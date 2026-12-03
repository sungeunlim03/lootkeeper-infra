"""receiver: 결제 웹훅 접수.

규칙 (docs/02-architecture.md 5-1)
1. 서명 검증 실패 → 401, 저장하지 않음
2. INSERT 후 커밋이 끝나야 200
3. 같은 event_id 재전송: 내용이 같으면 200, 다르면 409
4. DB 오류·결과를 모르는 경우 → 503 (결제사가 재시도, 3번 규칙으로 중복 저장 없음)
"""
import json
import logging
import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from .common import env, make_pool, payload_hash, read_secret_file, validate_event, verify

log = logging.getLogger("receiver")

# 서명 키: 클러스터에서는 Secret 파일(WEBHOOK_SECRETS_FILE), 로컬 테스트에서는 환경 변수.
# 쉼표로 여러 개를 두면 키 교체 기간에 현재 키와 이전 키를 모두 받는다.
_secrets_file = os.environ.get("WEBHOOK_SECRETS_FILE")
_raw = read_secret_file(_secrets_file) if _secrets_file else env("WEBHOOK_SECRETS")
SECRETS = [s.strip() for s in _raw.split(",") if s.strip()]
pool = make_pool(env("LK_DB_DSN"), max_size=env("DB_POOL_MAX", "10", int), name="receiver")

app = FastAPI(title="lootkeeper-receiver")


@app.on_event("shutdown")
def _close_pool():
    # 종료 시 연결 풀을 직접 닫는다 (dispatcher에서 확인한 종료 지연 방지)
    pool.close(timeout=5)

INSERT_SQL = """
INSERT INTO events (event_id, game_id, user_id, item_id, qty, payload_hash)
VALUES (%(event_id)s, %(game_id)s, %(user_id)s, %(item_id)s, %(qty)s, %(payload_hash)s)
ON CONFLICT (event_id) DO NOTHING
RETURNING event_id
"""


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/readyz")
def readyz():
    try:
        with pool.connection() as conn:
            conn.execute("SELECT 1")
        return {"ok": True}
    except Exception:
        return JSONResponse({"ok": False}, status_code=503)


@app.post("/webhooks")
async def webhooks(request: Request):
    body = await request.body()
    if not verify(SECRETS, request.headers.get("x-lk-timestamp"), request.headers.get("x-lk-signature"), body):
        return JSONResponse({"error": "invalid signature"}, status_code=401)
    try:
        evt = json.loads(body)
    except ValueError:
        return JSONResponse({"error": "invalid json"}, status_code=400)
    problem = validate_event(evt)
    if problem:
        return JSONResponse({"error": problem}, status_code=400)
    evt["payload_hash"] = payload_hash(evt)
    # DB 호출은 블로킹이라 스레드에서 실행 (이벤트 루프를 막지 않게)
    return await run_in_threadpool(_store, evt)


def _store(evt):
    # DB 작업은 짧은 트랜잭션 하나.
    try:
        with pool.connection() as conn:
            with conn.transaction():
                row = conn.execute(INSERT_SQL, evt).fetchone()
                if row is None:
                    stored = conn.execute(
                        "SELECT payload_hash FROM events WHERE event_id = %s", (evt["event_id"],)
                    ).fetchone()
            # 여기까지 오면 커밋이 끝난 상태
    except Exception as exc:  # DB 오류, 연결 끊김, 풀 대기 시간 초과 포함
        log.warning("store failed for %s: %s", evt["event_id"], exc)
        return JSONResponse({"error": "temporarily unavailable"}, status_code=503)

    if row is not None:
        return {"status": "accepted", "event_id": evt["event_id"]}
    if stored and stored[0] == evt["payload_hash"]:
        return {"status": "duplicate", "event_id": evt["event_id"]}
    return JSONResponse({"error": "event_id reused with different payload"}, status_code=409)
