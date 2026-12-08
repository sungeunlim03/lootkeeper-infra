#!/usr/bin/env bash
# config/db/failover.sh 로컬 시험 (root, Ubuntu postgresql-16 + postgresql-common, Linux)
#   bash tests/local/test_failover.sh
# 한 기계에 클러스터 두 개: db-1 = 16/main(127.0.0.2:5432), db-2 = 16/standby(127.0.0.3:5433, 동기 standby 'db2')
# 클라우드와 같은 조건(시험용 CA 서버 인증서, 복제 TLS verify-full, 우리 규칙 hostssl)은 setup-db-tls.sh 세 단계를 실제로 실행해 만든다.
# tests/local/failover_fake/ 의 가짜 ssh·sudo·systemctl 이 호스트 IP 를 각 클러스터로 보낸다. 실제 failover.sh 를 그대로 실행한다.
# 경우: 차단 전 승격 거부, 차단·되살림(승격 전), 차단 → 승격 → 승격 뒤 되살림 거부, 재합류(새로 복제·TLS·sync), 대기 남으면 계획 전환 거부,
#       계획 전환(체크포인트 위치 확인) → 재합류로 원래 역할 복귀, 단계마다 쓴 표식 행이 끝에 두 서버 모두에 있음
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
W=$(mktemp -d /tmp/lk-fo-XXXX); mkdir -p "$W/config/db" "$W/config/tls" "$W/secrets"
cp "$ROOT/config/db/setup-db-tls.sh" "$ROOT/config/db/failover.sh" "$W/config/db/"; cp "$ROOT/config/tls/make-certs.sh" "$W/config/tls/"
cd "$W" && git init -q && printf 'secrets/\n' > .gitignore
bash config/tls/make-certs.sh 127.0.0.1 127.0.0.2 127.0.0.3 >/dev/null
export PATH="$ROOT/tests/local/failover_fake:$PATH" LK_PORT_MAP="127.0.0.3=5433"
rm -rf /tmp/lk-fo-units
OUT="$ROOT/tests/local/results/$(date +%Y%m%d-%H%M%S)-failover"; mkdir -p "$OUT"
q1() { runuser -u postgres -- psql -X -Atq -h /var/run/postgresql -p 5432 -d "${2:-postgres}" -c "$1" 2>/dev/null; }
q2() { runuser -u postgres -- psql -X -Atq -h /var/run/postgresql -p 5433 -d "${2:-postgres}" -c "$1" 2>/dev/null; }

setup_clusters() {
  pg_dropcluster 16 standby --stop >/dev/null 2>&1; pg_ctlcluster 16 main stop >/dev/null 2>&1
  pg_dropcluster 16 main --stop >/dev/null 2>&1; pg_createcluster 16 main -p 5432 >/dev/null
  printf "listen_addresses = '127.0.0.1,127.0.0.2'\nwal_level = replica\n" > /etc/postgresql/16/main/conf.d/lab.conf
  sed -i 's|^\(host *replication *all *127.0.0.1/32.*\)$|# \1|' /etc/postgresql/16/main/pg_hba.conf
  printf '%s\n' "# BEGIN lootkeeper" "host replication replicator 127.0.0.2/32 scram-sha-256" "host replication replicator 127.0.0.3/32 scram-sha-256" \
    "host replication replicator 127.0.0.1/32 scram-sha-256" "# END lootkeeper" >> /etc/postgresql/16/main/pg_hba.conf
  pg_ctlcluster 16 main start
  PW=$(openssl rand -hex 16); printf 'REPL_PW=%s\n' "$PW" > secrets/db.env
  runuser -u postgres -- psql -X -q -c "CREATE ROLE replicator WITH LOGIN REPLICATION PASSWORD '$PW'"
  q1 "CREATE TABLE IF NOT EXISTS lk_sync_probe (at timestamptz NOT NULL DEFAULT now())" >/dev/null
  q1 "CREATE TABLE marks (step text)" >/dev/null
  q1 "CREATE DATABASE lootkeeper" >/dev/null; q1 "CREATE TABLE events (event_id text primary key, status text)" lootkeeper >/dev/null
  pg_createcluster 16 standby -p 5433 >/dev/null; pg_ctlcluster 16 standby stop >/dev/null 2>&1; rm -rf /var/lib/postgresql/16/standby/*
  printf '127.0.0.2:5432:replication:replicator:%s\n' "$PW" > /var/lib/postgresql/.pgpass; chown postgres /var/lib/postgresql/.pgpass; chmod 600 /var/lib/postgresql/.pgpass
  runuser -u postgres -- pg_basebackup -h 127.0.0.2 -p 5432 -U replicator -D /var/lib/postgresql/16/standby -X stream -c fast -w
  runuser -u postgres -- touch /var/lib/postgresql/16/standby/standby.signal
  echo "primary_conninfo = 'host=127.0.0.2 port=5432 user=replicator application_name=db2 passfile=/var/lib/postgresql/.pgpass'" >> /var/lib/postgresql/16/standby/postgresql.auto.conf
  echo "listen_addresses = '127.0.0.3'" > /etc/postgresql/16/standby/conf.d/lab.conf
  cp /etc/postgresql/16/main/pg_hba.conf /etc/postgresql/16/standby/pg_hba.conf
  pg_ctlcluster 16 standby start; sleep 2
  q1 "ALTER SYSTEM SET synchronous_standby_names = 'db2'" >/dev/null; q1 "SELECT pg_reload_conf()" >/dev/null; sleep 1
  for st in certs replication enforce; do bash config/db/setup-db-tls.sh $st 127.0.0.2 127.0.0.3 --apply > "$OUT/setup_tls_$st.txt" 2>&1 || { echo "준비 실패: setup-db-tls $st"; exit 1; }; done
  rm -f /var/lib/postgresql/.pgpass   # db-1 쪽 .pgpass 가 없는 클라우드와 같게 (prepare 가 설치)
}
fo() { timeout 240 bash config/db/failover.sh "$1" 127.0.0.2 127.0.0.3 --apply > "$OUT/$2.txt" 2>&1; echo $?; }
pass=0; fail=0; rows=()
check() { if [ "$2" = 1 ]; then pass=$((pass+1)); r=통과; else fail=$((fail+1)); r=실패; fi; rows+=("| $1 | $r | $3 |"); echo "$r $1: $3"; }
ok() { if [ "$@" ]; then echo 1; else echo 0; fi; }   # ok "$값" = 기대  처럼 test 식 전체를 넘긴다
mark() { $1 "INSERT INTO marks VALUES ('$2')" >/dev/null; }

echo "== 준비: TLS 동기 복제"; setup_clusters
check "준비 상태" $(ok "$(q1 "SELECT s.ssl||'/'||r.sync_state FROM pg_stat_replication r JOIN pg_stat_ssl s USING (pid) WHERE application_name='db2'")" = "true/sync") "db2 TLS sync"
mark q1 before

rc=$(fo prepare P); check "P prepare: .pgpass·두 방향 복제 접속" $( [ "$rc" = 0 ] && grep -q '\[OK\] db-1 → db-2' "$OUT/P.txt" && grep -q '\[OK\] db-2 → db-1' "$OUT/P.txt" && echo 1 || echo 0) "종료 $rc"

rc=$(fo promote-db2 A1); check "A1 차단 전 승격 거부" $( [ "$rc" = 1 ] && [ "$(q2 'SELECT pg_is_in_recovery()')" = t ] && [ "$(q1 'SELECT pg_is_in_recovery()')" = f ] && echo 1 || echo 0) "종료 $rc, db-2 recovery=$(q2 'SELECT pg_is_in_recovery()')"

rc=$(fo fence-db1 A2); check "A2 db-1 차단" $( [ "$rc" = 0 ] && [ "$(pg_lsclusters -h | awk '$2=="main"{print $4}')" = down ] && grep -q disabled /etc/postgresql/16/main/start.conf && echo 1 || echo 0) "종료 $rc, $(grep -o 'T_FENCED' "$OUT/A2.txt")"
pg_ctlcluster 16 main start >/dev/null 2>&1; r1=$?; systemctl start postgresql@16-main >/dev/null 2>&1; r2=$?
check "A3 차단된 db-1 은 pg_ctlcluster·systemctl 로도 시작 안 됨" $( [ "$r1" != 0 ] && [ "$r2" != 0 ] && [ "$(pg_lsclusters -h | awk '$2=="main"{print $4}')" = down ] && echo 1 || echo 0) "pg_ctlcluster $r1, systemctl $r2"

rc=$(fo unfence-db1 A4); check "A4 승격 전에는 되살림 허용" $( [ "$rc" = 0 ] && [ "$(q1 'SELECT pg_is_in_recovery()')" = f ] && echo 1 || echo 0) "종료 $rc"
sleep 2; mark q1 after_unfence
rc=$(fo fence-db1 A5); check "A5 다시 차단" $(ok "$rc" = 0) "종료 $rc"

rc=$(fo promote-db2 B1); check "B1 db-2 승격·동기 상대 비움·쓰기" $( [ "$rc" = 0 ] && [ "$(q2 'SELECT pg_is_in_recovery()')" = f ] && [ -z "$(q2 'SHOW synchronous_standby_names')" ] && grep -q 'T_WRITE_OK' "$OUT/B1.txt" && echo 1 || echo 0) "종료 $rc"
check "B2 승격된 db-2 에 차단 전 표식 2행" $(ok "$(q2 "SELECT count(*) FROM marks")" = 2) "$(q2 "SELECT string_agg(step, ',') FROM marks")"
mark q2 after_promote

rc=$(fo unfence-db1 B3); check "B3 승격 뒤 옛 primary 되살림 거부" $( [ "$rc" = 1 ] && [ "$(pg_lsclusters -h | awk '$2=="main"{print $4}')" = down ] && echo 1 || echo 0) "종료 $rc"

rc=$(fo rejoin-db1 C1); check "C1 db-1 재합류 (새로 복제, TLS streaming, sync, 쓰기)" $( [ "$rc" = 0 ] && [ "$(q1 'SELECT pg_is_in_recovery()')" = t ] && [ "$(q2 "SELECT s.ssl||'/'||r.sync_state FROM pg_stat_replication r JOIN pg_stat_ssl s USING (pid) WHERE application_name='db1'")" = true/sync ] && [ "$(q2 'SHOW synchronous_standby_names')" = db1 ] && echo 1 || echo 0) "종료 $rc, $(q2 "SELECT application_name||'/'||sync_state FROM pg_stat_replication")"
check "C2 옛 데이터 폴더 보관" $(ok "$(ls -d /var/lib/postgresql/16/main.before-rejoin-* 2>/dev/null | wc -l)" -ge 1) "$(ls -d /var/lib/postgresql/16/main.before-rejoin-* 2>/dev/null | wc -l)개"
check "C3 db-1 primary_conninfo = db-2, application_name db1, verify-full" $( q1 "SHOW primary_conninfo" | grep -q 'host=127.0.0.3' && q1 "SHOW primary_conninfo" | grep -q 'application_name=db1' && q1 "SHOW primary_conninfo" | grep -q 'sslmode=verify-full' && echo 1 || echo 0) "$(q1 "SHOW primary_conninfo" | sed -E 's/passfile=[^ ]*//')"
mark q2 after_rejoin; sleep 1
check "C4 재합류 뒤 db-2 의 새 행이 db-1 에 복제" $(ok "$(q1 "SELECT count(*) FROM marks")" = 4) "$(q1 "SELECT string_agg(step, ',') FROM marks")"

q2 "INSERT INTO events VALUES ('e1','pending')" lootkeeper >/dev/null
rc=$(fo switchover-to-db1 D1); check "D1 대기 남으면 계획 전환 거부 (아무것도 멈추지 않음)" $( [ "$rc" = 1 ] && [ "$(q2 'SELECT pg_is_in_recovery()')" = f ] && [ "$(q1 'SELECT pg_is_in_recovery()')" = t ] && echo 1 || echo 0) "종료 $rc"
q2 "UPDATE events SET status='delivered'" lootkeeper >/dev/null; mark q2 before_switchover

rc=$(fo switchover-to-db1 D2); check "D2 계획 전환: 체크포인트 위치 확인 뒤 db-1 승격" $( [ "$rc" = 0 ] && grep -q '재생 위치' "$OUT/D2.txt" && [ "$(q1 'SELECT pg_is_in_recovery()')" = f ] && [ "$(pg_lsclusters -h | awk '$2=="standby"{print $4}')" = down ] && echo 1 || echo 0) "종료 $rc, $(grep -o '마지막 체크포인트 위치 [0-9A-F/]*' "$OUT/D2.txt")"
check "D3 계획 전환 뒤 db-1 에 표식 5행 (잃은 것 없음)" $(ok "$(q1 "SELECT count(*) FROM marks")" = 5) "$(q1 "SELECT string_agg(step, ',') FROM marks")"

rc=$(fo rejoin-db2 E1); check "E1 db-2 재합류 → 원래 역할 (db-1 primary, db2 TLS sync)" $( [ "$rc" = 0 ] && [ "$(q1 "SELECT s.ssl||'/'||r.sync_state FROM pg_stat_replication r JOIN pg_stat_ssl s USING (pid) WHERE application_name='db2'")" = true/sync ] && [ "$(q1 'SHOW synchronous_standby_names')" = db2 ] && [ "$(q2 'SELECT pg_is_in_recovery()')" = t ] && echo 1 || echo 0) "종료 $rc"
mark q1 final; sleep 1
check "E2 끝: 두 서버 모두 표식 6행" $( [ "$(q1 "SELECT count(*) FROM marks")" = 6 ] && [ "$(q2 "SELECT count(*) FROM marks")" = 6 ] && echo 1 || echo 0) "db-1 $(q1 "SELECT count(*) FROM marks"), db-2 $(q2 "SELECT count(*) FROM marks")"
rc=$(timeout 60 bash config/db/setup-db-tls.sh status 127.0.0.2 127.0.0.3 > "$OUT/E3_tls_status.txt" 2>&1; echo $?)
check "E3 원래 역할에서 DB TLS status 동작" $( [ "$rc" = 0 ] && grep -q 'verify-full' "$OUT/E3_tls_status.txt" && grep -q '|sync' "$OUT/E3_tls_status.txt" && echo 1 || echo 0) "종료 $rc"

{ echo "# DB 전환·재합류 스크립트 로컬 시험 (PostgreSQL 16 두 클러스터, TLS verify-full 동기 복제, 실제 스크립트 + 가짜 ssh·systemctl)"; echo
  echo "| 경우 | 결과 | 내용 |"; echo "|---|---|---|"; printf '%s\n' "${rows[@]}"; echo
  echo "각 단계 출력: 같은 폴더의 *.txt"; } > "$OUT/report.md"
sed -i -E 's/[0-9a-f]{32,}/<HEX>/g' "$OUT"/*.txt
rm -rf "$W"
echo; echo "결과: $pass/$((pass+fail)) 통과 → ${OUT#$ROOT/}"
[ $fail = 0 ]
