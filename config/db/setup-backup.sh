#!/usr/bin/env bash
# 복원 시험용 연속 백업: db-2 가 db-1 의 WAL 을 이어받고(pg_receivewal), 기준 백업(pg_basebackup)을 떠 둔다
#
#   bash config/db/setup-backup.sh <단계> <DB1_IP> <DB2_IP>            ← 바꿀 내용만 보여 줌 (plan)
#   bash config/db/setup-backup.sh <단계> <DB1_IP> <DB2_IP> --apply    ← 적용 + 자동 판정
#   bash config/db/setup-backup.sh status <DB1_IP> <DB2_IP>            ← 읽기 전용 상태 확인
#
# 단계 (이 순서로)
#   install  db-1: 복제 슬롯 lk_backup 생성, max_slot_wal_keep_size=2GB (reload, 재시작 없음, 바꾸기 전 auto.conf 보관)
#            db-2: /var/backups/lootkeeper-pg/{wal,base} 와 systemd 서비스 lk-backup-receiver (pg_receivewal --synchronous)
#            판정: 수신기가 db-1 에서 streaming·async 로 보임, 슬롯 active, 기존 동기 standby db2 는 계속 sync,
#                  WAL 을 일부러 한 개 닫아 보관 폴더에 완성 파일이 생김. 하나라도 아니면 되돌리고 종료 코드 1
#   base     db-2 에서 db-1 로 pg_basebackup -X stream (WAL 포함, 자체 완결) → pg_verifybackup
#            → 기준 백업 끝까지 WAL 이 이어지는지(backup_check.py)
#   freeze   수신기를 멈추고 멈췄는지(서비스·프로세스·db-1 연결)만 확인. 이미 멈춰 있으면 거부
#   seal     수신기가 멈춰 있어야 함(active 면 거부). 8초 뒤에도 멈춘 채인지 확인 → 파일 목록·해시(manifest) 기록 → WAL 연속성 확인
#            (운영 DB 장애가 아니라 "받는 쪽을 멈춘 시험"이다. 시각을 재는 시험기는 freeze 를 거치지 않고 직접 수신기를 멈춘 뒤 seal 만 부른다.
#             슬롯은 남아 db-1 에 WAL 이 쌓이므로 시험 뒤 remove)
#   remove   서비스·슬롯·설정을 되돌림 (백업 파일은 남김)
#   purge    백업 파일 삭제 (remove 뒤에만)
#   status   읽기 전용
# 공통: 적용 전 역할 확인(db-1 primary, db-2 standby, db2 sync). 전환(승격) 뒤에는 이 스크립트를 쓰지 않는다 (슬롯은 db-1 에만 있음).
#       백업 파일에는 실제 데이터와 역할 비밀번호 해시가 들어 있다. 저장소·증빙에 넣지 않는다 (db-2 의 700 폴더에만 둠).
#       비밀번호는 쓰지 않는다 (db-2 의 postgres 사용자 .pgpass 를 그대로 사용, 화면·명령 인자에 나오지 않음).
# [확인 범위] 12/8 클라우드: install·base·seal·remove·purge 적용 통과, TLS verify-full 로 pg_receivewal·pg_basebackup 동작,
#       수신기 정지 상태에서 base·freeze 거부. .partial 은 16MiB 그대로이며 완성 이름으로 바꿔 복구에 쓴다(로컬 PostgreSQL 16 시험).
#       확인하지 못한 것: freeze 의 정지 경로(시험기는 수신기를 직접 멈춤), 수신기 동작 중 seal 거부, max_slot_wal_keep_size 상한에 닿았을 때의 동작
set -euo pipefail

STAGE="${1:?단계 필요: install | base | freeze | seal | remove | purge | status}"; DB1="${2:?DB1_IP 필요}"; DB2="${3:?DB2_IP 필요}"; MODE="${4:-plan}"
[ "$MODE" = "plan" ] || [ "$MODE" = "--apply" ] || { echo "네 번째 인자는 없거나 --apply"; exit 1; }
HERE="$(cd "$(dirname "$0")" && pwd)"
PGVER=16
PGBIN="/usr/lib/postgresql/${PGVER}/bin"
PGETC="/etc/postgresql/${PGVER}/main"
PGDATA="/var/lib/postgresql/${PGVER}/main"
BK=/var/backups/lootkeeper-pg
SLOT=lk_backup
APP=lk_backup
UNIT=lk-backup-receiver.service
KEEP_SIZE=2GB
MIN_FREE_MB=4096
O=(-o BatchMode=yes -o ConnectTimeout=10 -o LogLevel=ERROR)
vm() { ssh "${O[@]}" "ubuntu@$1" "${@:2}"; }
vmn() { ssh -n "${O[@]}" "ubuntu@$1" "${@:2}"; }
q() { vmn "$1" "sudo -u postgres psql -X -Atq -d postgres -c \"$2\""; }
step() { printf '\n== %s\n' "$*"; }
die() { echo "중단: $*"; exit 1; }

wait_for() {  # $1 = 제한 시간(초), 나머지 = 통과하면 0 을 돌려주는 명령
  local limit="$1" t0="$SECONDS"
  shift
  while [ $((SECONDS - t0)) -lt "$limit" ]; do
    if "$@"; then return 0; fi
    sleep 1
  done
  return 1
}

role_check() {
  local r1 r2 sync
  r1=$(q "$DB1" "SELECT pg_is_in_recovery()"); r2=$(q "$DB2" "SELECT pg_is_in_recovery()")
  sync=$(q "$DB1" "SELECT sync_state FROM pg_stat_replication WHERE application_name = 'db2'")
  echo "db-1 recovery=${r1} (f), db-2 recovery=${r2} (t), 복제=${sync} (sync)"
  [ "$r1" = f ] && [ "$r2" = t ] && [ "$sync" = sync ] || die "역할·복제 상태가 예상과 다름 (전환 뒤에는 백업을 다시 구성해야 함)"
}

free_mb() { vmn "$1" "df -BM --output=avail / | tail -1 | tr -dc 0-9"; }
slot_count() { q "$DB1" "SELECT count(*) FROM pg_replication_slots WHERE slot_name = '${SLOT}'"; }
unit_exists() { vmn "$DB2" "test -e /etc/systemd/system/${UNIT} && echo yes || echo no"; }
keep_source() { q "$DB1" "SELECT source FROM pg_settings WHERE name = 'max_slot_wal_keep_size'"; }
db2_sync() { q "$DB1" "SELECT sync_state FROM pg_stat_replication WHERE application_name = 'db2'"; }

unit_state() {  # systemctl is-active 의 출력. inactive 는 정상 답이므로 종료 코드 3 은 허용하고, ssh 실패(255)만 중단
  local o rc
  o=$(vmn "$DB2" "systemctl is-active ${UNIT}" 2>/dev/null) && rc=0 || rc=$?
  [ "$rc" -ne 255 ] || die "db-2 에 ssh 접속 실패"
  echo "${o:-없음}"
}

c_streaming() { [ "$(q "$DB1" "SELECT state || '|' || sync_state FROM pg_stat_replication WHERE application_name = '${APP}'")" = "streaming|async" ]; }
c_keep_set() { [ "$(q "$DB1" "SHOW max_slot_wal_keep_size")" = "$KEEP_SIZE" ]; }
c_slot_inactive() { [ "$(q "$DB1" "SELECT count(*) FROM pg_replication_slots WHERE slot_name = '${SLOT}' AND active")" = 0 ]; }
c_slot_active() { [ "$(q "$DB1" "SELECT count(*) FROM pg_replication_slots WHERE slot_name = '${SLOT}' AND active")" = 1 ]; }
c_receiver_gone() { [ "$(q "$DB1" "SELECT count(*) FROM pg_stat_replication WHERE application_name = '${APP}'")" = 0 ]; }
c_wal_closed() { [ "$(vmn "$DB2" "sudo ls ${BK}/wal | grep -c -E '^[0-9A-F]{24}\$'")" -ge 1 ]; }

# ---------- 원격에서 실행할 내용 (함수로 정의하고 ssh 표준 입력으로 보낸다. 인자는 bash -s -- 뒤에 위치 인자로) ----------
r_conf_backup() {  # $1 = 보관할 파일. 보관 폴더 이름을 출력
  cat <<'SH'
B=$(mktemp -d "/var/backups/lootkeeper-pgbackup-conf-$(date +%Y%m%d-%H%M%S)-XXXX") || exit 1
cp -a "$1" "$B/" || exit 1
echo "$B"
SH
}

r_dirs() {  # $1 = 백업 폴더
  cat <<'SH'
install -d -o postgres -g postgres -m 700 "$1" "$1/wal" "$1/base" || exit 1
SH
}

unit_text() {
  cat <<EOF
[Unit]
Description=LootKeeper WAL 수신 (pg_receivewal, 복원 시험용 백업)
After=network-online.target
Wants=network-online.target

[Service]
User=postgres
ExecStart=${PGBIN}/pg_receivewal -d "host=${DB1} port=5432 user=replicator application_name=${APP} sslmode=verify-full sslrootcert=${PGETC}/tls/ca.crt passfile=/var/lib/postgresql/.pgpass" -D ${BK}/wal --slot=${SLOT} --synchronous
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
}

r_base() {  # $1=백업 폴더 $2=PG bin $3=PG etc $4=DB1. 결과는 BASE_* 줄로 출력 (소요 시간은 db-2 시계 한 대 안의 차이)
  cat <<'SH'
set -u
STAMP=$(date +%Y%m%d-%H%M%S)
D="$1/base/$STAMP"
T0=$(date +%s)
if ! sudo -u postgres env PGPASSFILE=/var/lib/postgresql/.pgpass PGSSLMODE=verify-full PGSSLROOTCERT="$3/tls/ca.crt" \
  "$2/pg_basebackup" -h "$4" -p 5432 -U replicator -D "$D" -X stream -c fast -w --manifest-checksums=sha256 -l "lk-base-$STAMP"; then
  echo "BASE_FAIL pg_basebackup"; exit 1
fi
T1=$(date +%s)
if ! sudo -u postgres "$2/pg_verifybackup" "$D"; then
  mv "$D" "$1/base/failed-$STAMP"; echo "BASE_FAIL pg_verifybackup (폴더 이름 앞에 failed- 를 붙임)"; exit 1
fi
echo "BASE_DIR $D"
echo "BASE_SECONDS $((T1 - T0))"
echo "BASE_MB $(du -sm "$D" | cut -f1)"
SH
}

r_manifest() {  # $1=백업 폴더 $2=기준 백업 폴더 이름
  cat <<'SH'
set -eu -o pipefail
STAMP=$(date +%Y%m%d-%H%M%S)
M="$1/freeze-$STAMP.sha256"
( cd "$1" && find "base/$2" wal -type f | sort | xargs -d '\n' sha256sum ) > "$M"
chown postgres:postgres "$M"; chmod 600 "$M"
echo "MANIFEST $M"
echo "FILES $(wc -l < "$M" | tr -d ' ')"
echo "MANIFEST_SHA256 $(sha256sum "$M" | cut -d' ' -f1)"
echo "WAL_LAST $(ls -1 "$1/wal" | grep -E '^[0-9A-F]{24}(\.partial)?$' | sort | tail -1)"
echo "WAL_PARTIAL $(ls -1 "$1/wal" | grep -E '\.partial$' | tr '\n' ' ')"
SH
}

preflight() {  # 읽기 전용 확인
  local mb1 mb2
  role_check
  mb1=$(free_mb "$DB1"); mb2=$(free_mb "$DB2")
  echo "여유 디스크: db-1 ${mb1} MB, db-2 ${mb2} MB (각 ${MIN_FREE_MB} MB 이상이어야 함)"
  [ "$mb1" -ge "$MIN_FREE_MB" ] && [ "$mb2" -ge "$MIN_FREE_MB" ] || die "디스크 여유 부족"
  vmn "$DB2" "test -x ${PGBIN}/pg_receivewal && test -x ${PGBIN}/pg_basebackup && test -x ${PGBIN}/pg_verifybackup && test -x ${PGBIN}/pg_waldump" \
    || die "db-2 에 pg_receivewal·pg_basebackup·pg_verifybackup·pg_waldump 중 없는 것이 있음"
  vmn "$DB2" "sudo test -f ${PGETC}/tls/ca.crt" || die "db-2 에 CA 파일이 없음 (${PGETC}/tls/ca.crt)"
  [ "$(vmn "$DB2" "sudo grep -c '^${DB1}:5432:replication:replicator:' /var/lib/postgresql/.pgpass")" -ge 1 ] \
    || die "db-2 의 .pgpass 에 db-1 복제 계정 줄이 없음"
  echo "필요한 실행 파일·CA·.pgpass 줄 확인 (비밀번호는 읽지 않음)"
}

# ---------- install ----------
do_install() {  # 0 = 끝까지 진행, 2 = 아무것도 바꾸기 전에 중단(되돌릴 것 없음), 1 = 바꾼 뒤 실패(되돌려야 함)
  local bdir
  step "1. db-1: auto.conf 보관, max_slot_wal_keep_size, 슬롯"
  bdir=$(r_conf_backup | vm "$DB1" "sudo bash -s -- ${PGDATA}/postgresql.auto.conf") \
    || { echo "  설정 보관 실패 → 아무것도 바꾸지 않고 중단"; return 2; }
  echo "  보관: db-1 의 ${bdir}"
  q "$DB1" "ALTER SYSTEM SET max_slot_wal_keep_size = '${KEEP_SIZE}'" >/dev/null || return 1
  q "$DB1" "SELECT pg_reload_conf()" >/dev/null || return 1
  wait_for 10 c_keep_set || { echo "  max_slot_wal_keep_size 가 적용되지 않음"; return 1; }
  echo "  max_slot_wal_keep_size = ${KEEP_SIZE}"
  q "$DB1" "SELECT 'slot=' || slot_name || ' lsn=' || lsn FROM pg_create_physical_replication_slot('${SLOT}', true)" || return 1
  step "2. db-2: 폴더와 서비스"
  r_dirs | vm "$DB2" "sudo bash -s -- ${BK}" || return 1
  unit_text | vm "$DB2" "sudo tee /etc/systemd/system/${UNIT} >/dev/null && sudo systemctl daemon-reload && sudo systemctl enable --now ${UNIT}" || return 1
  echo "  서비스 시작 요청 완료"
  return 0
}

judge_install() {  # 0 = 통과
  local fail=0
  if wait_for 30 c_streaming; then echo "  [OK] db-1 에서 본 수신기(${APP}): streaming, async"; else echo "  [NG] 수신기가 30초 안에 streaming·async 로 보이지 않음"; fail=1; fi
  if wait_for 10 c_slot_active; then echo "  [OK] 슬롯 ${SLOT} active"; else echo "  [NG] 슬롯이 active 가 아님"; fail=1; fi
  q "$DB1" "SELECT pg_create_restore_point('lk_backup_probe')" >/dev/null || fail=1
  q "$DB1" "SELECT pg_switch_wal()" >/dev/null || fail=1
  if wait_for 30 c_wal_closed; then echo "  [OK] WAL 을 닫은 뒤 보관 폴더에 완성된 파일이 생김"; else echo "  [NG] 30초 안에 완성된 WAL 파일이 생기지 않음"; fail=1; fi
  if [ "$(db2_sync)" = sync ]; then echo "  [OK] 기존 동기 standby db2 는 계속 sync"; else echo "  [NG] db2 가 sync 가 아님"; fail=1; fi
  echo "  db-1 복제 연결:"
  q "$DB1" "SELECT application_name || ' ' || state || ' ' || sync_state FROM pg_stat_replication ORDER BY 1" | sed 's/^/    /'
  return "$fail"
}

undo_install() {
  local bad=0 bdir cok=1
  echo "-- 되돌림 (db-2 서비스 → 슬롯 → db-1 설정 순)"
  if [ "$(unit_exists)" = yes ]; then
    vm "$DB2" "sudo systemctl disable --now ${UNIT} && sudo rm -f /etc/systemd/system/${UNIT} && sudo systemctl daemon-reload" \
      && echo "  db-2 서비스 제거" || { echo "  [경고] db-2 서비스 제거 실패 → 수동 확인"; bad=1; }
  fi
  if [ "$(slot_count)" = 1 ]; then
    if wait_for 15 c_slot_inactive; then
      q "$DB1" "SELECT pg_drop_replication_slot('${SLOT}')" >/dev/null && echo "  슬롯 삭제" || { echo "  [경고] 슬롯 삭제 실패"; bad=1; }
    else
      echo "  [경고] 슬롯이 아직 사용 중이라 삭제하지 못함"; bad=1
    fi
  fi
  if [ "$(keep_source)" != default ]; then
    bdir=$(r_conf_backup | vm "$DB1" "sudo bash -s -- ${PGDATA}/postgresql.auto.conf") || { echo "  [경고] auto.conf 보관 실패 → 설정은 그대로 둠"; bad=1; cok=0; }
    if [ "$cok" = 1 ]; then
      q "$DB1" "ALTER SYSTEM RESET max_slot_wal_keep_size" >/dev/null && q "$DB1" "SELECT pg_reload_conf()" >/dev/null && echo "  설정 되돌림 (보관: ${bdir})" \
        || { echo "  [경고] 설정 되돌림 실패"; bad=1; }
    fi
  fi
  return "$bad"
}

check_removed() {  # 0 = 모두 원래대로
  local fail=0 s
  [ "$(unit_exists)" = no ] && echo "  [OK] db-2 서비스 파일 없음" || { echo "  [NG] db-2 서비스 파일이 남음"; fail=1; }
  [ "$(slot_count)" = 0 ] && echo "  [OK] 슬롯 없음" || { echo "  [NG] 슬롯이 남음"; fail=1; }
  s=$(keep_source)
  [ "$s" = default ] && echo "  [OK] max_slot_wal_keep_size 가 기본값(설정 파일에 없음)" || { echo "  [NG] max_slot_wal_keep_size 의 출처가 ${s}"; fail=1; }
  c_receiver_gone && echo "  [OK] db-1 에서 ${APP} 연결 없음" || { echo "  [NG] ${APP} 연결이 남음"; fail=1; }
  [ "$(db2_sync)" = sync ] && echo "  [OK] db2 는 sync" || { echo "  [NG] db2 가 sync 가 아님"; fail=1; }
  return "$fail"
}

# ---------- base ----------
c_chain() { vm "$DB2" "sudo -u postgres python3 -I - ${1} ${BK}/wal" < "$HERE/backup_check.py" >/dev/null; }

do_base() {
  local out bdir chk chk_rc
  role_check
  c_streaming || die "수신기가 streaming·async 로 보이지 않음 → install 먼저 (status 확인)"
  step "기준 백업 (db-2 에서 db-1 로, -X stream)"
  if ! out=$(r_base | vm "$DB2" "sudo bash -s -- ${BK} ${PGBIN} ${PGETC} ${DB1}" 2>&1); then
    echo "$out" | sed 's/^/  /'
    die "기준 백업 실패 (위 출력 확인)"
  fi
  echo "$out" | sed 's/^/  /'
  bdir=$(echo "$out" | sed -n 's/^BASE_DIR //p')
  [ -n "$bdir" ] || die "기준 백업 폴더 이름을 읽지 못함"
  step "WAL 연속성 (백업이 끝난 WAL 을 닫은 뒤 확인, 최대 40초)"
  q "$DB1" "SELECT pg_create_restore_point('lk_base_end')" >/dev/null || die "restore point 실패"
  q "$DB1" "SELECT pg_switch_wal()" >/dev/null || die "WAL 전환 실패"
  chk_rc=0; chk=$(vm "$DB2" "sudo -u postgres python3 -I - ${bdir} ${BK}/wal" < "$HERE/backup_check.py") || chk_rc=$?
  if ! wait_for 40 c_chain "$bdir"; then
    echo "$chk" | sed 's/^/  /'
    die "WAL 이 기준 백업 끝까지 이어지지 않음 (위 출력, 점검 종료 코드 ${chk_rc})"
  fi
  chk=$(vm "$DB2" "sudo -u postgres python3 -I - ${bdir} ${BK}/wal" < "$HERE/backup_check.py") || die "연속성 점검 실패"
  echo "$chk" | sed 's/^/  /'
  [ "$(db2_sync)" = sync ] || die "db2 가 sync 가 아님"
  echo "  [OK] db2 는 계속 sync"
  echo
  echo "판정: 통과 - 기준 백업 ${bdir} (pg_verifybackup 통과, WAL 연속)"
}

# ---------- freeze / seal ----------
newest_base() {  # db-2 의 가장 최근 기준 백업 폴더 이름 (이름표, 시각이 아님)
  local n
  n=$(vmn "$DB2" "sudo ls -1 ${BK}/base | grep -E '^[0-9]{8}-[0-9]{6}\$' | sort | tail -1") || die "기준 백업 폴더가 없음 → base 먼저"
  [ -n "$n" ] || die "기준 백업 폴더가 없음 → base 먼저"
  echo "$n"
}

check_receiver_stopped() {  # 서비스·프로세스·db-1 연결 모두 없음
  [ "$(unit_state)" != active ] && echo "  [OK] 서비스 상태: $(unit_state)" || die "수신기 서비스가 active"
  [ "$(vmn "$DB2" "pgrep -x pg_receivewal | wc -l | tr -d ' '")" = 0 ] && echo "  [OK] pg_receivewal 프로세스 없음" || die "pg_receivewal 프로세스가 남음"
  wait_for 15 c_receiver_gone && echo "  [OK] db-1 에서 ${APP} 연결이 사라짐" || die "db-1 에서 ${APP} 연결이 남아 있음"
}

do_freeze() {
  role_check
  newest_base > /dev/null
  [ "$(unit_state)" = active ] || die "수신기가 이미 active 가 아님 (멈출 것이 없음)"
  step "1. 수신기 정지"
  vm "$DB2" "sudo systemctl stop ${UNIT}" || die "정지 실패"
  check_receiver_stopped
  echo
  echo "판정: 통과 - 수신기 정지 확인. 이어서 seal 로 고정 자료 기록 (슬롯이 남아 db-1 에 WAL 이 쌓이므로 시험 뒤 remove)"
}

do_seal() {
  local newest out lsn_now slot_lsn gap
  role_check
  newest=$(newest_base)
  echo "고정할 기준 백업: base/${newest} (db-2 폴더 이름, 시각이 아니라 이름표)"
  [ "$(unit_state)" != active ] || die "수신기가 아직 active → 먼저 멈춰야 함 (freeze 또는 시험기가 직접 정지)"
  step "1. 수신기가 멈춰 있는지"
  check_receiver_stopped
  step "2. 고정 시점의 db-1 값 (모두 db-1 에서 읽음)"
  lsn_now=$(q "$DB1" "SELECT pg_current_wal_lsn()")
  slot_lsn=$(q "$DB1" "SELECT restart_lsn FROM pg_replication_slots WHERE slot_name = '${SLOT}'")
  gap=$(q "$DB1" "SELECT pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn) FROM pg_replication_slots WHERE slot_name = '${SLOT}'")
  echo "  db-1 현재 WAL 위치 ${lsn_now}, 슬롯이 받았다고 확인한 위치 ${slot_lsn}, 차이 ${gap} 바이트"
  echo "  (슬롯 위치는 수신기가 마지막으로 보고한 위치. 동작을 문서로 확인하지 못해 참고 값으로만 기록하고 RPO 로 쓰지 않음)"
  step "3. 정지가 유지되는지 (자동 재시작 확인, 8초 뒤)"
  sleep 8
  [ "$(unit_state)" != active ] && c_receiver_gone && echo "  [OK] 8초 뒤에도 정지 상태, 연결 없음" || die "정지 뒤 수신기가 되살아남 (시험 조건이 달라짐)"
  step "4. 백업 자료 목록·해시 (manifest)"
  out=$(r_manifest | vm "$DB2" "sudo bash -s -- ${BK} ${newest}") || die "manifest 작성 실패"
  echo "$out" | sed 's/^/  /'
  vm "$DB2" "sudo -u postgres python3 -I - ${BK}/base/${newest} ${BK}/wal" < "$HERE/backup_check.py" | sed 's/^/  /' || die "고정된 자료의 WAL 연속성 실패"
  echo "SEAL_BASE ${newest}"
  echo
  echo "판정: 통과 - 백업 자료 고정 (base/${newest}). 이 목록 밖의 자료는 복원에 쓰지 않는다"
}

# ---------- remove / purge / status ----------
do_remove() {
  local fail=0 rc=0
  echo "db-1 recovery=$(q "$DB1" "SELECT pg_is_in_recovery()") (f 이면 primary), db-2 recovery=$(q "$DB2" "SELECT pg_is_in_recovery()") (정리 단계는 역할 확인으로 막지 않고 상태만 보여 줌)"
  undo_install || rc=$?
  step "확인"
  check_removed || fail=1
  [ "$rc" = 0 ] && [ "$fail" = 0 ] || { echo "판정: 실패 (위 [NG]·[경고] 확인)"; exit 1; }
  echo "판정: 통과 - 서비스·슬롯·설정이 원래대로. 백업 파일은 ${BK} 에 남아 있음 (지우려면 purge)"
}

do_purge() {
  [ "$BK" = /var/backups/lootkeeper-pg ] || die "BK 값이 예상과 다름"
  [ "$(unit_exists)" = no ] && [ "$(slot_count)" = 0 ] || die "서비스나 슬롯이 남아 있음 → remove 먼저"
  vm "$DB2" "sudo rm -rf ${BK}" || die "삭제 실패"
  [ "$(vmn "$DB2" "test -e ${BK} && echo yes || echo no")" = no ] && echo "판정: 통과 - ${BK} 삭제됨" || die "삭제 뒤에도 폴더가 남음"
}

do_status() {
  local s
  step "상태 (읽기 전용)"
  s=$(q "$DB1" "SELECT 'active=' || active || ' restart_lsn=' || coalesce(restart_lsn::text, '-') || ' wal_status=' || coalesce(wal_status, '-') FROM pg_replication_slots WHERE slot_name = '${SLOT}'")
  echo "[db-1] 슬롯 ${SLOT}: ${s:-없음}"
  echo "[db-1] max_slot_wal_keep_size: $(q "$DB1" "SHOW max_slot_wal_keep_size") (출처 $(keep_source))"
  echo "[db-1] 복제 연결:"
  q "$DB1" "SELECT application_name || ' ' || state || ' ' || sync_state || ' flush_lag=' || coalesce(flush_lag::text, '-') FROM pg_stat_replication ORDER BY 1" | sed 's/^/    /'
  echo "[여유 디스크] db-1 $(free_mb "$DB1") MB, db-2 $(free_mb "$DB2") MB"
  echo "[db-2] 서비스 파일 $(unit_exists), 상태 $(unit_state)"
  echo "[db-2] 백업 폴더:"
  vmn "$DB2" "sudo test -d ${BK} && { sudo du -sm ${BK}/base ${BK}/wal; echo base:; sudo ls -1 ${BK}/base; echo freeze:; sudo ls -1 ${BK} | grep '^freeze-' || echo '  (없음)'; echo wal 파일 수: \$(sudo ls ${BK}/wal | wc -l | tr -d ' '); } || echo '  (폴더 없음)'" | sed 's/^/    /'
}

# ---------- 단계 실행 ----------
case "$STAGE" in
status) do_status; exit 0 ;;
install)
  step "0. 사전 확인 (읽기 전용)"
  preflight
  [ "$(slot_count)" = 0 ] || die "슬롯 ${SLOT} 이 이미 있음 → status 확인 또는 remove 먼저"
  [ "$(unit_exists)" = no ] || die "db-2 에 서비스 파일이 이미 있음 → status 확인 또는 remove 먼저"
  [ "$(keep_source)" = default ] || die "max_slot_wal_keep_size 가 이미 설정되어 있음 → 값을 덮어쓰지 않고 중단"
  if [ "$MODE" = plan ]; then
    step "plan: 적용하면 바뀌는 것 (아직 아무것도 바꾸지 않음)"
    echo "- db-1: postgresql.auto.conf 를 /var/backups/lootkeeper-pgbackup-conf-<시각>-XXXX 에 보관"
    echo "- db-1: ALTER SYSTEM SET max_slot_wal_keep_size = '${KEEP_SIZE}' + reload (재시작 아님)"
    echo "- db-1: 물리 복제 슬롯 ${SLOT} 생성 (즉시 WAL 보관 시작)"
    echo "- db-2: ${BK}/{wal,base} 생성 (postgres 소유, 700)"
    echo "- db-2: 서비스 /etc/systemd/system/${UNIT} 추가·시작. 내용:"
    unit_text | sed 's/^/    /'
    echo "- pg_hba·ufw·TLS 설정은 바꾸지 않음 (db-2 → db-1 복제 접속 경로를 그대로 사용)"
    echo "- 판정 항목: streaming·async, 슬롯 active, WAL 닫기 → 완성 파일, db2 계속 sync. 실패하면 되돌림"
    echo
    echo "확인했으면 같은 명령 끝에 --apply 를 붙여 실행"
    exit 0
  fi
  rc=0; do_install || rc=$?
  [ "$rc" -ne 2 ] || exit 1
  if [ "$rc" -eq 0 ]; then
    step "3. 자동 판정"
    if judge_install; then echo; echo "판정: 통과 - 수신기·슬롯·WAL 보관 확인"; exit 0; fi
  fi
  echo; echo "실패 → 되돌림"
  undo_install || echo "[경고] 되돌림이 완전하지 않음"
  step "되돌림 확인"
  check_removed || echo "[경고] 위 [NG] 항목을 수동으로 확인"
  exit 1 ;;
base)
  step "0. 사전 확인 (읽기 전용)"
  preflight
  c_streaming || die "수신기가 streaming·async 로 보이지 않음 → install 먼저"
  if [ "$MODE" = plan ]; then
    step "plan: 적용하면 일어나는 일 (아직 아무것도 하지 않음)"
    echo "- db-2 에서 postgres 사용자로 pg_basebackup 을 db-1 에 대해 실행 (-X stream, -c fast, manifest sha256, TLS verify-full)"
    echo "  → ${BK}/base/<시각> 에 저장. db-1 에는 체크포인트 한 번과 읽기 부하가 생김 (데이터는 작음)"
    echo "- pg_verifybackup 으로 파일·WAL 검증, 실패하면 폴더 이름 앞에 failed- 를 붙여 남김"
    echo "- db-1 에서 restore point + WAL 전환 → 기준 백업 끝 세그먼트가 닫힌 채 받아지는지 backup_check.py 로 확인 (최대 40초)"
    echo
    echo "확인했으면 같은 명령 끝에 --apply 를 붙여 실행"
    exit 0
  fi
  do_base ;;
freeze)
  step "0. 사전 확인 (읽기 전용)"
  role_check
  if [ "$MODE" = plan ]; then
    step "plan: 적용하면 일어나는 일 (아직 아무것도 하지 않음)"
    echo "- db-2 의 수신기 서비스를 정지 → 서비스 정지·프로세스 없음·db-1 연결 사라짐 확인 (이미 멈춰 있으면 거부)"
    echo "- 슬롯은 남는다: db-1 에 WAL 이 쌓이므로 시험 뒤 remove 필요 (max_slot_wal_keep_size=${KEEP_SIZE} 가 상한)"
    echo "- 자료 고정(manifest)은 seal 단계에서 한다"
    echo
    echo "확인했으면 같은 명령 끝에 --apply 를 붙여 실행"
    exit 0
  fi
  do_freeze ;;
seal)
  step "0. 사전 확인 (읽기 전용)"
  role_check
  if [ "$MODE" = plan ]; then
    step "plan: 적용하면 일어나는 일 (아직 아무것도 하지 않음)"
    echo "- 수신기가 멈춰 있어야 함 (active 면 거부)"
    echo "- 서비스·프로세스·db-1 연결 없음 확인, 고정 시점의 db-1 값(WAL 위치·슬롯 위치) 기록, 8초 뒤에도 정지인지 확인"
    echo "- 가장 최근 기준 백업 + WAL 의 파일 목록·sha256 을 ${BK}/freeze-<시각>.sha256 에 기록, WAL 연속성 재확인"
    echo
    echo "확인했으면 같은 명령 끝에 --apply 를 붙여 실행"
    exit 0
  fi
  do_seal ;;
remove)
  step "0. 사전 확인 (읽기 전용)"
  echo "서비스 파일 $(unit_exists), 슬롯 수 $(slot_count), max_slot_wal_keep_size 출처 $(keep_source)"
  if [ "$MODE" = plan ]; then
    step "plan: 적용하면 일어나는 일 (아직 아무것도 하지 않음)"
    echo "- db-2: 서비스 정지·비활성화·파일 삭제 (있을 때만)"
    echo "- db-1: 슬롯 ${SLOT} 삭제 (사용 중이 아닐 때만, 최대 15초 대기), max_slot_wal_keep_size 설정 제거 + reload (auto.conf 보관)"
    echo "- 백업 파일(${BK})은 그대로 둠"
    echo
    echo "확인했으면 같은 명령 끝에 --apply 를 붙여 실행"
    exit 0
  fi
  do_remove ;;
purge)
  step "0. 사전 확인 (읽기 전용)"
  echo "서비스 파일 $(unit_exists), 슬롯 수 $(slot_count)"
  vmn "$DB2" "sudo test -d ${BK} && sudo du -sm ${BK}" | sed 's/^/  /' || die "백업 폴더가 없음"
  if [ "$MODE" = plan ]; then
    step "plan: 적용하면 일어나는 일 (아직 아무것도 하지 않음)"
    echo "- db-2 의 ${BK} 전체 삭제 (기준 백업·WAL·manifest. 되돌릴 수 없음)"
    echo
    echo "확인했으면 같은 명령 끝에 --apply 를 붙여 실행"
    exit 0
  fi
  do_purge ;;
*) die "알 수 없는 단계: ${STAGE}" ;;
esac
