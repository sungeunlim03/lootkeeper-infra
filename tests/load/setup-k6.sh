#!/usr/bin/env bash
# k6(부하 발생기)를 k6 VM 에 설치한다. Terraform 은 VM 생성까지, VM 안 설정은 스크립트로 한다 (다른 VM 과 같은 방식)
#
#   bash tests/load/setup-k6.sh            plan: 읽기만 한다 (지금 설치 상태, 설치 저장소에 닿는지)
#   bash tests/load/setup-k6.sh --apply    Grafana 공식 apt 저장소로 설치 → 서명 키 지문과 설치 버전을 출력
#   K6_VERSION=<버전> bash tests/load/setup-k6.sh --apply   그 버전으로 고정 설치 (재현할 때 이번에 기록한 버전을 넣는다)
#
# 설치 방법 출처: https://grafana.com/docs/k6/latest/set-up/install-k6/ (Debian/Ubuntu)
# 패키지 서명은 apt 가 검증한다(서명이 맞지 않으면 apt-get 이 실패하고 이 스크립트도 실패로 끝난다)
# k6 는 시험 도구로만 쓰고 배포물에 넣지 않는다. 라이선스는 THIRD_PARTY.md 에 적는다
set -euo pipefail
MODE="${1:-plan}"
case "$MODE" in plan|--apply) ;; *) echo "사용법: bash tests/load/setup-k6.sh [--apply]" >&2; exit 2 ;; esac
VER="${K6_VERSION:-}"
if [ -n "$VER" ] && ! [[ "$VER" =~ ^[0-9][0-9A-Za-z.+~-]{0,40}$ ]]; then
  echo "중단: K6_VERSION 형식이 이상함" >&2; exit 2
fi
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
K6_IP="$(terraform -chdir="$ROOT/terraform" output -json vm_ips | python3 -c 'import json,sys;print(json.load(sys.stdin)["k6"])')"
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=10 -o LogLevel=ERROR "ubuntu@${K6_IP}")

# 원격 역할 확인: cloud-init 이 쓴 역할 파일이 k6 인 VM 에만 설치한다 (다른 VM 에 잘못 설치하지 않게)
role="$("${SSH[@]}" "cat /etc/lootkeeper-role")"
if [ "$role" != "k6" ]; then
  echo "중단: 대상 VM 의 역할이 k6 가 아님 (역할 파일: ${role})" >&2; exit 1
fi

echo "== 지금 상태 (읽기만)"
"${SSH[@]}" 'set -euo pipefail
. /etc/os-release; echo "OS: ${PRETTY_NAME}"
if command -v k6 >/dev/null 2>&1; then echo "k6: $(k6 version | head -1)"; else echo "k6: 없음"; fi
if [ -f /etc/apt/sources.list.d/k6.list ]; then echo "k6 저장소 설정: 있음"; else echo "k6 저장소 설정: 없음"; fi
code=$(curl -sS -o /dev/null -w "%{http_code}" --max-time 15 https://dl.k6.io/key.gpg)
echo "dl.k6.io 서명 키 받기: HTTP ${code}"
[ "$code" = "200" ]'

if [ "$MODE" = "plan" ]; then
  cat <<EOF

== 할 일 (--apply)
  1. https://dl.k6.io/key.gpg 를 받아 지문을 출력하고 /usr/share/keyrings/k6-archive-keyring.gpg 로 저장
  2. /etc/apt/sources.list.d/k6.list 에 "deb [signed-by=...] https://dl.k6.io/deb stable main" 기록
  3. k6 저장소만 apt-get update → apt-get install -y k6${VER:+=$VER}
  4. k6 version 과 dpkg 버전 출력 (재현용으로 기록)
바꾸는 곳: k6 VM 한 대 (역할 파일 k6 확인됨). 다른 VM·클러스터는 바꾸지 않습니다.

plan 만 보여 줬습니다. 실행하려면 끝에 --apply 를 붙이세요.
EOF
  exit 0
fi

echo "== 설치"
"${SSH[@]}" "set -euo pipefail
VER='${VER}'
tmp=\$(mktemp -d)
trap 'rm -rf \"\$tmp\"' EXIT
curl -fsSL --max-time 30 https://dl.k6.io/key.gpg -o \"\$tmp/key.gpg\"
echo '-- 받은 서명 키 지문 (기록용)'
gpg --show-keys --with-fingerprint \"\$tmp/key.gpg\"
sudo gpg --batch --yes --dearmor -o /usr/share/keyrings/k6-archive-keyring.gpg \"\$tmp/key.gpg\"
echo 'deb [signed-by=/usr/share/keyrings/k6-archive-keyring.gpg] https://dl.k6.io/deb stable main' | sudo tee /etc/apt/sources.list.d/k6.list >/dev/null
sudo apt-get update -o Dir::Etc::sourcelist=sources.list.d/k6.list -o Dir::Etc::sourceparts=- -o APT::Get::List-Cleanup=0 >/dev/null
if [ -n \"\$VER\" ]; then pkg=\"k6=\$VER\"; else pkg=k6; fi
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y \"\$pkg\" >/dev/null
echo '-- 설치 결과'
k6 version | head -1
dpkg-query -W -f='dpkg: \${Package} \${Version}\n' k6"
echo "== 완료: 위 버전을 기록해 두세요 (재현 시 K6_VERSION=<버전>)"
