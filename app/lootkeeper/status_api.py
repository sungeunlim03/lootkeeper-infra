"""status-api: 결제별 지급 상태와 전체 현황.

item-server에 의존하지 않고 중계 DB(events)만 읽는다. 지급 서버가 멈춰도 "지급 대기"를 보여 줄 수 있다.
캐시(Redis)는 다음 단계에서 붙인다.

/metrics: 조회 요청 지표와 함께, 수집할 때마다 DB 에서 상태별 건수·가장 오래 기다린 시간을 읽어 내보낸다
(대기열 깊이 = 장애 중 쌓이는 양). DB 를 못 읽으면 lk_queue_scrape_ok 0 으로 알린다.
"""
import time

from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, Counter, Histogram, generate_latest
from prometheus_client.core import GaugeMetricFamily

from .common import env, make_pool

pool = make_pool(env("LK_DB_DSN"), max_size=env("DB_POOL_MAX", "10", int), name="status-api")
app = FastAPI(title="lootkeeper-status-api")


@app.on_event("shutdown")
def _close_pool():
    # 종료 시 연결 풀을 직접 닫는다 (dispatcher에서 확인한 종료 지연 방지)
    pool.close(timeout=5)

STATUS_REQUESTS = Counter("lk_status_requests_total", "상태 조회 요청 수 (결과별)", ["result"])
STATUS_SECONDS = Histogram("lk_status_duration_seconds", "상태 조회 처리 시간",
                           buckets=(0.002, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1))
for _r in ("found", "not_found", "unavailable"):
    STATUS_REQUESTS.labels(_r)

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
def status(event_id: str):
    t0 = time.perf_counter()
    resp, result = _status(event_id)
    STATUS_REQUESTS.labels(result).inc()
    STATUS_SECONDS.observe(time.perf_counter() - t0)
    return resp


def _status(event_id):
    try:
        with pool.connection() as conn:
            row = conn.execute(
                "SELECT status, attempts, received_at, delivered_at FROM events WHERE event_id = %s", (event_id,)
            ).fetchone()
    except Exception:
        return JSONResponse({"error": "temporarily unavailable"}, status_code=503), "unavailable"
    if row is None:
        return JSONResponse({"error": "not found"}, status_code=404), "not_found"
    st, attempts, received_at, delivered_at = row
    return {
        "event_id": event_id,
        "status": st,
        "message": LABEL[st],
        "attempts": attempts,
        "received_at": received_at.isoformat(),
        "delivered_at": delivered_at.isoformat() if delivered_at else None,
    }, "found"
