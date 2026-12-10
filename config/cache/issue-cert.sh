#!/usr/bin/env bash
# 조회 캐시(Redis) 서버 인증서 발급: config/tls/make-certs.sh 의 시험용 CA 로, 같은 방법(EC P-256, 90일)
#
#   bash config/cache/issue-cert.sh <인증서 폴더> <CACHE_IP> [--force]
#
# 결과: <폴더>/cache.crt, cache.key (키 600). 이름에 cache VM IP 와 127.0.0.1(VM 안 점검용)을 넣는다
# 이미 있고 이름에 같은 IP 가 들어 있으면 그대로 둔다 (--force 면 새로 만듦). 키는 화면에 출력하지 않는다
set -euo pipefail
D="${1:?인증서 폴더 필요}"; IP="${2:?CACHE_IP 필요}"; FORCE="${3:-}"
[[ "$IP" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || { echo "중단: IP 형식이 아님"; exit 1; }
[ -f "$D/ca.crt" ] && [ -f "$D/ca.key" ] || { echo "중단: $D 에 시험용 CA(ca.crt, ca.key)가 없음 (config/tls/make-certs.sh 먼저)"; exit 1; }
umask 077
cd "$D"
SAN="IP:${IP},DNS:lootkeeper-cache"
[ "$IP" = "127.0.0.1" ] || SAN="IP:${IP},IP:127.0.0.1,DNS:lootkeeper-cache"
if [ -f cache.crt ] && [ "$FORCE" != "--force" ]; then
  if openssl x509 -in cache.crt -noout -text | grep -q "IP Address:${IP}"; then
    echo "기존 cache 인증서 사용 (이름에 ${IP} 있음)"; exit 0
  fi
  echo "중단: 기존 cache.crt 의 이름에 ${IP} 가 없음. 새로 만들려면 --force"; exit 1
fi
openssl ecparam -name prime256v1 -genkey -noout -out cache.key
openssl req -new -key cache.key -subj "/CN=lootkeeper-cache" -out cache.csr
printf '%s\n' "basicConstraints = CA:FALSE" "keyUsage = critical,digitalSignature,keyEncipherment" \
  "extendedKeyUsage = serverAuth" "subjectAltName = ${SAN}" > cache.ext
openssl x509 -req -in cache.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 90 -sha256 -extfile cache.ext -out cache.crt 2>/dev/null
rm -f cache.csr cache.ext
chmod 600 cache.key; chmod 644 cache.crt
echo "cache 인증서 새로 만듦: $(openssl x509 -in cache.crt -noout -subject | sed 's/^subject=//') / 만료 $(openssl x509 -in cache.crt -noout -enddate | cut -d= -f2)"
openssl verify -CAfile ca.crt cache.crt
