#!/usr/bin/env bash
# config/db/setup-db-tls.sh 로컬 시험 (root, Ubuntu postgresql-16 + postgresql-common 필요)
#   bash tests/local/test_db_tls.sh
# 한 기계에 클러스터 두 개를 만든다: db-1 역할 16/main(127.0.0.2:5432), db-2 역할 16/standby(127.0.0.3:5433, 동기 복제 standby)
# tests/local/dbtls_fake/ 의 가짜 ssh·sudo·systemctl 이 호스트 IP 를 각 클러스터로 보낸다. 실제 스크립트를 그대로 실행한다.
# 클라우드와 같은 조건을 위해 Ubuntu 기본 pg_hba 의 루프백 복제 규칙은 주석 처리한다 (클라우드에서 db-2 는 자기 IP 로 접속)
# 경우: N 정상 순서(certs → replication → enforce), I 처음부터 hostssl 인 새 환경에서 enforce 재실행,
#       F-a 키 불일치(reload 는 성공하지만 무시됨), F-b 복제에 엉뚱한 CA, F-c pg_hba 오류 줄
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
W=$(mktemp -d /tmp/lk-dbtls-XXXX); mkdir -p "$W/config/db" "$W/config/tls"
cp "$ROOT/config/db/setup-db-tls.sh" "$W/config/db/"; cp "$ROOT/config/tls/make-certs.sh" "$W/config/tls/"
cd "$W" && git init -q && printf 'secrets/\n' > .gitignore
bash config/tls/make-certs.sh 127.0.0.1 127.0.0.2 127.0.0.3 >/dev/null
export PATH="$ROOT/tests/local/dbtls_fake:$PATH"
OUT="$ROOT/tests/local/results/$(date +%Y%m%d-%H%M%S)-dbtls"; mkdir -p "$OUT"
q1() { runuser -u postgres -- psql -X -Atq -c "$1"; }
q2() { runuser -u postgres -- psql -X -Atq -p 5433 -c "$1"; }
fp() { openssl s_client -starttls postgres -connect "$1" </dev/null 2>/dev/null | openssl x509 -noout -fingerprint -sha256 | cut -d= -f2 | cut -c1-17; }

setup_clusters() {
  pg_dropcluster 16 standby --stop >/dev/null 2>&1; pg_ctlcluster 16 main stop >/dev/null 2>&1
  for c in main; do rm -rf /etc/postgresql/16/$c/tls /etc/postgresql/16/$c/conf.d/lootkeeper-tls.conf; done
  printf "listen_addresses = '127.0.0.1,127.0.0.2'\nwal_level = replica\n" > /etc/postgresql/16/main/conf.d/lab.conf
  sed -i '/# BEGIN lootkeeper/,/# END lootkeeper/d; s|^\(host *replication *all *127.0.0.1/32.*\)$|# \1|' /etc/postgresql/16/main/pg_hba.conf
  printf '%s\n' "# BEGIN lootkeeper" "$1 replication replicator 127.0.0.2/32 scram-sha-256" "$1 replication replicator 127.0.0.3/32 scram-sha-256" \
    "$1 replication replicator 127.0.0.1/32 scram-sha-256" "$1 lootkeeper lk_receiver 127.0.0.4/32 scram-sha-256" "# END lootkeeper" >> /etc/postgresql/16/main/pg_hba.conf
  pg_ctlcluster 16 main start
  PW=$(openssl rand -hex 16)
  # standby 를 지운 뒤에는 동기 복제 설정부터 끈다. 그대로 두면 다음 쓰기(DROP ROLE 등)가 오지 않을 standby 를 영원히 기다린다
  q1 "ALTER SYSTEM RESET synchronous_standby_names" >/dev/null; q1 "SELECT pg_reload_conf()" >/dev/null; sleep 1
  q1 "DROP ROLE IF EXISTS replicator" >/dev/null 2>&1
  runuser -u postgres -- psql -X -q -c "CREATE ROLE replicator WITH LOGIN REPLICATION PASSWORD '$PW'"
  pg_createcluster 16 standby -p 5433 >/dev/null; pg_ctlcluster 16 standby stop >/dev/null 2>&1; rm -rf /var/lib/postgresql/16/standby/*
  printf '127.0.0.2:5432:replication:replicator:%s\n' "$PW" > /var/lib/postgresql/.pgpass; chown postgres /var/lib/postgresql/.pgpass; chmod 600 /var/lib/postgresql/.pgpass
  runuser -u postgres -- pg_basebackup -h 127.0.0.2 -p 5432 -U replicator -D /var/lib/postgresql/16/standby -X stream -c fast -w
  runuser -u postgres -- touch /var/lib/postgresql/16/standby/standby.signal
  echo "primary_conninfo = 'host=127.0.0.2 port=5432 user=replicator application_name=db2 passfile=/var/lib/postgresql/.pgpass'" >> /var/lib/postgresql/16/standby/postgresql.auto.conf
  echo "listen_addresses = '127.0.0.3'" > /etc/postgresql/16/standby/conf.d/lab.conf
  cp /etc/postgresql/16/main/pg_hba.conf /etc/postgresql/16/standby/pg_hba.conf
  pg_ctlcluster 16 standby start; sleep 2
  q1 "ALTER SYSTEM SET synchronous_standby_names = 'db2'" >/dev/null; q1 "SELECT pg_reload_conf()" >/dev/null; sleep 1
  echo "  준비: 복제 $(q1 "SELECT state||'/'||sync_state FROM pg_stat_replication"), standby recovery=$(q2 'SELECT pg_is_in_recovery()'), 규칙 형태 $1"
}
run() { timeout 200 bash config/db/setup-db-tls.sh "$1" 127.0.0.2 127.0.0.3 --apply > "$OUT/$2.txt" 2>&1; echo $?; }
pass=0; fail=0; rows=()
check() { if [ "$2" = 1 ]; then pass=$((pass+1)); r=통과; else fail=$((fail+1)); r=실패; fi; rows+=("| $1 | $r | $3 |"); echo "$r $1: $3"; }

echo "== N 정상 순서 (클라우드 현재 상태: host 규칙, Ubuntu 기본 인증서)"; setup_clusters host
for st in certs replication enforce; do rc=$(run $st N_$st); check "N $st" $([ "$rc" = 0 ] && echo 1 || echo 0) "종료 $rc, $(grep '^판정' "$OUT/N_$st.txt")"; done
check "N 결과: 복제 verify-full·TLS·sync" $([ "$(q2 "SELECT conninfo FROM pg_stat_wal_receiver" | grep -o 'sslmode=verify-full')" = sslmode=verify-full ] && [ "$(q1 "SELECT s.ssl||'/'||r.sync_state FROM pg_stat_replication r JOIN pg_stat_ssl s USING (pid)")" = "true/sync" ] && echo 1 || echo 0) "$(q1 "SELECT s.ssl||'/'||s.version||'/'||r.sync_state FROM pg_stat_replication r JOIN pg_stat_ssl s USING (pid)")"
check "N 결과: 평문 거부(대조군은 비밀번호 단계)" $(grep -q '적용 전 평문.*no password supplied' "$OUT/N_enforce.txt" && grep -q '적용 후:.*no encryption' "$OUT/N_enforce.txt" && echo 1 || echo 0) "$(grep -o 'no encryption' "$OUT/N_enforce.txt" | head -1)"

echo "== I 처음부터 hostssl 인 새 환경 (setup-db.sh 12/4 판)"; setup_clusters hostssl
for st in certs replication enforce; do rc=$(run $st I_$st); check "I $st" $([ "$rc" = 0 ] && echo 1 || echo 0) "종료 $rc, $(grep '^판정' "$OUT/I_$st.txt")"; done
check "I enforce 바꾼 줄 0" $(grep -q '바꾼 줄 0 개' "$OUT/I_enforce.txt" && echo 1 || echo 0) "$(grep -m1 -o '바꾼 줄 [0-9]* 개' "$OUT/I_enforce.txt")"

echo "== F-a 인증서 키 불일치"; setup_clusters host
cp secrets/tls/db-1.key /tmp/db1.key.good; openssl ecparam -name prime256v1 -genkey -noout -out secrets/tls/db-1.key 2>/dev/null
b=$(fp 127.0.0.2:5432); rc=$(run certs Fa); a=$(fp 127.0.0.2:5432); cp /tmp/db1.key.good secrets/tls/db-1.key
check "F-a 실패로 판정, db-1 옛 인증서 유지" $([ "$rc" = 1 ] && [ "$a" = "$b" ] && grep -q '↩ 보관본' "$OUT/Fa.txt" && echo 1 || echo 0) "종료 $rc, db-1 지문 전 $b / 후 $a"

echo "== F-b 복제에 엉뚱한 CA"; setup_clusters host; run certs Fb_certs >/dev/null
openssl ecparam -name prime256v1 -genkey -noout -out /tmp/o.key 2>/dev/null; openssl req -x509 -new -key /tmp/o.key -subj /CN=Other -days 2 -out /tmp/o.crt 2>/dev/null
install -o postgres -m 644 /tmp/o.crt /etc/postgresql/16/standby/tls/ca.crt
rc=$(run replication Fb); sleep 2
check "F-b 실패로 판정, 이전 접속 설정으로 복구" $([ "$rc" = 1 ] && [ -z "$(q2 'SHOW primary_conninfo' | grep -o sslmode=verify-full)" ] && [ "$(q1 "SELECT sync_state FROM pg_stat_replication")" = sync ] && [ "$(q1 "SELECT count(*) FROM pg_stat_activity WHERE wait_event='SyncRep'")" = 0 ] && echo 1 || echo 0) "종료 $rc, $(grep -o '2초 넘게 멈춘 커밋 [0-9]*회' "$OUT/Fb.txt" | head -1), 복구 후 $(q1 "SELECT sync_state FROM pg_stat_replication")"

echo "== F-c pg_hba 오류 줄"; setup_clusters host
for c in main standby; do sed -i 's|^# END lootkeeper$|host lootkeeper lk_x 999.0.0.1/32 scram-sha-256\n# END lootkeeper|' /etc/postgresql/16/$c/pg_hba.conf; done
h=$(sha256sum /etc/postgresql/16/standby/pg_hba.conf | cut -c1-12); rc=$(run enforce Fc)
check "F-c 실패로 판정, db-2 pg_hba 그대로, db-1 은 손대지 않음" $([ "$rc" = 1 ] && [ "$(sha256sum /etc/postgresql/16/standby/pg_hba.conf | cut -c1-12)" = "$h" ] && [ "$(grep -c '^hostssl' /etc/postgresql/16/main/pg_hba.conf)" = 0 ] && echo 1 || echo 0) "종료 $rc"

{ echo "# DB TLS 스크립트 로컬 시험 (PostgreSQL 16 primary + 동기 standby, 실제 스크립트 + 가짜 ssh)"; echo
  echo "| 경우 | 결과 | 내용 |"; echo "|---|---|---|"; printf '%s\n' "${rows[@]}"; echo
  echo "각 단계 출력: 같은 폴더의 *.txt"; } > "$OUT/report.md"
sed -i -E 's/[0-9a-f]{32,}/<HEX>/g' "$OUT"/*.txt
rm -rf "$W"
echo; echo "결과: $pass/$((pass+fail)) 통과 → ${OUT#$ROOT/}"
[ $fail = 0 ]
