"""selfcheck(클라우드 점검 도구)가 권한을 맞게 판정하는지 로컬에서 확인한다.

config/db/setup-db.sh 의 GRANT·REVOKE 문을 그대로 읽어 임시 PostgreSQL(scram-sha-256)에 적용하고,
앱 계정 4개로 selfcheck 를 UID 10001 로 실행한다. 이어서 일부러 권한을 넓히거나 좁혀서
selfcheck 가 실패(종료 코드 1)로 잡아내는지 본다.

| 경우 | 기대 |
| S1 계정 4개, setup-db.sh 와 같은 권한 | 4개 모두 통과 |
| S2 시험 후 데이터 | selfcheck-probe 행 0건 (허용 작업이 되돌려졌는지) |
| S3 lk_status 에 DELETE 추가 | lk_status 실패 ("권한이 너무 넓음") |
| S4 lk_receiver 에서 INSERT 회수 | lk_receiver 실패 |
| S5 노드 IP 를 다르게 알려 줌 | 출발지 확인 실패 |
| S6 접속 오류 판정 (실제 예외로) | pg_hba 거부만 "거부", 닫힌 포트·응답 없는 주소는 "판정 불가" |
| S7 DB 가 꺼진 상태에서 selfcheck | 다른 DB 시험이 통과로 나오지 않고 전체 실패 |
| S8 hostssl + verify-full, SELFCHECK_REQUIRE=verify-full,hostssl | 통과 (서버 인증서 검증, 평문 거부 확인) |
| S9 pg_hba 가 아직 host 인데 hostssl 요구 | 실패 ("허용됨 (막혀야 함)") |
| S10 verify-full 요구인데 DSN 이 sslmode 기본값 | 실패 |
| S11 verify-full 인데 엉뚱한 CA | 실패 (DB 접속 실패) |

실행 (root, PostgreSQL 16): python3 -u tests/local/test_selfcheck.py
"""
import json
import os
import re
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
PORT = 55434
UID = 10001
WORK = Path(tempfile.mkdtemp(prefix="lk-selfcheck-"))
os.chmod(WORK, 0o755)
shutil.copytree(ROOT / "app" / "lootkeeper", WORK / "lootkeeper")
for p in WORK.rglob("*"):
    os.chmod(p, 0o755 if p.is_dir() else 0o644)
PGDATA, PGLOG = WORK / "pgdata", WORK / "pg.log"
ROLES = {  # 역할 → (DB, DSN 환경 변수)
    "lk_receiver": ("lootkeeper", "LK_DB_DSN"),
    "lk_dispatcher": ("lootkeeper", "LK_DB_DSN"),
    "lk_status": ("lootkeeper", "LK_DB_DSN"),
    "game_item": ("gamedb", "GAME_DB_DSN"),
}
PW = {r: secrets.token_hex(24) for r in ROLES}


def pg(*args, input=None, db="postgres"):
    return subprocess.run(["runuser", "-u", "postgres", "--", str(PGBIN / "psql"), "-h", str(WORK), "-p", str(PORT),
                           "-d", db, "-X", "-q", "-v", "ON_ERROR_STOP=1", *args],
                          input=input, capture_output=True, text=True, check=True).stdout


def setup_sql_from_script():
    """setup-db.sh 3단계에서 DB 별 GRANT·REVOKE 문만 순서대로 뽑는다 (비밀번호 줄은 제외)."""
    text = (ROOT / "config" / "db" / "setup-db.sh").read_text(encoding="utf-8")
    part = text[text.index('step "3.'):text.index('step "4.')]
    blocks = {"postgres": [], "lootkeeper": [], "gamedb": []}
    cur = "postgres"
    for line in part.splitlines():
        s = line.strip()
        if s.startswith("\\connect "):
            cur = s.split()[1]
        elif re.match(r"^(GRANT|REVOKE) ", s):
            blocks[cur].append(s.split("--")[0].strip())
    return blocks


def make_tls():
    """시험용 CA 와 127.0.0.1 서버 인증서 (config/tls/make-certs.sh 와 같은 방식)."""
    t = WORK / "tls"; t.mkdir(); os.chmod(t, 0o755)
    def run(*a): subprocess.run(a, check=True, capture_output=True, cwd=t)
    for name in ("ca", "other-ca"):
        run("openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", f"{name}.key")
        (t / f"{name}.cnf").write_text("[req]\ndistinguished_name=dn\nprompt=no\n[dn]\nCN=" + name +
                                       "\n[v3]\nbasicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign\n")
        run("openssl", "req", "-x509", "-new", "-key", f"{name}.key", "-days", "2", "-config", f"{name}.cnf",
            "-extensions", "v3", "-out", f"{name}.crt")
    run("openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", "server.key")
    run("openssl", "req", "-new", "-key", "server.key", "-subj", "/CN=lootkeeper-db-test", "-out", "server.csr")
    (t / "server.ext").write_text("basicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\nsubjectAltName=IP:127.0.0.1\n")
    run("openssl", "x509", "-req", "-in", "server.csr", "-CA", "ca.crt", "-CAkey", "ca.key", "-CAcreateserial",
        "-days", "2", "-extfile", "server.ext", "-out", "server.crt")
    shutil.chown(t / "server.key", "postgres"); os.chmod(t / "server.key", 0o600)
    for f in ("ca.crt", "other-ca.crt", "server.crt"):
        os.chmod(t / f, 0o644)
    return t


HBA_BASE = ("local all postgres trust\n"
            "{t} lootkeeper lk_receiver,lk_dispatcher,lk_status 127.0.0.1/32 scram-sha-256\n"
            "{t} gamedb     game_item                          127.0.0.1/32 scram-sha-256\n")


def set_hba(rule_type):
    (PGDATA / "pg_hba.conf").write_text(HBA_BASE.format(t=rule_type))
    subprocess.run(["runuser", "-u", "postgres", "--", str(PGBIN / "pg_ctl"), "-D", str(PGDATA), "reload"],
                   check=True, capture_output=True)
    time.sleep(0.5)


def start():
    PGDATA.mkdir(); shutil.chown(PGDATA, "postgres", "postgres"); os.chmod(PGDATA, 0o700); shutil.chown(WORK, "postgres")
    subprocess.run(["runuser", "-u", "postgres", "--", str(PGBIN / "initdb"), "-D", str(PGDATA), "-U", "postgres",
                    "--auth-local=trust", "--auth-host=scram-sha-256"], check=True, capture_output=True)
    # setup-db.sh 와 같은 모양의 pg_hba: 앱 계정은 자기 DB 에만, 허용 주소(여기서는 127.0.0.1)에서만
    (PGDATA / "pg_hba.conf").write_text(HBA_BASE.format(t="host"))
    tls = make_tls()
    subprocess.run(["runuser", "-u", "postgres", "--", str(PGBIN / "pg_ctl"), "-D", str(PGDATA), "-l", str(PGLOG),
                    "-w", "start", "-o", f"-p {PORT} -k {WORK} -c listen_addresses=127.0.0.1 -c ssl=on "
                    f"-c ssl_cert_file={tls}/server.crt -c ssl_key_file={tls}/server.key -c ssl_min_protocol_version=TLSv1.2"],
                   check=True, capture_output=True)
    roles = "".join(f"CREATE ROLE {r} LOGIN PASSWORD '{PW[r]}';\n" for r in ROLES)
    pg(input=roles + "CREATE DATABASE lootkeeper;\nCREATE DATABASE gamedb;\n")
    b = setup_sql_from_script()
    pg(input="\n".join(x + (";" if not x.endswith(";") else "") for x in b["postgres"]) + "\n")
    pg(input=(ROOT / "app/schema/lootkeeper.sql").read_text() + "\n".join(b["lootkeeper"]) + "\n", db="lootkeeper")
    pg(input=(ROOT / "app/schema/gamedb.sql").read_text() + "\n".join(b["gamedb"]) + "\n", db="gamedb")
    return b


def stop():
    subprocess.run(["runuser", "-u", "postgres", "--", str(PGBIN / "pg_ctl"), "-D", str(PGDATA), "-m", "fast", "stop"],
                   capture_output=True)


def selfcheck(role, node_ip="127.0.0.1", dsn_extra="", require=""):
    db, dsn_env = ROLES[role]
    f = WORK / "secret" / role
    f.parent.mkdir(exist_ok=True); os.chmod(f.parent, 0o755)
    f.write_text(PW[role]); os.chown(f, 0, UID); os.chmod(f, 0o440)  # K8s Secret 볼륨과 같은 권한
    env = {"PATH": "/usr/bin:/bin", "HOME": "/tmp", "DB_PASSWORD_FILE": str(f), "NODE_NAME": "local",
           "NODE_IP": node_ip, "POD_IP": "127.0.0.1",
           "SELFCHECK_REQUIRE": require,
           dsn_env: f"host=127.0.0.1 port={PORT} dbname={db} user={role} target_session_attrs=read-write connect_timeout=3 {dsn_extra}".strip()}
    code = (f"import sys, runpy; sys.path.insert(0, {str(WORK)!r}); "
            "runpy.run_module('lootkeeper.selfcheck', run_name='__main__')")
    r = subprocess.run([sys.executable, "-I", "-c", code, "--role", role, "--dsn-env", dsn_env], env=env,
                       user=UID, group=UID, extra_groups=[], capture_output=True, text=True, timeout=60)
    return r.returncode, r.stdout + r.stderr


def main():
    results, logs = [], []

    def check(case, ok, detail):
        results.append({"case": case, "pass": bool(ok), "detail": detail})
        print(f"{'PASS' if ok else 'FAIL'} {case}: {detail}")

    try:
        b = start()
        check("S0 setup-db.sh 에서 읽은 권한 문", sum(map(len, b.values())) >= 8,
              f"postgres {len(b['postgres'])}개, lootkeeper {len(b['lootkeeper'])}개, gamedb {len(b['gamedb'])}개")
        for role in ROLES:
            rc, out = selfcheck(role)
            logs.append(f"### S1 {role} (종료 코드 {rc})\n```\n{out.strip()}\n```")
            ng = [l for l in out.splitlines() if l.startswith("[NG]")]
            check(f"S1 {role} 기대 권한", rc == 0 and not ng, f"종료 코드 {rc}, NG {len(ng)}줄")
        left = [pg("-Atc", "SELECT count(*) FROM events WHERE event_id='selfcheck-probe'", db="lootkeeper").strip(),
                pg("-Atc", "SELECT count(*) FROM grants WHERE event_id='selfcheck-probe'", db="gamedb").strip(),
                pg("-Atc", "SELECT count(*) FROM inventory WHERE user_id='selfcheck-probe'", db="gamedb").strip()]
        check("S2 시험 후 남은 데이터", left == ["0", "0", "0"], f"events/grants/inventory = {'/'.join(left)}")

        pg("-c", "GRANT DELETE ON events TO lk_status", db="lootkeeper")
        rc, out = selfcheck("lk_status")
        logs.append(f"### S3 lk_status + DELETE (종료 코드 {rc})\n```\n{out.strip()}\n```")
        check("S3 권한을 넓히면 잡아냄", rc == 1 and "금지 DELETE events: 실행됨" in out, f"종료 코드 {rc}")
        pg("-c", "REVOKE DELETE ON events FROM lk_status", db="lootkeeper")

        pg("-c", "REVOKE INSERT ON events FROM lk_receiver", db="lootkeeper")
        rc, out = selfcheck("lk_receiver")
        logs.append(f"### S4 lk_receiver - INSERT (종료 코드 {rc})\n```\n{out.strip()}\n```")
        check("S4 권한을 좁히면 잡아냄", rc == 1 and "허용 INSERT events: 실패" in out, f"종료 코드 {rc}")
        pg("-c", "GRANT INSERT ON events TO lk_receiver", db="lootkeeper")

        rc, out = selfcheck("lk_receiver", node_ip="10.255.255.1")
        check("S5 출발지가 노드 IP 와 다르면 잡아냄", rc == 1 and "[NG] DB 가 본 출발지" in out, f"종료 코드 {rc}")

        # S6: 실제로 발생시킨 접속 오류를 판정 함수에 넣어 본다
        sys.path.insert(0, str(WORK))
        import psycopg
        from lootkeeper.selfcheck import classify_connect_error
        cases = {
            "pg_hba 거부": (f"host=127.0.0.1 port={PORT} dbname=gamedb user=lk_receiver password={PW['lk_receiver']} connect_timeout=3", "denied"),
            "닫힌 포트": ("host=127.0.0.1 port=1 dbname=gamedb user=lk_receiver connect_timeout=2", "unknown"),
            "응답 없는 주소": ("host=10.255.255.1 port=5432 dbname=gamedb user=lk_receiver connect_timeout=2", "unknown"),
        }
        got = {}
        for name, (dsn, want) in cases.items():
            try:
                psycopg.connect(dsn).close()
                got[name] = "connected"
            except psycopg.OperationalError as exc:
                got[name] = classify_connect_error(exc)[0]
        check("S6 접속 오류 판정", all(got[n] == w for n, (_, w) in cases.items()),
              ", ".join(f"{n}={got[n]}" for n in cases))

        # S8~S11: TLS (서버 인증서 검증, 평문 거부)
        T = WORK / "tls"
        vf = f"sslmode=verify-full sslrootcert={T}/ca.crt"
        set_hba("hostssl")
        rc, out = selfcheck("lk_receiver", dsn_extra=vf, require="verify-full,hostssl")
        logs.append(f"### S8 hostssl + verify-full (종료 코드 {rc})\n```\n{out.strip()}\n```")
        check("S8 hostssl + verify-full", rc == 0 and "[OK] 서버 인증서 검증으로 접속" in out and "서버가 거부 (no encryption)" in out,
              f"종료 코드 {rc}")
        rc, out = selfcheck("game_item", dsn_extra=vf, require="verify-full,hostssl")
        check("S8b game_item hostssl + verify-full", rc == 0, f"종료 코드 {rc}")
        set_hba("host")
        rc, out = selfcheck("lk_receiver", dsn_extra=vf, require="verify-full,hostssl")
        logs.append(f"### S9 host 규칙인데 hostssl 요구 (종료 코드 {rc})\n```\n{out.strip()}\n```")
        check("S9 아직 host 인데 hostssl 요구 → 실패", rc == 1 and "[NG] 암호화 없는 접속(sslmode=disable): 허용됨" in out, f"종료 코드 {rc}")
        set_hba("hostssl")
        rc, out = selfcheck("lk_receiver", dsn_extra="", require="verify-full")
        check("S10 verify-full 요구인데 sslmode 기본값 → 실패", rc == 1 and "[NG] 서버 인증서 검증으로 접속" in out, f"종료 코드 {rc}")
        rc, out = selfcheck("lk_receiver", dsn_extra=f"sslmode=verify-full sslrootcert={T}/other-ca.crt", require="verify-full")
        logs.append(f"### S11 엉뚱한 CA (종료 코드 {rc})\n```\n{out.strip()}\n```")
        check("S11 엉뚱한 CA 로 verify-full → 실패", rc == 1 and "[NG] DB 접속 실패" in out, f"종료 코드 {rc}")
        set_hba("host")

        # S7: DB 를 끈 상태 → 다른 DB 시험이 "거부(통과)"로 나오면 안 된다
        stop()
        rc, out = selfcheck("lk_receiver")
        logs.append(f"### S7 DB 중단 상태 (종료 코드 {rc})\n```\n{out.strip()}\n```")
        check("S7 DB 중단을 거부로 오판하지 않음",
              rc == 1 and "[OK] 다른 DB" not in out and "판정 불가" in out, f"종료 코드 {rc}")
    finally:
        stop()

    leak = [r for r in PW.values() if r in "\n".join(logs) or r in PGLOG.read_text(errors="replace")]
    check("출력·서버 로그에 비밀번호 원문 없음", not leak, "확인")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    outdir = ROOT / "tests" / "local" / "results" / f"{stamp}-selfcheck"
    outdir.mkdir(parents=True, exist_ok=True)
    md = ["# selfcheck 판정 시험 (로컬, scram-sha-256, UID 10001)", "",
          "권한은 config/db/setup-db.sh 의 GRANT·REVOKE 문을 그대로 읽어 적용했다. 비밀번호는 실행마다 새로 만들었고 기록하지 않았다.",
          "", "| 경우 | 결과 | 내용 |", "|---|---|---|"]
    md += [f"| {r['case']} | {'통과' if r['pass'] else '실패'} | {r['detail']} |" for r in results]
    md += ["", "## selfcheck 출력", ""] + logs
    (outdir / "report.md").write_text("\n".join(md) + "\n")
    (outdir / "report.json").write_text(json.dumps(results, ensure_ascii=False, indent=2))
    shutil.rmtree(WORK, ignore_errors=True)
    failed = [r for r in results if not r["pass"]]
    print(f"\n결과: {len(results) - len(failed)}/{len(results)} 통과 → {outdir.relative_to(ROOT)}")
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
