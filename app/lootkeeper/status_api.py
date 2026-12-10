"""status-api: 결제별 지급 상태와 전체 현황.

item-server에 의존하지 않고 중계 DB(events)만 읽는다. 지급 서버가 멈춰도 "지급 대기"를 보여 줄 수 있다.

조회 캐시 (Redis, 상태 조회 /status/<id> 에만. 12/10 추가, 설계 문서 3장·5장)
- 캐시는 '편의'일 뿐 원본은 DB 다. Redis 가 없거나 느리거나 오류면 짧은 제한 시간(기본 200ms) 뒤 DB 로 읽고,
  오류가 연달아 CACHE_FAIL_THRESHOLD 번(기본 3) 나면 CACHE_COOLDOWN 초(기본 5) 동안 Redis 를 건너뛴다
  (Redis 가 죽었을 때 매 요청이 제한 시간만큼 늦어지지 않게). 1순위 가용성.
  12/10 조정: 처음 판(제한 50ms, 오류 1번이면 5초 건너뜀)은 부하로 Pod CPU 가 상한(0.5코어)에 붙자 Redis 가 멀쩡한데도
  가끔 제한 시간을 넘겨(가능한 원인: CPU 대기·TLS 연결 맺기, 확인 안 함) 그때마다 그 Pod 가 5초씩 캐시를 건너뛰었다
  (after-on 1000 RPS: 응답 헤더 error 32건, skipped 50,214건). 그래서 제한 시간을 늘리고 '연달아 3번'일 때만 건너뛴다.
- 상태별 보관 시간: 지급 완료(delivered)는 다시 바뀌지 않아 길게(CACHE_TTL_FINAL, 기본 60초),
  대기·처리 중·dead 는 짧게(CACHE_TTL_OPEN, 기본 5초) — dead 는 사람이 재처리하면 바뀔 수 있어서 짧게 둔다.
  404(없는 결제)는 저장하지 않는다 (막 접수된 결제를 잠깐이라도 '없음'으로 보이지 않게).
  → 지급 완료가 화면에 늦게 보이는 최대 시간 ≈ CACHE_TTL_OPEN (요구사항 "상태가 수 초 늦게 반영")
- 응답 헤더 X-LK-Cache: hit | miss | off | error | skipped | bypass (부하 시험이 적중률을 셀 수 있게)
- 표본 기반 상태 불일치 검사: 캐시에서 꺼낸 응답 중 CACHE_VERIFY_SAMPLE(기본 0.02) 비율만 DB 와 다시 비교한다.
  상태가 다르면 '불일치'로 세고, DB 가 이미 지급 완료면 'DB 지급 완료 후 경과 시간(DB 시계 now() - delivered_at)'을 남긴다.
  이것은 표본의 불일치율·경과 시간이지, 사용자가 완료를 처음 본 시간이 아니다 (그건 tests/load/reflect_probe.py)
- 캐시 우회: 요청 헤더 X-LK-Cache-Bypass: 1 이 있고 출발지가 이 Pod 안(127.0.0.1)일 때만 DB 를 직접 읽는다.
  바깥(lb·NodePort)에서 오는 요청은 출발지가 127.0.0.1 이 아니라 우회할 수 없다 (캐시를 피해 DB 를 두드리는 길을 만들지 않음)
- Redis 연결: TLS(시험용 CA 로 서버 인증서·IP 검증) + ACL 사용자 lk_status(키 lk:st:* 의 GET·SET 만)

/metrics: 조회 요청 지표와 함께, 수집할 때마다 DB 에서 상태별 건수·가장 오래 기다린 시간을 읽어 내보낸다
(대기열 깊이 = 장애 중 쌓이는 양). DB 를 못 읽으면 lk_queue_scrape_ok 0 으로 알린다.
"""
import json
import os
import random
import threading
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, Counter, Histogram, generate_latest
from prometheus_client.core import GaugeMetricFamily

from .common import env, make_pool, read_secret_file

pool = make_pool(env("LK_DB_DSN"), max_size=env("DB_POOL_MAX", "10", int), name="status-api")
app = FastAPI(title="lootkeeper-status-api")


@app.on_event("shutdown")
def _close_pool():
    # 종료 시 연결 풀을 직접 닫는다 (dispatcher에서 확인한 종료 지연 방지)
    pool.close(timeout=5)

STATUS_REQUESTS = Counter("lk_status_requests_total", "상태 조회 요청 수 (결과별)", ["result"])
# 캐시 적중은 1ms 안팎이라 0.5ms·1ms 칸을 더했다 (12/10). 그 전 이미지와는 칸이 달라 Grafana p95 의 0~2ms 구간 해상도가 다르다
STATUS_SECONDS = Histogram("lk_status_duration_seconds", "상태 조회 처리 시간",
                           buckets=(0.0005, 0.001, 0.002, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1))
for _r in ("found", "not_found", "unavailable"):
    STATUS_REQUESTS.labels(_r)
CACHE_REQUESTS = Counter("lk_cache_requests_total", "상태 조회 캐시 결과", ["result"])
for _r in ("hit", "miss", "error", "skipped", "off", "bypass"):
    CACHE_REQUESTS.labels(_r)
CACHE_WRITE_ERRORS = Counter("lk_cache_write_errors_total", "캐시에 쓰다 실패한 수 (응답은 DB 값으로 정상)")
STALE_CHECKS = Counter("lk_cache_stale_checks_total", "표본 기반 상태 불일치 검사 (캐시 응답 상태 vs DB)", ["result"])
for _r in ("match", "mismatch", "error"):
    STALE_CHECKS.labels(_r)
STALE_AGE = Histogram("lk_cache_stale_age_seconds", "불일치 표본에서 DB 지급 완료 후 지난 시간 (DB 시계)",
                      buckets=(0.1, 0.25, 0.5, 1, 2, 3, 5, 10, 30, 60, 120))

QUEUE_SQL = """
SELECT s.status, count(e.event_id)
  FROM unnest(ARRAY['pending','in_flight','delivered','dead']) AS s(status)
  LEFT JOIN events e ON e.status = s.status
 GROUP BY s.status
"""
OLDEST_SQL = "SELECT EXTRACT(EPOCH FROM now() - min(received_at)) FROM events WHERE status IN ('pending','in_flight')"


class QueueCollector:
    """Prometheus 가 /metrics 를 읽을 때 DB 에서 현재 대기열 상태를 읽는다 (15초마다 쿼리 2개)."""

    def collect(self):
        ok = GaugeMetricFamily("lk_queue_scrape_ok", "대기열 상태를 DB 에서 읽었는지 (1 성공, 0 실패)")
        try:
            with pool.connection(timeout=2) as conn:
                rows = conn.execute(QUEUE_SQL).fetchall()
                oldest = conn.execute(OLDEST_SQL).fetchone()[0]
        except Exception:
            ok.add_metric([], 0)
            yield ok
            return
        events = GaugeMetricFamily("lk_queue_events", "상태별 이벤트 수", labels=["status"])
        for st, n in rows:
            events.add_metric([st], n)
        yield events
        yield GaugeMetricFamily("lk_queue_oldest_waiting_seconds", "아직 지급되지 않은 건 중 가장 오래 기다린 시간",
                                value=float(oldest) if oldest is not None else 0.0)
        ok.add_metric([], 1)
        yield ok


REGISTRY.register(QueueCollector())

LABEL = {
    "pending": "결제 확인 · 지급 대기 중",
    "in_flight": "지급 처리 중",
    "delivered": "지급 완료",
    "dead": "확인 필요 (고객센터 처리 대상)",
}


class StatusCache:
    """Redis 조회 캐시. 실패해도 예외를 밖으로 내지 않는다 (호출한 쪽은 None 을 받으면 DB 로 간다)"""

    def __init__(self):
        self.mode = os.environ.get("CACHE_MODE", "off").strip().lower()
        self.ttl_final = env("CACHE_TTL_FINAL", "60", int)
        self.ttl_open = env("CACHE_TTL_OPEN", "5", int)
        self.cooldown = env("CACHE_COOLDOWN", "5", float)
        self.threshold = env("CACHE_FAIL_THRESHOLD", "3", int)
        self.fails = 0
        self.sample = env("CACHE_VERIFY_SAMPLE", "0.02", float)
        self.skip_until = 0.0
        self.lock = threading.Lock()
        self.client = None
        if self.mode not in ("on", "off"):
            raise RuntimeError("CACHE_MODE 는 on 또는 off")
        if self.mode == "on":
            import redis
            from redis.backoff import NoBackoff
            from redis.retry import Retry
            host = env("CACHE_HOST")
            if not host:
                raise RuntimeError("CACHE_MODE=on 인데 CACHE_HOST 가 비어 있음")
            timeout = env("CACHE_TIMEOUT", "0.2", float)
            self.client = redis.Redis(
                host=host, port=env("CACHE_PORT", "6379", int), username=env("CACHE_USER", "lk_status"),
                password=read_secret_file(env("CACHE_PASSWORD_FILE")),
                ssl=env("CACHE_TLS", "1") == "1", ssl_ca_certs=os.environ.get("CACHE_CA_FILE") or None,
                ssl_check_hostname=True,
                socket_timeout=timeout, socket_connect_timeout=timeout,
                retry=Retry(NoBackoff(), 0),       # 다시 시도하지 않는다: 늦어지느니 바로 DB 로
                protocol=2, driver_info=None,  # 연결 때 HELLO·CLIENT SETINFO 를 보내지 않음 (ACL 최소 권한)
                max_connections=64, decode_responses=True)

    def usable(self):
        return self.client is not None and time.monotonic() >= self.skip_until

    def _fail(self):
        """오류 1번. 연달아 threshold 번이면 cooldown 초 동안 건너뛴다"""
        with self.lock:
            self.fails += 1
            if self.fails >= self.threshold:
                self.skip_until = time.monotonic() + self.cooldown
                self.fails = 0

    def _ok(self):
        if self.fails:
            with self.lock:
                self.fails = 0

    def get(self, event_id):
        """(값 또는 None, 결과 표시)"""
        if self.client is None:
            return None, "off"
        if not self.usable():
            return None, "skipped"
        try:
            raw = self.client.get("lk:st:" + event_id)
        except Exception:
            self._fail()
            return None, "error"
        self._ok()
        return (json.loads(raw), "hit") if raw else (None, "miss")

    def put(self, event_id, body):
        if not self.usable():
            return
        ttl = self.ttl_final if body["status"] == "delivered" else self.ttl_open
        try:
            self.client.set("lk:st:" + event_id, json.dumps(body, separators=(",", ":")), ex=ttl)
        except Exception:
            CACHE_WRITE_ERRORS.inc()
            self._fail()


cache = StatusCache()


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/metrics")
def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/status/summary")
def summary():
    try:
        with pool.connection() as conn:
            rows = conn.execute("SELECT status, count(*) FROM events GROUP BY status").fetchall()
            oldest = conn.execute(
                "SELECT EXTRACT(EPOCH FROM now() - min(received_at)) FROM events WHERE status IN ('pending','in_flight')"
            ).fetchone()[0]
    except Exception:
        return JSONResponse({"error": "temporarily unavailable"}, status_code=503)
    counts = {s: 0 for s in LABEL}
    counts.update({s: c for s, c in rows})
    return {"counts": counts, "oldest_waiting_seconds": float(oldest) if oldest is not None else 0.0}


@app.get("/status/{event_id}")
def status(event_id: str, request: Request):
    t0 = time.perf_counter()
    bypass = (request.headers.get("x-lk-cache-bypass") == "1"
              and request.client is not None and request.client.host in ("127.0.0.1", "::1"))
    code, body, result, cres = _status(event_id, bypass)
    STATUS_REQUESTS.labels(result).inc()
    CACHE_REQUESTS.labels(cres).inc()
    STATUS_SECONDS.observe(time.perf_counter() - t0)
    return JSONResponse(body, status_code=code, headers={"X-LK-Cache": cres})


def _db_row(event_id):
    with pool.connection() as conn:
        return conn.execute(
            "SELECT status, attempts, received_at, delivered_at FROM events WHERE event_id = %s", (event_id,)
        ).fetchone()


def _verify(event_id, cached):
    """표본 기반 상태 불일치 검사: 캐시 응답의 상태와 DB 상태 비교. 경과 시간은 DB 시계끼리(now() - delivered_at)"""
    try:
        with pool.connection() as conn:
            row = conn.execute("SELECT status, EXTRACT(EPOCH FROM now() - delivered_at) FROM events WHERE event_id = %s",
                               (event_id,)).fetchone()
    except Exception:
        STALE_CHECKS.labels("error").inc()
        return
    if row is None or row[0] == cached["status"]:
        STALE_CHECKS.labels("match").inc()
        return
    STALE_CHECKS.labels("mismatch").inc()
    if row[0] == "delivered" and row[1] is not None:
        STALE_AGE.observe(max(0.0, float(row[1])))


def _status(event_id, bypass=False):
    """반환: (HTTP 코드, 본문, 조회 결과, 캐시 결과)"""
    cres = "bypass" if bypass else "off"
    if not bypass and len(event_id) <= 128:
        cached, cres = cache.get(event_id)
        if cached is not None:
            if cache.sample > 0 and random.random() < cache.sample:
                _verify(event_id, cached)
            return 200, cached, "found", "hit"
    try:
        row = _db_row(event_id)
    except Exception:
        return 503, {"error": "temporarily unavailable"}, "unavailable", cres
    if row is None:
        return 404, {"error": "not found"}, "not_found", cres
    st, attempts, received_at, delivered_at = row
    body = {
        "event_id": event_id,
        "status": st,
        "message": LABEL[st],
        "attempts": attempts,
        "received_at": received_at.isoformat(),
        "delivered_at": delivered_at.isoformat() if delivered_at else None,
    }
    if cres == "miss":
        cache.put(event_id, body)
    return 200, body, "found", cres
