#!/usr/bin/env bash
# 조회 캐시 VM(cache) 설정: Redis TLS·ACL·캐시 전용 설정 + ufw + 허용·차단 시험 (사용자 PC 에서, VPN 연결 상태)
#
#   CTRL=<컨트롤 노드 IP> bash config/cache/setup-redis.sh <관리 출발지>            plan: 읽기만 (지금 상태·할 일)
#   CTRL=<컨트롤 노드 IP> bash config/cache/setup-redis.sh <관리 출발지> --apply    적용 + 시험
#   CTRL=<컨트롤 노드 IP> bash config/cache/setup-redis.sh <관리 출발지> status     시험만 다시 (읽기만)
#   <관리 출발지> = VM 에서 본 내 PC 주소 (config/fw/setup-ufw.sh 와 같음, VPN 경유 시 10.0.0.10)
#
# VM 은 Terraform(terraform/vms.tf 의 "cache")이 만들고, 서버 안 설정은 이 스크립트가 한다 (다른 VM 과 같은 방식)
# 비밀 값
#   - secrets/redis.env (없으면 만듦, 600, Git 무시): REDIS_STATUS_PW(앱 lk_status), REDIS_OPS_PW(점검 lk_ops)
#   - VM 의 ACL 파일에는 SHA-256 해시만 쓴다. 비밀번호·키는 ssh 표준 입력으로만 보낸다 (명령 인자·화면에 남기지 않음)
#   - 서버 인증서: secrets/tls/cache.crt·cache.key (config/cache/issue-cert.sh, 시험용 CA)
# 방화벽 (들어오는 연결 기본 차단): 22 ← 관리 출발지만, 6379 ← 워커 3대만 (Pod 는 워커 IP 로 나감, Calico natOutgoing)
#   켜기 전에 3분 뒤 ufw 를 끄는 예약을 걸고, 켠 뒤 SSH 가 되면 예약을 취소 (잠기면 3분 뒤 자동 복구, setup-ufw.sh 와 같음)
# 판정 (실제로 보이는 것으로): 허용은 열림·차단은 응답 없음, 평문 거부, default 사용자 끔, 틀린 비밀번호 거부,
#   lk_status 는 lk:st:* 의 GET·SET 만 (다른 키·FLUSHALL·CONFIG 는 NOPERM), 디스크 저장 끔. 하나라도 다르면 종료 코드 1
set -euo pipefail
ADMIN="${1:?관리 출발지 필요 (VPN 경유 시 VM 에서 본 내 PC 주소)}"; MODE="${2:-plan}"
case "$MODE" in plan|--apply|status) ;; *) echo "두 번째 인자는 없거나 --apply 또는 status"; exit 2 ;; esac
: "${CTRL:?CTRL(컨트롤 노드 IP) 환경 변수 필요 (워커 IP 조회·Pod 에서의 허용 시험)}"
[[ "$ADMIN" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || { echo "중단: 관리 출발지는 IPv4"; exit 2; }
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
O=(-o BatchMode=yes -o ConnectTimeout=8 -o LogLevel=ERROR)
VMS=$(terraform -chdir="$ROOT/terraform" output -json vm_ips)
pick() { echo "$VMS" | python3 -c 'import json,sys; print(json.load(sys.stdin).get(sys.argv[1], ""))' "$1"; }
CACHE=$(pick cache); LB=$(pick lb); K6=$(pick k6)
[ -n "$CACHE" ] || { echo "중단: terraform output vm_ips 에 cache 가 없음 (terraform apply 먼저)"; exit 1; }
vm() { ssh "${O[@]}" "ubuntu@$CACHE" "$@"; }
vmn() { ssh -n "${O[@]}" "ubuntu@$CACHE" "$@"; }
step() { printf '\n== %s\n' "$*"; }
ENVF="$ROOT/secrets/redis.env"; TLS="$ROOT/secrets/tls"
WORKERS=$(ssh -n "${O[@]}" "cloud@$CTRL" "kubectl get nodes -l '!node-role.kubernetes.io/control-plane' -o jsonpath='{range .items[*]}{.status.addresses[?(@.type==\"InternalIP\")].address}{\" \"}{end}'")
NW=$(echo "$WORKERS" | wc -w | tr -d ' ')
[ "$NW" -ge 1 ] || { echo "중단: 워커 IP 를 읽지 못함"; exit 1; }

step "대상 확인 (읽기만)"
role=$(vmn "cat /etc/lootkeeper-role")
[ "$role" = "cache" ] || { echo "중단: 대상 VM 역할이 cache 가 아님 (${role})"; exit 1; }
seen=$(vmn 'echo ${SSH_CLIENT%% *}')
[ "$seen" = "$ADMIN" ] || { echo "중단: VM 에서 본 내 주소(${seen})가 관리 출발지(${ADMIN})와 다름 → ufw 를 켜면 잠길 수 있음"; exit 1; }
echo "역할 cache 확인, 관리 출발지 ${ADMIN} 일치, 워커 ${NW}대"
vmn 'set -e
echo "redis-server: $(redis-server --version | cut -d" " -f3)"
if ldd "$(command -v redis-server)" | grep -q libssl; then echo "TLS 지원: 있음"; else echo "TLS 지원: 없음"; exit 7; fi
r=0; sudo grep -q "^include /etc/redis/lootkeeper.conf" /etc/redis/redis.conf || r=$?
case $r in 0) echo "우리 설정 포함: 있음" ;; 1) echo "우리 설정 포함: 없음" ;; *) echo "우리 설정 포함: 확인 실패 (grep 종료 코드 $r)"; exit 8 ;; esac
echo "서비스: $(systemctl is-active redis-server)"
echo "듣는 포트: $(ss -ltnH "( sport = :6379 )" | awk "{print \$4}" | tr "\n" " ")"
echo "ufw: $(sudo ufw status | head -1)"'

# ---------------------------------------------------------------- 시험 (status 와 --apply 끝에서)
probe_from_vm() { ssh -n "${O[@]}" "ubuntu@$1" "timeout 3 bash -c '</dev/tcp/$2/$3' 2>/dev/null; echo \$?" || echo ssh_fail; }
probe_from_pc() { python3 -c "import socket,sys
try:
    socket.create_connection((sys.argv[1], int(sys.argv[2])), 3).close(); print(0)
except socket.timeout: print(124)
except OSError: print(1)" "$1" "$2"; }
probe_from_pod() { ssh -n "${O[@]}" "cloud@$CTRL" "kubectl -n lootkeeper exec deploy/status-api -- python -c \"import socket
try:
    socket.create_connection(('$1', $2), 3).close(); print(0)
except socket.timeout: print(124)
except OSError: print(1)\"" 2>/dev/null || echo exec_fail; }
word() { case "$1" in 0) echo 열림;; 124) echo "응답 없음(차단)";; *) echo "거부/오류($1)";; esac; }

# VM 안에서 redis-cli 로 권한 시험. 비밀번호는 표준 입력 2줄로만 넘기고 REDISCLI_AUTH(환경 변수, 명령 인자 아님)로 쓴다
acl_tests() {
  # shellcheck disable=SC1090
  . "$ENVF"
  printf '%s\n%s\n' "$REDIS_STATUS_PW" "$REDIS_OPS_PW" | vm 'set -u
read -r SPW; read -r OPW
C="redis-cli -h 127.0.0.1 -p 6379 --no-auth-warning"
T="--tls --cacert /usr/local/share/lootkeeper/ca.crt"
bad=0
chk() { # $1 이름  $2 기대 문자열  $3.. 명령
  name=$1; want=$2; shift 2; got=$("$@" 2>&1 | head -1)
  case "$got" in *"$want"*) echo "  [OK] $name → $got" ;; *) echo "  [NG] $name → $got (기대: $want)"; bad=1 ;; esac; }
plain=$($C PING 2>&1 | head -1)
case "$plain" in *PONG*) echo "  [NG] 평문 접속 → $plain (기대: 거부)"; bad=1 ;; *) echo "  [OK] 평문 접속 거부 → ${plain:-(응답 없음)}" ;; esac
chk "TLS + 인증 없음 → NOAUTH"   "NOAUTH"   $C $T PING
chk "틀린 비밀번호 → WRONGPASS"  "WRONGPASS" env REDISCLI_AUTH=wrong-password-xxxxxxxx $C $T --user lk_status PING
chk "lk_status PING"             "PONG"     env REDISCLI_AUTH="$SPW" $C $T --user lk_status PING
chk "lk_status SET lk:st:*"      "OK"       env REDISCLI_AUTH="$SPW" $C $T --user lk_status SET lk:st:setupcheck 1 EX 10
chk "lk_status GET 다른 키"      "NOPERM"   env REDISCLI_AUTH="$SPW" $C $T --user lk_status GET other:key
chk "lk_status FLUSHALL"         "NOPERM"   env REDISCLI_AUTH="$SPW" $C $T --user lk_status FLUSHALL
chk "lk_status CONFIG"           "NOPERM"   env REDISCLI_AUTH="$SPW" $C $T --user lk_status CONFIG GET maxmemory
pol=$(REDISCLI_AUTH="$OPW" $C $T --user lk_ops CONFIG GET maxmemory-policy | tail -1)
[ "$pol" = "allkeys-lru" ] && echo "  [OK] 메모리 정책 → $pol" || { echo "  [NG] 메모리 정책 → $pol"; bad=1; }
sv=$(REDISCLI_AUTH="$OPW" $C $T --user lk_ops CONFIG GET save | tail -1)
[ -z "$sv" ] && echo "  [OK] save 값 비어 있음" || { echo "  [NG] save 값: $sv"; bad=1; }
exit $bad'
}

run_tests() {
  local bad=0 r
  step "연결 시험 (기대: Pod(워커)·VM 안만 열림, 나머지 응답 없음)"
  while IFS='|' read -r name src port want; do
    case "$src" in pc) r=$(probe_from_pc "$CACHE" "$port");; pod) r=$(probe_from_pod "$CACHE" "$port");; *) r=$(probe_from_vm "$src" "$CACHE" "$port");; esac
    if { [ "$want" = open ] && [ "$r" = 0 ]; } || { [ "$want" = blocked ] && [ "$r" = 124 ]; }; then m="[OK]"; else m="[NG]"; bad=1; fi
    printf '  %s %-24s %s (기대: %s)\n' "$m" "$name" "$(word "$r")" "$([ "$want" = open ] && echo 열림 || echo 차단)"
  done <<EOF
Pod(status-api) → 6379|pod|6379|open
k6 → 6379|$K6|6379|blocked
lb → 6379|$LB|6379|blocked
내 PC → 6379|pc|6379|blocked
k6 → 22|$K6|22|blocked
EOF
  step "Redis 권한 시험 (VM 안, TLS)"
  acl_tests || bad=1
  return $bad
}

if [ "$MODE" = "status" ]; then
  if run_tests; then echo; echo "판정: 모두 기대대로"; exit 0; else echo; echo "판정: 기대와 다른 항목 있음"; exit 1; fi
fi

if [ "$MODE" = "plan" ]; then
  cat <<EOF

== 할 일 (--apply)
  1. secrets/redis.env 가 없으면 만듦 (REDIS_STATUS_PW, REDIS_OPS_PW, 600, Git 무시 확인)
  2. 서버 인증서 secrets/tls/cache.crt (이름: cache IP, 127.0.0.1) — 없을 때만 발급 (config/cache/issue-cert.sh)
  3. 설정 생성 (config/cache/redis_conf.py): bind ${CACHE:+<CACHE_IP>} 127.0.0.1, TLS 만(6379), default 끔, lk_status·lk_ops(해시만),
     maxmemory 256mb allkeys-lru, 디스크 저장 끔
  4. VM 에 올림: /etc/redis/tls/(폴더 750 redis, 키 600), /etc/redis/lootkeeper.conf, /etc/redis/users.acl (redis 소유, ACL 600),
     점검용 공개 CA /usr/local/share/lootkeeper/ca.crt(644) → 키는 redis 만 읽는지 확인
     /etc/redis/redis.conf 끝에 include 한 줄(이미 있으면 그대로, 1줄인지 확인), 네트워크가 올라온 뒤 시작하도록 systemd 설정
     → redis-server 재시작 → TLS PING 확인
  5. ufw: 들어오는 연결 기본 차단, 22 ← ${ADMIN}, 6379 ← 워커 ${NW}대 (3분 자동 해제 예약 → 켜기 → SSH 확인 → 예약 취소)
  6. 시험: Pod → 6379 열림 / k6·lb·내 PC → 6379, k6 → 22 응답 없음 / 평문·인증 없음·틀린 비밀번호 거부 / lk_status 권한 제한
바꾸는 곳: cache VM 한 대 (역할 파일 cache 확인됨). 다른 VM·클러스터는 바꾸지 않습니다 (Pod 시험은 연결만 해 봄).

plan 만 보여 줬습니다. 실행하려면 끝에 --apply 를 붙이세요.
EOF
  exit 0
fi

# ---------------------------------------------------------------- --apply
step "1. 비밀번호 파일"
if [ ! -f "$ENVF" ]; then
  (umask 077; { echo "REDIS_STATUS_PW=$(openssl rand -hex 24)"; echo "REDIS_OPS_PW=$(openssl rand -hex 24)"; } > "$ENVF")
  echo "새로 만듦: secrets/redis.env (권한 600)"
else
  echo "기존 secrets/redis.env 사용"
fi
git -C "$ROOT" check-ignore -q "$ENVF" || { echo "중단: secrets/redis.env 가 Git 무시 대상이 아님"; exit 1; }
# shellcheck disable=SC1090
. "$ENVF"
[ "${#REDIS_STATUS_PW}" -ge 16 ] && [ "${#REDIS_OPS_PW}" -ge 16 ] || { echo "중단: redis.env 의 비밀번호가 비었거나 짧음"; exit 1; }

step "2. 서버 인증서"
bash "$ROOT/config/cache/issue-cert.sh" "$TLS" "$CACHE"

step "3. 설정 생성"
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
printf '%s\n%s\n' "$REDIS_STATUS_PW" "$REDIS_OPS_PW" | python3 "$ROOT/config/cache/redis_conf.py" \
  --bind "$CACHE" 127.0.0.1 --tls-dir /etc/redis/tls --out "$WORK"
if grep -qF "$REDIS_STATUS_PW" "$WORK/users.acl" || grep -qF "$REDIS_OPS_PW" "$WORK/users.acl"; then
  echo "중단: ACL 파일에 비밀번호 원문이 들어감"; exit 1
fi

step "4. VM 에 올리고 재시작"
# /etc/redis 는 패키지가 redis 사용자만 들어가게 막아 둔 폴더라, VM 안 점검(redis-cli, ubuntu 사용자)은 그 안의 CA 를 못 읽는다
# (12/10 첫 적용: "Invalid CA Certificate File"). 서버용 파일은 /etc/redis/tls(750, redis)에 두고,
# 점검용으로 공개 정보인 CA 인증서만 /usr/local/share/lootkeeper/ca.crt(644)에 따로 둔다. 키는 redis 만 읽는다
vm "sudo install -d -o redis -g redis -m 750 /etc/redis/tls"
vm "sudo install -o redis -g redis -m 644 /dev/stdin /etc/redis/tls/ca.crt" < "$TLS/ca.crt"
vm "sudo install -o redis -g redis -m 644 /dev/stdin /etc/redis/tls/cache.crt" < "$TLS/cache.crt"
vm "sudo install -o redis -g redis -m 600 /dev/stdin /etc/redis/tls/cache.key" < "$TLS/cache.key"
vm "sudo install -d -m 755 /usr/local/share/lootkeeper && sudo install -m 644 /dev/stdin /usr/local/share/lootkeeper/ca.crt" < "$TLS/ca.crt"
vmn 'set -e; k=$(sudo stat -c %a:%U /etc/redis/tls/cache.key); [ "$k" = 600:redis ] || { echo "키 권한: $k" >&2; exit 1; }
test -r /usr/local/share/lootkeeper/ca.crt; ! test -r /etc/redis/tls/cache.key' \
  || { echo "실패: 인증서 파일 권한이 기대와 다름 (키 600 redis 소유·ubuntu 는 못 읽음, 점검용 CA 는 읽을 수 있어야 함)"; exit 1; }
echo "인증서 파일 권한 확인 (키 600 redis, ubuntu 는 키를 못 읽고 점검용 CA 만 읽음)"
vm "sudo install -o redis -g redis -m 640 /dev/stdin /etc/redis/lootkeeper.conf" < "$WORK/lootkeeper.conf"
vm "sudo install -o redis -g redis -m 600 /dev/stdin /etc/redis/users.acl" < "$WORK/users.acl"
vmn 'set -e
r=0; sudo grep -q "^include /etc/redis/lootkeeper.conf" /etc/redis/redis.conf || r=$?
case $r in 0) ;; 1) echo "include /etc/redis/lootkeeper.conf" | sudo tee -a /etc/redis/redis.conf >/dev/null ;; *) echo "redis.conf 를 읽지 못함 (grep 종료 코드 $r)" >&2; exit 8 ;; esac
n=$(sudo grep -c "^include /etc/redis/lootkeeper.conf" /etc/redis/redis.conf)
[ "$n" = 1 ] || { echo "include 줄이 ${n}개 (1개여야 함)" >&2; exit 8; }
# VM IP 에 bind 하므로 네트워크가 올라온 뒤에 시작하게 한다 (재부팅 때 주소가 아직 없어 시작에 실패하는 것을 막음)
sudo install -d /etc/systemd/system/redis-server.service.d
printf "[Unit]\nWants=network-online.target\nAfter=network-online.target\n" | sudo tee /etc/systemd/system/redis-server.service.d/lk-network.conf >/dev/null
sudo systemctl daemon-reload
sudo systemctl restart redis-server
for i in $(seq 1 20); do systemctl is-active --quiet redis-server && ss -ltnH "( sport = :6379 )" | grep -q . && break; sleep 0.5; done
systemctl is-active redis-server
echo "듣는 주소: $(ss -ltnH "( sport = :6379 )" | awk "{print \$4}" | tr "\n" " ")"'
printf '%s\n' "$REDIS_OPS_PW" | vm 'read -r P; r=$(REDISCLI_AUTH="$P" redis-cli -h 127.0.0.1 -p 6379 --no-auth-warning --tls --cacert /usr/local/share/lootkeeper/ca.crt --user lk_ops PING); echo "TLS PING: $r"; [ "$r" = PONG ]'

step "5. ufw"
{
  echo "ufw default deny incoming"
  echo "ufw default allow outgoing"
  echo "ufw allow from $ADMIN to any port 22 proto tcp comment 'admin ssh (VPN)'"
  for w in $WORKERS; do echo "ufw allow from $w to any port 6379 proto tcp comment 'status-api pods via worker'"; done
} > "$WORK/rules"
sed 's/^/  /' "$WORK/rules"
vm 'set -e; while read -r line; do sudo sh -c "$line" >/dev/null; done' < "$WORK/rules"
vmn "sudo systemd-run --on-active=180 --unit=lk-ufw-rescue ufw disable >/dev/null && sudo ufw --force enable >/dev/null"
if vmn "true"; then
  vmn "set -e; sudo systemctl stop lk-ufw-rescue.timer; if systemctl is-active --quiet lk-ufw-rescue.timer; then echo '자동 해제 예약이 남아 있음' >&2; exit 1; fi; sudo ufw status | head -1"
  echo "SSH 확인 → 3분 자동 해제 예약 취소 확인"
else
  echo "실패: ufw 를 켠 뒤 SSH 가 안 됨 → 3분 뒤 자동으로 꺼짐. 그 뒤 원인을 확인하세요"; exit 1
fi

if run_tests; then echo; echo "판정: 모두 기대대로 (cache VM 설정 완료)"; else echo; echo "판정: 기대와 다른 항목 있음 → 위 [NG] 확인"; exit 1; fi
