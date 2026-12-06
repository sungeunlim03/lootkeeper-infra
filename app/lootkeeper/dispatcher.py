"""dispatcher: 대기 이벤트를 임대 방식으로 확보해 item-server로 전달한다.

흐름 (docs/02-architecture.md 5-2)
  짧은 트랜잭션으로 확보(커밋) → 트랜잭션 없이 지급 요청 → 짧은 트랜잭션으로 결과 기록
결과 기록은 lease_owner가 내 토큰일 때만 반영된다. 임대가 만료돼 다른 작업자가 가져갔다면
늦게 돌아온 작업자의 기록은 0건 갱신으로 무시된다.
"""
import logging
import random
import signal
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx
from prometheus_client import Counter, Histogram, start_http_server

from .common import env, make_pool

log = logging.getLogger("dispatcher")

# 지표 (Prometheus, METRICS_PORT 에서 /metrics): 전달 시도 결과와 "결제 접수 → 지급 완료" 지연
ATTEMPTS = Counter("lk_dispatch_attempts_total", "지급 요청 시도 수 (결과별)", ["result"])
DELIVERY_SECONDS = Histogram("lk_delivery_latency_seconds", "접수(received_at)부터 지급 완료 기록까지 걸린 시간",
                             buckets=(0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60, 120, 300, 600, 1800, 3600))
for _r in ("delivered", "retry", "dead", "lease_lost", "record_failed"):
    ATTEMPTS.labels(_r)

CLAIM_SQL = """
WITH c AS (
    SELECT event_id FROM events
    WHERE (status = 'pending' AND next_attempt_at <= now())
       OR (status = 'in_flight' AND lease_until < now())
    ORDER BY next_attempt_at
    LIMIT %(batch)s
    FOR UPDATE SKIP LOCKED
)
UPDATE events e
   SET status = 'in_flight',
       lease_owner = %(owner)s,
       lease_until = now() + make_interval(secs => %(lease)s),
       attempts = e.attempts + 1
  FROM c
 WHERE e.event_id = c.event_id
RETURNING e.event_id, e.game_id, e.user_id, e.item_id, e.qty, e.attempts
"""

DONE_SQL = """
UPDATE events
   SET status = 'delivered', delivered_at = now(), lease_owner = NULL, lease_until = NULL, last_error = NULL
 WHERE event_id = %(event_id)s AND lease_owner = %(owner)s AND status = 'in_flight'
RETURNING EXTRACT(EPOCH FROM delivered_at - received_at)
"""

RETRY_SQL = """
UPDATE events
   SET status = CASE WHEN attempts >= %(max_attempts)s OR %(fatal)s THEN 'dead' ELSE 'pending' END,
       next_attempt_at = now() + make_interval(secs => %(delay)s),
       lease_owner = NULL, lease_until = NULL, last_error = %(error)s
 WHERE event_id = %(event_id)s AND lease_owner = %(owner)s AND status = 'in_flight'
"""


def claim(pool, owner, batch, lease_seconds):
    with pool.connection() as conn:
        with conn.transaction():
            cur = conn.execute(CLAIM_SQL, {"batch": batch, "owner": owner, "lease": lease_seconds})
            cols = [d.name for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]


def finish_ok_latency(pool, event_id, owner):
    """반환값: (갱신된 행 수, 접수부터 지급 완료까지 초). 행 수 0 이면 임대를 잃은 것."""
    with pool.connection() as conn:
        with conn.transaction():
            cur = conn.execute(DONE_SQL, {"event_id": event_id, "owner": owner})
            row = cur.fetchone()
            return cur.rowcount, (float(row[0]) if row and row[0] is not None else None)


def finish_ok(pool, event_id, owner):
    """반환값: 갱신된 행 수 (0이면 임대를 잃은 것)."""
    return finish_ok_latency(pool, event_id, owner)[0]


def finish_retry(pool, event_id, owner, error, delay, max_attempts, fatal=False):
    with pool.connection() as conn:
        with conn.transaction():
            return conn.execute(
                RETRY_SQL,
                {"event_id": event_id, "owner": owner, "error": error[:500], "delay": delay,
                 "max_attempts": max_attempts, "fatal": fatal},
            ).rowcount


def backoff(attempts, base, cap):
    """지수 백오프 + 무작위 지연 (여러 작업자가 동시에 몰려 재시도하지 않게)."""
    return min(cap, base * (2 ** max(0, attempts - 1))) * random.uniform(0.5, 1.0)


class Dispatcher:
    def __init__(self):
        self.pool = make_pool(env("LK_DB_DSN"), max_size=env("DB_POOL_MAX", "10", int), name="dispatcher")
        self.item_url = env("ITEM_SERVER_URL").rstrip("/") + "/grants"
        self.timeout = env("DISPATCH_TIMEOUT", "5", float)
        self.lease = env("LEASE_SECONDS", "30", float)
        self.batch = env("BATCH_SIZE", "20", int)
        self.concurrency = env("CONCURRENCY", "8", int)
        self.max_attempts = env("MAX_ATTEMPTS", "20", int)
        self.backoff_base = env("BACKOFF_BASE", "1", float)
        self.backoff_max = env("BACKOFF_MAX", "60", float)
        self.poll = env("POLL_INTERVAL", "0.5", float)
        self.http = httpx.Client(timeout=self.timeout)
        self.running = True
        self.lost_leases = 0
        self.record_failures = 0

    def safe_deliver(self, evt, owner):
        """이벤트 하나의 처리 중 오류가 실행 루프 전체를 멈추지 않게 한다.
        결과 기록(DB) 단계에서 실패하면 그 이벤트는 in_flight로 남고,
        임대가 만료되면 다른 작업자(또는 자신)가 다시 가져간다. 지급 서버는 event_id로 중복을 막는다."""
        try:
            self.deliver(evt, owner)
        except Exception as exc:
            self.record_failures += 1
            ATTEMPTS.labels("record_failed").inc()
            log.warning("result not recorded for %s, will be retried after lease expiry: %s",
                        evt["event_id"], exc)

    def deliver(self, evt, owner):
        body = {k: evt[k] for k in ("event_id", "game_id", "user_id", "item_id", "qty")}
        try:
            r = self.http.post(self.item_url, json=body)
        except httpx.HTTPError as exc:
            self._retry(evt, owner, f"{type(exc).__name__}: {exc}")
            return
        if r.status_code == 200:
            n, latency = finish_ok_latency(self.pool, evt["event_id"], owner)
            if n == 0:
                self.lost_leases += 1
                ATTEMPTS.labels("lease_lost").inc()
                log.warning("lease lost before recording delivery: %s", evt["event_id"])
            else:
                ATTEMPTS.labels("delivered").inc()
                if latency is not None:
                    DELIVERY_SECONDS.observe(latency)
        elif r.status_code == 409:
            # 같은 ID에 다른 내용: 재시도해도 해결되지 않으므로 실패 보관함으로
            self._retry(evt, owner, "409 conflict at item-server", fatal=True)
        else:
            self._retry(evt, owner, f"HTTP {r.status_code}")

    def _retry(self, evt, owner, error, fatal=False):
        delay = backoff(evt["attempts"], self.backoff_base, self.backoff_max)
        if finish_retry(self.pool, evt["event_id"], owner, error, delay, self.max_attempts, fatal) == 0:
            self.lost_leases += 1
            ATTEMPTS.labels("lease_lost").inc()
            log.warning("lease lost before recording retry: %s", evt["event_id"])
        else:
            dead = fatal or evt["attempts"] >= self.max_attempts
            ATTEMPTS.labels("dead" if dead else "retry").inc()

    def run(self):
        signal.signal(signal.SIGTERM, lambda *_: setattr(self, "running", False))
        with ThreadPoolExecutor(max_workers=self.concurrency) as ex:
            while self.running:
                owner = str(uuid.uuid4())
                try:
                    events = claim(self.pool, owner, self.batch, self.lease)
                except Exception as exc:  # DB 전환 중 등: 잠시 쉬고 다시 시도
                    log.warning("claim failed: %s", exc)
                    time.sleep(1)
                    continue
                if not events:
                    time.sleep(self.poll)
                    continue
                list(ex.map(lambda e: self.safe_deliver(e, owner), events))
        # 종료 신호(SIGTERM, 쿠버네티스 Pod 종료) 후 자원을 직접 닫는다.
        # 닫지 않으면 인터프리터 종료 중 연결 풀 정리가 백그라운드 스레드를 기다리며 멈춘다(로컬 테스트에서 확인).
        self.http.close()
        self.pool.close(timeout=5)
        log.info("dispatcher stopped (lost leases: %d, unrecorded results: %d)",
                 self.lost_leases, self.record_failures)


def main():
    logging.basicConfig(level=env("LOG_LEVEL", "INFO"), format="%(asctime)s %(name)s %(levelname)s %(message)s")
    port = env("METRICS_PORT", "9100", int)
    if port > 0:
        start_http_server(port)  # HTTP 가 없는 작업자라 지표용 작은 서버를 따로 띄운다 (0 이면 끔)
    Dispatcher().run()


if __name__ == "__main__":
    main()
