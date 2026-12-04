#!/usr/bin/env bash
# PostgreSQL primary(db-1) → standby(db-2) 동기 복제 + 앱별 최소 권한 계정 구성
# 사용자 PC에서 실행 (VPN 연결, SSH 키 접속 가능 상태):
#   bash config/db/setup-db.sh <DB1_IP> <DB2_IP> "<WORKER1_IP> <WORKER2_IP> <WORKER3_IP>"
#
# - 비밀번호는 secrets/db.env 에 만들어 두고(저장소 제외 대상) 화면·명령 인자에 남기지 않는다.
# - 로컬 테스트의 trust 인증은 쓰지 않는다. 접속은 scram-sha-256 + 출발지 IP 제한(pg_hba).
# - 동기 복제 설정(synchronous_standby_names)은 standby 복제가 붙은 뒤에 켠다.
#   먼저 켜면 standby가 그 설정을 물려받아 승격 직후 커밋이 멈춘다(로컬 T5·T7에서 확인한 함정).
# - db-2 는 매 실행마다 db-1 에서 새로 복제한다(standby 데이터는 지워진다).
#
# [제한] 초기 구축 전용. 데이터가 쌓였거나 전환(승격)으로 역할이 바뀐 뒤에는 실행하지 않는다.
#        실행하면 primary 재시작, 동기 복제 일시 해제, standby 데이터 삭제가 일어난다.
#        마지막 확인은 출력만 하며 자동으로 실패 판정하지 않는다(다음 단계에서 보완 예정).
#        비밀번호는 저장소에 넣지 않고 로컬 secrets/db.env 와 db-2 의 /var/lib/postgresql/.pgpass(권한 600)에만 둔다.
set -euo pipefail

DB1="${1:?DB1_IP 필요}"; DB2="${2:?DB2_IP 필요}"; WORKERS="${3:?워커 IP 목록 필요}"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SECRETS="$ROOT/secrets/db.env"
PGVER=16
PGDATA="/var/lib/postgresql/$PGVER/main"
PGETC="/etc/postgresql/$PGVER/main"
SSH="ssh -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new"

step() { printf '\n== %s\n' "$*"; }

step "0. 비밀번호 준비 (secrets/db.env)"
mkdir -p "$ROOT/secrets"; chmod 700 "$ROOT/secrets"
if [ ! -f "$SECRETS" ]; then
  umask 077
  {
    echo "REPL_PW=$(openssl rand -hex 24)"
    echo "RECEIVER_PW=$(openssl rand -hex 24)"
    echo "DISPATCHER_PW=$(openssl rand -hex 24)"
    echo "STATUS_PW=$(openssl rand -hex 24)"
    echo "ITEM_PW=$(openssl rand -hex 24)"
  } > "$SECRETS"
  echo "새로 만듦: secrets/db.env (권한 600)"
else
  echo "기존 secrets/db.env 사용"
fi
# shellcheck disable=SC1090
. "$SECRETS"
git -C "$ROOT" check-ignore -q "$SECRETS" && echo "확인: secrets/db.env 는 Git 무시 대상" \
  || { echo "중단: secrets/db.env 가 Git 무시 대상이 아님"; exit 1; }

step "1. 접속 확인"
for h in "$DB1" "$DB2"; do $SSH "ubuntu@$h" "cloud-init status --wait >/dev/null; cat /etc/lootkeeper-role"; done

# pg_hba 블록: 복제는 DB 두 대끼리만, 앱 계정은 워커 노드 IP에서만, 모두 TLS 접속만(hostssl)
# (12/4 변경: 처음부터 hostssl. 이 단계에서는 Ubuntu 기본 인증서로 암호화되고, 시험용 CA 인증서·인증서 검증은
#  다음 단계 config/db/setup-db-tls.sh certs → replication 에서 붙인다. 구축 순서는 README 참고)
HBA="# BEGIN lootkeeper
hostssl replication replicator $DB1/32 scram-sha-256
hostssl replication replicator $DB2/32 scram-sha-256"
for w in $WORKERS; do
  HBA="$HBA
hostssl lootkeeper lk_receiver,lk_dispatcher,lk_status $w/32 scram-sha-256
hostssl gamedb     game_item                          $w/32 scram-sha-256"
done
HBA="$HBA
# END lootkeeper"

configure_host() {  # $1 = host. pg_hba 블록 교체 + 접속 허용 설정 (두 서버 동일: 전환 대비)
  printf '%s\n' "$HBA" | $SSH "ubuntu@$1" "sudo sed -i '/# BEGIN lootkeeper/,/# END lootkeeper/d' $PGETC/pg_hba.conf \
    && sudo tee -a $PGETC/pg_hba.conf >/dev/null"
}

step "2. db-1(primary) 설정: 접속 허용·WAL 보존, pg_hba"
configure_host "$DB1"
$SSH "ubuntu@$DB1" "sudo -u postgres psql -q -v ON_ERROR_STOP=1 \
  -c \"ALTER SYSTEM SET listen_addresses = '*'\" \
  -c \"ALTER SYSTEM SET wal_keep_size = '512MB'\" \
  -c \"ALTER SYSTEM SET synchronous_standby_names = ''\" \
  && sudo systemctl restart postgresql"

step "3. db-1: 계정·DB·스키마·권한"
{
cat <<SQL
\set ON_ERROR_STOP 1
DO \$\$
DECLARE r text;
BEGIN
  FOREACH r IN ARRAY ARRAY['replicator','lk_receiver','lk_dispatcher','lk_status','game_item'] LOOP
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = r) THEN
      EXECUTE format('CREATE ROLE %I LOGIN', r);
    END IF;
  END LOOP;
END \$\$;
ALTER ROLE replicator WITH REPLICATION PASSWORD '$REPL_PW';
ALTER ROLE lk_receiver   PASSWORD '$RECEIVER_PW';
ALTER ROLE lk_dispatcher PASSWORD '$DISPATCHER_PW';
ALTER ROLE lk_status     PASSWORD '$STATUS_PW';
ALTER ROLE game_item     PASSWORD '$ITEM_PW';
SELECT 'CREATE DATABASE lootkeeper' WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'lootkeeper')\gexec
SELECT 'CREATE DATABASE gamedb'     WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'gamedb')\gexec
REVOKE CONNECT ON DATABASE lootkeeper FROM PUBLIC;
REVOKE CONNECT ON DATABASE gamedb FROM PUBLIC;
GRANT CONNECT ON DATABASE lootkeeper TO lk_receiver, lk_dispatcher, lk_status;
GRANT CONNECT ON DATABASE gamedb TO game_item;
\connect lootkeeper
SQL
cat "$ROOT/app/schema/lootkeeper.sql"
cat <<'SQL'
GRANT SELECT, INSERT ON events TO lk_receiver;     -- 접수: 저장과 중복 확인
GRANT SELECT, UPDATE ON events TO lk_dispatcher;   -- 전달: 임대 확보와 결과 기록
GRANT SELECT ON events TO lk_status;               -- 상태 조회: 읽기만
\connect gamedb
SQL
cat "$ROOT/app/schema/gamedb.sql"
cat <<'SQL'
GRANT SELECT, INSERT ON grants TO game_item;
GRANT SELECT, INSERT, UPDATE ON inventory TO game_item;
SQL
} | $SSH "ubuntu@$DB1" "sudo -u postgres psql -q -X"

step "4. db-2(standby): db-1 에서 새로 복제"
configure_host "$DB2"
printf '%s\n' "$DB1:5432:replication:replicator:$REPL_PW" "$DB2:5432:replication:replicator:$REPL_PW" \
  | $SSH "ubuntu@$DB2" "sudo -u postgres tee /var/lib/postgresql/.pgpass >/dev/null && sudo -u postgres chmod 600 /var/lib/postgresql/.pgpass"
$SSH "ubuntu@$DB2" "set -e
  sudo systemctl stop postgresql
  sudo rm -rf $PGDATA
  sudo -u postgres env PGPASSFILE=/var/lib/postgresql/.pgpass pg_basebackup -h $DB1 -U replicator -D $PGDATA -X stream -c fast -w
  sudo -u postgres touch $PGDATA/standby.signal
  echo \"primary_conninfo = 'host=$DB1 port=5432 user=replicator application_name=db2 passfile=/var/lib/postgresql/.pgpass'\" | sudo -u postgres tee -a $PGDATA/postgresql.auto.conf >/dev/null
  sudo systemctl start postgresql"

step "5. 복제 연결 대기"
for i in $(seq 1 30); do
  st=$($SSH "ubuntu@$DB1" "sudo -u postgres psql -Atq -c \"SELECT state FROM pg_stat_replication WHERE application_name='db2'\"" || true)
  [ "$st" = "streaming" ] && { echo "streaming (${i}회 확인)"; break; }
  sleep 2
done
[ "$st" = "streaming" ] || { echo "중단: standby 가 streaming 상태가 아님"; exit 1; }

step "6. db-1: 동기 복제 켜기"
$SSH "ubuntu@$DB1" "sudo -u postgres psql -q -c \"ALTER SYSTEM SET synchronous_standby_names = 'db2'\" -c 'SELECT pg_reload_conf()' >/dev/null"
sleep 2

step "7. 확인"
echo "[db-1] 복제 상태 (sync 이어야 함)"
$SSH "ubuntu@$DB1" "sudo -u postgres psql -c \"SELECT application_name, state, sync_state FROM pg_stat_replication\""
echo "[db-2] standby 여부 (t 이어야 함) 와 복제된 테이블"
$SSH "ubuntu@$DB2" "sudo -u postgres psql -Atc 'SELECT pg_is_in_recovery()'; sudo -u postgres psql -d lootkeeper -Atc '\\dt'; sudo -u postgres psql -d gamedb -Atc '\\dt'"
echo "[접근 제한] 허용되지 않은 곳(db-2)에서 앱 계정으로 db-1 접속 → 거부되어야 함"
$SSH "ubuntu@$DB2" "psql 'host=$DB1 user=lk_status dbname=lootkeeper connect_timeout=5' -w -c 'select 1' 2>&1 | head -1" || true
echo
echo "완료. 비밀번호는 저장소 밖(로컬 secrets/db.env, db-2 .pgpass)에만 있고 화면에 출력하지 않음."
