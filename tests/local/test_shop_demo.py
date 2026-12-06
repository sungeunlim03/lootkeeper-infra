"""시연 상점 흐름과 지표 시험 (실제 PostgreSQL 16 + 실제 앱 프로세스, 로컬 단일 호스트).

| 시험 | 확인할 결과 |
| D1 정상 구매 | 구매 → 접수(2xx) → 지급 완료, 인벤토리 증가. 페이지·상품 목록·보안 헤더 |
| D2 지급 서버 중단 | 중단 중 구매는 "접수 완료 · 지급 대기"에 머물고 지급되지 않음, 인벤토리 조회는 503.
|                   | 복구 후 다시 구매하지 않아도 모두 지급, 인벤토리 수량 정확 |
| D3 같은 알림 재전송 | 운영자 재전송(127.0.0.1 만)은 receiver 가 duplicate 로 받고 인벤토리 변화 없음. 바깥 주소에서는 404 |
| D4 입력 검증 | 잘못된 사용자·상품·수량은 400, 초당 상한을 넘으면 429 |
| D5 수신 API 중단 | 결제사(상점) 재시도: receiver 가 멈춘 동안 "전달 중", 다시 뜨면 접수 → 지급 |
| D6 지표 | 각 앱 /metrics 값이 실제 결과(DB·요청 수)와 맞음, DB 를 못 읽으면 lk_queue_scrape_ok 0 |

실행: python3 tests/local/test_shop_demo.py   (root, PostgreSQL 16 은 postgres 사용자로 띄움)
결과: tests/local/results/<시각>-shop/report.md
"""
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

import httpx
import psycopg

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "app"
PGBIN = Path("/usr/lib/postgresql/16/bin")
PGROOT = Path("/tmp/lk-pg-shop")
PORT = 55442
RCV, ITM, STA, SHOP, DMET = 18091, 18092, 18093, 18094, 19100
SECRET = "local-shop-secret-" + uuid.uuid4().hex[:8]
OUT = ROOT / "tests" / "local" / "results" / (datetime.now().strftime("%Y%m%d-%H%M%S") + "-shop")
OUT.mkdir(parents=True, exist_ok=True)
LK_DSN = f"host=127.0.0.1 port={PORT} dbname=lootkeeper user=postgres connect_timeout=2"
GAME_DSN = f"host=127.0.0.1 port={PORT} dbname=gamedb user=postgres connect_timeout=2"
procs, results = {}, []


def as_pg(*cmd):
    return subprocess.run(["runuser", "-u", "postgres", "--", *map(str, cmd)], check=True, capture_output=True, text=True)


def pg_start():
    as_pg(PGBIN / "pg_ctl", "-D", PGROOT / "data", "-l", PGROOT / "pg.log", "-w", "start")


def pg_stop():
    as_pg(PGBIN / "pg_ctl", "-D", PGROOT / "data", "-m", "fast", "-w", "stop")


def setup_pg():
    if PGROOT.exists():
        subprocess.run(["pkill", "-u", "postgres", "-f", str(PGROOT)], check=False)
        time.sleep(1)
        shutil.rmtree(PGROOT)
    PGROOT.mkdir()
    shutil.chown(PGROOT, "postgres", "postgres")
    as_pg(PGBIN / "initdb", "-D", PGROOT / "data", "-U", "postgres", "--auth=trust")
    with open(PGROOT / "data" / "postgresql.conf", "a") as f:
        f.write(f"port={PORT}\nlisten_addresses='127.0.0.1'\nunix_socket_directories='{PGROOT}'\n")
    pg_start()
    with psycopg.connect(f"host=127.0.0.1 port={PORT} dbname=postgres user=postgres", autocommit=True) as c:
        for db in ("lootkeeper", "gamedb"):
            c.execute(f"CREATE DATABASE {db}")
    for db, f in (("lootkeeper", "lootkeeper.sql"), ("gamedb", "gamedb.sql")):
        with psycopg.connect(f"host=127.0.0.1 port={PORT} dbname={db} user=postgres", autocommit=True) as c:
            c.execute((APP / "schema" / f).read_text())


ENV = {**os.environ, "PYTHONPATH": str(APP), "LK_DB_DSN": LK_DSN, "GAME_DB_DSN": GAME_DSN, "WEBHOOK_SECRETS": SECRET,
       "ITEM_SERVER_URL": f"http://127.0.0.1:{ITM}", "RECEIVER_URL": f"http://127.0.0.1:{RCV}",
       "STATUS_API_URL": f"http://127.0.0.1:{STA}", "DB_POOL_TIMEOUT": "2", "DISPATCH_TIMEOUT": "1.5",
       "LEASE_SECONDS": "5", "MAX_ATTEMPTS": "200", "BACKOFF_BASE": "0.2", "BACKOFF_MAX": "2", "POLL_INTERVAL": "0.2",
       "METRICS_PORT": str(DMET)}
PORTS = {"receiver": RCV, "item_server": ITM, "status_api": STA, "shop": SHOP}


def start(name, host="127.0.0.1"):
    log = open(OUT / f"{name}.log", "a")
    if name == "dispatcher":
        cmd = [sys.executable, "-m", "lootkeeper.dispatcher"]
    else:
        cmd = [sys.executable, "-m", "uvicorn", f"lootkeeper.{name}:app", "--host", host, "--port", str(PORTS[name]),
               "--log-level", "warning"]
    procs[name] = subprocess.Popen(cmd, cwd=APP, env=ENV, stdout=log, stderr=subprocess.STDOUT)
    if name == "dispatcher":
        wait(lambda: httpx.get(f"http://127.0.0.1:{DMET}/metrics", timeout=1).status_code == 200, 20, "dispatcher metrics")
    else:
        wait(lambda: httpx.get(f"http://127.0.0.1:{PORTS[name]}/healthz", timeout=1).status_code == 200, 20, name)


def stop(name):
    p = procs.pop(name, None)
    if p:
        p.send_signal(signal.SIGTERM)
        p.wait(timeout=15)


def wait(pred, timeout, what):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            if pred():
                return round(time.time() - t0, 2)
        except Exception:
            pass
        time.sleep(0.2)
    raise TimeoutError(f"timeout: {what}")


S = f"http://127.0.0.1:{SHOP}"


def buy(user, item, qty):
    return httpx.post(f"{S}/shop/api/purchase", json={"user_id": user, "item_id": item, "qty": qty}, timeout=10)


def order(oid):
    return httpx.get(f"{S}/shop/api/orders/{oid}", timeout=10).json()


def inv(user):
    r = httpx.get(f"{S}/shop/api/inventory/{user}", timeout=10)
    return r.status_code, ({i["item_id"]: i["qty"] for i in r.json()["items"]} if r.status_code == 200 else r.json())


def metric(url, name, labels=None):
    text = httpx.get(url, timeout=5).text
    want = "" if not labels else "{" + ",".join(f'{k}="{v}"' for k, v in labels.items()) + "}"
    for line in text.splitlines():
        if line.startswith(name + want + " "):
            return float(line.split()[-1])
    return None


def record(name, goal, ok, evidence):
    results.append({"name": name, "goal": goal, "passed": bool(ok), "evidence": evidence})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}", flush=True)


def d1():
    u = "player_d1"
    page = httpx.get(f"{S}/shop/", timeout=5)
    cat = httpx.get(f"{S}/shop/api/catalog", timeout=5).json()
    r = buy(u, "gem_box", 2).json()
    t = wait(lambda: order(r["order_id"])["stage"] == "delivered", 15, "D1 delivered")
    st = order(r["order_id"])
    code, items = inv(u)
    ok = (page.status_code == 200 and "default-src 'self'" in page.headers.get("content-security-policy", "")
          and "<title>여행 상점</title>" in page.text and len(cat["items"]) == 6
          and r["relay"] == "acked" and st["stage"] == "delivered" and code == 200 and items == {"gem_box": 2})
    record("D1 정상 구매", "구매 → 접수 → 지급 완료, 인벤토리 보석 +2", ok,
           {"page": page.status_code, "csp": page.headers.get("content-security-policy"), "catalog": len(cat["items"]),
            "purchase": r, "seconds_to_delivered": t, "order": st, "inventory": items})


def d2():
    u = "player_d2"
    buy(u, "gem_box", 2)
    wait(lambda: inv(u)[1] == {"gem_box": 2}, 15, "D2 baseline")
    stop("item_server")
    t_down = time.time()
    oids = [buy(u, i, q).json()["order_id"] for i, q in (("gem_box", 5), ("potion_hp", 1), ("green_cloak", 1))]
    time.sleep(6)
    during = [order(o) for o in oids]
    inv_during = inv(u)
    with psycopg.connect(LK_DSN) as c:
        waiting = c.execute("SELECT count(*) FROM events WHERE event_id = ANY(%s) AND status <> 'delivered'", (oids,)).fetchone()[0]
        attempts = c.execute("SELECT max(attempts) FROM events WHERE event_id = ANY(%s)", (oids,)).fetchone()[0]
    start("item_server")
    t_up = time.time()
    t = wait(lambda: all(order(o)["stage"] == "delivered" for o in oids), 30, "D2 delivered after recovery")
    code, items = inv(u)
    after = [order(o) for o in oids]
    ok = (all(o["relay"] == "acked" and o["stage"] in ("waiting", "processing") for o in during)
          and inv_during[0] == 503 and waiting == 3 and attempts >= 2
          and items == {"gem_box": 7, "potion_hp": 1, "green_cloak": 1})
    record("D2 지급 서버 중단 → 복구 후 자동 지급", "중단 중 지급 대기·인벤토리 조회 불가, 복구 후 재구매 없이 전부 지급", ok,
           {"down_seconds": round(t_up - t_down, 1), "stages_during": [o["stage"] for o in during],
            "messages_during": [o["message"] for o in during], "inventory_during": inv_during,
            "undelivered_in_db_during": waiting, "max_attempts_during": attempts,
            "seconds_to_all_delivered_after_recovery": t, "inventory_after": items,
            "attempts_after": [o.get("attempts") for o in after]})
    return oids


def d3(oids):
    u = "player_d2"
    before = inv(u)[1]
    loop = httpx.post(f"{S}/admin/resend/{oids[0]}", timeout=10)
    time.sleep(3)
    after = inv(u)[1]
    with psycopg.connect(GAME_DSN) as c:
        grants = c.execute("SELECT count(*) FROM grants WHERE event_id = %s", (oids[0],)).fetchone()[0]
    ext_ip = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ext_ip = s.getsockname()[0]
        s.close()
    except OSError:
        pass
    ext = None
    if ext_ip and ext_ip != "127.0.0.1":
        # shop 은 0.0.0.0 으로 떠 있다 → 같은 주문을 바깥 주소로 요청하면 거부돼야 한다
        ext = httpx.post(f"http://{ext_ip}:{SHOP}/admin/resend/{oids[0]}", timeout=10).status_code
    body = loop.json()
    ok = (loop.status_code == 200 and body["receiver_status"] == 200 and body["receiver_body"].get("status") == "duplicate"
          and before == after and grants == 1 and (ext is None or ext == 404))
    record("D3 같은 알림 재전송 → 중복 지급 없음", "receiver duplicate, 인벤토리·지급 기록 그대로, 바깥 주소는 404", ok,
           {"resend": body, "inventory_before": before, "inventory_after": after, "grants_rows": grants,
            "external_addr": ext_ip, "external_resend_status": ext if ext is not None else "외부 주소 없음 (시험 생략)"})


def d4():
    bad = {
        "user_short": buy("ab", "gem_box", 1).status_code,
        "user_chars": buy("a<b>c", "gem_box", 1).status_code,
        "unknown_item": buy("player_d4", "free_gold", 1).status_code,
        "qty_0": buy("player_d4", "gem_box", 0).status_code,
        "qty_11": buy("player_d4", "gem_box", 11).status_code,
        "qty_bool": buy("player_d4", "gem_box", True).status_code,
        "qty_str": buy("player_d4", "gem_box", "1").status_code,
        "not_json": httpx.post(f"{S}/shop/api/purchase", content=b"x", timeout=5).status_code,
    }
    time.sleep(1.1)
    # 한꺼번에 보낸다: 차례로 보내면 요청이 1초 경계를 넘어 나뉘어 상한에 안 걸릴 수 있다 (12/7 실제로 한 번 그렇게 실패)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(8) as ex:
        burst = list(ex.map(lambda _: buy("player_d4", "potion_hp", 1).status_code, range(8)))
    ok = all(v == 400 for v in bad.values()) and burst.count(429) >= 1 and burst.count(200) >= 1
    record("D4 입력 검증·초당 상한", "잘못된 입력 400, 초당 5건 넘으면 429", ok, {"bad_inputs": bad, "burst_8": burst})


def d5():
    u = "player_d5"
    time.sleep(1.1)  # D4 의 초당 상한 구간을 벗어난 뒤 시작
    stop("receiver")
    r = buy(u, "travel_map", 1).json()
    time.sleep(3)
    during = order(r["order_id"])
    start("receiver")
    t = wait(lambda: order(r["order_id"])["stage"] == "delivered", 60, "D5 delivered")
    after = order(r["order_id"])
    ok = (r["relay"] == "retrying" and during["stage"] == "relaying" and during["send_attempts"] >= 2
          and after["stage"] == "delivered" and inv(u)[1] == {"travel_map": 1})
    record("D5 수신 API 중단 → 결제사 재시도", "receiver 중단 중 '전달 중', 다시 뜨면 접수·지급", ok,
           {"first_response": r, "during": {k: during[k] for k in ("stage", "message", "send_attempts", "last_error")},
            "seconds_to_delivered_after_receiver_up": t, "after_send_attempts": after["send_attempts"]})


def d6():
    R, D, ST, I, SH = (f"http://127.0.0.1:{RCV}/metrics", f"http://127.0.0.1:{DMET}/metrics",
                       f"http://127.0.0.1:{STA}/metrics", f"http://127.0.0.1:{ITM}/metrics", f"http://127.0.0.1:{SHOP}/metrics")
    def unsettled():
        with psycopg.connect(LK_DSN) as c:
            return c.execute("SELECT count(*) FROM events WHERE status IN ('pending','in_flight')").fetchone()[0]
    wait(lambda: unsettled() == 0, 30, "all settled")
    with psycopg.connect(LK_DSN) as c:
        db = dict(c.execute("SELECT status, count(*) FROM events GROUP BY status").fetchall())
    m = {
        "receiver_accepted": metric(R, "lk_webhook_requests_total", {"result": "accepted"}),
        "receiver_duplicate": metric(R, "lk_webhook_requests_total", {"result": "duplicate"}),
        "receiver_duration_count": metric(R, "lk_webhook_duration_seconds_count"),
        "dispatch_delivered": metric(D, "lk_dispatch_attempts_total", {"result": "delivered"}),
        "dispatch_retry": metric(D, "lk_dispatch_attempts_total", {"result": "retry"}),
        "delivery_latency_count": metric(D, "lk_delivery_latency_seconds_count"),
        "delivery_latency_sum": metric(D, "lk_delivery_latency_seconds_sum"),
        "queue_delivered": metric(ST, "lk_queue_events", {"status": "delivered"}),
        "queue_pending": metric(ST, "lk_queue_events", {"status": "pending"}),
        "queue_scrape_ok": metric(ST, "lk_queue_scrape_ok"),
        "item_granted": metric(I, "lk_grants_total", {"result": "granted"}),
        "shop_accepted": metric(SH, "lk_shop_purchases_total", {"result": "accepted"}),
        "shop_rejected": metric(SH, "lk_shop_purchases_total", {"result": "rejected"}),
    }
    delivered = db.get("delivered", 0)
    pg_stop()
    scrape_down = metric(ST, "lk_queue_scrape_ok")
    pg_start()
    wait(lambda: metric(ST, "lk_queue_scrape_ok") == 1.0, 20, "scrape ok again")
    # receiver 는 D5 에서 다시 시작해 그 뒤 값만 센다 → 다시 시작한 뒤 접수된 건수 이상이면 된다
    ok = (m["queue_delivered"] == delivered and m["queue_pending"] == db.get("pending", 0) and m["queue_scrape_ok"] == 1.0
          and m["dispatch_delivered"] == delivered and m["delivery_latency_count"] == delivered
          and m["dispatch_retry"] and m["dispatch_retry"] >= 1 and m["item_granted"] is not None and m["item_granted"] >= 1
          and m["receiver_accepted"] is not None and m["receiver_accepted"] >= 1 and m["receiver_duration_count"] >= 1
          and m["shop_accepted"] == delivered and m["shop_rejected"] >= 8 and scrape_down == 0.0)
    record("D6 지표 값 = 실제 결과", "대기열 지표 = DB 건수, 지급 완료 지표 = DB delivered, DB 중단 시 scrape_ok 0", ok,
           {"db_counts": db, "metrics": m, "queue_scrape_ok_when_db_down": scrape_down,
            "note": "receiver·item-server 는 D2·D5 에서 다시 시작해 그 뒤 값만 센다. dispatcher·shop·status-api 는 처음부터"})


def write_report():
    (OUT / "report.json").write_text(json.dumps(results, ensure_ascii=False, indent=2, default=str))
    lines = [f"# 시연 상점 흐름·지표 로컬 시험 ({datetime.now().isoformat(timespec='seconds')})", "",
             "> 범위: 로컬 단일 호스트, PostgreSQL 16 단일 서버(복제 없음), 실제 앱 프로세스. 클라우드 검증 아님.", "",
             "실행: `python3 tests/local/test_shop_demo.py`", "", "| 시험 | 확인할 결과 | 결과 |", "|---|---|---|"]
    for t in results:
        lines.append(f"| {t['name']} | {t['goal']} | {'통과' if t['passed'] else '실패'} |")
    for t in results:
        lines += ["", f"## {t['name']}", "", "```json", json.dumps(t["evidence"], ensure_ascii=False, indent=2), "```"]
    (OUT / "report.md").write_text("\n".join(lines) + "\n")


def main():
    setup_pg()
    try:
        for n in ("item_server", "receiver", "status_api", "dispatcher"):
            start(n)
        start("shop", host="0.0.0.0")  # D3 에서 바깥 주소로 운영자 기능을 막는지 보려고 모든 주소에서 받음
        oids = None
        for fn in (d1, d2, d3, d4, d5, d6):
            try:
                if fn is d3:
                    d3(oids)
                elif fn is d2:
                    oids = d2()
                else:
                    fn()
            except Exception as exc:
                import traceback
                record(fn.__name__, "-", False, {"error": repr(exc), "trace": traceback.format_exc()[-1500:]})
    finally:
        for n in list(procs):
            stop(n)
        try:
            pg_stop()
        except Exception:
            pass
        write_report()
        print(f"report: {OUT / 'report.md'}")
    if any(not t["passed"] for t in results):
        sys.exit(1)


if __name__ == "__main__":
    main()
