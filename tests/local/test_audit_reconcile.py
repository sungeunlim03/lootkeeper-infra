"""감사 계정(lk_audit) SQL 과 정상 흐름 대조 판정(--expect-count), 발송 도구 CLI 로컬 시험.

| 경우 | 기대 |
| A1 audit-role.sql 적용 후 audit-verify.sql | 9항목 모두 t |
| A2 같은 SQL 을 두 번 적용 | 오류 없음, 결과 같음 (여러 번 실행 가능) |
| A3 lk_audit 로 쓰기 시도 | 거부 (권한 없음 + 읽기 전용 트랜잭션) |
| A4 권한을 일부러 넓힘 (INSERT 추가) | audit-verify 가 f 로 잡음 |
| R1 N건 모두 정상 + --expect-count N | 통과 (lk_audit, SCRAM, 비밀번호 파일, target_session_attrs=primary) |
| R2 발송 기록 0건 | 실패 |
| R3 접수 확인 0건 (기존 판정만 쓰면 통과하는 경우) | --expect-count 로 실패, 기존 판정은 ok=true 임을 함께 기록 |
| R4 지급 1건 누락 | 실패 |
| R5 접수 N-1건 | 실패 |
| M1 발송 도구 --secret-file, --unique-users | 서명 검증 통과, 사용자 ID 에 실행 접두어 |

실행 (root, PostgreSQL 16): python3 -u tests/local/test_audit_reconcile.py
"""
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PGBIN = Path("/usr/lib/postgresql/16/bin")
PORT = 55435
WORK = Path(tempfile.mkdtemp(prefix="lk-audit-"))
os.chmod(WORK, 0o755)
PGDATA, PGLOG = WORK / "pgdata", WORK / "pg.log"
AUDIT_PW = secrets.token_hex(24)
N = 20
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "tests" / "tools"))


def psql(*args, db="postgres", input=None, check=True):
    return subprocess.run(["runuser", "-u", "postgres", "--", str(PGBIN / "psql"), "-h", str(WORK), "-p", str(PORT),
                           "-d", db, "-X", *args], input=input, capture_output=True, text=True, check=check)


def start():
    PGDATA.mkdir(); shutil.chown(PGDATA, "postgres", "postgres"); os.chmod(PGDATA, 0o700); shutil.chown(WORK, "postgres")
    subprocess.run(["runuser", "-u", "postgres", "--", str(PGBIN / "initdb"), "-D", str(PGDATA), "-U", "postgres",
                    "--auth-local=trust", "--auth-host=scram-sha-256"], check=True, capture_output=True)
    (PGDATA / "pg_hba.conf").write_text("local all postgres trust\n"
                                        "host lootkeeper,gamedb lk_audit 127.0.0.1/32 scram-sha-256\n")
    subprocess.run(["runuser", "-u", "postgres", "--", str(PGBIN / "pg_ctl"), "-D", str(PGDATA), "-l", str(PGLOG), "-w",
                    "start", "-o", f"-p {PORT} -k {WORK} -c listen_addresses=127.0.0.1"], check=True, capture_output=True)
    psql("-q", input="CREATE DATABASE lootkeeper;\nCREATE DATABASE gamedb;\n")
    psql("-q", db="lootkeeper", input=(ROOT / "app/schema/lootkeeper.sql").read_text())
    psql("-q", db="gamedb", input=(ROOT / "app/schema/gamedb.sql").read_text())


def apply_audit_sql():
    # add-audit-role.sh 와 같은 방식: 비밀번호는 표준 입력의 \set 으로만 넘긴다
    return psql("-q", "-v", "ON_ERROR_STOP=1", check=False,
                input=f"\\set audit_pw '{AUDIT_PW}'\n" + (ROOT / "config/db/audit-role.sql").read_text())


def verify():
    out = psql(input=(ROOT / "config/db/audit-verify.sql").read_text()).stdout
    rows = [l for l in out.splitlines() if "|" in l]
    return rows, sum(l.endswith("|t") for l in rows), sum(l.endswith("|f") for l in rows)


def seed(n, prefix):
    """정상 흐름이 끝난 상태를 DB 에 만든다 (events delivered, grants, inventory 일치)."""
    from mock_provider import make_events
    from lootkeeper.common import payload_hash
    evs = make_events(n, prefix, unique_users=True)
    ev_sql, gr_sql, inv = [], [], {}
    for e in evs:
        h = payload_hash(e)
        ev_sql.append(f"('{e['event_id']}','{e['game_id']}','{e['user_id']}','{e['item_id']}',{e['qty']},'{h}','delivered',1,now())")
        gr_sql.append(f"('{e['event_id']}','{e['user_id']}','{e['item_id']}',{e['qty']},'{h}')")
        inv[(e["user_id"], e["item_id"])] = inv.get((e["user_id"], e["item_id"]), 0) + e["qty"]
    psql("-q", db="lootkeeper", input="INSERT INTO events (event_id, game_id, user_id, item_id, qty, payload_hash, status, attempts, delivered_at) VALUES "
         + ",".join(ev_sql) + ";\n")
    psql("-q", db="gamedb", input="INSERT INTO grants (event_id, user_id, item_id, qty, payload_hash) VALUES " + ",".join(gr_sql) + ";\n"
         + "INSERT INTO inventory (user_id, item_id, qty) VALUES " + ",".join(f"('{u}','{i}',{q})" for (u, i), q in inv.items()) + ";\n")
    return evs


def reconcile(ledger_rows, expect=None):
    f = WORK / "ledger.jsonl"
    f.write_text("".join(json.dumps(r) + "\n" for r in ledger_rows))
    pw = WORK / "audit.pw"; pw.write_text(AUDIT_PW); os.chmod(pw, 0o400)
    dsn = f"host=127.0.0.1 port={PORT} user=lk_audit target_session_attrs=primary connect_timeout=3"
    cmd = [sys.executable, "-I", str(ROOT / "tests/tools/reconcile.py"), "--ledger", str(f),
           "--lk-dsn", dsn + " dbname=lootkeeper", "--game-dsn", dsn + " dbname=gamedb"]
    if expect is not None:
        cmd += ["--expect-count", str(expect)]
    r = subprocess.run(cmd, env={"PATH": "/usr/bin:/bin", "DB_PASSWORD_FILE": str(pw)}, capture_output=True, text=True)
    try:
        rep = json.loads(r.stdout)
    except ValueError:
        rep = {"raw": (r.stdout + r.stderr)[-400:]}
    return r.returncode, rep


def mock_cli_check():
    """발송 도구 CLI: 서명 키 파일로 서명하고, 사용자 ID 에 실행 접두어가 붙는지 (서명 검증하는 간이 서버로)."""
    from lootkeeper.common import verify as verify_sig
    key = secrets.token_hex(32)
    got = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["content-length"]))
            ok = verify_sig([key], self.headers.get("x-lk-timestamp"), self.headers.get("x-lk-signature"), body)
            got.append((ok, json.loads(body)))
            self.send_response(200 if ok else 401); self.end_headers()

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    kf = WORK / "webhook.secret"; kf.write_text(key + ", old-key\n"); os.chmod(kf, 0o600)
    led = WORK / "mock_ledger.jsonl"
    r = subprocess.run([sys.executable, "-I", str(ROOT / "tests/tools/mock_provider.py"), "--url",
                        f"http://127.0.0.1:{srv.server_port}", "--secret-file", str(kf), "--count", "10",
                        "--prefix", "rtest", "--unique-users", "--ledger", str(led)], capture_output=True, text=True, timeout=60)
    srv.shutdown()
    summary = json.loads(r.stdout.strip().splitlines()[-1])
    users_ok = all(b["user_id"].startswith("user_rtest_") for _, b in got)
    sig_ok = len(got) == 10 and all(ok for ok, _ in got)
    leak = key in (r.stdout + r.stderr + led.read_text())
    return summary, sig_ok, users_ok, leak


def main():
    results = []

    def check(case, ok, detail):
        results.append({"case": case, "pass": bool(ok), "detail": detail})
        print(f"{'PASS' if ok else 'FAIL'} {case}: {detail}")

    try:
        start()
        r = apply_audit_sql()
        rows, t, f = verify()
        check("A1 감사 계정 권한 9항목", r.returncode == 0 and t == 9 and f == 0, f"t {t}개, f {f}개")
        r2 = apply_audit_sql()
        rows2, t2, f2 = verify()
        check("A2 두 번 적용", r2.returncode == 0 and (t2, f2) == (9, 0), f"종료 코드 {r2.returncode}, t {t2}개")
        w = subprocess.run([sys.executable, "-I", "-c",
                            "import psycopg,sys\n"
                            f"c=psycopg.connect('host=127.0.0.1 port={PORT} dbname=lootkeeper user=lk_audit password={AUDIT_PW}')\n"
                            "try:\n c.execute(\"INSERT INTO events (event_id, game_id, user_id, item_id, qty, payload_hash) VALUES ('x','g','u','i',1,'h')\")\n print('WRITE_OK')\n"
                            "except psycopg.Error as e:\n print(type(e).__name__, str(e).splitlines()[0])\n"],
                           capture_output=True, text=True)
        check("A3 lk_audit 쓰기 시도", "WRITE_OK" not in w.stdout and ("ReadOnly" in w.stdout or "InsufficientPrivilege" in w.stdout),
              w.stdout.strip())
        psql("-c", "GRANT INSERT ON events TO lk_audit", db="lootkeeper")
        _, t4, f4 = verify()
        check("A4 권한을 넓히면 잡아냄", f4 >= 1, f"f {f4}개")
        psql("-c", "REVOKE INSERT ON events FROM lk_audit", db="lootkeeper")

        evs = seed(N, "rlocal")
        ledger = [{**e, "acked": True, "last_status": 200, "attempts": 1} for e in evs]
        rc, rep = reconcile(ledger, expect=N)
        check("R1 정상 N건 + --expect-count N", rc == 0 and rep.get("expectation", {}).get("ok"),
              f"종료 코드 {rc}, 건수 {rep.get('expectation', {}).get('counts')}")
        rc, rep = reconcile([], expect=N)
        check("R2 발송 기록 0건", rc == 1, f"종료 코드 {rc}, 불일치 {rep.get('expectation', {}).get('mismatch')}")
        unacked = [{**r, "acked": False} for r in ledger]
        rc_old, rep_old = reconcile(unacked)
        rc, rep = reconcile(unacked, expect=N)
        check("R3 접수 0건", rc == 1 and rc_old == 0 and rep_old.get("ok") is True,
              f"기존 판정만: 종료 코드 {rc_old}(ok={rep_old.get('ok')}) → --expect-count: 종료 코드 {rc}")
        psql("-c", f"DELETE FROM grants WHERE event_id = '{evs[0]['event_id']}'", db="gamedb")
        rc, rep = reconcile(ledger, expect=N)
        check("R4 지급 1건 누락", rc == 1 and len(rep.get("acked_but_not_granted", [])) == 1, f"종료 코드 {rc}")
        rc, rep = reconcile(ledger[:-1] + [{**ledger[-1], "acked": False}], expect=N)
        check("R5 접수 N-1건", rc == 1 and "acked_by_receiver" in rep.get("expectation", {}).get("mismatch", {}),
              f"종료 코드 {rc}, 불일치 {rep.get('expectation', {}).get('mismatch')}")
        summary, sig_ok, users_ok, leak = mock_cli_check()
        check("M1 발송 도구 CLI", sig_ok and users_ok and not leak and summary.get("acked") == 10,
              f"서명 검증 {sig_ok}, 실행별 사용자 ID {users_ok}, 키 노출 {leak}, 요약 {summary}")
    finally:
        subprocess.run(["runuser", "-u", "postgres", "--", str(PGBIN / "pg_ctl"), "-D", str(PGDATA), "-m", "fast", "stop"],
                       capture_output=True)
    check("서버 로그에 감사 비밀번호 원문 없음", AUDIT_PW not in PGLOG.read_text(errors="replace"), "확인")

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    outdir = ROOT / "tests" / "local" / "results" / f"{stamp}-audit"
    outdir.mkdir(parents=True, exist_ok=True)
    md = ["# 감사 계정·정상 흐름 대조 판정 시험 (로컬, scram-sha-256)", "",
          "비밀번호·서명 키는 실행마다 새로 만들었고 기록하지 않았다.", "",
          "| 경우 | 결과 | 내용 |", "|---|---|---|"]
    md += [f"| {r['case']} | {'통과' if r['pass'] else '실패'} | {r['detail']} |" for r in results]
    (outdir / "report.md").write_text("\n".join(md) + "\n")
    (outdir / "report.json").write_text(json.dumps(results, ensure_ascii=False, indent=2))
    shutil.rmtree(WORK, ignore_errors=True)
    failed = [r for r in results if not r["pass"]]
    print(f"\n결과: {len(results) - len(failed)}/{len(results)} 통과 → {outdir.relative_to(ROOT)}")
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
