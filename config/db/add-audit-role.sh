#!/usr/bin/env bash
# 대조 전용 읽기 계정 lk_audit 추가 (setup-db.sh 를 다시 돌리지 않는 별도 변경)
#
#   bash config/db/add-audit-role.sh <DB1_IP> <DB2_IP> "<WORKER1_IP> <WORKER2_IP> <WORKER3_IP>"           ← 바꿀 내용만 보여 줌 (plan)
#   bash config/db/add-audit-role.sh <DB1_IP> <DB2_IP> "<WORKER1_IP> <WORKER2_IP> <WORKER3_IP>" --apply   ← 실제 적용
#
# 하는 일
#   0. 역할 확인: db-1 = primary, db-2 = standby, 동기 복제 sync 가 아니면 중단 (전환 뒤 잘못된 서버에 적용 방지)
#   1. 비밀번호: secrets/db.env 에 AUDIT_PW 가 없으면 만든다 (저장소 밖, 권한 600)
#   2. db-1 에 config/db/audit-role.sql 적용 (계정·권한. standby 에는 복제로 전달)
#   3. 두 서버 pg_hba 에 lk_audit 블록 추가 후 reload (재시작 없음, 기존 앱 연결 유지)
#   4. 자동 판정: 권한 9항목(audit-verify.sql), 두 서버의 pg_hba 규칙 수, standby 에 계정 복제 여부. 하나라도 다르면 종료 코드 1
# 건드리지 않는 것: 기존 데이터, 앱 계정, 복제 설정, setup-db.sh 가 넣은 pg_hba 블록
set -euo pipefail

DB1="${1:?DB1_IP 필요}"; DB2="${2:?DB2_IP 필요}"; WORKERS="${3:?워커 IP 목록 필요}"; MODE="${4:-plan}"
[ "$MODE" = "plan" ] || [ "$MODE" = "--apply" ] || { echo "네 번째 인자는 없거나 --apply"; exit 1; }
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SECRETS="$ROOT/secrets/db.env"
PGETC=/etc/postgresql/16/main
SSH="ssh -o BatchMode=yes -o ConnectTimeout=10"
step() { printf '\n== %s\n' "$*"; }
q() { $SSH "ubuntu@$1" "sudo -u postgres psql -X -Atq -c \"$2\""; }

step "0. 역할 확인"
r1=$(q "$DB1" "SELECT pg_is_in_recovery()"); r2=$(q "$DB2" "SELECT pg_is_in_recovery()")
sync=$(q "$DB1" "SELECT sync_state FROM pg_stat_replication WHERE application_name = 'db2'")
echo "db-1 recovery=$r1 (f 여야 함), db-2 recovery=$r2 (t 여야 함), 복제=$sync (sync 여야 함)"
[ "$r1" = "f" ] && [ "$r2" = "t" ] && [ "$sync" = "sync" ] || { echo "중단: 역할·복제 상태가 예상과 다름"; exit 1; }

NW=$(echo $WORKERS | wc -w | tr -d ' ')
HBA="# BEGIN lootkeeper-audit"
for w in $WORKERS; do HBA="$HBA
hostssl lootkeeper,gamedb lk_audit $w/32 scram-sha-256"; done   # TLS 접속만 (12/4)
HBA="$HBA
# END lootkeeper-audit"

if [ "$MODE" = "plan" ]; then
  step "plan: 적용하면 바뀌는 것 (아직 아무것도 바꾸지 않음)"
  grep -q '^AUDIT_PW=' "$SECRETS" 2>/dev/null && echo "- 비밀번호: secrets/db.env 의 기존 AUDIT_PW 사용" \
    || echo "- 비밀번호: secrets/db.env 에 AUDIT_PW 를 새로 만들어 추가"
  echo "- db-1 에 실행할 SQL (비밀번호는 표준 입력의 \\set audit_pw 로 전달, 아래에는 나오지 않음):"
  grep -v '^--' "$ROOT/config/db/audit-role.sql" | sed 's/^/    /'
  echo "- db-1, db-2 의 $PGETC/pg_hba.conf 끝에 추가할 블록 (워커 ${NW}대):"
  printf '%s\n' "$HBA" | sed 's/^/    /'
  echo "- 두 서버 postgresql reload (재시작 아님)"
  echo
  echo "확인했으면 같은 명령 끝에 --apply 를 붙여 실행"
  exit 0
fi

step "1. 비밀번호 (secrets/db.env)"
git -C "$ROOT" check-ignore -q "$SECRETS" || { echo "중단: secrets/db.env 가 Git 무시 대상이 아님"; exit 1; }
if ! grep -q '^AUDIT_PW=' "$SECRETS"; then
  (umask 077; echo "AUDIT_PW=$(openssl rand -hex 24)" >> "$SECRETS"); echo "AUDIT_PW 추가 (값은 출력하지 않음)"
else
  echo "기존 AUDIT_PW 사용"
fi
AUDIT_PW=$(grep '^AUDIT_PW=' "$SECRETS" | cut -d= -f2-)

step "2. db-1: 계정·권한 (audit-role.sql)"
{ printf "\\\\set audit_pw '%s'\n" "$AUDIT_PW"; cat "$ROOT/config/db/audit-role.sql"; } \
  | $SSH "ubuntu@$DB1" "sudo -u postgres psql -X -q -v ON_ERROR_STOP=1" && echo "적용"

step "3. pg_hba (두 서버) + reload"
for h in "$DB1" "$DB2"; do
  printf '%s\n' "$HBA" | $SSH "ubuntu@$h" "sudo sed -i '/# BEGIN lootkeeper-audit/,/# END lootkeeper-audit/d' $PGETC/pg_hba.conf \
    && sudo tee -a $PGETC/pg_hba.conf >/dev/null && sudo systemctl reload postgresql" && echo "$h 적용"
done
sleep 2

step "4. 자동 판정"
fail=0
out=$($SSH "ubuntu@$DB1" "sudo -u postgres psql -X" < "$ROOT/config/db/audit-verify.sql")
echo "$out" | sed 's/^/  /'
[ "$(echo "$out" | grep -c '|t$')" -eq 9 ] && ! echo "$out" | grep -q '|f$' || { echo "  → 권한 확인 실패"; fail=1; }
for h in "$DB1" "$DB2"; do
  n=$(q "$h" "SELECT count(*) FROM pg_hba_file_rules WHERE 'lk_audit' = ANY(user_name) AND error IS NULL")
  e=$(q "$h" "SELECT count(*) FROM pg_hba_file_rules WHERE error IS NOT NULL")
  echo "  $h pg_hba: lk_audit 규칙 ${n}개 (기대 ${NW}), 오류 줄 ${e}개 (기대 0)"
  [ "$n" -eq "$NW" ] && [ "$e" -eq 0 ] || fail=1
done
rep=$(q "$DB2" "SELECT count(*) FROM pg_roles WHERE rolname = 'lk_audit'")
echo "  db-2(standby) 에 계정 복제: ${rep} (기대 1)"; [ "$rep" = "1" ] || fail=1
sync=$(q "$DB1" "SELECT sync_state FROM pg_stat_replication WHERE application_name = 'db2'")
echo "  적용 후 복제 상태: $sync (기대 sync)"; [ "$sync" = "sync" ] || fail=1
echo
if [ $fail = 0 ]; then echo "판정: 통과 - lk_audit 추가·권한·접근 규칙 확인"; else echo "판정: 실패 (위 항목 확인)"; exit 1; fi
