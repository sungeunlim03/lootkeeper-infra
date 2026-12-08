#!/usr/bin/env bash
# DB 전환·재합류 절차 (사용자 PC 에서 실행, VPN). 설계 문서 6-3 절을 단계별 명령으로 만든 것
#
#   bash config/db/failover.sh <단계> <DB1_IP> <DB2_IP>            ← 읽기 전용 확인 + 할 일 (plan)
#   bash config/db/failover.sh <단계> <DB1_IP> <DB2_IP> --apply    ← 적용 + 자동 판정
#
# 단계 (X = db1 또는 db2, 상대 = 나머지)
#   status          읽기 전용: 두 서버의 실행·역할·동기 상대·차단 상태·복제 연결
#   prepare         두 서버에 같은 .pgpass(복제 계정) 설치, 두 방향 복제 접속(TLS verify-full, IDENTIFY_SYSTEM)을 실제로 시험
#   fence-X         X 의 PostgreSQL 을 immediate 로 멈추고(충돌과 같은 상태) 다시 켜지지 않게 막음:
#                   start.conf=disabled(postgresql-common 이 시작 거부) + systemd 서비스 mask. 멈춤·포트 닫힘을 확인
#   promote-X       상대가 차단된 것(실행 안 함, start.conf disabled, mask, 상대 서버에서 접속 응답 없음)을 확인한 뒤에만
#                   X 를 승격 → 동기 상대 비움(단독 운영 모드) → 5초 안에 쓰기 되는지
#   rejoin-X        상대가 primary 이고 X 가 차단돼 있을 때만: X 의 데이터 폴더를 옆으로 옮기고 상대에서 새로 복제(TLS verify-full)
#                   → standby 설정(application_name=X 이름) → 차단 해제·시작 → streaming·TLS 확인 → 상대의 동기 상대를 X 로 → sync·쓰기 확인
#                   동기 상대를 바꾼 뒤 쓰기가 5초 안에 안 되면 동기 상대를 다시 비우고 실패로 끝남 (새 primary 단독 운영 유지)
#   switchover-to-X 계획된 전환: 현재 primary(상대)의 대기·처리 중 0 확인 → 상대를 fast 로 정지·차단 → 정지한 상대의
#                   마지막 체크포인트 위치를 X 가 넘어 재생했는지 확인 → X 승격. 이어서 rejoin-(상대) 를 따로 실행
#   unfence-X       차단 해제 후 시작. 상대가 standby(승격 안 됨)일 때만 허용 — 승격 뒤에는 옛 primary 를 다시 켜지 않는다
#
# 규칙: 어떤 단계도 실패했을 때 옛 primary 를 자동으로 켜지 않는다. 데이터 폴더는 지우지 않고 옮긴다(<폴더>.before-rejoin-<시각>).
#       비밀번호는 로컬 secrets/db.env 의 REPL_PW 를 ssh 표준 입력으로만 넘긴다(화면·명령 인자·저장소에 남기지 않음).
#       서버별 고유 값(서버 인증서·pg_hba 는 /etc 에 있어 복제로 바뀌지 않음, application_name·primary_conninfo·동기 상대)은 단계마다 명시적으로 쓴다.
# 시각은 이 PC 시계 (T_* 줄, epoch 초). DB 시각과 섞지 않는다.
set -euo pipefail

STAGE="${1:?단계 필요: status | prepare | fence-db1 | fence-db2 | promote-db1 | promote-db2 | rejoin-db1 | rejoin-db2 | switchover-to-db1 | switchover-to-db2 | unfence-db1 | unfence-db2}"
DB1="${2:?DB1_IP 필요}"; DB2="${3:?DB2_IP 필요}"; MODE="${4:-plan}"
[ "$MODE" = plan ] || [ "$MODE" = --apply ] || { echo "네 번째 인자는 없거나 --apply"; exit 1; }
HERE="$(cd "$(dirname "$0")" && pwd)"; ROOT="$(cd "$HERE/../.." && pwd)"
O=(-o BatchMode=yes -o ConnectTimeout=10 -o LogLevel=ERROR)
# 서버 쪽 경로는 환경 변수로 바꿀 수 있다(로컬 시험용 가짜 ssh 가 클러스터마다 다르게 넣음). 클라우드는 기본값
R='PGETC=${PGETC:-/etc/postgresql/16/main}; PGPORT=${PGPORT:-5432}; LKCLUSTER=${LKCLUSTER:-main}; PGDATA=/var/lib/postgresql/16/$LKCLUSTER; UNIT=postgresql@16-$LKCLUSTER; PGBIN=/usr/lib/postgresql/16/bin; export PGETC PGPORT LKCLUSTER PGDATA UNIT PGBIN;'
vm() { ssh "${O[@]}" "ubuntu@$1" "$R ${*:2}"; }
vmn() { ssh -n "${O[@]}" "ubuntu@$1" "$R ${*:2}"; }
q() { vmn "$1" "sudo -u postgres psql -X -Atq -p \$PGPORT -d postgres -c \"$2\""; }
step() { printf '\n== %s\n' "$*"; }
die() { echo "중단: $*"; exit 1; }
now() { python3 -c 'import time; print(f"{time.time():.3f}")'; }
# 상대 서버 포트: 클라우드는 모두 5432. 로컬 시험은 한 기계에 클러스터 두 개라 LK_PORT_MAP="127.0.0.3=5433" 처럼 넘긴다
port_of() {
  local kv
  for kv in ${LK_PORT_MAP:-}; do [ "${kv%%=*}" = "$1" ] && { echo "${kv#*=}"; return; }; done
  echo 5432
}
ip_of() { [ "$1" = db1 ] && echo "$DB1" || echo "$DB2"; }
other() { [ "$1" = db1 ] && echo db2 || echo db1; }

wait_for() {  # $1 = 제한(초), 나머지 = 통과하면 0 을 돌려주는 명령
  local limit="$1" t0="$SECONDS"; shift
  while [ $((SECONDS - t0)) -lt "$limit" ]; do "$@" && return 0; sleep 1; done
  return 1
}

# ---- 상태 읽기 (실패해도 멈추지 않고 '?' 로)
running() { vmn "$1" "pg_lsclusters -h 2>/dev/null | awk -v c=\$LKCLUSTER '\$1==16 && \$2==c {print \$4}'" 2>/dev/null || echo "?"; }
recov() { q "$1" "SELECT pg_is_in_recovery()" 2>/dev/null || echo "-"; }
startconf() { vmn "$1" "sudo grep -v -E '^[[:space:]]*(#|$)' \$PGETC/start.conf | head -1 | tr -dc a-z" 2>/dev/null || echo "?"; }
masked() {  # systemctl is-enabled 의 출력(enabled·masked 등). 상태에 따라 종료 코드가 달라서 출력만 쓴다
  vmn "$1" "s=\$(systemctl is-enabled \$UNIT 2>/dev/null); echo \"\${s:-unknown}\"" 2>/dev/null || echo "?"
}
peer_sees() {  # $1 = 보는 서버, $2 = 대상 서버 → pg_isready 종료 코드 (0 응답, 1 거부, 2 응답 없음, 3 오류)
  local rc=0
  vmn "$1" "pg_isready -q -h $2 -p $(port_of "$2") -t 3" || rc=$?
  echo "$rc"
}
sync_names() { q "$1" "SHOW synchronous_standby_names" 2>/dev/null || echo "?"; }
repl_row() { q "$1" "SELECT r.application_name||'|'||r.state||'|'||r.sync_state||'|'||coalesce(s.ssl::text,'-') FROM pg_stat_replication r LEFT JOIN pg_stat_ssl s USING (pid) WHERE r.application_name IN ('db1','db2')" 2>/dev/null || echo ""; }
write_ok() {  # 동기 복제를 실제로 거치는 쓰기 (관리용 표에 행). 5초 안에 끝나면 yes
  vmn "$1" "timeout 5 sudo -u postgres psql -X -Atq -p \$PGPORT -d postgres -c 'INSERT INTO lk_sync_probe DEFAULT VALUES' >/dev/null 2>&1 && echo yes || echo no"
}

# ---- wait_for 에 넘기는 조건 (같은 셸의 함수라 따옴표를 겹치지 않는다)
c_primary() { [ "$(recov "$1")" = f ]; }
c_online() { case "$(running "$1")" in online*) return 0 ;; *) return 1 ;; esac; }
c_tls_streaming() { [ "$(q "$1" "SELECT count(*) FROM pg_stat_replication r JOIN pg_stat_ssl s USING (pid) WHERE r.application_name='$2' AND r.state='streaming' AND s.ssl")" = 1 ]; }
c_sync() { [ "$(q "$1" "SELECT sync_state FROM pg_stat_replication WHERE application_name='$2'")" = sync ]; }
c_replayed() { [ "$(q "$1" "SELECT pg_last_wal_replay_lsn() > '$2'::pg_lsn")" = t ]; }

show_status() {
  local h n
  for n in db1 db2; do
    h=$(ip_of $n)
    echo "[$n] 실행=$(running "$h"), recovery=$(recov "$h"), 동기 상대='$(sync_names "$h")', start.conf=$(startconf "$h"), 서비스=$(masked "$h")"
    echo "     복제 연결(이 서버가 primary 일 때): $(repl_row "$h" | tr '\n' ' ')"
  done
}

is_fenced() {  # $1 = 이름. 실행 안 함 + start.conf disabled + mask + 상대 서버에서 응답 없음
  local h p r s m ps
  h=$(ip_of "$1"); p=$(ip_of "$(other "$1")")
  r=$(running "$h"); s=$(startconf "$h"); m=$(masked "$h"); ps=$(peer_sees "$p" "$h")
  echo "  $1: 실행=$r, start.conf=$s, 서비스=$m, 상대 서버에서 pg_isready 종료 코드=$ps (2 = 응답 없음)"
  [ "$r" = down ] && [ "$s" = disabled ] && [ "$m" = masked ] && [ "$ps" = 2 ]
}

do_fence() {  # $1 = 이름, $2 = immediate|fast
  local h; h=$(ip_of "$1")
  echo "T_FENCE_START $(now)"
  vm "$h" "set -e; sudo pg_ctlcluster 16 \$LKCLUSTER stop -m $2
    [ -f \$PGETC/start.conf.before-fence ] || sudo cp \$PGETC/start.conf \$PGETC/start.conf.before-fence
    echo disabled | sudo tee \$PGETC/start.conf >/dev/null
    sudo systemctl mask \$UNIT >/dev/null 2>&1" || die "$1 정지·차단 명령 실패 (상태: $(running "$h"))"
  echo "T_FENCED $(now)"
  is_fenced "$1" && echo "  [OK] $1 차단 확인" || die "$1 차단이 확인되지 않음"
}

do_promote() {  # $1 = 승격할 이름
  local h r w; h=$(ip_of "$1")
  step "승격 전 확인: 상대 $(other "$1") 차단"
  is_fenced "$(other "$1")" || die "상대가 차단되지 않았음 → 승격하지 않음 (두 서버 동시 쓰기 방지)"
  r=$(recov "$h"); [ "$r" = t ] || die "$1 이 standby 가 아님 (recovery=$r)"
  step "$1 승격"
  echo "T_PROMOTE_START $(now)"
  [ "$(q "$h" "SELECT pg_promote(true, 60)")" = t ] || die "pg_promote 실패"
  wait_for 30 c_primary "$h" || die "승격 뒤 30초 안에 recovery=f 가 되지 않음"
  echo "T_PROMOTED $(now)"
  q "$h" "ALTER SYSTEM SET synchronous_standby_names = ''" >/dev/null && q "$h" "SELECT pg_reload_conf()" >/dev/null
  sleep 1
  [ -z "$(sync_names "$h")" ] && echo "  [OK] 동기 상대 비움 → 단독 운영 모드 (이 동안 데이터는 $1 한 곳에만 있음)" || die "동기 상대를 비우지 못함"
  w=$(write_ok "$h"); echo "T_WRITE_OK $(now)"
  [ "$w" = yes ] && echo "  [OK] 5초 안에 쓰기 성공" || die "승격했지만 쓰기가 5초 안에 끝나지 않음"
}

pgpass_lines() {
  local pw
  pw=$(grep -E '^REPL_PW=' "$ROOT/secrets/db.env" | head -1 | cut -d= -f2-)
  [ -n "$pw" ] || die "secrets/db.env 에 REPL_PW 가 없음"
  printf '%s\n' "$DB1:$(port_of "$DB1"):replication:replicator:$pw" "$DB2:$(port_of "$DB2"):replication:replicator:$pw"
}
install_pgpass() {  # $1 = 호스트
  pgpass_lines | vm "$1" "sudo -u postgres tee /var/lib/postgresql/.pgpass >/dev/null && sudo -u postgres chmod 600 /var/lib/postgresql/.pgpass"
}
conninfo_to() {  # $1 = primary IP, $2 = application_name
  echo "host=$1 port=$(port_of "$1") user=replicator application_name=$2 passfile=/var/lib/postgresql/.pgpass sslmode=verify-full sslrootcert=\$PGETC/tls/ca.crt"
}
identify_from() {  # $1 = 접속하는 서버, $2 = 상대 IP → 복제 접속 IDENTIFY_SYSTEM (읽기 전용)
  vmn "$1" "sudo -u postgres psql -X -Atq \"$(conninfo_to "$2" lk_check) dbname=replication replication=true\" -c 'IDENTIFY_SYSTEM' >/dev/null 2>&1 && echo yes || echo no"
}

do_rejoin() {  # $1 = 다시 붙일 이름(standby 가 됨)
  local n="$1" h p pr stamp out
  h=$(ip_of "$n"); p=$(ip_of "$(other "$n")")
  step "재합류 전 확인"
  pr=$(recov "$p"); [ "$pr" = f ] || die "상대 $(other "$n") 가 primary 가 아님 (recovery=$pr)"
  is_fenced "$n" || die "$n 이 차단 상태가 아님 → 새로 복제하지 않음"
  [ -z "$(sync_names "$p")" ] || die "상대의 동기 상대가 비어 있지 않음 ('$(sync_names "$p")'). 복제가 붙기 전에 쓰기가 멈출 수 있음"
  step "$n: 데이터 폴더를 옆으로 옮기고 $(other "$n") 에서 새로 복제"
  install_pgpass "$h"
  stamp=$(date +%Y%m%d-%H%M%S)
  echo "T_REJOIN_START $(now)"
  out=$(vm "$h" "set -e
    sudo mv \$PGDATA \$PGDATA.before-rejoin-$stamp
    sudo install -d -o postgres -g postgres -m 700 \$PGDATA
    sudo -u postgres \$PGBIN/pg_basebackup -d \"$(conninfo_to "$p" "$n")\" -D \$PGDATA -X stream -c fast -w
    sudo -u postgres touch \$PGDATA/standby.signal
    sudo -u postgres sed -i -E '/^(primary_conninfo|synchronous_standby_names|primary_slot_name)[[:space:]]*=/d' \$PGDATA/postgresql.auto.conf
    printf '%s\n' \"primary_conninfo = '$(conninfo_to "$p" "$n")'\" \"synchronous_standby_names = ''\" | sudo -u postgres tee -a \$PGDATA/postgresql.auto.conf >/dev/null
    echo MOVED \$PGDATA.before-rejoin-$stamp" 2>&1) || { echo "$out" | tail -5 | sed 's/^/  /'; die "새로 복제 실패 ($n 은 차단 상태 그대로, 옛 데이터는 .before-rejoin-$stamp)"; }
  echo "$out" | grep '^MOVED' | sed 's/^/  옛 데이터 보관: /'
  echo "T_CLONED $(now)"
  do_unfence_raw "$n"
  step "streaming·TLS 확인 (최대 60초)"
  wait_for 60 c_tls_streaming "$p" "$n" || die "$n 이 60초 안에 TLS streaming 으로 붙지 않음 (상대는 단독 운영 유지)"
  echo "  [OK] $(repl_row "$p")"
  echo "T_STREAMING $(now)"
  step "상대의 동기 상대를 $n 으로"
  q "$p" "ALTER SYSTEM SET synchronous_standby_names = '$n'" >/dev/null && q "$p" "SELECT pg_reload_conf()" >/dev/null
  if wait_for 15 c_sync "$p" "$n" && [ "$(write_ok "$p")" = yes ]; then
    echo "T_SYNC $(now)"
    echo "  [OK] $n sync, 쓰기 5초 안에 성공 → 단독 운영 모드 끝"
  else
    q "$p" "ALTER SYSTEM SET synchronous_standby_names = ''" >/dev/null; q "$p" "SELECT pg_reload_conf()" >/dev/null
    die "동기 복제로 바꾼 뒤 sync 또는 쓰기 확인 실패 → 동기 상대를 다시 비움 ($(other "$n") 단독 운영 유지)"
  fi
}

do_unfence_raw() {  # $1 = 이름. 차단 해제 + 시작 (안전 확인은 호출하는 쪽에서)
  local h; h=$(ip_of "$1")
  vm "$h" "set -e
    if [ -f \$PGETC/start.conf.before-fence ]; then sudo cp \$PGETC/start.conf.before-fence \$PGETC/start.conf; sudo rm -f \$PGETC/start.conf.before-fence; else echo auto | sudo tee \$PGETC/start.conf >/dev/null; fi
    sudo systemctl unmask \$UNIT >/dev/null 2>&1
    sudo systemctl start \$UNIT" || die "$1 차단 해제·시작 실패"
  wait_for 30 c_online "$h" || die "$1 이 30초 안에 시작되지 않음"
  echo "  [OK] $1 차단 해제·시작 (start.conf=$(startconf "$h"), 서비스=$(masked "$h"))"
}

do_switchover() {  # $1 = 새 primary 가 될 이름
  local n="$1" o h p ckpt pend
  o=$(other "$n"); h=$(ip_of "$n"); p=$(ip_of "$o")
  step "계획된 전환 전 확인"
  [ "$(recov "$p")" = f ] || die "$o 가 primary 가 아님"
  [ "$(recov "$h")" = t ] || die "$n 이 standby 가 아님"
  [ "$(q "$p" "SELECT sync_state FROM pg_stat_replication WHERE application_name='$n'")" = sync ] || die "$n 이 $o 의 sync standby 가 아님"
  pend=$(vmn "$p" "sudo -u postgres psql -X -Atq -p \$PGPORT -d lootkeeper -c \"SELECT count(*) FROM events WHERE status IN ('pending','in_flight')\"") || die "대기 건수를 읽지 못함"
  [ "$pend" = 0 ] || die "대기·처리 중 이벤트 $pend 건 → 발송을 멈추고 대기 0 이 된 뒤에"
  echo "  [OK] 대기·처리 중 0, $n sync"
  step "$o 정상 정지(fast)·차단"
  do_fence "$o" fast
  ckpt=$(vmn "$p" "sudo -u postgres \$PGBIN/pg_controldata \$PGDATA | awk -F': *' '/^Latest checkpoint location/ {print \$2}'")
  [ -n "$ckpt" ] || die "정지한 $o 의 마지막 체크포인트 위치를 읽지 못함 ($o 는 차단 상태, $n 은 standby 그대로)"
  echo "  정지한 $o 의 마지막 체크포인트 위치 $ckpt"
  wait_for 30 c_replayed "$h" "$ckpt" || die "$n 이 30초 안에 $ckpt 를 넘어 재생하지 못함 → 승격하지 않음 ($o 는 차단 상태. 되돌리려면 unfence-$o)"
  echo "  [OK] $n 재생 위치 $(q "$h" "SELECT pg_last_wal_replay_lsn()") > $ckpt"
  do_promote "$n"
}

case "$STAGE" in
status) show_status ;;
prepare)
  step "현재 상태 (읽기 전용)"; show_status
  if [ "$MODE" = plan ]; then
    step "plan"
    echo "- 두 서버에 같은 .pgpass(복제 계정, 두 IP) 설치 — db-2 에는 같은 내용이 이미 있음"
    echo "- db-1 → db-2, db-2 → db-1 복제 접속(TLS verify-full, IDENTIFY_SYSTEM, 읽기 전용) 시험"
    echo "확인했으면 같은 명령 끝에 --apply"; exit 0
  fi
  install_pgpass "$DB1"; install_pgpass "$DB2"; echo "  .pgpass 설치 (두 서버, 600)"
  a=$(identify_from "$DB1" "$DB2"); b=$(identify_from "$DB2" "$DB1")
  echo "  [$([ "$a" = yes ] && echo OK || echo NG)] db-1 → db-2 복제 접속 (TLS verify-full)"
  echo "  [$([ "$b" = yes ] && echo OK || echo NG)] db-2 → db-1 복제 접속 (TLS verify-full)"
  [ "$(q "$DB1" "SELECT to_regclass('lk_sync_probe') IS NOT NULL")" = t ] && echo "  [OK] 쓰기 확인용 표 lk_sync_probe 있음" || die "lk_sync_probe 표가 없음"
  [ "$a" = yes ] && [ "$b" = yes ] && echo "판정: 통과" || die "복제 접속 시험 실패" ;;
fence-db1|fence-db2|promote-db1|promote-db2|rejoin-db1|rejoin-db2|switchover-to-db1|switchover-to-db2|unfence-db1|unfence-db2)
  # 단계 이름을 동작과 대상으로 나눈다 (switchover-to-db1 → switchover, db1). 모르는 동작은 아래 case 에서 실패
  n="${STAGE##*-}"
  case "$STAGE" in fence-*) act=fence ;; promote-*) act=promote ;; rejoin-*) act=rejoin ;; switchover-to-*) act=switchover ;; unfence-*) act=unfence ;; *) die "단계 해석 실패: $STAGE" ;; esac
  step "현재 상태 (읽기 전용)"; show_status
  if [ "$MODE" = plan ]; then
    step "plan ($act $n)"
    case "$act" in
      fence) echo "- $n PostgreSQL 을 immediate 로 정지 → start.conf=disabled, systemctl mask → 멈춤·상대에서 응답 없음 확인" ;;
      promote) echo "- 상대 차단 확인(실행 안 함·disabled·masked·응답 없음) → $n 승격(pg_promote) → 동기 상대 비움 → 5초 쓰기 확인" ;;
      rejoin) echo "- 상대 primary·$n 차단·상대 동기 상대 빈 값 확인 → $n 데이터 폴더 옮김 → 상대에서 새로 복제(TLS) → standby 설정 → 차단 해제·시작 → TLS streaming → 상대 동기 상대 = $n → sync·쓰기 확인" ;;
      switchover) echo "- 현재 primary 대기·처리 중 0, $n sync 확인 → 현재 primary fast 정지·차단 → 마지막 체크포인트 위치를 $n 이 넘어 재생했는지 → $n 승격. 그다음 rejoin-(상대) 를 따로" ;;
      unfence) echo "- 상대가 standby(승격 안 됨)일 때만 $n 차단 해제·시작" ;;
      *) die "모르는 동작: $act" ;;
    esac
    echo "확인했으면 같은 명령 끝에 --apply"; exit 0
  fi
  case "$act" in
    fence) do_fence "$n" immediate ;;
    promote) do_promote "$n" ;;
    rejoin) do_rejoin "$n" ;;
    switchover) do_switchover "$n" ;;
    unfence)
      pr=$(recov "$(ip_of "$(other "$n")")")
      [ "$pr" = t ] || die "상대 $(other "$n") 가 standby 가 아님(recovery=$pr). 승격 뒤에는 옛 primary 를 다시 켜지 않음 → rejoin-$n 을 쓰세요"
      do_unfence_raw "$n" ;;
    *) die "모르는 동작: $act" ;;
  esac
  step "끝 상태"; show_status
  echo "판정: 통과 ($act $n)" ;;
*) die "알 수 없는 단계: $STAGE" ;;
esac
