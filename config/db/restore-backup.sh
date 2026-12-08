#!/usr/bin/env bash
# 복원 시험용 임시 VM 에서 root 로 실행하는 복원 도구 (tests/cloud/restoretest.py 가 ssh 표준 입력으로 보낸다)
#
#   sudo env LK_FORBID="<운영 VM 주소들>" LK_DB1="<db-1 주소>" bash -s -- <단계> <인자...> < config/db/restore-backup.sh
#
# 단계 (출력은 KEY 값 형태의 줄 + 사람이 읽는 줄. 종료 코드 0 = 통과, 1 = 실패, 2 = 거부(아무것도 바꾸지 않음))
#   guard                                   대상 확인: 역할 파일이 restore, 이 VM 의 주소가 운영 VM 주소(LK_FORBID)가 아님
#   prepare <작업폴더>                      작업폴더를 비우고 다시 만듦 (대상 확인 통과 시에만)
#   verify-set <작업폴더>                   전송된 자료가 manifest 와 정확히 같은지: 해시 일치 + 파일 목록 일치(여분 파일 없음)
#   inject <방식> <작업폴더> <기준백업이름>  시험용 고장 주입 (도구 판정이 잘못 통과하지 않는지 확인하는 용도)
#            방식: corrupt | base-wal-missing | partial-missing | tail-wal-missing | sync-leftover
#   restore <작업폴더> <기준백업이름> <제한초>  기준 백업 + 보관 WAL 을 끝까지 적용해 쓰기 가능한 primary 로 올림
#   check                                   복원본 확인 (읽기 전용)
#   hashes                                  표 내용 해시 (db-1 과 복원본에서 같은 코드로 계산, 읽기 전용, 대상 확인 없음)
# 환경 변수: LK_DRY=1 이면 대상 확인까지만 하고 바꾸지 않음. LK_ROLE_FILE·LK_SELF_IPS 는 로컬 시험용.
# 운영 VM 에는 실행하지 않는다. 지우는 단계(prepare, inject, restore)는 대상 확인을 통과해야만 진행한다.
set -uo pipefail

PGV=16
CL=main
DATA="/var/lib/postgresql/${PGV}/${CL}"
SEG_BYTES=16777216
STAGE="/var/lib/postgresql/lk-restore-walstage"
LOG="/var/log/postgresql/postgresql-${PGV}-${CL}.log"
PHASE="${1:-}"
[ $# -gt 0 ] && shift

pgq() { runuser -u postgres -- psql -X -Atq "$@"; }
secs() { awk -v a="$1" -v b="$2" 'BEGIN { printf "%.2f", b - a }'; }

guard() {
  local role ip f
  local -a forbid selfs
  role=$(cat "${LK_ROLE_FILE:-/etc/lootkeeper-role}" 2>/dev/null || echo "?")
  [ "$role" = restore ] || { echo "GUARD_NG 역할 파일이 restore 가 아님 (${role})"; return 1; }
  read -ra forbid <<< "${LK_FORBID:-}"
  [ "${#forbid[@]}" -gt 0 ] || { echo "GUARD_NG 운영 VM 주소 목록(LK_FORBID)이 비어 있음"; return 1; }
  read -ra selfs <<< "${LK_SELF_IPS:-$(hostname -I)}"
  [ "${#selfs[@]}" -gt 0 ] || { echo "GUARD_NG 이 VM 의 주소를 읽지 못함"; return 1; }
  for ip in "${selfs[@]}"; do
    for f in "${forbid[@]}"; do
      [ "$ip" != "$f" ] || { echo "GUARD_NG 이 VM 의 주소가 운영 VM 주소와 같음"; return 1; }
    done
  done
  echo "GUARD_OK role=restore"
}

phase_prepare() {
  local W="$1"
  guard || return 2
  [ -n "$W" ] && [ "$W" != / ] || { echo "PREPARE_NG 작업폴더 값이 이상함"; return 2; }
  [ "${LK_DRY:-0}" != 1 ] || { echo "DRY 작업폴더(${W})를 비우고 다시 만들 예정"; return 0; }
  rm -rf "$W" && mkdir -p "$W" && chmod 700 "$W" || { echo "PREPARE_NG"; return 1; }
  echo "PREPARE_OK"
}

phase_verify_set() {
  local W="$1" bad=0 n
  cd "$W" 2>/dev/null || { echo "SET_NG 작업폴더가 없음"; return 1; }
  [ -f manifest.sha256 ] || { echo "SET_NG manifest 가 없음"; return 1; }
  n=$(wc -l < manifest.sha256 | tr -d ' ')
  if ! sha256sum --quiet -c manifest.sha256 > .verify.out 2>&1; then
    echo "SET_NG 해시가 다르거나 파일이 없음 (${n}개 중)"
    head -3 .verify.out | sed 's/^/  /'
    bad=1
  fi
  sed 's/^[0-9a-f]\{64\}  //' manifest.sha256 | sort > .list.manifest
  find base wal -type f | sort > .list.actual
  if ! diff -q .list.manifest .list.actual > /dev/null; then
    echo "SET_NG 파일 목록이 manifest 와 다름 (여분 또는 누락)"
    diff .list.manifest .list.actual | head -4 | sed 's/^/  /'
    bad=1
  fi
  [ "$bad" = 0 ] || return 1
  echo "SET_OK files=${n}"
}

phase_inject() {
  local mode="${1:-}" W="${2:-}" B="${3:-}" f n base_max
  guard || return 2
  [ "${LK_DRY:-0}" != 1 ] || { echo "DRY 고장 주입(${mode})은 하지 않음"; return 0; }
  case "$mode" in
    corrupt)
      f=$(find "$W/base/$B/base" -type f -size +0 | sort | head -1)
      [ -n "$f" ] || { echo "INJECT_NG 바꿀 파일이 없음"; return 1; }
      python3 -I -c "import sys; p=open(sys.argv[1],'r+b'); b=p.read(1); p.seek(0); p.write(bytes([b[0] ^ 0xff])); p.close()" "$f" \
        || { echo "INJECT_NG"; return 1; }
      echo "INJECT corrupt 데이터 파일 1바이트 변경" ;;
    base-wal-missing)
      n=$(find "$W/base/$B/pg_wal" -maxdepth 1 -type f -name '[0-9A-F]*' | wc -l | tr -d ' ')
      find "$W/base/$B/pg_wal" -maxdepth 1 -type f -name '[0-9A-F]*' -delete
      echo "INJECT base-wal-missing 기준 백업 안의 WAL ${n}개 삭제" ;;
    partial-missing)
      n=$(find "$W/wal" -maxdepth 1 -type f -name '*.partial' | wc -l | tr -d ' ')
      find "$W/wal" -maxdepth 1 -type f -name '*.partial' -delete
      echo "INJECT partial-missing .partial ${n}개 삭제" ;;
    tail-wal-missing)
      base_max=$(find "$W/base/$B/pg_wal" -maxdepth 1 -type f -name '[0-9A-F]*' -printf '%f\n' | sort | tail -1)
      [ -n "$base_max" ] || { echo "INJECT_NG 기준 백업의 WAL 이름을 읽지 못함"; return 1; }
      n=0
      for f in "$W"/wal/*; do
        [ -e "$f" ] || continue
        if [ "$(basename "${f%.partial}")" \> "$base_max" ]; then rm -f "$f"; n=$((n + 1)); fi
      done
      echo "INJECT tail-wal-missing 기준 백업 이후의 보관 WAL ${n}개 삭제" ;;
    sync-leftover)
      echo sync-leftover > "$W/.inject"
      echo "INJECT sync-leftover 복원 시 synchronous_standby_names 를 비우지 않음" ;;
    *) echo "INJECT_NG 알 수 없는 방식: ${mode}"; return 2 ;;
  esac
}

phase_restore() {
  local W="$1" B="$2" TMO="${3:-600}" S f n sz inj sync_val t0 t1 t2 t3 rec i start_rc last_staged end_seg
  guard || return 2
  [ "$(id -u)" = 0 ] || { echo "RESTORE_NG root 로 실행해야 함"; return 2; }
  [ -d "$W/base/$B" ] && [ -d "$W/wal" ] || { echo "RESTORE_NG 기준 백업 또는 WAL 폴더가 없음"; return 2; }
  [ "${LK_DRY:-0}" != 1 ] || { echo "DRY 복원 예정: ${DATA} 를 지우고 base/${B} 를 복사, WAL 은 ${W}/wal 에서 끝까지 적용"; return 0; }

  [ "$DATA" = "/var/lib/postgresql/16/main" ] || { echo "RESTORE_NG 데이터 폴더 값이 예상과 다름"; return 2; }
  t0=$(date +%s.%N)
  S="$STAGE"
  rm -rf "$S" && mkdir -p "$S" && chown postgres:postgres "$S" && chmod 700 "$S" || { echo "RESTORE_NG WAL 준비 폴더를 만들지 못함"; return 1; }
  for f in "$W"/wal/*; do
    [ -e "$f" ] || continue
    n=$(basename "$f")
    case "$n" in
      *.partial)
        sz=$(stat -c %s "$f")
        if [ "$sz" != "$SEG_BYTES" ]; then echo "RESTORE_NG .partial 크기가 16MiB 가 아님 (${n}, ${sz} 바이트) → 완성 파일로 쓰지 않음"; return 2; fi
        [ ! -e "$W/wal/${n%.partial}" ] || { echo "RESTORE_NG 같은 세그먼트의 완성 파일과 .partial 이 함께 있음"; return 2; }
        cp "$f" "$S/${n%.partial}" || return 1
        echo "PARTIAL_USED ${n} 크기 ${sz}" ;;
      *) cp "$f" "$S/$n" || return 1 ;;
    esac
  done
  chown -R postgres:postgres "$S"
  last_staged=$(find "$S" -maxdepth 1 -type f -name '[0-9A-F]*' -printf '%f\n' | sort | tail -1)
  [ -n "$last_staged" ] || { echo "RESTORE_NG 적용할 WAL 이 하나도 없음"; return 2; }
  t1=$(date +%s.%N)
  if pg_ctlcluster "$PGV" "$CL" status > /dev/null 2>&1; then
    pg_ctlcluster "$PGV" "$CL" stop -m fast || { echo "RESTORE_NG 기존 클러스터를 멈추지 못함"; return 1; }
  fi
  rm -rf "$DATA" && mkdir -p "$DATA" && cp -a "$W/base/$B/." "$DATA/" || { echo "RESTORE_NG 복사 실패"; return 1; }
  chown -R postgres:postgres "$DATA" && chmod 700 "$DATA"
  rm -f "$DATA/postmaster.pid" "$DATA/standby.signal"
  t2=$(date +%s.%N)

  inj=$(cat "$W/.inject" 2>/dev/null || echo none)
  sync_val=""
  [ "$inj" != sync-leftover ] || sync_val="db2"
  {
    echo "# 복원 시험용 최소 설정. 원본의 auto.conf(동기 복제 이름·WAL 보관 설정 등)는 쓰지 않는다"
    echo "synchronous_standby_names = '${sync_val}'"
    echo "restore_command = 'cp ${S}/%f \"%p\"'"
  } > "$DATA/postgresql.auto.conf"
  chown postgres:postgres "$DATA/postgresql.auto.conf"
  runuser -u postgres -- touch "$DATA/recovery.signal"

  : > "$LOG" 2>/dev/null
  pg_ctlcluster "$PGV" "$CL" start; start_rc=$?
  echo "START_RC ${start_rc}"
  rec=t
  for i in $(seq 1 "$TMO"); do
    rec=$(pgq -d postgres -c "SELECT pg_is_in_recovery()" 2>/dev/null)
    [ "$rec" != f ] || break
    sleep 1
  done
  t3=$(date +%s.%N)
  echo "T_WAL_STAGE $(secs "$t0" "$t1")"
  echo "T_COPY $(secs "$t1" "$t2")"
  echo "T_RECOVER $(secs "$t2" "$t3")"
  echo "T_TOTAL $(secs "$t0" "$t3")"
  if [ "$rec" != f ]; then
    echo "PROMOTED no (${TMO}초 안에 복구가 끝나지 않음)"
    tail -6 "$LOG" 2>/dev/null | sed 's/^/  로그: /'
    return 1
  fi
  echo "PROMOTED yes"
  end_seg=$(pgq -d postgres -c "SELECT pg_walfile_name(pg_current_wal_lsn())" 2>/dev/null)
  echo "STAGED_LAST_SEG ${last_staged}"
  echo "REPLAY_END_SEG ${end_seg}"
  if [ -z "$end_seg" ] || [ "${end_seg:8}" \< "${last_staged:8}" ]; then
    echo "REPLAY_NG 복구가 보관 WAL 의 끝까지 가지 못함 (시점이 기준 백업 쪽에 머문 것으로 봄)"
    tail -6 "$LOG" 2>/dev/null | sed 's/^/  로그: /'
    return 1
  fi
  echo "REPLAY_OK"
}

hash_one() {  # $1=DB $2=표 $3=정렬 열
  local out
  out=$(pgq -d "$1" -c "SET TimeZone='UTC'" -c "SELECT count(*) || ' ' || coalesce(md5(string_agg(t::text, E'\\n' ORDER BY $3)), '-') FROM $2 t" 2>&1) \
    && echo "HASH $1.$2 ${out}" || { echo "HASH_ERR $1.$2"; echo "HASH_MSG $1.$2 $(printf '%s' "$out" | head -1)"; }
}

phase_hashes() {
  hash_one lootkeeper events event_id
  hash_one gamedb grants event_id
  hash_one gamedb inventory "user_id, item_id"
}

phase_check() {
  local rec m cols listen_all w
  rec=$(pgq -d postgres -c "SELECT pg_is_in_recovery()" 2>/dev/null || echo "?")
  echo "IN_RECOVERY ${rec}"
  w=$(timeout 5 runuser -u postgres -- psql -X -Atq -d postgres -c "CREATE TABLE IF NOT EXISTS lk_restore_probe(x int); INSERT INTO lk_restore_probe VALUES (1)" > /dev/null 2>&1 && echo yes || echo no)
  echo "WRITE_OK ${w}"
  if m=$(pgq -d backup_probe -c "SELECT count(*), coalesce(max(n), 0), coalesce(min(n), 0), (max(n) - min(n) + 1 = count(*)), coalesce(extract(epoch from max(written_at))::text, '0') FROM marks" 2>/dev/null) && [ -n "$m" ]; then
    echo "MARKS ${m}"
  else
    echo "MARKS_MISSING backup_probe 또는 marks 표가 복원본에 없음"
  fi
  phase_hashes
  [ ! -e "$DATA/standby.signal" ] && echo "STANDBY_SIGNAL absent" || echo "STANDBY_SIGNAL present"
  [ -z "$(pgq -d postgres -c 'SHOW primary_conninfo' 2>/dev/null)" ] && echo "PRIMARY_CONNINFO empty" || echo "PRIMARY_CONNINFO set"
  if command -v ss > /dev/null 2>&1; then
    listen_all=$(ss -Hltn | awk '$4 ~ /:5432$/ && $4 !~ /^127\./ && $4 !~ /^\[::1\]/ {print $4}' | wc -l | tr -d ' ')
    [ "$listen_all" = 0 ] && echo "LISTEN loopback-only" || echo "LISTEN non-loopback ${listen_all}"
  else
    echo "LISTEN unknown (ss 명령이 없음)"
  fi
  if [ -n "${LK_DB1:-}" ]; then
    timeout 3 bash -c "</dev/tcp/${LK_DB1}/5432" 2> /dev/null
    case $? in 0) echo "REACH_DB1 open" ;; 124) echo "REACH_DB1 blocked" ;; *) echo "REACH_DB1 refused" ;; esac
  fi
  echo "DATA_MB $(du -sm "$DATA" 2>/dev/null | cut -f1)"
}

case "$PHASE" in
  guard) guard ;;
  prepare) phase_prepare "${1:?작업폴더}" ;;
  verify-set) phase_verify_set "${1:?작업폴더}" ;;
  inject) phase_inject "${1:-}" "${2:-}" "${3:-}" ;;
  restore) phase_restore "${1:?작업폴더}" "${2:?기준백업이름}" "${3:-600}" ;;
  check) phase_check ;;
  hashes) phase_hashes ;;
  *) echo "알 수 없는 단계: ${PHASE}"; exit 2 ;;
esac
