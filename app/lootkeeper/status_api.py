"""status-api: 결제별 지급 상태와 전체 현황.

item-server에 의존하지 않고 중계 DB(events)만 읽는다. 지급 서버가 멈춰도 "지급 대기"를 보여 줄 수 있다.
캐시(Redis)는 다음 단계에서 붙인다.
"""
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from .common import env, make_pool

pool = make_pool(env("LK_DB_DSN"), max_size=env("DB_POOL_MAX", "10", int), name="status-api")
app = FastAPI(title="lootkeeper-status-api")


@app.on_event("shutdown")
def _close_pool():
    # 종료 시 연결 풀을 직접 닫는다 (dispatcher에서 확인한 종료 지연 방지)
    pool.close(timeout=5)

LABEL = {
    "pending": "결제 확인 · 지급 대기 중",
    "in_flight": "지급 처리 중",
    "delivered": "지급 완료",
    "dead": "확인 필요 (고객센터 처리 대상)",
}


@app.get("/healthz")
def healthz():
    return {"ok": True}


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
    try:
        with pool.connection() as conn:
            row = conn.execute(
                "SELECT status, attempts, received_at, delivered_at FROM events WHERE event_id = %s", (event_id,)
            ).fetchone()
    except Exception:
        return JSONResponse({"error": "temporarily unavailable"}, status_code=503)
    if row is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    st, attempts, received_at, delivered_at = row
    return {
        "event_id": event_id,
        "status": st,
        "message": LABEL[st],
        "attempts": attempts,
        "received_at": received_at.isoformat(),
        "delivered_at": delivered_at.isoformat() if delivered_at else None,
    }
