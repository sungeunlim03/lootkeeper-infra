"""비밀번호 파일(DB_PASSWORD_FILE) 방식 로컬 시험.

기존 T1~T7은 인증 없는(trust) DB를 써서 비밀번호 전달 방식을 증명하지 못한다.
그래서 이 시험은 scram-sha-256 인증만 허용하는 임시 PostgreSQL을 띄워 확인한다.

| 경우 | 기대 결과 |
| P1 올바른 비밀번호 파일 | SCRAM 인증 성공 |
| P2 틀린 비밀번호 | 접속 실패, 로그에 비밀번호 없음 |
| P3 파일 없음 | 명확한 오류 |
| P4 빈 파일 | 명확한 오류 |
| P5 읽기 권한 없음 (root 0400, 앱 UID 10001) | 명확한 오류 |
| P6 K8s 방식 권한 (root:10001 0440, 앱 UID 10001) | 읽기와 SCRAM 인증 성공 |
| P7 DSN에 password 포함 | 거부 |

실행 (root, PostgreSQL 16 필요): python3 -u tests/local/test_password_file.py
비밀번호는 실행마다 새로 만들고 화면·결과 파일에 기록하지 않는다.
"""
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PGBIN = Path("/usr/lib/postgresql/16/bin")
PORT = 55433
APP_UID = 10001
ROLE = "lk_test"

# 앱 코드를 UID 10001 도 읽을 수 있는 곳으로 복사한다 (컨테이너의 /srv 와 같은 상황)
WORK = Path(tempfile.mkdtemp(prefix="lk-pwfile-"))
os.chmod(WORK, 0o755)
shutil.copytree(ROOT / "app" / "lootkeeper", WORK / "lootkeeper")
for p in WORK.rglob("*"):
    os.chmod(p, 0o755 if p.is_dir() else 0o644)

PGDATA = WORK / "pgdata"
PGLOG = WORK / "pg.log"
GOOD = secrets.token_hex(24)
BAD = secrets.token_hex(24)
DSN = f"host=127.0.0.1 port={PORT} dbname=postgres user={ROLE} connect_timeout=3"

# 하위 프로세스에서 실행할 코드: make_pool로 접속해 결과를 JSON으로 출력
CHILD = r"""
import json, logging, sys
sys.path.insert(0, sys.argv[1])
logging.basicConfig(level=logging.WARNING, format="%(name)s %(levelname)s %(message)s")
import os
os.environ["DB_POOL_TIMEOUT"] = "4"
from lootkeeper.common import make_pool
out = {}
try:
    pool = make_pool(sys.argv[2], min_size=1, max_size=1, name="pwtest")
    try:
        with pool.connection() as c:
            out["user"] = c.execute("select current_user").fetchone()[0]
        out["result"] = "connected"
    finally:
        pool.close(timeout=2)
except Exception as exc:
    out["result"] = "error"
    out["error_type"] = type(exc).__name__
    out["error"] = str(exc)
print(json.dumps(out, ensure_ascii=False))
"""


def run_pg(*args, **kw):
    return subprocess.run(["runuser", "-u", "postgres", "--", *map(str, args)], check=True,
                          capture_output=True, text=True, **kw)


def start_db():
    PGDATA.mkdir()
    shutil.chown(PGDATA, "postgres", "postgres")
    os.chmod(PGDATA, 0o700)
    shutil.chown(WORK, "postgres")
    run_pg(PGBIN / "initdb", "-D", PGDATA, "--auth-local=trust", "--auth-host=scram-sha-256", "-U", "postgres")
    # TCP 접속은 scram-sha-256만 허용 (로컬 소켓은 시험 준비용 관리자 접속)
    (PGDATA / "pg_hba.conf").write_text(
        "local all postgres trust\nhost all all 127.0.0.1/32 scram-sha-256\n")
    run_pg(PGBIN / "pg_ctl", "-D", PGDATA, "-l", PGLOG, "-w", "start",
           "-o", f"-p {PORT} -k {WORK} -c listen_addresses=127.0.0.1 -c log_connections=on "
                 f"-c password_encryption=scram-sha-256")
    # 비밀번호는 명령 인자가 아니라 표준 입력으로 넘긴다
    run_pg(PGBIN / "psql", "-h", WORK, "-p", PORT, "-d", "postgres", "-q", "-v", "ON_ERROR_STOP=1",
           input=f"CREATE ROLE {ROLE} LOGIN PASSWORD '{GOOD}';\n")
    enc = run_pg(PGBIN / "psql", "-h", WORK, "-p", PORT, "-d", "postgres", "-Atc",
                 f"SELECT left(rolpassword, 14) FROM pg_authid WHERE rolname='{ROLE}'").stdout.strip()
    return enc


def stop_db():
    subprocess.run(["runuser", "-u", "postgres", "--", str(PGBIN / "pg_ctl"), "-D", str(PGDATA),
                    "-m", "fast", "stop"], capture_output=True)


def write_secret(name, content, mode, gid=0):
    p = WORK / "secret" / name
    p.parent.mkdir(exist_ok=True)
    os.chmod(p.parent, 0o755)
    p.write_text(content)
    os.chown(p, 0, gid)
    os.chmod(p, mode)
    return p


def child(dsn, password_file=None, uid=None):
    env = {"PATH": "/usr/bin:/bin", "HOME": "/tmp"}
    if password_file:
        env["DB_PASSWORD_FILE"] = str(password_file)
    kw = {"user": uid, "group": uid, "extra_groups": []} if uid else {}
    t0 = time.perf_counter()
    r = subprocess.run([sys.executable, "-I", "-c", CHILD, str(WORK), dsn], env=env,
                       capture_output=True, text=True, timeout=60, **kw)
    elapsed = round(time.perf_counter() - t0, 2)
    try:
        out = json.loads(r.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        out = {"result": "crash", "error": r.stdout[-300:]}
    out["elapsed_s"] = elapsed
    out["_stderr"] = r.stderr
    return out


def leaked(*texts):
    """출력·로그 어디에도 비밀번호 원문이 없어야 한다."""
    joined = "\n".join(texts)
    return GOOD in joined or BAD in joined


def main():
    results = []

    def check(case, ok, detail, out=None):
        stderr = (out or {}).pop("_stderr", "")
        leak = leaked(json.dumps(out or {}, ensure_ascii=False), stderr, detail)
        results.append({"case": case, "pass": bool(ok) and not leak, "secret_leaked": leak,
                        "detail": detail, "output": out,
                        "app_log_first_line": stderr.strip().splitlines()[0][:200] if stderr.strip() else ""})
        print(f"{'PASS' if ok and not leak else 'FAIL'} {case}: {detail}")

    enc = start_db()
    try:
        check("P0 서버 비밀번호 저장 방식", enc == "SCRAM-SHA-256$", f"rolpassword 접두어 = {enc}")

        f_good = write_secret("good", GOOD + "\n", 0o400)
        o = child(DSN, f_good)
        check("P1 올바른 비밀번호 파일 (root)", o["result"] == "connected" and o.get("user") == ROLE,
              f"result={o['result']}", o)

        f_bad = write_secret("bad", BAD, 0o400)
        o = child(DSN, f_bad)
        check("P2 틀린 비밀번호", o["result"] == "error" and o.get("error_type") == "PoolTimeout",
              f"result={o['result']} type={o.get('error_type')} ({o['elapsed_s']}s)", o)

        o = child(DSN, WORK / "secret" / "missing")
        check("P3 파일 없음", o["result"] == "error" and "없습니다" in o.get("error", ""),
              o.get("error", ""), o)

        f_empty = write_secret("empty", "\n", 0o400)
        o = child(DSN, f_empty)
        check("P4 빈 파일", o["result"] == "error" and "비어" in o.get("error", ""), o.get("error", ""), o)

        f_root_only = write_secret("root_only", GOOD, 0o400)
        o = child(DSN, f_root_only, uid=APP_UID)
        check("P5 읽기 권한 없음 (root:root 0400, UID 10001)",
              o["result"] == "error" and "권한" in o.get("error", ""), o.get("error", ""), o)

        f_k8s = write_secret("k8s", GOOD, 0o440, gid=APP_UID)
        o = child(DSN, f_k8s, uid=APP_UID)
        check("P6 K8s 방식 권한 (root:10001 0440, UID 10001)",
              o["result"] == "connected" and o.get("user") == ROLE, f"result={o['result']}", o)

        o = child(DSN + " password=x", f_good)
        check("P7 DSN에 password 포함", o["result"] == "error" and "DSN" in o.get("error", ""),
              o.get("error", ""), o)
    finally:
        stop_db()

    log = PGLOG.read_text(errors="replace")
    scram_ok = "method=scram-sha-256" in log
    auth_fail = f'password authentication failed for user "{ROLE}"' in log
    check("서버 로그: SCRAM 인증 성공 기록", scram_ok, "connection authenticated ... method=scram-sha-256 있음" if scram_ok else "없음")
    check("서버 로그: 틀린 비밀번호 거부 기록", auth_fail, "password authentication failed 있음" if auth_fail else "없음")
    check("서버 로그에 비밀번호 원문 없음", not leaked(log), "확인")

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    outdir = ROOT / "tests" / "local" / "results" / f"{stamp}-pwfile"
    outdir.mkdir(parents=True, exist_ok=True)
    (outdir / "report.json").write_text(json.dumps(results, ensure_ascii=False, indent=2))
    lines = ["# 비밀번호 파일 방식 시험 (로컬, scram-sha-256)", "",
             "비밀번호는 실행마다 새로 만들었고 이 파일에 기록하지 않았다.", "",
             "| 경우 | 결과 | 내용 |", "|---|---|---|"]
    lines += [f"| {r['case']} | {'통과' if r['pass'] else '실패'} | {r['detail']} |" for r in results]
    (outdir / "report.md").write_text("\n".join(lines) + "\n")
    shutil.rmtree(WORK, ignore_errors=True)
    failed = [r for r in results if not r["pass"]]
    print(f"\n결과: {len(results) - len(failed)}/{len(results)} 통과 → {outdir.relative_to(ROOT)}")
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
