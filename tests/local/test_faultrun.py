"""장애 시험 진행기(tests/cloud/faultrun.py)와 상점 발송 기록 시험 (실제 PostgreSQL 16 + 실제 앱 프로세스, 로컬 단일 호스트)

클라우드 연결부(CloudOps)만 로컬 연결부(LocalOps)로 바꿔 끼우고, 진행·판정 코드는 클라우드와 같은 것을 쓴다.
net-cut 은 dispatcher → item-server 사이 중계기가 "연결은 받되 전달하지 않음"(기존 연결은 끊음)으로 흉내 낸다.

| 시험 | 확인할 결과 |
| R1 발송 기록 운영자 기능 | /admin/ledger: 127.0.0.1 만, 바깥 주소 404, 잘못된 사용자 ID 400, 주문별 필드·접수 여부 정확 |
| R2 상점 주문 대조 | 발송 기록으로 대조 Job 입력 → 통과. 수량을 바꾼 기록은 실패 |
| R3 plan | --apply 없으면 사전 확인만 하고 장애를 넣지 않음 (item-server 그대로, 결과 폴더 없음) |
| R4 bulk item | 발송 중 item-stop → 대기 증가·재시도 증가·지급 멈춤 → item-start → 전부 지급·대조 통과 |
| R5 bulk net | 발송 중 net-cut → item-server 는 살아 있고 지급만 멈춤 → net-restore → 전부 지급·대조 통과 |
| R6 s1 | 사람 대신 콜백이 구매 3건 → 장애 중 대기 → 복구 후 지급 → 대조 통과 |
| R7 고장 난 장애 명령 | 장애 명령이 아무것도 안 하면 bulk·s1 판정이 실패해야 함 (잘못 통과 방지) |
| R8 판정 고장 주입 | 실제 관찰값을 하나씩 나쁘게 바꾸면 해당 확인이 실패해야 함 |
| R9 사전 확인·자동 복구 | 이전 장애·남은 발송이 있거나 쓰던 사용자면 시작 전 중단. 장애 뒤 오류가 나면 자동 복구 |
| R10 발송 시간 초과 | 발송이 끝나지 않으면 제한 시간에 발송을 끄고(꺼짐 확인) 복구한 뒤 실패로 끝남 |
| R11 발송 도중 Ctrl-C | 이번 발송이 실제로 멈추고(그 뒤 새 접수 0) 지급 서버가 복구됨 |
| R12 준비가 오래 걸림 | 발송 준비를 시험 시각 전에 끝내고, 장애 전 이번 시험분 정상 지급을 본 뒤에야 장애를 넣음 |
| R13 ssh 만 끊김 | 로컬 ssh 는 종료 코드 255 로 끝났지만 원격 발송은 계속 도는 경우 → 바로 오류 처리, 이번 접두어의 원격 발송 정리 확인, 복구 |

실행: python3 tests/local/test_faultrun.py   (root, PostgreSQL 16 은 postgres 사용자로 띄움)
결과: tests/local/results/<시각>-faultrun/report.md
"""
import copy
import io
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path

import httpx
import psycopg

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "app"
sys.path.insert(0, str(ROOT / "tests" / "cloud"))
import faultrun  # noqa: E402

PGBIN = Path("/usr/lib/postgresql/16/bin")
PGROOT = Path("/tmp/lk-pg-faultrun")
PORT = 55443
RCV, ITM, STA, SHOP, PROXY, DMET = 18101, 18102, 18103, 18104, 18105, 19110
SECRET = "local-faultrun-" + uuid.uuid4().hex[:8]
OUT = ROOT / "tests" / "local" / "results" / (datetime.now().strftime("%Y%m%d-%H%M%S") + "-faultrun")
OUT.mkdir(parents=True, exist_ok=True)
LK_DSN = f"host=127.0.0.1 port={PORT} dbname=lootkeeper user=postgres connect_timeout=2"
GAME_DSN = f"host=127.0.0.1 port={PORT} dbname=gamedb user=postgres connect_timeout=2"
procs, results = {}, []
RUNS = 0
SENDERS = []   # 이 시험에서 띄운 모의 결제사 프로세스 (남은 발송 확인용)


def as_pg(*cmd):
    return subprocess.run(["runuser", "-u", "postgres", "--", *map(str, cmd)], check=True, capture_output=True, text=True)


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
    as_pg(PGBIN / "pg_ctl", "-D", PGROOT / "data", "-l", PGROOT / "pg.log", "-w", "start")
    with psycopg.connect(f"host=127.0.0.1 port={PORT} dbname=postgres user=postgres", autocommit=True) as c:
        for db in ("lootkeeper", "gamedb"):
            c.execute(f"CREATE DATABASE {db}")
    for db, f in (("lootkeeper", "lootkeeper.sql"), ("gamedb", "gamedb.sql")):
        with psycopg.connect(f"host=127.0.0.1 port={PORT} dbname={db} user=postgres", autocommit=True) as c:
            c.execute((APP / "schema" / f).read_text())


# dispatcher 는 중계기(PROXY)를 거쳐 item-server 로, shop 은 item-server 로 직접 (클라우드 정책과 같은 모양)
ENV = {**os.environ, "PYTHONPATH": str(APP), "LK_DB_DSN": LK_DSN, "GAME_DB_DSN": GAME_DSN, "WEBHOOK_SECRETS": SECRET,
       "RECEIVER_URL": f"http://127.0.0.1:{RCV}", "STATUS_API_URL": f"http://127.0.0.1:{STA}",
       "DB_POOL_TIMEOUT": "2", "DISPATCH_TIMEOUT": "1.5", "LEASE_SECONDS": "5", "MAX_ATTEMPTS": "200",
       "BACKOFF_BASE": "0.2", "BACKOFF_MAX": "2", "POLL_INTERVAL": "0.2", "METRICS_PORT": str(DMET)}
PORTS = {"receiver": RCV, "item_server": ITM, "status_api": STA, "shop": SHOP}


def start(name, host="127.0.0.1"):
    log = open(OUT / f"{name}.log", "a")
    env = dict(ENV)
    if name == "dispatcher":
        env["ITEM_SERVER_URL"] = f"http://127.0.0.1:{PROXY}"
        cmd = [sys.executable, "-m", "lootkeeper.dispatcher"]
    else:
        env["ITEM_SERVER_URL"] = f"http://127.0.0.1:{ITM}"
        cmd = [sys.executable, "-m", "uvicorn", f"lootkeeper.{name}:app", "--host", host, "--port", str(PORTS[name]),
               "--log-level", "warning"]
    procs[name] = subprocess.Popen(cmd, cwd=APP, env=env, stdout=log, stderr=subprocess.STDOUT)
    url = f"http://127.0.0.1:{DMET}/metrics" if name == "dispatcher" else f"http://127.0.0.1:{PORTS[name]}/healthz"
    wait(lambda: httpx.get(url, timeout=1).status_code == 200, 20, name)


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


class Proxy:
    """dispatcher → item-server 중계. cut 이면 새 연결은 받아 두기만 하고(상대는 시간 초과), 기존 연결은 끊는다."""

    def __init__(self, port, target):
        self.target, self.cut = target, False
        self.lock, self.live, self.held = threading.Lock(), set(), []
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", port))
        self.srv.listen(64)
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            c, _ = self.srv.accept()
            with self.lock:
                if self.cut:
                    self.held.append(c)
                    continue
            try:
                u = socket.create_connection(self.target, timeout=2)
            except OSError:
                c.close()
                continue
            with self.lock:
                self.live.update((c, u))
            for a, b in ((c, u), (u, c)):
                threading.Thread(target=self._pipe, args=(a, b), daemon=True).start()

    def _pipe(self, a, b):
        try:
            while True:
                d = a.recv(65536)
                if not d:
                    break
                b.sendall(d)
        except OSError:
            pass
        for s in (a, b):
            try:
                s.close()
            except OSError:
                pass

    def set_cut(self, on):
        with self.lock:
            self.cut = on
            close = list(self.live) if on else self.held
            if on:
                self.live.clear()
            else:
                self.held = []
        for s in close:
            try:
                s.shutdown(socket.SHUT_RDWR)
                s.close()
            except OSError:
                pass


S = f"http://127.0.0.1:{SHOP}"


def buy(user, item, qty):
    r = httpx.post(f"{S}/shop/api/purchase", json={"user_id": user, "item_id": item, "qty": qty}, timeout=10)
    assert r.status_code == 200, r.text
    return r.json()


class LocalOps:
    """faultrun 의 CloudOps 와 같은 메서드. broken=True 면 장애 명령이 아무것도 하지 않는다 (잘못 통과 방지 시험용)."""

    via = "로컬 시험, 앱 프로세스에 직접"

    def __init__(self, proxy, pause_hooks=None, broken=False):
        self.proxy, self.hooks, self.broken = proxy, pause_hooks or {}, broken
        self.tmp = Path(f"/tmp/lk-faultrun-{uuid.uuid4().hex[:6]}")
        self.tmp.mkdir()

    def queue(self):
        return httpx.get(f"http://127.0.0.1:{STA}/status/summary", timeout=5).json()

    def order_status(self, event_id):
        r = httpx.get(f"http://127.0.0.1:{STA}/status/{event_id}", timeout=5)
        return None if r.status_code == 404 else r.json()

    def inventory(self, user):
        r = httpx.get(f"{S}/shop/api/inventory/{user}", timeout=5)
        if r.status_code != 200:
            raise faultrun.Abort(f"inventory {r.status_code}")
        return {i["item_id"]: i["qty"] for i in r.json()["items"]}

    def item_ready(self):
        p = procs.get("item_server")
        if p is None or p.poll() is not None:
            return 0
        try:
            return 2 if httpx.get(f"http://127.0.0.1:{ITM}/healthz", timeout=1).status_code == 200 else 0
        except httpx.HTTPError:
            return 0

    def retry_total(self):
        for line in httpx.get(f"http://127.0.0.1:{DMET}/metrics", timeout=5).text.splitlines():
            if line.startswith('lk_dispatch_attempts_total{result="retry"} '):
                return float(line.split()[-1])
        raise faultrun.Abort("retry 지표 없음")

    def fault(self, cmd):
        if self.broken and cmd in ("item-stop", "net-cut"):
            return f"(고장 난 장애 명령: {cmd} 를 실제로는 하지 않음)\n"
        if cmd == "item-stop":
            stop("item_server")
        elif cmd == "item-start":
            if "item_server" not in procs:
                start("item_server")
        elif cmd == "net-cut":
            self.proxy.set_cut(True)
        elif cmd == "net-restore":
            self.proxy.set_cut(False)
        else:
            raise faultrun.Abort(f"알 수 없는 장애 명령 {cmd}")
        return f"local {cmd} ok\n"

    def shop_ledger(self, user):
        r = httpx.get(f"{S}/admin/ledger", params={"user_id": user}, timeout=5)
        if r.status_code != 200:
            raise faultrun.Abort(f"ledger {r.status_code}")
        return [json.loads(x) for x in r.text.splitlines() if x.strip()]

    def prepare_sender(self):
        pass

    def sender_running(self):
        return any(h.poll() is None for h in SENDERS)

    def send_stop(self, handle, prefix):
        if handle.poll() is None:
            handle.terminate()
            handle.wait(10)
        if handle.poll() is None:
            raise faultrun.Abort("발송 프로세스가 멈추지 않음")

    def send_start(self, run_id, n, rate, prefix):
        h = self._popen(run_id, n, rate, prefix)
        SENDERS.append(h)
        return h

    def _popen(self, run_id, n, rate, prefix):
        return subprocess.Popen([sys.executable, str(ROOT / "tests/tools/mock_provider.py"), "--url", f"http://127.0.0.1:{RCV}",
                                 "--secret", SECRET, "--count", str(n), "--rate", str(rate), "--prefix", prefix,
                                 "--unique-users", "--max-duration", "60", "--ledger", str(self.tmp / f"{run_id}.jsonl")],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def send_wait(self, handle, run_id, out):
        so, se = handle.communicate(timeout=300)
        if handle.returncode != 0:
            raise faultrun.Abort(f"mock_provider rc={handle.returncode} {se[-300:]}")
        shutil.copy(self.tmp / f"{run_id}.jsonl", Path(out) / "ledger.jsonl")
        return json.loads(so.strip().splitlines()[-1])

    def reconcile(self, run_id, ledger_path, expect):
        r = subprocess.run([sys.executable, str(ROOT / "tests/tools/reconcile.py"), "--ledger", str(ledger_path),
                            "--lk-dsn", LK_DSN, "--game-dsn", GAME_DSN, "--expect-count", str(expect)],
                           capture_output=True, text=True, timeout=120)
        try:
            return r.returncode, json.loads(r.stdout)
        except ValueError:
            return r.returncode, {"raw_tail": (r.stdout + r.stderr)[-500:]}

    def pause(self, msg, step):
        hook = self.hooks.get(step)
        if hook:
            hook()


def record(name, goal, ok, evidence):
    results.append({"name": name, "goal": goal, "passed": bool(ok), "evidence": evidence})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}", flush=True)


def run_cli(args, ops):
    """faultrun.main 을 그대로 부른다 (명령줄·plan·보고서 경로까지 시험). 반환: (종료 코드, 출력, 결과 폴더)"""
    global RUNS
    RUNS += 1
    out = OUT / f"run-{RUNS:02d}-{args[0]}"
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = faultrun.main(args + ["--out", str(out)], ops=ops)
    return rc, buf.getvalue(), out


def obs_of(out):
    return json.loads((out / "obs.json").read_text())


def r1():
    u = "ledger_r1"
    o1 = buy(u, "gem_box", 2)
    o2 = buy(u, "apple_juice", 3)
    buy("someone_else", "potion_hp", 1)
    wait(lambda: all(LocalOps(proxy).order_status(o["order_id"])["status"] == "delivered" for o in (o1, o2)), 20, "R1")
    loop = httpx.get(f"{S}/admin/ledger", params={"user_id": u}, timeout=5)
    rows = [json.loads(x) for x in loop.text.splitlines() if x.strip()]
    all_rows = [json.loads(x) for x in httpx.get(f"{S}/admin/ledger", timeout=5).text.splitlines() if x.strip()]
    bad = httpx.get(f"{S}/admin/ledger", params={"user_id": "a<b"}, timeout=5).status_code
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.connect(("10.255.255.255", 1))
    ext_ip = s.getsockname()[0]
    s.close()
    ext = httpx.get(f"http://{ext_ip}:{SHOP}/admin/ledger", timeout=5).status_code if ext_ip != "127.0.0.1" else None
    want = [(o1["order_id"], "gem_box", 2), (o2["order_id"], "apple_juice", 3)]
    ok = (loop.status_code == 200 and loop.headers["content-type"].startswith("application/x-ndjson")
          and [(r["event_id"], r["item_id"], r["qty"]) for r in rows] == want
          and all(r["user_id"] == u and r["acked"] is True and r["fatal"] is False and r["game_id"] == "game-a"
                  and r["acked_at"] >= r["created_at"] for r in rows)
          and len(all_rows) >= 3 and bad == 400 and (ext is None or ext == 404))
    record("R1 발송 기록 운영자 기능", "127.0.0.1 만, 사용자별 주문·접수 여부 정확, 바깥 404, 잘못된 ID 400", ok,
           {"rows": rows, "all_rows": len(all_rows), "bad_user_status": bad, "external_addr_status": ext})


def r2():
    u = "ledger_r1"
    rc, text, out = run_cli(["shop-reconcile", "--user", u, "--expect", "2", "--apply"], LocalOps(proxy))
    rep = json.loads((out / "reconcile.json").read_text())
    led = (out / "ledger.jsonl").read_text().splitlines()
    tampered = OUT / "r2-tampered.jsonl"
    rows = [json.loads(x) for x in led]
    rows[0]["qty"] += 1
    tampered.write_text("".join(json.dumps(r) + "\n" for r in rows))
    trc, trep = LocalOps(proxy).reconcile("t", tampered, 2)
    wrong_expect, _, _ = run_cli(["shop-reconcile", "--user", u, "--expect", "3", "--apply"], LocalOps(proxy))
    ok = (rc == 0 and rep["ok"] and rep["expectation"]["ok"] and trc == 1 and trep["ok"] is False
          and trep["event_field_mismatch"] and wrong_expect == 1)
    record("R2 상점 주문 대조", "발송 기록으로 대조 통과, 수량 바꾼 기록·건수 틀린 목표는 실패", ok,
           {"rc": rc, "expectation": rep.get("expectation"), "tampered_rc": trc,
            "tampered_event_field_mismatch": trep.get("event_field_mismatch"), "wrong_expect_rc": wrong_expect})


def r3():
    ops = LocalOps(proxy)
    rc, text, out = run_cli(["bulk", "--fault", "item"], ops)
    rc2, text2, out2 = run_cli(["s1", "--user", "plan_user", "--expect", "2"], ops)
    ok = (rc == 0 and rc2 == 0 and "plan 만 보여 줬습니다" in text and "item-stop" in text
          and ops.item_ready() == 2 and not out.exists() and not out2.exists())
    record("R3 plan", "--apply 없으면 장애를 넣지 않고 결과 폴더도 만들지 않음", ok,
           {"bulk_rc": rc, "s1_rc": rc2, "item_ready_after": ops.item_ready(), "out_exists": out.exists(),
            "plan_head": text.splitlines()[:3]})


def r4():
    rc, text, out = run_cli(["bulk", "--fault", "item", "--count", "80", "--rate", "20", "--fault-after", "1.5",
                             "--hold", "6", "--drain-limit", "60", "--apply"], LocalOps(proxy))
    o = obs_of(out)
    ok, checks = faultrun.judge_bulk(o)
    record("R4 bulk item (발송 중 item-stop)", "대기 증가·재시도 증가·지급 멈춤 → 복구 후 전부 지급·대조 통과",
           rc == 0 and ok, {"rc": rc, "checks": checks, "report": (out / "report.md").read_text()[:2500]})
    return o


def r5():
    rc, text, out = run_cli(["bulk", "--fault", "net", "--count", "80", "--rate", "20",
                             "--hold", "6", "--drain-limit", "60", "--apply"], LocalOps(proxy))
    o = obs_of(out)
    ok, checks = faultrun.judge_bulk(o)
    record("R5 bulk net (기본: 조용한 시간 → net-cut → 발송)", "item-server 살아 있고 지급만 멈춤 → 복구 후 전부 지급·대조 통과",
           rc == 0 and ok and o["ready_pre"] == 2, {"rc": rc, "checks": checks})
    return o


def s1_hooks(user, n):
    items = [("gem_box", 1), ("potion_hp", 2), ("green_cloak", 1), ("travel_map", 1)]
    return {"buy": lambda: [buy(user, i, q) for i, q in items[:n]]}


def r6():
    u = "s1_local"
    rc, text, out = run_cli(["s1", "--user", u, "--expect", "3", "--hold", "6", "--drain-limit", "60", "--apply"],
                            LocalOps(proxy, s1_hooks(u, 3)))
    o = obs_of(out)
    ok, checks = faultrun.judge_s1(o)
    utc = faultrun.kst(faultrun.db_epoch("2026-12-07T03:04:05.500000+00:00")) == "12:04:05"
    report = (out / "report.md").read_text()
    ok = ok and utc and "로컬 시험" in report and "lb(https" not in report
    record("R6 s1 (장애 중 구매 3건)", "장애 중 접수·대기 → 복구 후 지급 → 주문 ID별 대조 통과, DB 시각(UTC)도 KST 로 표시",
           rc == 0 and ok,
           {"rc": rc, "checks": checks, "report": (out / "report.md").read_text()[:3000]})
    return o


def r7():
    rc1, _, out1 = run_cli(["bulk", "--fault", "item", "--count", "40", "--rate", "20", "--fault-after", "1",
                            "--hold", "4", "--drain-limit", "30", "--apply"], LocalOps(proxy, broken=True))
    ok1, c1 = faultrun.judge_bulk(obs_of(out1))
    rc2, _, out2 = run_cli(["bulk", "--fault", "net", "--count", "40", "--rate", "20", "--fault-after", "1",
                            "--hold", "4", "--drain-limit", "30", "--apply"], LocalOps(proxy, broken=True))
    ok2, c2 = faultrun.judge_bulk(obs_of(out2))
    u = "s1_broken"
    rc3, _, out3 = run_cli(["s1", "--user", u, "--expect", "2", "--hold", "4", "--drain-limit", "30", "--apply"],
                           LocalOps(proxy, s1_hooks(u, 2), broken=True))
    ok3, c3 = faultrun.judge_s1(obs_of(out3))
    failed = lambda cs: [c[0] for c in cs if not c[1]]
    ok = rc1 == 1 and not ok1 and rc2 == 1 and not ok2 and rc3 == 1 and not ok3
    record("R7 고장 난 장애 명령 → 판정 실패", "장애가 실제로 안 일어나면 bulk(item·net)·s1 모두 실패", ok,
           {"bulk_item_failed": failed(c1), "bulk_net_failed": failed(c2), "s1_failed": failed(c3)})


def r8(ob, os1, onet):
    cases_b = {
        "접수 1건 모자람": ("발송 N건 모두 2xx", lambda o: o["send"].__setitem__("acked", o["n"] - 1)),
        "장애 뒤 저장 0": ("장애 확인 뒤 추가 접수", lambda o: o.__setitem__("q_pre", {**o["q_pre"], "counts": {
            **o["q_fault"]["counts"]}})),
        "장애 전 지급 0 (발송 직후 장애)": ("장애 전 이번 시험분 정상 지급", lambda o: o["q_fault"]["counts"].__setitem__(
            "delivered", o["pre"]["queue"]["counts"]["delivered"])),
        "장애 중 지급 1건": ("지급 완료 수가 멈춤", lambda o: o["q_pre"]["counts"].__setitem__(
            "delivered", o["q_fault"]["counts"]["delivered"] + 1)),
        "대기 1건 사라짐": ("대기열 증가", lambda o: o["q_pre"]["counts"].__setitem__(
            "pending", o["q_pre"]["counts"]["pending"] - 1)),
        "재시도 그대로": ("재시도 지표 증가", lambda o: o.__setitem__("retry_pre", o["pre"]["retry_total"])),
        "중단 중 Ready 2": ("Ready 0", lambda o: o.__setitem__("ready_pre", 2)),
        "소진 못함": ("복구 후 전부 지급", lambda o: o.__setitem__("drained", False)),
        "지급 1건 모자람": ("복구 후 전부 지급", lambda o: o["q_end"]["counts"].__setitem__(
            "delivered", o["q_end"]["counts"]["delivered"] - 1)),
        "대조 건수 불일치": ("단계별 건수", lambda o: o["reconcile"]["expectation"].__setitem__("ok", False)),
        "대조 Job 실패": ("누락·중복·불일치 0", lambda o: o.__setitem__("reconcile_rc", 1)),
        "대조 불일치": ("누락·중복·불일치 0", lambda o: o["reconcile"].__setitem__("ok", False)),
    }
    cases_s = {
        "쓰던 사용자": ("사전", lambda o: o["pre"].__setitem__("inventory", {"gem_box": 1})),
        "접수 안 된 주문": ("2xx 접수", lambda o: o["ledger"][0].__setitem__("acked", False)),
        "장애 전 지급된 주문": ("모두 미지급", lambda o: next(iter(o["status_during"].values())).__setitem__(
            "status", "delivered")),
        "장애 중 지급": ("지급 완료 수가 멈춤", lambda o: o["q_pre"]["counts"].__setitem__(
            "delivered", o["q_fault"]["counts"]["delivered"] + 1)),
        "대기 수 불일치": ("대기열 = 이번 구매", lambda o: o["q_pre"]["counts"].__setitem__(
            "pending", o["q_pre"]["counts"]["pending"] + 1)),
        "재시도 그대로": ("재시도 지표 증가", lambda o: o.__setitem__("retry_pre", o["pre"]["retry_total"])),
        "복구 후 미지급": ("복구 후 전부 지급", lambda o: next(iter(o["status_final"].values())).__setitem__(
            "status", "pending")),
        "대조 Job 실패": ("누락·중복·불일치 0", lambda o: o.__setitem__("reconcile_rc", 1)),
        "가방 불일치": ("누락·중복·불일치 0", lambda o: o["reconcile"].__setitem__("ok", False)),
    }
    def first_bump(o):
        o["q_fault"]["counts"]["delivered"] += 1
        o["q_pre"]["counts"]["delivered"] += 1
        o["q_end"]["counts"]["delivered"] += 1
    cases_n = {
        "장애 먼저인데 장애 전 지급": ("장애 전 이번 시험분 지급 0", first_bump),
        "장애 먼저인데 저장 N-1": ("장애 확인 뒤 저장 = N", lambda o: o["q_pre"]["counts"].__setitem__(
            "pending", o["q_pre"]["counts"]["pending"] - 1)),
        "차단 중 item-server 죽음": ("살아 있음", lambda o: o.__setitem__("ready_pre", 0)),
    }
    out = {}
    good = faultrun.judge_bulk(ob)[0] and faultrun.judge_s1(os1)[0] and faultrun.judge_bulk(onet)[0]
    for label, judge, base, cases in (("bulk 발송 도중", faultrun.judge_bulk, ob, cases_b),
                                      ("s1", faultrun.judge_s1, os1, cases_s),
                                      ("bulk 장애 먼저", faultrun.judge_bulk, onet, cases_n)):
        for name, (target, mutate) in cases.items():
            o = copy.deepcopy(base)
            mutate(o)
            ok, checks = judge(o)
            failed = [c[0] for c in checks if not c[1]]
            # 판정별로 이름을 나눈다 (같은 이름이 덮어써져 일부 경우가 빠지던 실수, 12/7 발견)
            out[f"{label}: {name}"] = {"overall_fail": not ok, "failed": failed,
                                       "target_failed": any(target in f for f in failed)}
    ok = good and len(out) == len(cases_b) + len(cases_s) + len(cases_n) and all(
        v["overall_fail"] and v["target_failed"] for v in out.values())
    record("R8 판정 고장 주입", "관찰값을 하나씩 나쁘게 바꾸면 해당 확인이 실패 (원본 3개는 통과)", ok,
           {"original_pass": good, "cases": out})


def r9():
    ops = LocalOps(proxy)
    ops.fault("item-stop")
    _, probs_b = faultrun.bulk_precheck(ops, "item")
    ops.fault("item-start")
    _, probs_s = faultrun.s1_precheck(ops, "s1_local")   # R6 에서 쓴 사용자
    stray = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    SENDERS.append(stray)
    _, probs_left = faultrun.bulk_precheck(ops, "item")
    stray.terminate()
    stray.wait()

    class Failing(LocalOps):
        def send_start(self, *a):
            raise RuntimeError("일부러 낸 발송 오류")

    fops = Failing(proxy)
    out = OUT / "r9-failing"
    try:
        with redirect_stdout(io.StringIO()):
            rc = faultrun.main(["bulk", "--fault", "item", "--count", "10", "--rate", "10", "--fault-after", "0",
                                "--apply", "--out", str(out)], ops=fops)
    except RuntimeError as exc:
        rc = f"예외 {exc}"
    tl = (out / "timeline.tsv").read_text() if (out / "timeline.tsv").exists() else ""
    ready = fops.item_ready()
    ok = (any("Ready 0" in p for p in probs_b) and any("가방" in p for p in probs_s)
          and any("발송이 아직 실행 중" in p for p in probs_left) and rc != 0
          and "자동 복구 명령 성공" in tl and ready == 2)
    record("R9 사전 확인·자동 복구", "장애가 남아 있거나 쓰던 사용자면 중단, 장애 뒤 오류 시 자동 복구", ok,
           {"bulk_precheck_problems": probs_b, "s1_precheck_problems": probs_s, "left_sender_problems": probs_left,
            "failing_rc": rc,
            "timeline": tl.splitlines(), "item_ready_after": ready})


def drain_all():
    wait(lambda: faultrun.waiting(LocalOps(proxy).queue()) == 0, 60, "drain")


def r10():
    class HangOps(LocalOps):
        def _popen(self, *a):
            return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    ops = HangOps(proxy)
    out = OUT / "r10-hang"
    t0 = time.time()
    with redirect_stdout(io.StringIO()):
        rc = faultrun.main(["bulk", "--fault", "item", "--count", "10", "--rate", "10", "--fault-after", "0",
                            "--send-timeout", "5", "--apply", "--out", str(out)], ops=ops)
    took = time.time() - t0
    tl = (out / "timeline.tsv").read_text()
    ok = (rc == 2 and took < 40 and not ops.sender_running() and ops.item_ready() == 2
          and "발송 중지 확인" in tl and "자동 복구 명령 성공" in tl)
    record("R10 발송 시간 초과", "끝나지 않는 발송 → 제한 시간에 발송 중지·확인 → 복구 → 실패(종료 코드 2)", ok,
           {"rc": rc, "seconds": round(took, 1), "sender_running_after": ops.sender_running(),
            "item_ready_after": ops.item_ready(), "timeline": tl.splitlines()})


def r11():
    class InterruptOps(LocalOps):
        calls = 0
        def fault(self, cmd):
            if cmd == "item-stop":
                self.armed = True
            return super().fault(cmd)
        def queue(self):
            if getattr(self, "armed", False):
                self.calls += 1
                if self.calls == 3:
                    raise KeyboardInterrupt
            return super().queue()
    ops = InterruptOps(proxy)
    out = OUT / "r11-interrupt"
    got = None
    try:
        with redirect_stdout(io.StringIO()):
            faultrun.main(["bulk", "--fault", "item", "--count", "300", "--rate", "20", "--fault-after", "1",
                           "--apply", "--out", str(out)], ops=ops)
    except KeyboardInterrupt:
        got = "KeyboardInterrupt"
    q1 = LocalOps(proxy).queue()
    time.sleep(3)
    q2 = LocalOps(proxy).queue()
    tl = (out / "timeline.tsv").read_text()
    ok = (got == "KeyboardInterrupt" and not ops.sender_running() and ops.item_ready() == 2
          and faultrun.total(q1) == faultrun.total(q2) and faultrun.total(q1) - faultrun.total(json.loads(
              (out / "status_before.json").read_text())) < 300
          and "발송 중지 확인" in tl and "자동 복구 명령 성공" in tl)
    drain_all()
    record("R11 발송 도중 Ctrl-C", "이번 발송 중지(그 뒤 3초간 새 저장 0, 300건 중 일부만 저장) + 지급 서버 복구", ok,
           {"exception": got, "stored_after_stop_3s": faultrun.total(q2) - faultrun.total(q1),
            "sender_running_after": ops.sender_running(), "item_ready_after": ops.item_ready(), "timeline": tl.splitlines()})


def r12():
    class SlowPrepOps(LocalOps):
        def prepare_sender(self):
            time.sleep(4)   # 클라우드의 k6 준비(pip 설치·복사)처럼 오래 걸리는 준비
    rc, text, out = run_cli(["bulk", "--fault", "item", "--count", "80", "--rate", "20", "--fault-after", "1",
                             "--hold", "5", "--drain-limit", "60", "--apply"], SlowPrepOps(proxy))
    o = obs_of(out)
    ok, checks = faultrun.judge_bulk(o)
    tl = [l.split("\t")[2] for l in (out / "timeline.tsv").read_text().splitlines()[1:]]
    order = [i for i, w in enumerate(tl) if w.startswith(("발송 준비 끝", "발송 시작", "장애 전 정상 지급", "장애 명령"))]
    before = o["q_fault"]["counts"]["delivered"] - o["pre"]["queue"]["counts"]["delivered"]
    ok = rc == 0 and ok and len(order) == 4 and order == sorted(order) and before >= 1
    record("R12 준비가 오래 걸려도 장애는 정상 지급 뒤", "준비 → 발송 시작 → 장애 전 지급 확인 → 장애 순서, 판정 통과", ok,
           {"rc": rc, "timeline": tl, "delivered_before_fault": before, "checks": checks})


def r13():
    class SshDropOps(LocalOps):
        """클라우드에서 ssh 연결만 끊긴 경우: 로컬 ssh(handle)는 255 로 끝나지만 원격(k6)의 발송은 계속 돈다."""
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.remote = {}
        def send_start(self, run_id, n, rate, prefix):
            real = self._popen(run_id, n, rate, prefix)          # 원격 발송 역할
            SENDERS.append(real)
            self.remote[prefix] = real
            return subprocess.Popen([sys.executable, "-c", "import sys, time; time.sleep(5); sys.exit(255)"])
        def send_stop(self, handle, prefix):                     # 클라우드의 pkill·pgrep 처럼 접두어로 원격 발송을 끈다
            if handle.poll() is None:
                handle.terminate()
                handle.wait(10)
            r = self.remote.get(prefix)
            if r is not None and r.poll() is None:
                r.terminate()
                r.wait(10)
            if r is not None and r.poll() is None:
                raise faultrun.Abort("원격 발송이 멈추지 않음")
    ops = SshDropOps(proxy)
    out = OUT / "r13-ssh-drop"
    t0 = time.time()
    with redirect_stdout(io.StringIO()):
        rc = faultrun.main(["bulk", "--fault", "item", "--count", "300", "--rate", "10", "--fault-after", "1",
                            "--apply", "--out", str(out)], ops=ops)
    took = time.time() - t0
    remote_alive = any(r.poll() is None for r in ops.remote.values())
    q1 = LocalOps(proxy).queue()
    time.sleep(3)
    q2 = LocalOps(proxy).queue()
    tl = (out / "timeline.tsv").read_text()
    ok = (rc == 2 and took < 40 and not remote_alive and ops.item_ready() == 2
          and faultrun.total(q1) == faultrun.total(q2) and "발송 중지 확인" in tl and "자동 복구 명령 성공" in tl)
    drain_all()
    record("R13 ssh 만 끊김 → 원격 발송 정리", "ssh 255 종료 즉시 오류, 이번 접두어 원격 발송 중지(그 뒤 3초간 새 저장 0), 복구", ok,
           {"rc": rc, "seconds": round(took, 1), "remote_alive_after": remote_alive,
            "stored_after_stop_3s": faultrun.total(q2) - faultrun.total(q1), "item_ready_after": ops.item_ready(),
            "timeline": tl.splitlines()})


def write_report():
    (OUT / "report.json").write_text(json.dumps(results, ensure_ascii=False, indent=2, default=str))
    lines = [f"# 장애 시험 진행기·발송 기록 로컬 시험 ({datetime.now().isoformat(timespec='seconds')})", "",
             "> 범위: 로컬 단일 호스트, PostgreSQL 16 단일 서버, 실제 앱 프로세스(dispatcher 1개). net-cut 은 중계기로 흉내"
             "(기존 연결도 끊음). 클라우드 검증 아님.",
             "> 참고: 중계기를 거치면 장애가 없어도 재시도가 몇 건 생길 수 있다(중계기 부작용, 중계기 없이 유휴 간격 0.5~6초로"
             " 128건 보낸 확인에서는 재시도 0). 그래서 '재시도 증가'는 단독 증거로 쓰지 않고 지급 멈춤·대기열과 함께 판정한다.", "",
             "실행: `python3 tests/local/test_faultrun.py`", "", "| 시험 | 확인할 결과 | 결과 |", "|---|---|---|"]
    for t in results:
        lines.append(f"| {t['name']} | {t['goal']} | {'통과' if t['passed'] else '실패'} |")
    for t in results:
        lines += ["", f"## {t['name']}", "", "```json", json.dumps(t["evidence"], ensure_ascii=False, indent=2, default=str)[:6000],
                  "```"]
    (OUT / "report.md").write_text("\n".join(lines) + "\n")


proxy = None


def main():
    global proxy
    setup_pg()
    proxy = Proxy(PROXY, ("127.0.0.1", ITM))
    try:
        for n in ("item_server", "receiver", "status_api", "dispatcher"):
            start(n)
        start("shop", host="0.0.0.0")
        ob = os1 = onet = None
        for fn in (r1, r2, r3, r4, r5, r6, r7, r8, r9, r10, r11, r12, r13):
            try:
                if fn is r4:
                    ob = r4()
                elif fn is r5:
                    onet = r5()
                elif fn is r6:
                    os1 = r6()
                elif fn is r8:
                    r8(ob, os1, onet)
                else:
                    fn()
            except Exception as exc:
                import traceback
                record(fn.__name__, "-", False, {"error": repr(exc), "trace": traceback.format_exc()[-2000:]})
    finally:
        for n in list(procs):
            stop(n)
        try:
            as_pg(PGBIN / "pg_ctl", "-D", PGROOT / "data", "-m", "fast", "-w", "stop")
        except Exception:
            pass
        write_report()
        print(f"report: {OUT / 'report.md'}")
    if any(not t["passed"] for t in results):
        sys.exit(1)


if __name__ == "__main__":
    main()
