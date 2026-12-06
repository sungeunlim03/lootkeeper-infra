"""item-server: 게임사 지급 서버 역할(모의).

중복 확인 기록(grants)과 인벤토리 지급을 한 트랜잭션으로 처리한다 (docs/02-architecture.md 5-3).
FAULT_INJECTION=1 일 때만 /admin/fault 로 장애를 흉내 낸다 (실험용, 운영 배포에서는 끈다).
GET /inventory/{user_id}: 게임사 쪽 인벤토리 조회 (시연 상점 화면이 실제 지급 결과를 읽는 경로).
"""
import logging
import threading
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, generate_latest

from .common import env, make_pool, payload_hash, validate_event

log = logging.getLogger("item-server")

pool = make_pool(env("GAME_DB_DSN"), max_size=env("DB_POOL_MAX", "10", int), name="item-server")
FAULTS_ENABLED = env("FAULT_INJECTION", "0") == "1"

app = FastAPI(title="lootkeeper-item-server")

GRANTS = Counter("lk_grants_total", "지급 요청 처리 결과 (게임사 쪽)", ["result"])
for _r in ("granted", "already_granted", "conflict"):
    GRANTS.labels(_r)


@app.on_event("shutdown")
def _close_pool():
    # 종료 시 연결 풀을 직접 닫는다 (dispatcher에서 확인한 종료 지연 방지)
    pool.close(timeout=5)

_lock = threading.Lock()
_fault = {"mode": "none", "remaining": 0, "sleep": 0.0}
_stats = {"granted": 0, "already_granted": 0, "conflict": 0, "dropped_after_commit": 0}


def _take_fault():
    """남은 횟수가 있는 장애 모드를 하나 꺼낸다."""
    with _lock:
        mode = _fault["mode"]
        if mode == "none":
            return "none", 0.0
        if _fault["remaining"] > 0:
            _fault["remaining"] -= 1
            if _fault["remaining"] == 0:
                _fault["mode"] = "none"
        return mode, _fault["sleep"]


def _count(key):
    with _lock:
        _stats[key] += 1
    if key in ("granted", "already_granted", "conflict"):
        GRANTS.labels(key).inc()


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/metrics")
def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/inventory/{user_id}")
def inventory(user_id: str):
    if not user_id or len(user_id) > 128:
        return JSONResponse({"error": "user_id 형식이 잘못됐습니다"}, status_code=400)
    try:
        with pool.connection() as conn:
            rows = conn.execute(
                "SELECT item_id, qty FROM inventory WHERE user_id = %s AND qty > 0 ORDER BY item_id", (user_id,)
            ).fetchall()
    except Exception:
        return JSONResponse({"error": "temporarily unavailable"}, status_code=503)
    return {"user_id": user_id, "items": [{"item_id": i, "qty": q} for i, q in rows]}


@app.post("/grants")
def grant(evt: dict):
    problem = validate_event({**evt, "game_id": evt.get("game_id", "-")})
    if problem:
        return JSONResponse({"error": problem}, status_code=400)
    evt.setdefault("game_id", "-")
    h = payload_hash(evt)

    mode, sleep = _take_fault() if FAULTS_ENABLED else ("none", 0.0)
    if mode == "slow":
        time.sleep(sleep)

    with pool.connection() as conn:
        with conn.transaction():
            inserted = conn.execute(
                """INSERT INTO grants (event_id, user_id, item_id, qty, payload_hash)
                   VALUES (%s, %s, %s, %s, %s) ON CONFLICT (event_id) DO NOTHING RETURNING event_id""",
                (evt["event_id"], evt["user_id"], evt["item_id"], evt["qty"], h),
            ).fetchone()
            if inserted:
                conn.execute(
                    """INSERT INTO inventory (user_id, item_id, qty) VALUES (%s, %s, %s)
                       ON CONFLICT (user_id, item_id) DO UPDATE SET qty = inventory.qty + EXCLUDED.qty""",
                    (evt["user_id"], evt["item_id"], evt["qty"]),
                )
            else:
                stored = conn.execute(
                    "SELECT payload_hash FROM grants WHERE event_id = %s", (evt["event_id"],)
                ).fetchone()
    # 여기서 커밋 완료

    if mode == "drop_after_commit":
        # 지급은 끝났지만 응답이 늦어 호출자가 시간 초과로 끊는 상황
        _count("dropped_after_commit")
        time.sleep(sleep)

    if inserted:
        _count("granted")
        return {"result": "granted", "event_id": evt["event_id"]}
    if stored and stored[0] == h:
        _count("already_granted")
        return {"result": "already_granted", "event_id": evt["event_id"]}
    _count("conflict")
    return JSONResponse({"error": "event_id reused with different payload"}, status_code=409)


@app.post("/admin/fault")
async def set_fault(request: Request):
    if not FAULTS_ENABLED:
        return JSONResponse({"error": "fault injection disabled"}, status_code=404)
    body = await request.json()
    with _lock:
        _fault["mode"] = body.get("mode", "none")
        _fault["remaining"] = int(body.get("count", 0))
        _fault["sleep"] = float(body.get("sleep", 0))
    return dict(_fault)


@app.get("/admin/stats")
def stats():
    if not FAULTS_ENABLED:
        return JSONResponse({"error": "fault injection disabled"}, status_code=404)
    with _lock:
        return {"fault": dict(_fault), "stats": dict(_stats)}
