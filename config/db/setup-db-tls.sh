#!/usr/bin/env bash
# PostgreSQL TLS 단계 적용 (db-1 primary, db-2 standby). setup-db.sh 를 다시 돌리지 않는 별도 변경
#
#   bash config/db/setup-db-tls.sh <단계> <DB1_IP> <DB2_IP>            ← 바꿀 내용만 보여 줌 (plan)
#   bash config/db/setup-db-tls.sh <단계> <DB1_IP> <DB2_IP> --apply    ← 적용 + 자동 판정 (실패하면 그 단계를 되돌림)
#   bash config/db/setup-db-tls.sh status <DB1_IP> <DB2_IP>            ← 읽기 전용 상태 확인
#
# 단계 (이 순서로. 앞 단계가 끝나야 다음 단계에서 접속이 끊기지 않는다)
#   certs        두 서버에 시험용 CA 가 발급한 서버 인증서 설치, conf.d/lootkeeper-tls.conf 로 지정, TLS 1.2 이상만, reload
#                판정은 reload 결과가 아니라 "새 연결"에서: 실제 제공 인증서 지문 = 새 인증서, CA 검증·IP 일치, TLS 버전
#                (잘못된 인증서는 reload 가 성공해도 무시되고 옛 인증서가 계속 쓰인다 — 로컬에서 확인)
#   replication  db-2 의 primary_conninfo 에 sslmode=verify-full sslrootcert=<CA> 추가 → reload (DB 재시작 없음, WAL receiver 만 재접속)
#                판정: WAL receiver 가 새 연결로 바뀜, 그 연결이 TLS, verify-full, 동기 복제 sync. 재접속 동안 쓰기 대기 시간 측정
#   enforce      두 서버의 우리 pg_hba 블록(lootkeeper, lootkeeper-audit)에서 host → hostssl (암호화 없는 접속 거부), reload
#                판정: pg_hba 오류 0, hostssl 규칙 수, 복제를 일부러 끊었다가 새 연결로 다시 붙는지(TLS·sync), 평문 접속 거부
# 공통: 적용 전 역할 확인(db-1 primary, db-2 standby, sync), 바꾸는 파일은 실행마다 새 폴더에 보관(보관 실패 시 바꾸기 전에 중단),
#       키는 ssh 표준 입력으로만 보내고 임시 폴더는 끝나면 지운다
set -euo pipefail
STAGE_NAME="${1:?단계 필요: certs | replication | enforce | status}"; DB1="${2:?DB1_IP 필요}"; DB2="${3:?DB2_IP 필요}"; MODE="${4:-plan}"
[ "$MODE" = "plan" ] || [ "$MODE" = "--apply" ] || { echo "네 번째 인자는 없거나 --apply"; exit 1; }
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
TLS="$ROOT/secrets/tls"
DB1_PORT="${DB1_PORT:-5432}"   # db-2 에서 db-1 로 접속할 때의 포트 (두 서버 모두 5432)
O=(-o BatchMode=yes -o ConnectTimeout=10 -o LogLevel=ERROR)
# 원격 기본값 (시험 환경에서는 ssh 쪽에서 바꿔 넣는다)
R='PGETC=${PGETC:-/etc/postgresql/16/main}; PGPORT=${PGPORT:-5432}; export PGETC PGPORT;'
vm() { ssh "${O[@]}" "ubuntu@$1" "$R ${*:2}"; }
vmn() { ssh -n "${O[@]}" "ubuntu@$1" "$R ${*:2}"; }
q() { vmn "$1" "sudo -u postgres psql -X -Atq -p \$PGPORT -d postgres -c \"$2\""; }
step() { printf '\n== %s\n' "$*"; }
fp() { openssl x509 -in "$1" -noout -fingerprint -sha256 | cut -d= -f2; }

role_check() {
  r1=$(q "$DB1" "SELECT pg_is_in_recovery()"); r2=$(q "$DB2" "SELECT pg_is_in_recovery()")
  sync=$(q "$DB1" "SELECT sync_state FROM pg_stat_replication WHERE application_name = 'db2'")
  echo "db-1 recovery=$r1 (f), db-2 recovery=$r2 (t), 복제=$sync (sync)"
  [ "$r1" = f ] && [ "$r2" = t ] && [ "$sync" = sync ] || { echo "중단: 역할·복제 상태가 예상과 다름"; exit 1; }
}

served() {  # $1 host → 새 연결에서 실제로 받은 인증서의 지문|CA 검증 결과|TLS 버전 (호스트 자신이 자기 IP 로 접속: ufw 는 lo 를 허용)
  # CA 파일이 아직 없으면(첫 적용 전) 지문만 본다
  vmn "$1" "opt=''; [ -r \$PGETC/tls/ca.crt ] && opt=\"-CAfile \$PGETC/tls/ca.crt -verify_ip $1\";
    out=\$(openssl s_client -starttls postgres -connect $1:\$PGPORT \$opt </dev/null 2>/dev/null);
    f=\$(printf '%s\n' \"\$out\" | openssl x509 -noout -fingerprint -sha256 2>/dev/null | cut -d= -f2);
    v=\$(printf '%s\n' \"\$out\" | grep -m1 'Verify return code' | sed 's/.*code: //');
    p=\$(printf '%s\n' \"\$out\" | grep -m1 -o -E 'New, TLSv1\.[0-9]' | sed 's/New, //');
    echo \"\$f|\$v|\$p\""
}

repl_state() {  # db-1 에서 본 db2 복제 연결: 시작 시각|TLS|버전|sync
  q "$DB1" "SELECT r.backend_start, s.ssl, s.version, r.sync_state FROM pg_stat_replication r JOIN pg_stat_ssl s USING (pid) WHERE r.application_name = 'db2'"
}

plain_try() {  # db-2 → db-1 로 암호화 없이 복제 연결을 시도하고 서버 응답 첫 줄 (비밀번호는 주지 않는다)
  vmn "$DB2" "psql 'host=$DB1 port=$DB1_PORT user=replicator replication=true dbname=replication sslmode=disable connect_timeout=5' -w -c IDENTIFY_SYSTEM 2>&1 | grep -v '^\s*$' | head -1" || true
}

wait_repl_new() {  # $1 = 이전 backend_start("" 이면 연결이 없던 상태) → 새 연결이 TLS·sync 로 붙을 때까지 (실제 시각 기준 최대 30초)
  # 동기 복제 커밋을 2초 제한으로 반복해 쓰기 대기 시간을 잰다. 복제가 끊긴 동안 커밋은 멈추므로 2초 = "대기 중(2초 이상)"
  # 측정은 실제 행을 쓰는 커밋으로 한다. SELECT txid_current() 는 standby 가 없어도 기다리지 않아 측정이 되지 않았다(로컬에서 확인)
  local before="$1" t0 now st d max=0 n=0 stalled=0
  t0=$(date +%s)
  while [ $(( $(date +%s) - t0 )) -lt 30 ]; do
    d=$(vmn "$DB1" "s=\$(date +%s%N); timeout 2 sudo -u postgres psql -X -Atq -p \$PGPORT -d postgres -c 'INSERT INTO lk_sync_probe DEFAULT VALUES' >/dev/null 2>&1; rc=\$?; e=\$(date +%s%N); echo \$(( (e - s) / 1000000 )) \$rc")
    [ "${d##* }" != 0 ] && stalled=$((stalled + 1))
    d=${d%% *}; [ "$d" -gt "$max" ] && max=$d; n=$((n + 1))
    st=$(repl_state || true)
    if [ -n "$st" ] && [ "${st%%|*}" != "$before" ] && [ "$(echo "$st" | cut -d'|' -f2)" = t ] && [ "${st##*|}" = sync ]; then
      echo "  새 복제 연결: $(echo "$st" | cut -d'|' -f2-) ($(( $(date +%s) - t0 ))초 안에 확인, 동기 복제 커밋 ${n}회 중 최대 ${max} ms, 2초 넘게 멈춘 커밋 ${stalled}회)"
      return 0
    fi
    sleep 0.5
  done
  echo "  30초 안에 새 복제 연결이 TLS·sync 로 붙지 않음 (마지막 상태: ${st:-연결 없음}, 2초 넘게 멈춘 커밋 ${stalled}회)"; return 1
}

backup_remote() {  # 원격에서 실행할 보관 함수 정의 (보관 실패 시 바꾸기 전에 중단)
  cat <<'SH'
B=$(mktemp -d "/var/backups/lootkeeper-pg-$(date +%Y%m%d-%H%M%S)-XXXX") || { echo "  보관 폴더 실패 → 중단"; exit 1; }
keep() { for f in "$@"; do n=$(echo "$f" | tr '/' '_'); if [ -e "$f" ]; then cp -a "$f" "$B/$n" || { echo "  보관 실패: $f → 중단"; exit 1; }; else touch "$B/$n.absent" || exit 1; fi; done; }
putback() { for f in "$@"; do n=$(echo "$f" | tr '/' '_'); if [ -e "$B/$n.absent" ]; then rm -f "$f"; else cp -a "$B/$n" "$f"; fi; done; }
SH
}

case "$STAGE_NAME" in
status)
  step "상태 (읽기 전용)"
  for pair in "db-1:$DB1" "db-2:$DB2"; do
    n=${pair%%:*}; h=${pair#*:}
    echo "[$n] ssl=$(q "$h" "SHOW ssl"), 인증서 파일=$(q "$h" "SHOW ssl_cert_file"), 최소 버전=$(q "$h" "SHOW ssl_min_protocol_version")"
    echo "     새 연결에서 받은 인증서: $(served "$h" | awk -F'|' '{print "지문 " substr($1,1,23) "… / CA 검증 " $2 " / " $3}')"
    [ -f "$TLS/$n.crt" ] && echo "     기대 지문(secrets/tls/$n.crt): $(fp "$TLS/$n.crt" | cut -c1-23)…"
    echo "     우리 pg_hba 규칙 형태: $(vmn "$h" "sudo sed -n '/# BEGIN lootkeeper/,/# END lootkeeper/p' \$PGETC/pg_hba.conf | grep -v '^#' | awk '{print \$1}' | sort | uniq -c | tr '\n' ' '")"
  done
  echo "[복제] db-1 에서 본 db2 연결: $(repl_state)"
  echo "[복제] db-2 접속 설정의 sslmode: $(q "$DB2" "SELECT conninfo FROM pg_stat_wal_receiver" | grep -o 'sslmode=[a-z-]*' || echo '지정 안 함(기본 prefer)')"
  exit 0 ;;
certs|replication|enforce) ;;
*) echo "알 수 없는 단계: $STAGE_NAME"; exit 1 ;;
esac

step "0. 역할 확인"
role_check
if [ "$MODE" = "--apply" ] && [ "$STAGE_NAME" != certs ]; then
  # 쓰기 대기 측정용 표 (관리용 postgres DB, 앱 DB 아님). 복제가 sync 인 지금 만든다 (만드는 것도 standby 확인을 기다리므로)
  q "$DB1" "CREATE TABLE IF NOT EXISTS lk_sync_probe (at timestamptz NOT NULL DEFAULT now())" >/dev/null
fi

# ---------------------------------------------------------------- certs
if [ "$STAGE_NAME" = certs ]; then
  for f in ca.crt db-1.crt db-1.key db-2.crt db-2.key; do [ -f "$TLS/$f" ] || { echo "중단: secrets/tls/$f 없음 → config/tls/make-certs.sh 먼저"; exit 1; }; done
  for n in db-1 db-2; do openssl verify -CAfile "$TLS/ca.crt" "$TLS/$n.crt" >/dev/null || { echo "중단: $n.crt 가 CA 로 검증되지 않음"; exit 1; }; done
  if [ "$MODE" = plan ]; then
    step "plan (아직 아무것도 바꾸지 않음)"
    for pair in "db-2:$DB2" "db-1:$DB1"; do
      n=${pair%%:*}; h=${pair#*:}
      echo "- $n: \$PGETC/tls/{server.crt,server.key,ca.crt} 설치 (키 postgres 600), conf.d/lootkeeper-tls.conf 작성 후 reload"
      echo "    ssl = on / ssl_cert_file·ssl_key_file = tls/ 의 파일 / ssl_min_protocol_version = 'TLSv1.2'"
      echo "    기대 지문 $(fp "$TLS/$n.crt" | cut -c1-23)…  지금 제공 중: $(served "$h" | cut -c1-23)…"
    done
    echo "  순서: db-2 → db-1. 새 연결에서 지문이 다르면 그 서버를 보관본으로 되돌리고 중단"
    echo "  되돌림은 서버 단위: 먼저 성공한 서버는 새 인증서를 유지 (두 인증서 모두 유효해 서비스 영향 없음, 고쳐서 다시 실행하면 맞춰짐)"
    exit 0
  fi
  for pair in "db-2:$DB2" "db-1:$DB1"; do
    n=${pair%%:*}; h=${pair#*:}
    step "$n 인증서 적용"
    STG=/root/lk-pgtls-stage
    vm "$h" "sudo rm -rf $STG && sudo install -d -m 700 $STG"
    vm "$h" "sudo tee $STG/server.crt >/dev/null" < "$TLS/$n.crt"
    vm "$h" "sudo tee $STG/ca.crt >/dev/null" < "$TLS/ca.crt"
    vm "$h" "sudo sh -c 'umask 077; cat > $STG/server.key'" < "$TLS/$n.key"
    { backup_remote; cat <<SH
STG=$STG
trap 'rm -rf "\$STG"' EXIT
T=\$PGETC/tls; C=\$PGETC/conf.d/lootkeeper-tls.conf
grep -q "^include_dir = 'conf.d'" \$PGETC/postgresql.conf || { echo "  중단: postgresql.conf 에 include_dir 'conf.d' 없음"; exit 1; }
keep "\$T/server.crt" "\$T/server.key" "\$T/ca.crt" "\$C"
echo "  보관: \$B"
install -d -o postgres -g postgres -m 755 "\$T"   # 폴더는 공개(인증서·CA), 키 파일만 600
install -o postgres -g postgres -m 644 "\$STG/server.crt" "\$T/server.crt"
install -o postgres -g postgres -m 644 "\$STG/ca.crt" "\$T/ca.crt"
install -o postgres -g postgres -m 600 "\$STG/server.key" "\$T/server.key"
printf '%s\n' "# 관리: config/db/setup-db-tls.sh certs" "ssl = on" "ssl_cert_file = '\$T/server.crt'" "ssl_key_file = '\$T/server.key'" "ssl_min_protocol_version = 'TLSv1.2'" > "\$C"
chown postgres:postgres "\$C"; chmod 644 "\$C"
systemctl reload postgresql || { putback "\$T/server.crt" "\$T/server.key" "\$T/ca.crt" "\$C"; systemctl reload postgresql; echo "  reload 실패 → 되돌림"; exit 1; }
echo "\$B" > /root/lk-pgtls-last-backup
echo "  설치·reload 완료 (판정은 새 연결에서)"
SH
    } | vm "$h" "sudo -E bash -s"
    sleep 1
    want=$(fp "$TLS/$n.crt"); got=$(served "$h")
    echo "  새 연결: 지문 $(echo "$got" | cut -d'|' -f1 | cut -c1-23)… / CA 검증 $(echo "$got" | cut -d'|' -f2) / $(echo "$got" | cut -d'|' -f3)"
    echo "  기대:     지문 ${want:0:23}… / CA 검증 0 (ok) / TLSv1.2 이상"
    if [ "$(echo "$got" | cut -d'|' -f1)" = "$want" ] && [ "$(echo "$got" | cut -d'|' -f2)" = "0 (ok)" ] && [[ "$(echo "$got" | cut -d'|' -f3)" =~ ^TLSv1\.[23]$ ]]; then
      echo "  [OK] $n 새 인증서 적용 확인"
    else
      echo "  [NG] $n 새 연결에서 새 인증서가 확인되지 않음 → 되돌림"
      { backup_remote | sed '1,2d'; cat <<'SH'
B=$(cat /root/lk-pgtls-last-backup); T=$PGETC/tls; C=$PGETC/conf.d/lootkeeper-tls.conf
putback "$T/server.crt" "$T/server.key" "$T/ca.crt" "$C"; systemctl reload postgresql; echo "  ↩ 보관본($B)으로 되돌림"
SH
      } | vm "$h" "sudo -E bash -s"
      echo "  되돌린 뒤 제공 인증서: $(served "$h" | cut -c1-23)…"
      exit 1
    fi
  done
  step "판정"
  s=$(q "$DB1" "SELECT sync_state FROM pg_stat_replication WHERE application_name = 'db2'"); echo "  동기 복제: $s"
  [ "$s" = sync ] && echo "판정: 통과 - 두 서버 모두 새 연결에서 새 인증서·CA 검증·TLS 1.2 이상 확인" || { echo "판정: 실패 (복제 상태)"; exit 1; }
fi

# ---------------------------------------------------------------- replication
if [ "$STAGE_NAME" = replication ]; then
  OLD=$(q "$DB2" "SHOW primary_conninfo")
  BASE=$(echo "$OLD" | sed -E 's/ ?sslmode=[^ ]*//; s/ ?sslrootcert=[^ ]*//')
  NEW="$BASE sslmode=verify-full sslrootcert=$(vmn "$DB2" 'echo $PGETC')/tls/ca.crt"
  echo "현재 db-2 primary_conninfo: $OLD"
  echo "바꿀 값:                  $NEW"
  echo "현재 복제 연결(db-1 에서): $(repl_state)"
  vmn "$DB2" "sudo test -f \$PGETC/tls/ca.crt" || { echo "중단: db-2 에 CA 파일 없음 → certs 단계 먼저"; exit 1; }
  if [ "$MODE" = plan ]; then
    step "plan (아직 아무것도 바꾸지 않음)"
    echo "- db-2: ALTER SYSTEM SET primary_conninfo = <바꿀 값>, SELECT pg_reload_conf() (DB 재시작 없음, WAL receiver 만 재접속)"
    echo "- 재접속 동안 동기 복제 커밋이 잠시 기다릴 수 있음 → 커밋 대기 시간 측정"
    echo "- 30초 안에 새 연결이 TLS·sync 로 붙지 않으면 원래 값으로 되돌림"
    echo "  ⚠ 실패하면 되돌릴 때까지 최대 약 30초 + 복구 시간 동안 동기 복제 쓰기(웹훅 접수 커밋)가 멈출 수 있음 → 접수가 적은 시간에 실행"
    exit 0
  fi
  step "적용"
  BEFORE=$(repl_state | cut -d'|' -f1)
  vmn "$DB2" "sudo mkdir -p /var/backups && echo '$OLD' | sudo tee /var/backups/lootkeeper-primary_conninfo.before >/dev/null" && echo "  이전 값 보관: /var/backups/lootkeeper-primary_conninfo.before"
  printf "\\\\set ci '%s'\nALTER SYSTEM SET primary_conninfo = :'ci';\nSELECT pg_reload_conf();\n" "$NEW" | vm "$DB2" "sudo -u postgres psql -X -q -v ON_ERROR_STOP=1 -p \$PGPORT" >/dev/null && echo "  db-2 설정 변경·reload"
  if wait_repl_new "$BEFORE"; then
    mode=$(q "$DB2" "SELECT conninfo FROM pg_stat_wal_receiver" | grep -o 'sslmode=[a-z-]*' || true)
    step "판정"
    echo "  db-2 WAL receiver 접속 설정: $mode (기대 sslmode=verify-full)"
    [ "$mode" = sslmode=verify-full ] && echo "판정: 통과 - 복제가 새 연결에서 CA 로 primary 인증서를 검증하며 TLS·sync" || { echo "판정: 실패"; exit 1; }
  else
    printf "\\\\set ci '%s'\nALTER SYSTEM SET primary_conninfo = :'ci';\nSELECT pg_reload_conf();\n" "$OLD" | vm "$DB2" "sudo -u postgres psql -X -q -v ON_ERROR_STOP=1 -p \$PGPORT" >/dev/null
    echo "  ↩ primary_conninfo 를 이전 값으로 되돌림 → 복제 복구 확인"
    wait_repl_new "" || echo "  ↩ 복구도 확인되지 않음 → db-2 로그와 pg_stat_wal_receiver 를 직접 확인할 것"
    echo "판정: 실패 (설정은 이전 값으로 되돌림)"; exit 1
  fi
fi

# ---------------------------------------------------------------- enforce
if [ "$STAGE_NAME" = enforce ]; then
  for pair in "db-1:$DB1" "db-2:$DB2"; do
    h=${pair#*:}; echo "[${pair%%:*}] 바꿀 규칙 (우리 블록의 host 줄):"
    vmn "$h" "sudo sed -n '/# BEGIN lootkeeper/,/# END lootkeeper/p' \$PGETC/pg_hba.conf | grep '^host '" | sed 's/^/    /' || echo "    없음 (이미 hostssl)"
  done
  if [ "$MODE" = plan ]; then
    step "plan (아직 아무것도 바꾸지 않음)"
    echo "- 두 서버: 위 줄의 host → hostssl, reload. pg_hba 에 오류 줄이 생기면 그 서버를 되돌림"
    echo "- 확인: 복제 연결을 일부러 끊어 새 연결이 hostssl 규칙으로 다시 붙는지(TLS·sync, 커밋 대기 시간 측정),"
    echo "  ⚠ 끊는 동안 동기 복제 쓰기가 잠깐 멈춤 (로컬 시험 약 0.1초)"
    echo "        db-2 에서 db-1 로 암호화 없이(sslmode=disable) 복제 연결 → 서버가 'no encryption' 으로 거부하는지"
    exit 0
  fi
  PRE=$(plain_try)
  echo "적용 전 평문 복제 연결 시도(대조군): $PRE"
  for pair in "db-2:$DB2" "db-1:$DB1"; do
    n=${pair%%:*}; h=${pair#*:}
    step "$n pg_hba: host → hostssl"
    { backup_remote; cat <<'SH'
H=$PGETC/pg_hba.conf
keep "$H"; echo "  보관: $B"
before=$(sed -n '/# BEGIN lootkeeper/,/# END lootkeeper/p' "$H" | grep -c '^host ' || true)
sed -i '/# BEGIN lootkeeper/,/# END lootkeeper/ s/^host /hostssl /' "$H"
systemctl reload postgresql || { putback "$H"; systemctl reload postgresql; echo "  reload 실패 → 되돌림"; exit 1; }
sleep 1
err=$(sudo -u postgres psql -X -Atq -p $PGPORT -c "SELECT count(*) FROM pg_hba_file_rules WHERE error IS NOT NULL")
# 우리 계정 이름이 적힌 줄만 보면 사용자 'all' 인 기본 규칙을 놓친다 → 루프백을 뺀 모든 평문(host) 규칙을 센다
plain=$(sudo -u postgres psql -X -Atq -p $PGPORT -c "SELECT count(*) FROM pg_hba_file_rules WHERE type = 'host' AND address NOT IN ('127.0.0.1', '::1')")
loop=$(sudo -u postgres psql -X -Atq -p $PGPORT -c "SELECT count(*) FROM pg_hba_file_rules WHERE type = 'host' AND address IN ('127.0.0.1', '::1')")
if [ "$err" != 0 ] || [ "$plain" != 0 ]; then putback "$H"; systemctl reload postgresql; echo "  [NG] pg_hba 오류 줄 $err, 루프백 밖 평문(host) 규칙 $plain → 되돌림"; exit 1; fi
echo "  [OK] 바꾼 줄 $before 개, pg_hba 오류 0, 루프백 밖 평문(host) 규칙 0 (루프백 평문 규칙 $loop 개는 서버 자신의 관리 접속용 Ubuntu 기본값)"
SH
    } | vm "$h" "sudo -E bash -s"
  done
  step "확인: 복제를 끊었다가 새 연결로 다시 붙는지 (hostssl 규칙으로)"
  BEFORE=$(repl_state | cut -d'|' -f1)
  q "$DB1" "SELECT pg_terminate_backend(pid) FROM pg_stat_replication WHERE application_name = 'db2'" >/dev/null && echo "  db-1 에서 db2 복제 연결 종료"
  fail=0; wait_repl_new "$BEFORE" || fail=1
  step "확인: 암호화 없는 접속 거부 (db-2 → db-1 복제 연결, sslmode=disable)"
  # 허용 규칙이 실제로 있는 조합(복제 연결, replicator, db-2 주소)으로 시험해야 의미가 있다.
  # 적용 전에는 규칙이 맞아 비밀번호 단계로 넘어가고(여기서는 비밀번호를 주지 않음), 적용 후에는 "no encryption" 으로 거부된다
  r=$(plain_try)
  echo "  적용 후: $r"
  echo "  (적용 전: $PRE)"
  echo "$r" | grep -q 'no encryption' && echo "  [OK] 서버가 평문 접속을 pg_hba 로 거부" || { echo "  [NG] 평문 접속 거부가 확인되지 않음"; fail=1; }
  echo
  [ $fail = 0 ] && echo "판정: 통과 - 우리 계정은 TLS 로만 접속 가능, 복제 새 연결도 TLS·sync" || { echo "판정: 실패 (위 항목)"; exit 1; }
fi
