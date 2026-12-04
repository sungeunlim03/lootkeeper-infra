"""selfcheck: 앱을 배포하기 전에 Pod 안에서 DB 접속·출발지 주소·계정 권한을 확인한다.

    python -m lootkeeper.selfcheck --role lk_receiver --dsn-env LK_DB_DSN

- 앱과 같은 방식(DSN + DB_PASSWORD_FILE)으로 접속한다.
- 데이터를 바꾸지 않는다: 허용 작업은 트랜잭션 안에서 실행한 뒤 되돌리고(ROLLBACK),
  UPDATE·DELETE 는 WHERE false 로 행을 건드리지 않는다. 권한 검사는 행이 없어도 실행 시작 시점에 일어난다.
- 기대와 다르면 종료 코드 1.
- TLS: 항상 TLS 사용을 확인한다. 환경 변수 SELFCHECK_REQUIRE 에 쉼표로 더 엄격한 조건을 줄 수 있다
    verify-full  DSN 이 sslmode=verify-full 이고 그 설정으로 접속 성공 (서버 인증서·이름 검증)
    hostssl      같은 계정으로 암호화 없이(sslmode=disable) 접속하면 서버가 "no encryption" 으로 거부
"""
import argparse
import os
import stat
import sys

import psycopg
from psycopg import errors
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from .common import env, read_secret_file

SQL = {
    "SELECT events": "SELECT count(*) FROM events WHERE false",
    "INSERT events": "INSERT INTO events (event_id, game_id, user_id, item_id, qty, payload_hash) "
                     "VALUES ('selfcheck-probe', 'g', 'u', 'i', 1, 'x')",
    "UPDATE events": "UPDATE events SET attempts = attempts WHERE false",
    "DELETE events": "DELETE FROM events WHERE false",
    "SELECT grants": "SELECT count(*) FROM grants WHERE false",
    "INSERT grants": "INSERT INTO grants (event_id, user_id, item_id, qty, payload_hash) "
                     "VALUES ('selfcheck-probe', 'u', 'i', 1, 'x')",
    "UPDATE grants": "UPDATE grants SET qty = qty WHERE false",
    "DELETE grants": "DELETE FROM grants WHERE false",
    "SELECT inventory": "SELECT count(*) FROM inventory WHERE false",
    "INSERT inventory": "INSERT INTO inventory (user_id, item_id, qty) VALUES ('selfcheck-probe', 'i', 1)",
    "UPDATE inventory": "UPDATE inventory SET qty = qty WHERE false",
    "DELETE inventory": "DELETE FROM inventory WHERE false",
    "CREATE TABLE": "CREATE TABLE selfcheck_probe (id int)",
}

# 계정별 기대 권한 (config/db/setup-db.sh 3단계의 GRANT 와 같아야 한다)
EXPECT = {
    "lk_receiver": {"db": "lootkeeper", "other_db": "gamedb",
                    "allow": ["SELECT events", "INSERT events"],
                    "deny": ["UPDATE events", "DELETE events", "CREATE TABLE"]},
    "lk_dispatcher": {"db": "lootkeeper", "other_db": "gamedb",
                      "allow": ["SELECT events", "UPDATE events"],
                      "deny": ["INSERT events", "DELETE events", "CREATE TABLE"]},
    "lk_status": {"db": "lootkeeper", "other_db": "gamedb",
                  "allow": ["SELECT events"],
                  "deny": ["INSERT events", "UPDATE events", "DELETE events", "CREATE TABLE"]},
    "game_item": {"db": "gamedb", "other_db": "lootkeeper",
                  "allow": ["SELECT grants", "INSERT grants", "SELECT inventory", "INSERT inventory",
                            "UPDATE inventory"],
                  "deny": ["UPDATE grants", "DELETE grants", "DELETE inventory", "CREATE TABLE"]},
}


# 다른 DB 접속 시험에서 "막혔다"고 인정하는 경우: 서버가 접근을 거부했다고 답한 때만.
# 연결 거부·시간 초과·DB 중단 같은 통신 실패는 권한 차단의 증거가 아니므로 판정 불가(실패)로 둔다.
DENIAL_SQLSTATES = {"28000", "42501"}  # pg_hba 거부(invalid_authorization_specification), CONNECT 권한 거부
DENIAL_MARKERS = ("no pg_hba.conf entry", "permission denied for database")


def classify_connect_error(exc):
    """반환: ("denied", 이유) 또는 ("unknown", 이유)."""
    msg = str(exc)
    fatal = [ln.split("FATAL:")[-1].strip() for ln in msg.splitlines() if "FATAL:" in ln]
    if getattr(exc, "sqlstate", None) in DENIAL_SQLSTATES or any(m in msg for m in DENIAL_MARKERS):
        return "denied", (fatal or [msg.splitlines()[0]])[0][:120]
    return "unknown", msg.strip().splitlines()[-1].strip()[:120]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--role", required=True, choices=sorted(EXPECT))
    ap.add_argument("--dsn-env", required=True, help="DSN 이 들어 있는 환경 변수 이름 (예: LK_DB_DSN)")
    a = ap.parse_args()
    exp = EXPECT[a.role]
    dsn = env(a.dsn_env)
    require = {r.strip() for r in os.environ.get("SELFCHECK_REQUIRE", "").split(",") if r.strip()}
    unknown = require - {"verify-full", "hostssl"}
    if unknown:
        raise SystemExit(f"SELFCHECK_REQUIRE 에 모르는 값: {sorted(unknown)}")
    problems = []

    def line(ok, text):
        print(f"[{'OK' if ok else 'NG'}] {text}", flush=True)
        if not ok:
            problems.append(text)

    print(f"== selfcheck role={a.role} node={os.environ.get('NODE_NAME', '?')} pod_ip={os.environ.get('POD_IP', '?')} "
          f"require={','.join(sorted(require)) or '기본(TLS 사용)'}")

    # 1) Secret 파일: 앱 사용자(UID)가 읽을 수 있는지, 권한은 어떤지 (내용은 출력하지 않음)
    pw_file = os.environ.get("DB_PASSWORD_FILE")
    kwargs = {}
    if pw_file:
        st = os.stat(pw_file)
        print(f"     password file: mode={stat.filemode(st.st_mode)} owner={st.st_uid}:{st.st_gid} "
              f"process={os.getuid()}:{os.getgid()} groups={os.getgroups()}")
        try:
            kwargs["password"] = read_secret_file(pw_file)
            line(True, "비밀번호 파일 읽기")
        except RuntimeError as exc:
            line(False, str(exc))
    else:
        line(False, "DB_PASSWORD_FILE 없음")
    line(os.getuid() != 0, f"root 가 아닌 사용자로 실행 (uid={os.getuid()})")

    # 2) 접속 정보: DB 가 본 출발지 주소, 접속한 서버의 역할, TLS 사용 여부
    params = conninfo_to_dict(dsn)
    line(params.get("user") == a.role, f"DSN 사용자 = {params.get('user')}")
    try:
        with psycopg.connect(dsn, **kwargs) as conn:
            info = conn.execute(
                "SELECT current_user, current_database(), host(inet_client_addr()), host(inet_server_addr()), "
                "pg_is_in_recovery(), (SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()), "
                "(SELECT version FROM pg_stat_ssl WHERE pid = pg_backend_pid())").fetchone()
            user, db, client, server, in_recovery, ssl, ssl_ver = info
            print(f"     connected: user={user} db={db} server={server} client_addr(DB가 본 출발지)={client} "
                  f"ssl={ssl} {ssl_ver or ''}")
            node_ip = os.environ.get("NODE_IP")
            pod_ip = os.environ.get("POD_IP")
            if node_ip:
                line(client == node_ip, f"DB 가 본 출발지 = 이 Pod 가 뜬 노드 IP ({'같음' if client == node_ip else '다름'}, "
                                        f"Pod IP 와 {'같음' if client == pod_ip else '다름'})")
            line(in_recovery is False, "쓰기 가능한 primary 에 접속 (target_session_attrs=read-write)")
            line(ssl is True, f"TLS 사용 ({ssl_ver or '없음'})")
            sslmode = params.get("sslmode", "prefer(기본값)")
            if "verify-full" in require:
                line(sslmode == "verify-full", f"서버 인증서 검증으로 접속 (sslmode={sslmode}, sslrootcert={params.get('sslrootcert', '-')})")
            else:
                print(f"     [참고] sslmode={sslmode}")

            # 3) 권한: 허용 작업은 성공 후 되돌리고, 금지 작업은 권한 오류(42501)여야 한다
            for name in exp["allow"]:
                try:
                    with conn.transaction(force_rollback=True):
                        conn.execute(SQL[name])
                    line(True, f"허용 {name}: 성공 (되돌림)")
                except psycopg.Error as exc:
                    line(False, f"허용 {name}: 실패 {type(exc).__name__}: {str(exc).splitlines()[0]}")
            for name in exp["deny"]:
                try:
                    with conn.transaction(force_rollback=True):
                        conn.execute(SQL[name])
                    line(False, f"금지 {name}: 실행됨 (권한이 너무 넓음)")
                except errors.InsufficientPrivilege as exc:
                    line(True, f"금지 {name}: 거부 ({str(exc).splitlines()[0]})")
                except psycopg.Error as exc:
                    line(False, f"금지 {name}: 권한 오류가 아닌 다른 오류 {type(exc).__name__}")
    except psycopg.OperationalError as exc:
        line(False, f"DB 접속 실패: {str(exc).splitlines()[-1]}")

    # 3-1) 암호화 없는 접속: hostssl 이면 서버가 "no encryption" 으로 거부한다
    plain = make_conninfo(dsn, sslmode="disable", connect_timeout=5)
    try:
        with psycopg.connect(plain, **kwargs):
            plain_result = "allowed"
    except psycopg.OperationalError as exc:
        kind, why = classify_connect_error(exc)
        plain_result = "rejected_no_encryption" if (kind == "denied" and "no encryption" in str(exc)) else f"other: {why}"
    if "hostssl" in require:
        line(plain_result == "rejected_no_encryption",
             "암호화 없는 접속(sslmode=disable): " + {"allowed": "허용됨 (막혀야 함)",
                                                    "rejected_no_encryption": "서버가 거부 (no encryption)"}.get(plain_result, f"판정 불가 - {plain_result}"))
    else:
        label = {"allowed": "허용됨 (아직 hostssl 아님)", "rejected_no_encryption": "서버가 거부 (no encryption)"}.get(plain_result, plain_result)
        print(f"     [참고] 암호화 없는 접속(sslmode=disable): {label}")

    # 4) 다른 DB 접속은 서버가 "거부"해야 한다 (pg_hba·CONNECT 권한). 통신 실패는 통과로 치지 않는다
    other = make_conninfo(dsn, dbname=exp["other_db"], connect_timeout=5)
    try:
        with psycopg.connect(other, **kwargs):
            line(False, f"다른 DB({exp['other_db']}) 접속: 성공 (막혀야 함)")
    except psycopg.OperationalError as exc:
        kind, why = classify_connect_error(exc)
        if kind == "denied":
            line(True, f"다른 DB({exp['other_db']}) 접속: 서버가 거부 ({why})")
        else:
            line(False, f"다른 DB({exp['other_db']}) 접속: 판정 불가 - 거부가 아닌 통신 실패 ({why})")

    print(f"== 판정 role={a.role}: {'통과' if not problems else f'실패 {len(problems)}건'}")
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
