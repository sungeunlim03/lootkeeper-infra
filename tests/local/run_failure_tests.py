"""로컬 실패 테스트 실행기 (실제 PostgreSQL + 실제 앱 프로세스).

구성: PostgreSQL 16 primary(55432) + 동기 복제 standby(55433), receiver·item-server·status-api(uvicorn),
dispatcher(프로세스). 앱은 DB 주소를 "standby,primary" 순서 + target_session_attrs=read-write로 받는다.

  T1 지급 서버 중단 후 복구
  T2 같은 이벤트 반복 전송 (+ 같은 ID 다른 내용 → 409)
  T3 지급 완료 후 응답 유실
  T4 작업자 강제 종료 (SIGKILL) + 이전 작업자 상태 덮어쓰기 방지
  T5 DB primary 장애 → 승격: 장애 전 접수한 미지급 이벤트 보존 + 앱 재연결 (로컬 단순화 버전)
  T6 지급 처리 중 DB 중단 → dispatcher 생존, 복구 후 재처리
  T7 동기 복제 대기 재현: statement_timeout과 드라이버 취소 요청의 동작

주의: 테스트 격리를 위해 postgres 관리자 계정과 인증 없는(trust) 로컬 접속을 쓴다.
      이 설정을 클라우드에 재사용하지 않는다. 클라우드는 앱별 DB 계정·비밀번호 인증·접속 제한을 따로 적용한다.

실행: python3 tests/local/run_failure_tests.py   (root에서 실행, PostgreSQL은 postgres 사용자로 띄움)
결과: tests/local/results/<시각>/report.md, report.json, 로그
"""
import hashlib
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx
import psycopg

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "app"
sys.path.insert(0, str(ROOT / "tests" / "tools"))
sys.path.insert(0, str(APP))
from mock_provider import make_events, send_events, write_ledger  # noqa: E402
from reconcile import reconcile, snapshot_inventory  # noqa: E402

PGBIN = Path("/usr/lib/postgresql/16/bin")
PGROOT = Path("/tmp/lk-pg")
P_PORT, S_PORT = 55432, 55433
SECRET = "local-test-secret-" + uuid.uuid4().hex[:8]  # 실험마다 새로 만드는 더미 값
RCV, ITM, STA = 18081, 18082, 18083
STAMP = datetime.now().strftime("%Y%m%d-%H%M%S")
OUT = ROOT / "tests" / "local" / "results" / STAMP
OUT.mkdir(parents=True, exist_ok=True)


def dsn(db, ports=(S_PORT, P_PORT)):
    hosts = ",".join(["127.0.0.1"] * len(ports))
    return f"host={hosts} port={','.join(map(str, ports))} dbname={db} user=postgres target_session_attrs=read-write connect_timeout=2"


LK_DSN, GAME_DSN = dsn("lootkeeper"), dsn("gamedb")
results = {"env": {}, "tests": []}
procs = {}


# ---------- 준비 ----------
def as_pg(*cmd, check=True):
    return subprocess.run(["runuser", "-u", "postgres", "--", *map(str, cmd)], check=check,
                          capture_output=True, text=True)


def setup_postgres():
    if PGROOT.exists():
        subprocess.run(["pkill", "-u", "postgres", "-f", str(PGROOT)], check=False)
        time.sleep(1)
        shutil.rmtree(PGROOT)
    PGROOT.mkdir()
    shutil.chown(PGROOT, "postgres", "postgres")
    p, s = PGROOT / "primary", PGROOT / "standby"
    as_pg(PGBIN / "initdb", "-D", p, "-U", "postgres", "--auth=trust")
    with open(p / "postgresql.conf", "a") as f:
        f.write(f"port={P_PORT}\nlisten_addresses='127.0.0.1'\nunix_socket_directories='{PGROOT}'\n"
                "wal_level=replica\nmax_wal_senders=5\nhot_standby=on\n")
    with open(p / "pg_hba.conf", "a") as f:
        f.write("host replication all 127.0.0.1/32 trust\n")
    as_pg(PGBIN / "pg_ctl", "-D", p, "-l", PGROOT / "primary.log", "-w", "start")
    # 동기 복제 설정을 basebackup 전에 넣는다 → standby도 이 설정을 물려받는다(승격 시 함정 재현)
    psql(P_PORT, "ALTER SYSTEM SET synchronous_standby_names = 'standby1'")
    psql(P_PORT, "ALTER SYSTEM SET synchronous_commit = 'on'")
    psql(P_PORT, "SELECT pg_reload_conf()")
    as_pg(PGBIN / "pg_basebackup", "-h", "127.0.0.1", "-p", P_PORT, "-U", "postgres", "-D", s, "-R", "-X", "stream")
    with open(s / "postgresql.auto.conf", "a") as f:
        f.write(f"primary_conninfo = 'host=127.0.0.1 port={P_PORT} user=postgres application_name=standby1'\n"
                f"port = {S_PORT}\n")
    as_pg(PGBIN / "pg_ctl", "-D", s, "-l", PGROOT / "standby.log", "-w", "start")
    wait_until(lambda: psql(P_PORT, "SELECT count(*) FROM pg_stat_replication WHERE application_name='standby1' AND sync_state='sync'").strip() == "1", 20, "sync standby")
    for db in ("lootkeeper", "gamedb"):
        psql(P_PORT, f"CREATE DATABASE {db}")
    psql(P_PORT, (APP / "schema" / "lootkeeper.sql").read_text(), db="lootkeeper")
    psql(P_PORT, (APP / "schema" / "gamedb.sql").read_text(), db="gamedb")


def psql(port, sql, db="postgres"):
    with psycopg.connect(f"host=127.0.0.1 port={port} dbname={db} user=postgres", autocommit=True) as c:
        cur = c.execute(sql)
        try:
            return "\n".join("|".join(str(v) for v in r) for r in cur.fetchall())
        except psycopg.ProgrammingError:
            return ""


def wait_until(pred, timeout, what):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            if pred():
                return time.time() - t0
        except Exception:
            pass
        time.sleep(0.2)
    raise TimeoutError(f"timeout waiting for {what}")


# ---------- 앱 프로세스 ----------
BASE_ENV = {
    **os.environ, "PYTHONPATH": str(APP), "LK_DB_DSN": LK_DSN, "GAME_DB_DSN": GAME_DSN, "WEBHOOK_SECRETS": SECRET,
    "ITEM_SERVER_URL": f"http://127.0.0.1:{ITM}", "FAULT_INJECTION": "1", "DB_POOL_TIMEOUT": "3",
    "DISPATCH_TIMEOUT": "1.5", "LEASE_SECONDS": "5", "BATCH_SIZE": "20", "CONCURRENCY": "8",
    "MAX_ATTEMPTS": "50", "BACKOFF_BASE": "0.2", "BACKOFF_MAX": "2", "POLL_INTERVAL": "0.2",
    "METRICS_PORT": "0",  # T4 등에서 dispatcher 를 여러 번 띄우므로 지표 포트는 끔 (지표는 test_shop_demo.py D6 에서 시험)
}


def start(name):
    log = open(OUT / f"{name}.log", "a")
    if name == "dispatcher":
        cmd = [sys.executable, "-m", "lootkeeper.dispatcher"]
    else:
        port = {"receiver": RCV, "item_server": ITM, "status_api": STA}[name]
        cmd = [sys.executable, "-m", "uvicorn", f"lootkeeper.{name}:app", "--host", "127.0.0.1",
               "--port", str(port), "--log-level", "warning"]
    procs[name] = subprocess.Popen(cmd, cwd=APP, env=BASE_ENV, stdout=log, stderr=subprocess.STDOUT)
    if name != "dispatcher":
        wait_until(lambda: httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=1).status_code == 200, 20, name)


def stop(name, sig=signal.SIGTERM):
    p = procs.pop(name, None)
    if p:
        p.send_signal(sig)
        p.wait(timeout=10)


def counts(prefix):
    with psycopg.connect(LK_DSN) as c:
        return dict(c.execute("SELECT status, count(*) FROM events WHERE event_id LIKE %s GROUP BY status",
                              (f"pay_{prefix}_%",)).fetchall())


def fault(mode, count=0, sleep=0.0):
    httpx.post(f"http://127.0.0.1:{ITM}/admin/fault", json={"mode": mode, "count": count, "sleep": sleep})


def item_stats():
    return httpx.get(f"http://127.0.0.1:{ITM}/admin/stats").json()["stats"]


def record(name, goal, passed, evidence, commands):
    results["tests"].append({"name": name, "goal": goal, "passed": bool(passed), "evidence": evidence,
                             "commands": commands})
    print(f"[{'PASS' if passed else 'FAIL'}] {name}", flush=True)
    write_report()


def run_reconcile(tag, res, baseline, check_inventory=True):
    write_ledger(OUT / f"ledger_{tag}.jsonl", res)
    ledger = [json.loads(l) for l in open(OUT / f"ledger_{tag}.jsonl")]
    rep = reconcile(ledger, LK_DSN, GAME_DSN, baseline, check_inventory)
    (OUT / f"reconcile_{tag}.json").write_text(json.dumps(rep, ensure_ascii=False, indent=2))
    return rep


def short(rep):
    keys = ["ledger_events", "acked_by_receiver", "not_acked", "stored_events", "delivered", "granted",
            "events_with_retries", "max_attempts"]
    out = {k: rep[k] for k in keys}
    for k in ["acked_but_missing_in_events", "event_field_mismatch", "not_delivered", "acked_but_not_granted",
              "grant_field_mismatch", "inventory_mismatch"]:
        out[k] = len(rep[k])
    return out


def all_delivered(prefix, n):
    return lambda: counts(prefix).get("delivered", 0) == n


# ---------- 테스트 ----------
def t1():
    n, prefix = 300, "t1" + uuid.uuid4().hex[:4]
    base = snapshot_inventory(GAME_DSN)
    stop("item_server")  # 지급 서버 중단
    t_down = time.time()
    res = send_events(f"http://127.0.0.1:{RCV}", SECRET, make_events(n, prefix), concurrency=20)
    acked = sum(r["acked"] for r in res.values())
    time.sleep(3)
    during = counts(prefix)
    sample = next(iter(res))
    st = httpx.get(f"http://127.0.0.1:{STA}/status/{sample}").json()
    down_for = time.time() - t_down
    start("item_server")  # 복구
    drain = wait_until(all_delivered(prefix, n), 90, "T1 drain")
    rep = run_reconcile("t1", res, base)
    passed = acked == n and during.get("delivered", 0) == 0 and st["status"] in ("pending", "in_flight") and rep["ok"]
    record("T1 지급 서버 중단 후 복구",
           "접수된 이벤트가 남고, 복구 후 지급됨",
           passed,
           {"events": n, "acked_while_item_server_down": acked, "status_during_outage": during,
            "status_api_during_outage": {"status": st["status"], "message": st["message"]},
            "item_server_down_seconds": round(down_for, 1), "drain_seconds_after_recovery": round(drain, 1),
            "reconcile": short(rep)},
           ["item-server 프로세스 SIGTERM", f"모의 결제사로 {n}건 발송 (동시 20)", "status-api 조회",
            "item-server 재기동", "전부 delivered까지 대기", "reconcile"])


def t2():
    n, prefix = 50, "t2" + uuid.uuid4().hex[:4]
    base = snapshot_inventory(GAME_DSN)
    events = make_events(n, prefix)
    res = send_events(f"http://127.0.0.1:{RCV}", SECRET, events, dup=5, concurrency=25)
    wait_until(all_delivered(prefix, n), 60, "T2 drain")
    rep = run_reconcile("t2", res, base)
    # 같은 ID, 다른 내용 → 409 이고 저장된 내용은 그대로
    tampered = {**events[0], "qty": events[0]["qty"] + 100}
    r409 = send_events(f"http://127.0.0.1:{RCV}", SECRET, [tampered], max_duration=10)
    code409 = r409[tampered["event_id"]]["status"]
    with psycopg.connect(LK_DSN) as c:
        stored_qty = c.execute("SELECT qty FROM events WHERE event_id=%s", (events[0]["event_id"],)).fetchone()[0]
    # item-server에 직접 같은 지급 요청을 다시 보내기
    before = item_stats()["already_granted"]
    d = httpx.post(f"http://127.0.0.1:{ITM}/grants", json=events[1]).json()
    after = item_stats()["already_granted"]
    rep2 = reconcile([{**e, "acked": True} for e in events], LK_DSN, GAME_DSN, base)
    passed = (rep["ok"] and rep["stored_events"] == n and rep["granted"] == n and code409 == 409
              and stored_qty == events[0]["qty"] and d["result"] == "already_granted" and after == before + 1
              and rep2["ok"])
    record("T2 같은 이벤트 반복 전송",
           "실제 지급은 한 번만 됨",
           passed,
           {"unique_events": n, "requests_sent": n * 5, "stored_events": rep["stored_events"],
            "granted": rep["granted"], "inventory_mismatch": len(rep["inventory_mismatch"]),
            "same_id_different_payload_status": code409, "stored_qty_unchanged": stored_qty == events[0]["qty"],
            "direct_regrant_result": d["result"], "inventory_mismatch_after_direct_regrant": len(rep2["inventory_mismatch"])},
           ["이벤트 50개를 각 5번씩 섞어서 동시 발송", "같은 event_id에 qty만 바꿔 발송", "item-server에 같은 지급 직접 재요청", "reconcile"])


def t3():
    n, k, prefix = 40, 20, "t3" + uuid.uuid4().hex[:4]
    base = snapshot_inventory(GAME_DSN)
    before = item_stats()
    fault("drop_after_commit", count=k, sleep=3.0)  # 지급 커밋 후 3초 지연 → dispatcher(1.5초) 시간 초과
    res = send_events(f"http://127.0.0.1:{RCV}", SECRET, make_events(n, prefix), concurrency=10)
    wait_until(all_delivered(prefix, n), 90, "T3 drain")
    time.sleep(3.5)  # 마지막 지연 응답까지 끝나게
    after = item_stats()
    rep = run_reconcile("t3", res, base)
    dropped = after["dropped_after_commit"] - before["dropped_after_commit"]
    regrants = after["already_granted"] - before["already_granted"]
    passed = rep["ok"] and rep["granted"] == n and dropped == k and regrants >= 1 and rep["events_with_retries"] >= 1
    record("T3 지급 완료 후 응답 유실",
           "재시도해도 추가 지급되지 않음",
           passed,
           {"events": n, "responses_dropped_after_commit": dropped, "redelivered_and_detected_as_duplicate": regrants,
            "events_with_retries": rep["events_with_retries"], "granted": rep["granted"],
            "inventory_mismatch": len(rep["inventory_mismatch"]), "reconcile": short(rep)},
           [f"item-server 장애 주입: 지급 커밋 후 3초 지연 {k}회 (dispatcher 시간 제한 1.5초)",
            f"{n}건 발송", "전부 delivered까지 대기", "reconcile"])


def t4():
    n, prefix = 30, "t4" + uuid.uuid4().hex[:4]
    base = snapshot_inventory(GAME_DSN)
    stop("dispatcher")
    res = send_events(f"http://127.0.0.1:{RCV}", SECRET, make_events(n, prefix), concurrency=10)
    fault("slow", count=1000, sleep=1.0)  # 지급이 1초 걸리게 해서 처리 중에 죽이기
    start("dispatcher")
    wait_until(lambda: counts(prefix).get("in_flight", 0) > 0, 15, "in_flight")
    time.sleep(0.3)
    t_kill = time.time()
    stop("dispatcher", signal.SIGKILL)  # 강제 종료
    stuck = counts(prefix).get("in_flight", 0)
    fault("none")
    time.sleep(1.2)  # 죽기 전에 item-server로 나간 요청이 끝나게 (지급은 됐는데 기록은 못 한 상태 만들기)
    granted_not_recorded = 0
    with psycopg.connect(LK_DSN) as c1, psycopg.connect(GAME_DSN) as c2:
        inflight_ids = [r[0] for r in c1.execute(
            "SELECT event_id FROM events WHERE status='in_flight' AND event_id LIKE %s", (f"pay_{prefix}_%",))]
        if inflight_ids:
            granted_not_recorded = c2.execute("SELECT count(*) FROM grants WHERE event_id = ANY(%s)",
                                              (inflight_ids,)).fetchone()[0]
    start("dispatcher")  # 새 작업자
    drain = wait_until(all_delivered(prefix, n), 60, "T4 drain")
    recovered_after_kill = time.time() - t_kill
    rep = run_reconcile("t4", res, base)
    left = counts(prefix).get("in_flight", 0)

    # T4b 이전 작업자 덮어쓰기 방지: 임대 만료 → 새 작업자 확보 → 이전 작업자가 늦게 기록 시도
    from lootkeeper.common import make_pool
    from lootkeeper.dispatcher import claim, finish_ok
    eid = f"pay_t4b_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(LK_DSN) as c:
        c.execute("INSERT INTO events (event_id, game_id, user_id, item_id, qty, payload_hash) "
                  "VALUES (%s,'g','u','i',1,'h')", (eid,))
    stop("dispatcher")  # 이 행을 실행 중인 dispatcher가 가져가지 않도록
    pool = make_pool(LK_DSN, name="t4b")
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    got_a = [e["event_id"] for e in claim(pool, a, 100, 1) if e["event_id"] == eid]
    time.sleep(1.5)
    got_b = [e["event_id"] for e in claim(pool, b, 100, 30) if e["event_id"] == eid]
    stale_write = finish_ok(pool, eid, a)
    with psycopg.connect(LK_DSN) as c:
        st_after_stale = c.execute("SELECT status, lease_owner::text FROM events WHERE event_id=%s", (eid,)).fetchone()
    new_write = finish_ok(pool, eid, b)
    with psycopg.connect(LK_DSN) as c:
        st_final = c.execute("SELECT status FROM events WHERE event_id=%s", (eid,)).fetchone()[0]
        c.execute("DELETE FROM events WHERE event_id=%s", (eid,))
    pool.close()
    start("dispatcher")

    passed = (stuck > 0 and left == 0 and rep["ok"] and got_a and got_b and stale_write == 0
              and st_after_stale == ("in_flight", b) and new_write == 1 and st_final == "delivered")
    record("T4 작업자 강제 종료",
           "작업이 영구적으로 '처리 중'에 갇히지 않음 + 늦은 작업자가 상태를 덮어쓰지 못함",
           passed,
           {"events": n, "in_flight_at_kill": stuck,
            "granted_but_not_recorded_at_kill": granted_not_recorded,
            "lease_seconds": float(BASE_ENV["LEASE_SECONDS"]),
            "all_delivered_seconds_after_kill": round(recovered_after_kill, 1), "in_flight_left": left,
            "reconcile": short(rep),
            "stale_owner": {"old_worker_rows_updated": stale_write, "state_after_old_write": list(st_after_stale),
                            "new_worker_rows_updated": new_write, "final_state": st_final}},
           ["dispatcher 정지 후 30건 발송", "item-server 지급을 1초 지연", "dispatcher 기동 → in_flight 확인 → SIGKILL",
            "새 dispatcher 기동 → 임대(5초) 만료 후 재처리", "reconcile",
            "T4b: 토큰 A로 임대 1초 확보 → 만료 → 토큰 B 확보 → A로 완료 기록 시도 → B로 완료 기록"])


def t5():
    """장애 전에 접수 성공(2xx)한 미지급 이벤트가 primary 장애·승격 후에도 보존·지급되는지.
    순서: 지급 서버 중단 → 이벤트 접수 확인 → primary 강제 정지(차단) → standby 승격
          → 동기 설정 해제 → 지급 서버 복구 → 장애 전·후 이벤트 모두 대조.
    로컬 단순화: 같은 호스트의 프로세스 2개, 차단은 프로세스 정지로 대신함."""
    import threading
    n_before, n_after = 100, 40
    pa, pb = "t5a" + uuid.uuid4().hex[:4], "t5b" + uuid.uuid4().hex[:4]
    base = snapshot_inventory(GAME_DSN)
    with psycopg.connect(LK_DSN) as c:
        chosen = c.execute("SHOW port").fetchone()[0], c.execute("SELECT pg_is_in_recovery()").fetchone()[0]

    stop("item_server")  # 지급 서버 중단 → 접수된 이벤트가 미지급 상태로 쌓임
    res_a = send_events(f"http://127.0.0.1:{RCV}", SECRET, make_events(n_before, pa), concurrency=10)
    acked_before = sum(r["acked"] for r in res_a.values())
    before_counts = counts(pa)
    on_standby_before = int(psql(S_PORT, f"SELECT count(*) FROM events WHERE event_id LIKE 'pay_{pa}_%'",
                                 db="lootkeeper"))

    t0 = time.time()
    as_pg(PGBIN / "pg_ctl", "-D", PGROOT / "primary", "-m", "immediate", "stop")  # 장애 + 옛 primary 차단
    holder = {}
    sender = threading.Thread(target=lambda: holder.setdefault("res", send_events(
        f"http://127.0.0.1:{RCV}", SECRET, make_events(n_after, pb), concurrency=5, max_duration=120,
        retry_base=0.5, retry_cap=2.0)))
    sender.start()  # 장애 중에도 결제사는 계속 보냄 (2xx 전까지 결제사가 재시도)
    time.sleep(2)
    as_pg(PGBIN / "pg_ctl", "-D", PGROOT / "standby", "-w", "promote")
    t_promote = time.time() - t0
    time.sleep(3)
    syncrep_waiters = int(psql(S_PORT, "SELECT count(*) FROM pg_stat_activity WHERE wait_event = 'SyncRep'"))
    psql(S_PORT, "ALTER SYSTEM SET synchronous_standby_names = ''")  # 단독 운영 모드
    psql(S_PORT, "SELECT pg_reload_conf()")
    t_async = time.time() - t0
    start("item_server")  # 지급 서버 복구
    sender.join()
    res_b = holder["res"]
    wait_until(lambda: counts(pa).get("delivered", 0) == n_before and counts(pb).get("delivered", 0) == n_after,
               90, "T5 drain")
    t_all = time.time() - t0
    # 묶음별로는 결제 ID 단위 대조만 하고, 인벤토리 증가분은 두 묶음 합계로 확인 (같은 사용자가 섞여 있음)
    rep_a = run_reconcile("t5_before", res_a, None, check_inventory=False)
    rep_b = run_reconcile("t5_after", res_b, None, check_inventory=False)
    merged = {**res_a, **res_b}
    rep_all = run_reconcile("t5_all", merged, base)
    with psycopg.connect(LK_DSN) as c:
        now_port = c.execute("SHOW port").fetchone()[0]
    passed = (chosen == (str(P_PORT), False) and acked_before == n_before
              and before_counts.get("delivered", 0) == 0 and on_standby_before == n_before
              and rep_a["ok"] and rep_b["ok"] and rep_all["ok"] and now_port == str(S_PORT))
    record("T5 DB primary 장애와 전환 (로컬 단순화)",
           "장애 전에 2xx를 받은 미지급 이벤트가 승격 후에도 보존·지급됨 + 드라이버·연결 풀 재연결",
           passed,
           {"driver_choice_before": {"port": chosen[0], "in_recovery": chosen[1]},
            "accepted_before_failure": acked_before, "delivered_before_failure": before_counts.get("delivered", 0),
            "same_events_visible_on_standby_before_failure": on_standby_before,
            "promote_done_seconds": round(t_promote, 1),
            "sessions_waiting_syncrep_after_promote": syncrep_waiters,
            "async_mode_set_seconds": round(t_async, 1), "all_delivered_seconds": round(t_all, 1),
            "port_after_failover": now_port,
            "reconcile_accepted_before_failure": short(rep_a),
            "reconcile_sent_during_after_failure": short(rep_b),
            "inventory_mismatch_all": len(rep_all["inventory_mismatch"])},
           ["item-server 중단", f"{n_before}건 접수(2xx) 및 standby 반영 확인", "primary 즉시 정지(차단)",
            f"장애 중에도 {n_after}건 발송 시작(결제사 재시도)", "standby 승격",
            "SyncRep 대기 세션 확인", "synchronous_standby_names='' + reload", "item-server 복구",
            "전부 delivered까지 대기", "장애 전 접수분·장애 중 발송분 각각 reconcile"])


def t6():
    """지급 처리 중 DB가 중단돼도 dispatcher 프로세스가 살아남고, 복구 후 전부 처리되는지."""
    n, prefix = 30, "t6" + uuid.uuid4().hex[:4]
    base = snapshot_inventory(GAME_DSN)
    stop("dispatcher")
    res = send_events(f"http://127.0.0.1:{RCV}", SECRET, make_events(n, prefix), concurrency=10)
    fault("slow", count=1000, sleep=1.0)  # 지급 요청이 진행 중인 상태를 만든다
    start("dispatcher")
    disp = procs["dispatcher"]
    wait_until(lambda: counts(prefix).get("in_flight", 0) > 0, 15, "in_flight")
    time.sleep(0.3)
    t_down = time.time()
    as_pg(PGBIN / "pg_ctl", "-D", PGROOT / "primary", "-m", "immediate", "stop")  # 처리 중 DB 중단
    time.sleep(4)
    alive_during = disp.poll() is None
    fault("none")
    as_pg(PGBIN / "pg_ctl", "-D", PGROOT / "primary", "-l", PGROOT / "primary.log", "-w", "start")
    down_for = time.time() - t_down
    wait_until(lambda: psql(P_PORT, "SELECT count(*) FROM pg_stat_replication WHERE sync_state='sync'").strip() == "1",
               30, "standby reconnect")
    drain = wait_until(all_delivered(prefix, n), 60, "T6 drain")
    alive_after = disp.poll() is None
    rep = run_reconcile("t6", res, base)
    log_text = (OUT / "dispatcher.log").read_text()
    unrecorded = log_text.count("result not recorded for pay_" + prefix)
    passed = alive_during and alive_after and rep["ok"] and unrecorded > 0
    record("T6 지급 처리 중 DB 중단",
           "dispatcher가 종료되지 않고, DB 복구 후 임대 만료를 거쳐 전부 지급됨",
           passed,
           {"events": n, "db_down_seconds": round(down_for, 1), "dispatcher_alive_during_outage": alive_during,
            "dispatcher_alive_after": alive_after, "results_not_recorded_logged": unrecorded,
            "drain_seconds_after_db_back": round(drain, 1), "reconcile": short(rep)},
           ["dispatcher 정지 후 30건 접수", "item-server 지급 1초 지연", "dispatcher 기동 → in_flight 확인",
            "primary 즉시 정지(처리 중 DB 중단) 4초", "dispatcher 프로세스 생존 확인", "primary 재기동",
            "임대 만료 후 재처리 → 전부 delivered", "reconcile"])


def t7():
    """동기 복제 상대가 없을 때 커밋 대기에 대한 재현 증거.
    A: statement_timeout=2s 세션의 커밋이 6초 뒤에도 끝나지 않는지
    B: 드라이버 취소 요청(cancel)을 보내면 대기는 끝나지만, primary에만 커밋된 채 경고가 오는지"""
    import threading
    as_pg(PGBIN / "pg_ctl", "-D", PGROOT / "standby", "-m", "fast", "stop")  # 동기 상대 제거
    out = {}

    def probe(tag, opts, keep):
        notices = []
        conn = psycopg.connect(f"host=127.0.0.1 port={P_PORT} dbname=lootkeeper user=postgres "
                               f"application_name={tag} {opts}")
        conn.add_notice_handler(lambda d: notices.append(d.message_primary or ""))
        keep[tag] = conn
        eid = f"probe_{tag}_{uuid.uuid4().hex[:6]}"
        conn.execute("INSERT INTO events (event_id, game_id, user_id, item_id, qty, payload_hash) "
                     "VALUES (%s,'g','u','i',1,'h')", (eid,))
        t = time.time()
        err = None
        try:
            conn.commit()
        except psycopg.Error as exc:
            err = repr(exc)
        out[tag] = {"event_id": eid, "commit_returned_after_s": round(time.time() - t, 1),
                    "error": err, "notices": notices}

    conns = {}
    ta = threading.Thread(target=probe, args=("probe_a", "options='-c statement_timeout=2000'", conns), daemon=True)
    tb = threading.Thread(target=probe, args=("probe_b", "", conns), daemon=True)
    ta.start(); tb.start()
    time.sleep(6)
    a_waiting_6s = ta.is_alive()
    waiters = psql(P_PORT, "SELECT application_name FROM pg_stat_activity WHERE wait_event='SyncRep' "
                           "AND application_name LIKE 'probe_%' ORDER BY 1")
    conns["probe_b"].cancel_safe()  # B만 취소 요청
    tb.join(timeout=10)
    b_row = psql(P_PORT, f"SELECT count(*) FROM events WHERE event_id = '{out['probe_b']['event_id']}'",
                 db="lootkeeper").strip()
    as_pg(PGBIN / "pg_ctl", "-D", PGROOT / "standby", "-l", PGROOT / "standby.log", "-w", "start")  # 상대 복귀
    wait_until(lambda: psql(P_PORT, "SELECT count(*) FROM pg_stat_replication WHERE sync_state='sync'").strip() == "1",
               30, "standby reconnect")
    ta.join(timeout=15)
    for c in conns.values():
        c.close()
    psql(P_PORT, "DELETE FROM events WHERE event_id LIKE 'probe_%'", db="lootkeeper")
    b = out.get("probe_b", {})
    passed = (a_waiting_6s and "probe_a" in waiters and b.get("error") is None
              and any("synchronous replication" in m for m in b.get("notices", [])) and b_row == "1")
    record("T7 동기 복제 대기 재현 (statement_timeout·취소)",
           "statement_timeout은 대기를 끝내지 못하고, 취소 요청은 대기를 끝내지만 primary에만 커밋된 상태가 됨",
           passed,
           {"A_statement_timeout_2s_still_waiting_after_6s": a_waiting_6s,
            "sessions_in_SyncRep_wait_at_6s": waiters.split("\n") if waiters else [],
            "A_after_standby_back": out.get("probe_a"),
            "B_after_cancel": b, "B_row_committed_on_primary": b_row == "1"},
           ["standby 정지(동기 상대 없음)", "A: statement_timeout=2s로 INSERT 후 커밋", "B: 시간 제한 없이 INSERT 후 커밋",
            "6초 뒤 대기 세션 확인", "B에만 드라이버 취소 요청(cancel_safe)", "B 커밋 결과·경고·행 존재 확인",
            "standby 재기동 → A 커밋 완료 확인"])


def environment():
    pgv = psql(P_PORT, "SHOW server_version")
    results["env"] = {
        "run_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "os": f"{platform.system()} {platform.release()} ({platform.machine()})",
        "python": platform.python_version(), "postgresql": pgv,
        "psycopg": psycopg.__version__, "libpq": psycopg.pq.version(),
        "topology": f"primary :{P_PORT} + sync standby :{S_PORT} (same host)",
        "app_dsn_order": "standby, primary + target_session_attrs=read-write",
        "dispatcher": {k: BASE_ENV[k] for k in ("DISPATCH_TIMEOUT", "LEASE_SECONDS", "BATCH_SIZE", "CONCURRENCY",
                                                 "BACKOFF_BASE", "BACKOFF_MAX")},
        # 같은 코드로 실행했는지 비교하기 위한 값 (앱 코드 + 이 실행기)
        "code_md5": hashlib.md5(b"".join(f.read_bytes() for f in sorted((APP / "lootkeeper").glob("*.py")))
                                + Path(__file__).read_bytes()).hexdigest(),
        "note": "로컬 단일 호스트 검증. 클라우드 장애 대응 검증과는 별개. postgres 관리자·trust 인증은 테스트 전용.",
    }


def write_report():
    (OUT / "report.json").write_text(json.dumps(results, ensure_ascii=False, indent=2, default=str))
    e = results["env"]
    lines = [f"# 로컬 실패 테스트 결과 ({e['run_at_utc']})", "",
             "> 범위: 로컬 단일 호스트에서 실제 PostgreSQL과 앱 프로세스로 실행. **클라우드 장애 대응 검증은 아님.**", "",
             "## 실행 환경", "", "| 항목 | 값 |", "|---|---|"]
    for k in ("os", "python", "postgresql", "psycopg", "libpq", "topology", "app_dsn_order", "code_md5", "note"):
        lines.append(f"| {k} | {e[k]} |")
    lines.append(f"| dispatcher 설정 | {json.dumps(e['dispatcher'])} |")
    lines += ["", "실행 명령: `python3 tests/local/run_failure_tests.py`", "", "## 요약", "",
              "| 테스트 | 확인할 결과 | 결과 |", "|---|---|---|"]
    for t in results["tests"]:
        lines.append(f"| {t['name']} | {t['goal']} | {'통과' if t['passed'] else '실패'} |")
    for t in results["tests"]:
        lines += ["", f"## {t['name']}", "", "절차: " + " → ".join(t["commands"]), "", "```json",
                  json.dumps(t["evidence"], ensure_ascii=False, indent=2), "```"]
    (OUT / "report.md").write_text("\n".join(lines) + "\n")


def main():
    setup_postgres()
    environment()
    write_report()
    for name in ("item_server", "receiver", "status_api", "dispatcher"):
        start(name)
    try:
        for t in (t1, t2, t3, t4, t6, t7, t5):  # t5는 구성을 바꾸므로 마지막
            try:
                t()
            except Exception as exc:
                import traceback
                record(t.__name__, "-", False, {"error": repr(exc), "trace": traceback.format_exc()[-1500:]}, [])
    finally:
        for name in list(procs):
            stop(name)
        write_report()
        print(f"report: {OUT / 'report.md'}")
    failed = [t["name"] for t in results["tests"] if not t["passed"]]
    if failed:
        print("FAILED:", ", ".join(failed))
        sys.exit(1)  # 하나라도 실패하면 실행 명령도 실패로 끝난다 (CI에서 성공으로 표시되지 않게)


if __name__ == "__main__":
    main()
