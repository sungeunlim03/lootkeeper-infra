"""모의 결제사: 서명된 결제 완료 웹훅을 보낸다.

2xx를 받기 전까지는 결제사 책임이다(docs/02-architecture.md 5-5).
그래서 보낸 이벤트를 발송 기록(ledger, JSON Lines)에 남기고, 2xx를 받을 때까지 재시도한다.
이 기록이 대조(reconcile.py)의 기준이 된다.

사용 예:
  python mock_provider.py --url http://127.0.0.1:18081 --secret-file webhook.secret --count 100 --ledger ledger.jsonl --unique-users
  (--secret 은 로컬 테스트용. 클라우드에서는 명령 인자에 키가 남지 않도록 --secret-file 을 쓴다)
  --rate 10 : 초당 10건 속도로 첫 발송을 나눠 보낸다 (장애를 "발송 도중에" 넣는 시험용. 0 이면 최대한 빨리)
"""
import argparse
import json
import random
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "app"))
from lootkeeper.common import sign  # noqa: E402

ITEMS = ["gem_pack_100", "skin_dragon", "booster_xp", "starter_bundle"]


def make_events(count, prefix=None, game_id="game-a", unique_users=False):
    """event_id 는 실행마다 새 접두어라 이전 실행과 겹치지 않는다.
    unique_users=True 면 사용자 ID 에도 접두어를 붙여, 인벤토리 대조가 이전 실행분과 섞이지 않게 한다."""
    prefix = prefix or uuid.uuid4().hex[:8]
    user_tag = f"{prefix}_" if unique_users else ""
    return [
        {
            "event_id": f"pay_{prefix}_{i:06d}",
            "game_id": game_id,
            "user_id": f"user_{user_tag}{random.randint(1, max(1, count // 3)):05d}",
            "item_id": random.choice(ITEMS),
            "qty": random.choice([1, 1, 1, 2, 5]),
        }
        for i in range(count)
    ]


def _post(client, url, secret, evt):
    body = json.dumps(evt, separators=(",", ":")).encode()
    ts = int(time.time())
    headers = {"content-type": "application/json", "x-lk-timestamp": str(ts), "x-lk-signature": sign(secret, ts, body)}
    return client.post(url, content=body, headers=headers)


def send_events(url, secret, events, dup=1, concurrency=20, max_duration=120.0, retry_base=0.2, retry_cap=2.0, verify=True,
                rate=0.0, progress=None):
    """각 이벤트를 dup번씩 보낸다. 각 발송은 2xx 또는 409를 받을 때까지(최대 max_duration) 재시도한다.
    verify: https 인증서 검증 (True = 시스템 신뢰 목록, 파일 경로 = 그 CA 로 검증). 검증을 끄는 선택지는 두지 않는다.
    rate: 초당 첫 발송 수 (0 = 제한 없음). k번째 발송은 시작 후 k/rate 초 이전에는 보내지 않는다.
          재시도 마감은 "마지막 예정 발송 시각 + max_duration" 이라 느리게 보내도 뒤쪽 이벤트가 재시도 기회를 잃지 않는다.
    progress: 파일 경로. 처음 2xx 를 받을 때마다 event_id 한 줄을 바로 덧붙인다 (장애를 넣기 전에 '이미 2xx 를 받은 목록'을
              시각 비교 없이 확정하려고. 진행기가 이 파일을 읽은 뒤에 장애를 넣는다)
    반환: event_id → 발송 결과(acked, acked_at, status, attempts, latencies)"""
    prog = open(progress, "a", encoding="utf-8", buffering=1) if progress else None
    url = url.rstrip("/") + "/webhooks"
    results = {e["event_id"]: {"event": e, "acked": False, "acked_at": None, "status": None, "attempts": 0, "latencies": []}
               for e in events}
    lock = threading.Lock()
    jobs = [e for e in events for _ in range(dup)]
    random.shuffle(jobs)
    t_start = time.time()
    span = len(jobs) / rate if rate > 0 else 0.0
    deadline = t_start + span + max_duration

    def one(job):
        idx, evt = job
        if rate > 0:
            wait = t_start + idx / rate - time.time()
            if wait > 0:
                time.sleep(wait)
        delay = retry_base
        with httpx.Client(timeout=10, verify=verify) as client:
            while time.time() < deadline:
                t0 = time.perf_counter()
                try:
                    r = _post(client, url, secret, evt)
                    code = r.status_code
                except httpx.HTTPError:
                    code = None
                lat = time.perf_counter() - t0
                with lock:
                    rec = results[evt["event_id"]]
                    rec["attempts"] += 1
                    rec["latencies"].append(lat)
                    rec["status"] = code
                    if code is not None and 200 <= code < 300 and not rec["acked"]:
                        rec["acked"] = True
                        rec["acked_at"] = time.time()   # 처음 2xx 를 받은 시각 (장애 전후 접수 수를 셀 때 사용)
                        if prog:
                            prog.write(evt["event_id"] + "\n")
                if code is not None and (200 <= code < 300 or code == 409 or code == 401 or code == 400):
                    return
                time.sleep(delay * random.uniform(0.5, 1.0))
                delay = min(retry_cap, delay * 2)

    try:
        with ThreadPoolExecutor(max_workers=concurrency) as ex:
            list(ex.map(one, list(enumerate(jobs))))
    finally:
        if prog:
            prog.close()
    return results


def write_ledger(path, results):
    with open(path, "w", encoding="utf-8") as f:
        for rec in results.values():
            f.write(json.dumps({**rec["event"], "acked": rec["acked"], "last_status": rec["status"],
                                "attempts": rec["attempts"],
                                "acked_at": round(rec["acked_at"], 3) if rec["acked_at"] else None},
                               ensure_ascii=False) + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    key = ap.add_mutually_exclusive_group(required=True)
    key.add_argument("--secret", help="서명 키 (로컬 테스트용)")
    key.add_argument("--secret-file", help="서명 키 파일 (첫 줄, 쉼표로 여러 개면 첫 번째 = 현재 키)")
    ap.add_argument("--count", type=int, default=100)
    ap.add_argument("--dup", type=int, default=1)
    ap.add_argument("--concurrency", type=int, default=20)
    ap.add_argument("--max-duration", type=float, default=120)
    ap.add_argument("--ledger", default="ledger.jsonl")
    ap.add_argument("--prefix", help="event_id 접두어 (없으면 무작위)")
    ap.add_argument("--unique-users", action="store_true", help="사용자 ID 에도 실행 접두어를 붙임")
    ap.add_argument("--ca-file", help="https 접속 시 서버 인증서를 검증할 CA 파일 (시험용 CA)")
    ap.add_argument("--rate", type=float, default=0.0, help="초당 첫 발송 수 (0 = 제한 없음)")
    ap.add_argument("--progress", help="처음 2xx 를 받을 때마다 event_id 를 덧붙일 파일")
    a = ap.parse_args()
    if a.secret_file:
        with open(a.secret_file, encoding="utf-8") as f:
            secret = f.read().strip().split(",")[0].strip()
        if not secret:
            raise SystemExit("서명 키 파일이 비어 있습니다")
    else:
        secret = a.secret
    prefix = a.prefix or uuid.uuid4().hex[:8]
    t0 = time.time()
    res = send_events(a.url, secret, make_events(a.count, prefix, unique_users=a.unique_users),
                      a.dup, a.concurrency, a.max_duration, verify=a.ca_file or True, rate=a.rate, progress=a.progress)
    write_ledger(a.ledger, res)
    acked = sum(r["acked"] for r in res.values())
    lat = sorted(l for r in res.values() for l in r["latencies"])
    p95 = lat[int(len(lat) * 0.95) - 1] if lat else None
    print(json.dumps({"prefix": prefix, "sent_events": len(res), "acked": acked, "not_acked": len(res) - acked,
                      "requests": len(lat), "send_seconds": round(time.time() - t0, 2), "rate": a.rate,
                      "started_at": round(t0, 3), "ended_at": round(time.time(), 3),
                      "latency_p95_ms": round(p95 * 1000, 1) if p95 else None}))


if __name__ == "__main__":
    main()
