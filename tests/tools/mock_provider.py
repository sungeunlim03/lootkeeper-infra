"""모의 결제사: 서명된 결제 완료 웹훅을 보낸다.

2xx를 받기 전까지는 결제사 책임이다(docs/02-architecture.md 5-5).
그래서 보낸 이벤트를 발송 기록(ledger, JSON Lines)에 남기고, 2xx를 받을 때까지 재시도한다.
이 기록이 대조(reconcile.py)의 기준이 된다.

사용 예:
  python mock_provider.py --url http://127.0.0.1:18081 --secret $SECRET --count 100 --ledger ledger.jsonl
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


def make_events(count, prefix=None, game_id="game-a"):
    prefix = prefix or uuid.uuid4().hex[:8]
    return [
        {
            "event_id": f"pay_{prefix}_{i:06d}",
            "game_id": game_id,
            "user_id": f"user_{random.randint(1, max(1, count // 3)):05d}",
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


def send_events(url, secret, events, dup=1, concurrency=20, max_duration=120.0, retry_base=0.2, retry_cap=2.0):
    """각 이벤트를 dup번씩 보낸다. 각 발송은 2xx 또는 409를 받을 때까지(최대 max_duration) 재시도한다.
    반환: event_id → 발송 결과(acked, status, attempts, latencies)"""
    url = url.rstrip("/") + "/webhooks"
    results = {e["event_id"]: {"event": e, "acked": False, "status": None, "attempts": 0, "latencies": []} for e in events}
    lock = threading.Lock()
    deadline = time.time() + max_duration

    def one(evt):
        delay = retry_base
        with httpx.Client(timeout=10) as client:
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
                    if code is not None and 200 <= code < 300:
                        rec["acked"] = True
                if code is not None and (200 <= code < 300 or code == 409 or code == 401 or code == 400):
                    return
                time.sleep(delay * random.uniform(0.5, 1.0))
                delay = min(retry_cap, delay * 2)

    jobs = [e for e in events for _ in range(dup)]
    random.shuffle(jobs)
    with ThreadPoolExecutor(max_workers=concurrency) as ex:
        list(ex.map(one, jobs))
    return results


def write_ledger(path, results):
    with open(path, "w", encoding="utf-8") as f:
        for rec in results.values():
            f.write(json.dumps({**rec["event"], "acked": rec["acked"], "last_status": rec["status"],
                                "attempts": rec["attempts"]}, ensure_ascii=False) + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--secret", required=True)
    ap.add_argument("--count", type=int, default=100)
    ap.add_argument("--dup", type=int, default=1)
    ap.add_argument("--concurrency", type=int, default=20)
    ap.add_argument("--max-duration", type=float, default=120)
    ap.add_argument("--ledger", default="ledger.jsonl")
    a = ap.parse_args()
    res = send_events(a.url, a.secret, make_events(a.count), a.dup, a.concurrency, a.max_duration)
    write_ledger(a.ledger, res)
    acked = sum(r["acked"] for r in res.values())
    print(json.dumps({"sent_events": len(res), "acked": acked, "not_acked": len(res) - acked}))


if __name__ == "__main__":
    main()
