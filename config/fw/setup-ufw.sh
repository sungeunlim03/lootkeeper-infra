#!/usr/bin/env bash
# VM 4대 호스트 방화벽(ufw) 설정과 허용·차단 시험 (설계 9장)
#
#   bash config/fw/setup-ufw.sh <관리 출발지> <DB1_IP> <DB2_IP> <LB_IP> <K6_IP> "<WORKER1_IP> <WORKER2_IP> <WORKER3_IP>" [--apply]
#   <관리 출발지> = VM 에서 본 내 PC 주소 (VPN 경유 시 ssh 후 echo $SSH_CLIENT 의 첫 값)
#
# 규칙 (들어오는 연결 기본 차단, 나가는 연결 허용)
#   공통   22/tcp  ← 관리 출발지만
#   db-1·2 5432/tcp ← 워커 3대, 상대 DB (복제·전환 대비)
#   lb     80, 443/tcp ← 어디서나 (서비스 진입점)
#   k6     추가 허용 없음 (나가는 요청만 함)
# 안전장치
#   - 시작 전에 각 VM 에서 본 내 주소가 <관리 출발지> 와 같은지 확인 (다르면 중단 → SSH 잠김 방지)
#   - 켜기 전에 3분 뒤 ufw 를 끄는 예약을 걸고, 켠 뒤 SSH 가 되면 예약을 취소 (잠기면 3분 뒤 자동 복구)
#   - 순서: k6 → lb → db-2 → db-1 (덜 중요한 것부터)
# 판정: 켜기 전·후에 같은 연결 시험을 하고, "허용은 열림 / 차단은 응답 없음" 이 아니면 종료 코드 1
# 범위 밖: 워커 노드(CKS)의 NodePort 직접 접근 차단은 이 스크립트가 다루지 않는다 (남는 위험으로 기록)
set -euo pipefail
ADMIN="${1:?관리 출발지 필요}"; DB1="${2:?}"; DB2="${3:?}"; LB="${4:?}"; K6="${5:?}"; WORKERS="${6:?워커 IP 목록 필요}"; MODE="${7:-plan}"
[ "$MODE" = "plan" ] || [ "$MODE" = "--apply" ] || { echo "일곱 번째 인자는 없거나 --apply"; exit 1; }
: "${CTRL:?CTRL(컨트롤 노드 IP) 환경 변수 필요 (Pod 에서의 허용 시험용)}"
O=(-o BatchMode=yes -o ConnectTimeout=8 -o LogLevel=ERROR)
vm() { ssh "${O[@]}" "ubuntu@$1" "${@:2}"; }
vmn() { ssh -n "${O[@]}" "ubuntu@$1" "${@:2}"; }   # 표준 입력을 읽지 않음 (반복문 안에서 쓰면 목록을 먹어 버리므로)
step() { printf '\n== %s\n' "$*"; }

rules_for() {  # $1 = 역할 → ufw 명령 목록 (한 줄에 하나)
  echo "ufw default deny incoming"
  echo "ufw default allow outgoing"
  echo "ufw allow from $ADMIN to any port 22 proto tcp comment 'admin ssh (VPN)'"
  case "$1" in
    db-1|db-2)
      for w in $WORKERS; do echo "ufw allow from $w to any port 5432 proto tcp comment 'app pods via worker'"; done
      peer=$([ "$1" = db-1 ] && echo "$DB2" || echo "$DB1")
      echo "ufw allow from $peer to any port 5432 proto tcp comment 'replication peer'" ;;
    lb)
      echo "ufw allow 80/tcp comment 'service entry'"
      echo "ufw allow 443/tcp comment 'service entry (tls)'" ;;
    k6) ;;
  esac
}

# 연결 시험: 0=열림, 124=응답 없음(차단), 그 밖=거부(포트 닫힘)
probe_from_vm() { vmn "$1" "timeout 3 bash -c '</dev/tcp/$2/$3' 2>/dev/null; echo \$?" || echo ssh_fail; }
probe_from_pc() { python3 -c "import socket,sys
try:
    socket.create_connection((sys.argv[1], int(sys.argv[2])), 3).close(); print(0)
except socket.timeout: print(124)
except OSError: print(1)" "$1" "$2"; }
probe_from_pod() { ssh -n "${O[@]}" "cloud@$CTRL" "kubectl -n lootkeeper exec deploy/receiver -- python -c \"import socket
try:
    socket.create_connection(('$1', $2), 3).close(); print(0)
except socket.timeout: print(124)
except OSError: print(1)\"" 2>/dev/null || echo exec_fail; }
word() { case "$1" in 0) echo 열림;; 124) echo "응답 없음(차단)";; *) echo "거부/오류($1)";; esac; }

# 시험 목록: 이름|출발|목적지|포트|기대(open/blocked)
TESTS="Pod(워커) → db-1:5432|pod|$DB1|5432|open
Pod(워커) → db-2:5432|pod|$DB2|5432|open
db-2 → db-1:5432 (복제)|$DB2|$DB1|5432|open
내 PC → lb:80|pc|$LB|80|open
k6 → lb:80|$K6|$LB|80|open
k6 → db-1:5432|$K6|$DB1|5432|blocked
lb → db-1:5432|$LB|$DB1|5432|blocked
k6 → db-2:5432|$K6|$DB2|5432|blocked
내 PC → db-1:5432|pc|$DB1|5432|blocked
k6 → db-1:22|$K6|$DB1|22|blocked
k6 → lb:22|$K6|$LB|22|blocked
lb → k6:22|$LB|$K6|22|blocked"

run_tests() {  # $1 = 제목, $2 = 판정 여부(judge/none)
  echo "[$1]"
  local bad=0
  while IFS='|' read -r name src dst port want; do
    case "$src" in pc) r=$(probe_from_pc "$dst" "$port");; pod) r=$(probe_from_pod "$dst" "$port");; *) r=$(probe_from_vm "$src" "$dst" "$port");; esac
    mark=""
    if [ "$2" = judge ]; then
      if { [ "$want" = open ] && [ "$r" = 0 ]; } || { [ "$want" = blocked ] && [ "$r" = 124 ]; }; then mark="[OK] "; else mark="[NG] "; bad=1; fi
    fi
    printf '  %s%-26s %s (기대: %s)\n' "$mark" "$name" "$(word "$r")" "$([ "$want" = open ] && echo 열림 || echo 차단)"
  done <<< "$TESTS"
  return $bad
}

step "0. 관리 출발지 확인 (각 VM 에서 본 내 주소)"
for h in "$K6" "$LB" "$DB2" "$DB1"; do
  seen=$(vm "$h" 'echo ${SSH_CLIENT%% *}'); role=$(vm "$h" cat /etc/lootkeeper-role)
  echo "  $role: 내 주소 = $seen, ufw = $(vm "$h" 'sudo ufw status | head -1')"
  [ "$seen" = "$ADMIN" ] || { echo "중단: $role 에서 본 내 주소가 $ADMIN 이 아님 (그대로 켜면 SSH 가 잠김)"; exit 1; }
done

step "1. 켜기 전 연결 시험 (비교 기준)"
run_tests "적용 전" none || true

if [ "$MODE" = "plan" ]; then
  step "plan: 적용하면 바뀌는 것 (아직 아무것도 바꾸지 않음)"
  for pair in "k6:$K6" "lb:$LB" "db-2:$DB2" "db-1:$DB1"; do
    echo "- ${pair%%:*}: 기존 ufw 규칙 초기화(reset) 후"
    rules_for "${pair%%:*}" | sed 's/^/    /'
    echo "    ufw --force enable   (켜기 전 3분 뒤 자동 해제 예약, SSH 확인 후 예약 취소)"
  done
  echo
  echo "확인했으면 같은 명령 끝에 --apply 를 붙여 실행"
  exit 0
fi

step "2. 적용 (k6 → lb → db-2 → db-1)"
for pair in "k6:$K6" "lb:$LB" "db-2:$DB2" "db-1:$DB1"; do
  role="${pair%%:*}"; h="${pair#*:}"
  rules_for "$role" | vm "$h" "set -e
    sudo systemctl stop lk-ufw-rollback.timer lk-ufw-rollback.service 2>/dev/null || true
    sudo systemctl reset-failed lk-ufw-rollback.service 2>/dev/null || true
    sudo systemd-run --quiet --unit=lk-ufw-rollback --on-active=180 /usr/sbin/ufw disable </dev/null
    sudo ufw --force reset </dev/null >/dev/null
    while read -r cmd; do eval \"sudo \$cmd\" </dev/null >/dev/null; done
    sudo ufw --force enable </dev/null >/dev/null"
  # 켠 뒤 새 SSH 접속이 되는지 확인되면 자동 해제 예약 취소
  if vmn "$h" "sudo systemctl stop lk-ufw-rollback.timer && sudo ufw status | head -1"; then
    echo "  $role 적용, SSH 확인, 자동 해제 예약 취소"
  else
    echo "중단: $role 에 SSH 가 안 됨. 3분 뒤 자동으로 ufw 가 꺼진다. 그 뒤 원인 확인"; exit 1
  fi
done

step "3. 적용 후 규칙"
for pair in "k6:$K6" "lb:$LB" "db-2:$DB2" "db-1:$DB1"; do
  echo "[${pair%%:*}]"; vm "${pair#*:}" "sudo ufw status numbered" | sed '1,/^ *--/d; s/^/  /'
done

step "4. 켠 뒤 연결 시험 (자동 판정)"
fail=0
run_tests "적용 후" judge || fail=1
sync=$(vm "$DB1" "sudo -u postgres psql -Atc \"SELECT sync_state FROM pg_stat_replication WHERE application_name = 'db2'\"")
echo "  동기 복제: $sync (기대 sync)"; [ "$sync" = sync ] || fail=1
echo
if [ $fail = 0 ]; then echo "판정: 통과 - 허용 경로는 열리고 차단 경로는 응답 없음"; else echo "판정: 실패 (위 [NG] 항목)"; exit 1; fi
