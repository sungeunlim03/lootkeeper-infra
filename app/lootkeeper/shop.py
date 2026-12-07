"""shop: 시연용 게임 상점 + 모의 결제사 (한 페이지).

역할 구분 (docs/02-architecture.md 1장)
- 브라우저: 아이템을 고르고 "구매"를 누른다. 서명 키는 브라우저에 없다.
- shop(이 서버): 게임 상점과 결제사 역할. 결제가 끝났다고 보고, 서명한 결제 완료 웹훅을
  LootKeeper receiver 로 보낸다(클러스터에서는 lb 의 https 주소, 실제 결제사와 같은 경로).
  2xx 를 받을 때까지 재시도하는 것은 결제사 책임이다(설계 5-5).
- 지급 상태: LootKeeper status-api 를 서버끼리 조회. 인벤토리: 게임사 item-server 를 조회.
  화면은 타이머가 아니라 이 두 조회 결과로 바뀐다.

시연용 단순화 (보고서에 적는다)
- 주문·재시도 대기는 이 프로세스 메모리에만 있다. Pod 가 다시 뜨면 "아직 접수 안 된 주문"은 사라진다
  (실제 결제사는 영구 저장소에 둔다). 그래서 replicas 1.
- 사용자 인증·실제 결제는 없다. 상품·수량·사용자 ID 형식과 초당 구매 수만 제한한다.
- /admin/resend 는 같은 결제 알림을 다시 보내 "중복 지급이 없는지" 보여 주는 운영자 기능.
  Pod 안(127.0.0.1)에서 온 요청만 받는다 (kubectl exec 로 호출, tests/demo/fault.sh resend).
- /admin/ledger 는 결제사 발송 기록(주문별 사용자·상품·수량·접수 여부)을 JSON Lines 로 꺼내는 운영자 기능.
  대조 Job(tests/tools/reconcile.py)의 입력 형식과 같아서 시연 주문을 주문 ID별로 대조할 수 있다. 역시 127.0.0.1 만.
"""
import json
import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from starlette.concurrency import run_in_threadpool

from .common import env, read_secret_file, sign

log = logging.getLogger("shop")

CATALOG = {
    "gem_box": {"name": "작은 보석 상자", "price": 3300, "desc": "보석 100개가 담긴 상자"},
    "potion_hp": {"name": "회복 물약", "price": 500, "desc": "체력을 회복하는 붉은 물약"},
    "apple_juice": {"name": "사과 주스", "price": 300, "desc": "여행 중 마시기 좋은 주스"},
    "travel_map": {"name": "여행 지도", "price": 1200, "desc": "주변 마을과 길이 표시된 지도"},
    "old_compass": {"name": "낡은 나침반", "price": 2500, "desc": "다음 목적지를 찾는 작은 나침반"},
    "green_cloak": {"name": "초록 망토", "price": 6600, "desc": "가볍게 걸칠 수 있는 여행용 망토"},
}
USER_RE = re.compile(r"^[A-Za-z0-9_-]{3,32}$")
MAX_QTY = 10
MAX_ORDERS = 5000          # 메모리 보호: 이보다 많으면 새 주문을 받지 않는다
RATE_PER_SEC = 5           # 전체 초당 구매 수 제한 (시연용 상한)

_secrets_file = os.environ.get("WEBHOOK_SECRETS_FILE")
_raw = read_secret_file(_secrets_file) if _secrets_file else env("WEBHOOK_SECRETS")
SECRET = [s.strip() for s in _raw.split(",") if s.strip()][0]   # 첫 번째 = 현재 키
RECEIVER_URL = env("RECEIVER_URL").rstrip("/") + "/webhooks"
STATUS_URL = env("STATUS_API_URL").rstrip("/")
ITEM_URL = env("ITEM_SERVER_URL").rstrip("/")
CA_FILE = os.environ.get("RECEIVER_CA_FILE")                     # https 인증서 검증용 시험 CA (없으면 시스템 신뢰 목록)
GAME_ID = env("GAME_ID", "game-a")

PURCHASES = Counter("lk_shop_purchases_total", "상점 구매 요청 (결과별)", ["result"])
SENDS = Counter("lk_shop_webhook_sends_total", "결제 완료 알림 발송 시도 (결과별)", ["result"])
ACK_SECONDS = Histogram("lk_shop_ack_seconds", "구매부터 LootKeeper 접수(2xx)까지 걸린 시간",
                        buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60, 300))
for _r in ("accepted", "rejected", "rate_limited"):
    PURCHASES.labels(_r)
for _r in ("ack", "duplicate", "retry", "fatal"):
    SENDS.labels(_r)

_lock = threading.Lock()
_orders = {}          # order_id(= event_id) → 주문 기록
_rate = {"sec": 0, "n": 0}
_http_receiver = httpx.Client(timeout=5, verify=CA_FILE or True)
_http_internal = httpx.Client(timeout=3)

app = FastAPI(title="lootkeeper-shop-demo")
PAGE = (Path(__file__).parent / "static" / "shop.html").read_text(encoding="utf-8")


def _signed_post(evt):
    body = json.dumps(evt, separators=(",", ":")).encode()
    ts = int(time.time())
    headers = {"content-type": "application/json", "x-lk-timestamp": str(ts), "x-lk-signature": sign(SECRET, ts, body)}
    return _http_receiver.post(RECEIVER_URL, content=body, headers=headers)


def _send_once(order):
    """알림 한 번 발송. 2xx 면 접수 확인, 400·401·409 는 다시 보내도 해결되지 않으므로 중단."""
    try:
        r = _signed_post(order["event"])
        code = r.status_code
    except httpx.HTTPError as exc:
        code, err = None, type(exc).__name__
    else:
        err = None if 200 <= code < 300 else f"HTTP {code}"
    with _lock:
        order["send_attempts"] += 1
        order["last_send"] = time.time()
        order["last_error"] = err
        if code is not None and 200 <= code < 300:
            if not order["acked"]:
                order["acked"] = True
                order["acked_at"] = time.time()
                ACK_SECONDS.observe(time.time() - order["created"])
            SENDS.labels("ack").inc()
        elif code in (400, 401, 409):
            order["fatal"] = True
            SENDS.labels("fatal").inc()
        else:
            SENDS.labels("retry").inc()
    return code


def _retry_loop():
    """접수 확인(2xx)을 못 받은 주문을 지수 백오프로 다시 보낸다 (결제사 재시도 역할)."""
    while True:
        time.sleep(0.5)
        now = time.time()
        with _lock:
            due = [o for o in _orders.values()
                   if not o["acked"] and not o["fatal"] and now - o["last_send"] >= o["backoff"]]
            for o in due:
                o["backoff"] = min(30.0, o["backoff"] * 2)
        for o in due:
            _send_once(o)


threading.Thread(target=_retry_loop, name="shop-retry", daemon=True).start()


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/metrics")
def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/shop/")
def page():
    return HTMLResponse(PAGE, headers={
        "Cache-Control": "no-store",
        "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
                                   "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'",
        "X-Content-Type-Options": "nosniff",
    })


@app.get("/shop/api/catalog")
def catalog():
    return {"game_id": GAME_ID, "items": [{"item_id": k, **v} for k, v in CATALOG.items()], "max_qty": MAX_QTY}


@app.post("/shop/api/purchase")
async def purchase(request: Request):
    try:
        req = await request.json()
    except ValueError:
        req = None
    if not isinstance(req, dict):
        PURCHASES.labels("rejected").inc()
        return JSONResponse({"error": "JSON 객체가 필요합니다"}, status_code=400)
    user, item, qty = req.get("user_id"), req.get("item_id"), req.get("qty")
    if not isinstance(user, str) or not USER_RE.match(user):
        PURCHASES.labels("rejected").inc()
        return JSONResponse({"error": "사용자 ID 는 영문·숫자·_- 3~32자"}, status_code=400)
    if item not in CATALOG:
        PURCHASES.labels("rejected").inc()
        return JSONResponse({"error": "없는 상품"}, status_code=400)
    if not isinstance(qty, int) or isinstance(qty, bool) or not 1 <= qty <= MAX_QTY:
        PURCHASES.labels("rejected").inc()
        return JSONResponse({"error": f"수량은 1~{MAX_QTY}"}, status_code=400)
    now = time.time()
    with _lock:
        sec = int(now)
        if _rate["sec"] != sec:
            _rate.update(sec=sec, n=0)
        if _rate["n"] >= RATE_PER_SEC or len(_orders) >= MAX_ORDERS:
            PURCHASES.labels("rate_limited").inc()
            return JSONResponse({"error": "요청이 많습니다. 잠시 후 다시 시도하세요"}, status_code=429)
        _rate["n"] += 1
        order_id = f"shop_{uuid.uuid4().hex[:20]}"
        order = {"event": {"event_id": order_id, "game_id": GAME_ID, "user_id": user, "item_id": item, "qty": qty},
                 "created": now, "acked": False, "fatal": False, "send_attempts": 0, "last_send": 0.0,
                 "last_error": None, "backoff": 1.0, "acked_at": None}
        _orders[order_id] = order
    PURCHASES.labels("accepted").inc()
    # 첫 발송은 바로 한다. 실패해도 구매(결제)는 끝난 것이고, 재시도 스레드가 계속 보낸다.
    await run_in_threadpool(_send_once, order)
    return {"order_id": order_id, "payment": "paid", **_relay(order)}


def _relay(order):
    with _lock:
        return {"relay": "acked" if order["acked"] else ("failed" if order["fatal"] else "retrying"),
                "send_attempts": order["send_attempts"], "last_error": order["last_error"]}


STAGE = {
    "pending": ("waiting", "접수 완료 · 지급 대기 중"),
    "in_flight": ("processing", "지급 처리 중"),
    "delivered": ("delivered", "지급 완료"),
    "dead": ("failed", "확인 필요 (고객센터)"),
}


@app.get("/shop/api/orders/{order_id}")
def order_status(order_id: str):
    with _lock:
        order = _orders.get(order_id)
    if order is None:
        return JSONResponse({"error": "이 상점 서버에 없는 주문 (서버가 다시 시작됐을 수 있음)"}, status_code=404)
    relay = _relay(order)
    out = {"order_id": order_id, **{k: order["event"][k] for k in ("user_id", "item_id", "qty")},
           "created_at": order["created"], **relay}
    if relay["relay"] == "failed":
        return {**out, "stage": "failed", "message": "결제 알림 거부됨 (확인 필요)"}
    if relay["relay"] == "retrying":
        return {**out, "stage": "relaying", "message": "결제 완료 · 지급 요청 전달 중"}
    try:
        r = _http_internal.get(f"{STATUS_URL}/status/{order_id}")
    except httpx.HTTPError:
        return {**out, "stage": "unknown", "message": "결제 완료 · 지급 상태 조회 불가"}
    if r.status_code != 200:
        return {**out, "stage": "unknown", "message": "결제 완료 · 지급 상태 조회 불가"}
    st = r.json()
    stage, msg = STAGE.get(st.get("status"), ("unknown", "알 수 없음"))
    return {**out, "stage": stage, "message": msg, "attempts": st.get("attempts"),
            "received_at": st.get("received_at"), "delivered_at": st.get("delivered_at")}


@app.get("/shop/api/inventory/{user_id}")
def inventory(user_id: str):
    if not USER_RE.match(user_id):
        return JSONResponse({"error": "사용자 ID 형식"}, status_code=400)
    try:
        r = _http_internal.get(f"{ITEM_URL}/inventory/{user_id}")
    except httpx.HTTPError:
        return JSONResponse({"error": "게임 서버 응답 없음 (인벤토리 조회 불가)"}, status_code=503)
    if r.status_code != 200:
        return JSONResponse({"error": "게임 서버 응답 없음 (인벤토리 조회 불가)"}, status_code=503)
    return r.json()


def _from_pod(request):
    """운영자 기능은 Pod 안(kubectl exec)에서 온 요청만. lb·NodePort 를 거친 요청은 127.0.0.1 이 아니다."""
    return request.client is not None and request.client.host == "127.0.0.1"


@app.get("/admin/ledger")
def ledger(request: Request, user_id: Optional[str] = None):
    """발송 기록을 주문 시각 순 JSON Lines 로. user_id 를 주면 그 사용자 주문만.
    acked = receiver 가 2xx 로 접수했는지. 대조는 접수된 주문을 events·grants·inventory 와 주문 ID별로 비교한다."""
    if not _from_pod(request):
        return JSONResponse({"error": "not found"}, status_code=404)
    if user_id is not None and not USER_RE.match(user_id):
        return JSONResponse({"error": "사용자 ID 형식"}, status_code=400)
    with _lock:
        rows = [{**o["event"], "acked": o["acked"], "fatal": o["fatal"], "attempts": o["send_attempts"],
                 "last_error": o["last_error"], "created_at": round(o["created"], 3),
                 "acked_at": round(o["acked_at"], 3) if o["acked_at"] else None}
                for o in _orders.values() if user_id is None or o["event"]["user_id"] == user_id]
    rows.sort(key=lambda r: r["created_at"])
    body = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    return Response(body, media_type="application/x-ndjson")


@app.post("/admin/resend/{order_id}")
def resend(order_id: str, request: Request):
    """같은 결제 알림(같은 event_id·내용)을 한 번 더 보낸다. Pod 안에서 온 요청만."""
    if not _from_pod(request):
        return JSONResponse({"error": "not found"}, status_code=404)
    with _lock:
        order = _orders.get(order_id)
    if order is None:
        return JSONResponse({"error": "없는 주문"}, status_code=404)
    try:
        r = _signed_post(order["event"])
    except httpx.HTTPError as exc:
        return JSONResponse({"error": type(exc).__name__}, status_code=502)
    try:
        body = r.json()
    except ValueError:
        body = {"raw": r.text[:200]}
    if r.status_code == 200 and body.get("status") == "duplicate":
        SENDS.labels("duplicate").inc()
    return {"order_id": order_id, "receiver_status": r.status_code, "receiver_body": body}
