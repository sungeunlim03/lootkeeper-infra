#!/usr/bin/env bash
# 시험용 자체 인증기관(CA)과 서버 인증서 만들기 (사용자 PC 에서, 처음 한 번)
#
#   bash config/tls/make-certs.sh <LB_IP> <DB1_IP> <DB2_IP>          ← 없으면 만들고, 있으면 그대로 둠
#   bash config/tls/make-certs.sh <LB_IP> <DB1_IP> <DB2_IP> --force  ← 새로 만듦 (기존 파일 덮어씀)
#
# 결과: secrets/tls/ (Git 무시 대상, 폴더 700·키 600)
#   ca.crt / ca.key        시험용 CA. 공개 신뢰 체계가 아니라 이 과제의 클라이언트에만 나눠 준다
#   lb.crt / lb.key        lb(Nginx) 서버 인증서, 이름에 lb IP 포함 (클라이언트가 IP 로 접속하므로)
#   db-1.crt / db-1.key    PostgreSQL 서버 인증서 (db-1 IP)
#   db-2.crt / db-2.key    PostgreSQL 서버 인증서 (db-2 IP)
# 키(.key)는 화면에 출력하지 않고, 서버에는 ssh 표준 입력으로만 보낸다
# LibreSSL(macOS 기본)과 OpenSSL 모두에서 되도록 설정 파일 방식을 쓴다
set -euo pipefail
LB="${1:?LB_IP 필요}"; DB1="${2:?DB1_IP 필요}"; DB2="${3:?DB2_IP 필요}"; FORCE="${4:-}"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
D="$ROOT/secrets/tls"
umask 077; mkdir -p "$D"; chmod 700 "$D"
git -C "$ROOT" check-ignore -q "$D/ca.key" || { echo "중단: secrets/tls 가 Git 무시 대상이 아님"; exit 1; }
cd "$D"
echo "openssl: $(openssl version)"

if [ -f ca.key ] && [ "$FORCE" != "--force" ]; then
  echo "기존 CA 사용 (새로 만들려면 --force)"
else
  printf '%s\n' "[req]" "distinguished_name = dn" "prompt = no" "[dn]" "CN = LootKeeper Test CA" \
    "[v3_ca]" "basicConstraints = critical,CA:TRUE" "keyUsage = critical,keyCertSign,cRLSign" "subjectKeyIdentifier = hash" > ca.cnf
  openssl ecparam -name prime256v1 -genkey -noout -out ca.key
  openssl req -x509 -new -key ca.key -sha256 -days 365 -config ca.cnf -extensions v3_ca -out ca.crt
  rm -f ca.cnf ca.srl
  echo "CA 새로 만듦"
fi

issue() {  # $1 이름  $2 IP
  if [ -f "$1.crt" ] && [ "$FORCE" != "--force" ]; then echo "기존 $1 인증서 사용"; return; fi
  openssl ecparam -name prime256v1 -genkey -noout -out "$1.key"
  openssl req -new -key "$1.key" -subj "/CN=lootkeeper-$1" -out "$1.csr"
  printf '%s\n' "basicConstraints = CA:FALSE" "keyUsage = critical,digitalSignature,keyEncipherment" \
    "extendedKeyUsage = serverAuth" "subjectAltName = IP:$2,DNS:lootkeeper-$1" > "$1.ext"
  openssl x509 -req -in "$1.csr" -CA ca.crt -CAkey ca.key -CAcreateserial -days 90 -sha256 -extfile "$1.ext" -out "$1.crt" 2>/dev/null
  rm -f "$1.csr" "$1.ext"
  echo "$1 인증서 새로 만듦"
}
issue lb "$LB"; issue db-1 "$DB1"; issue db-2 "$DB2"
chmod 600 ./*.key; chmod 644 ./*.crt

echo
echo "== 확인 (공개 정보만: 이름·기간·검증 결과. 키 내용은 출력하지 않음)"
for c in ca lb db-1 db-2; do
  echo "[$c] $(openssl x509 -in "$c.crt" -noout -subject | sed 's/^subject=//') / 만료 $(openssl x509 -in "$c.crt" -noout -enddate | cut -d= -f2)"
  [ "$c" = ca ] || { openssl x509 -in "$c.crt" -noout -text | grep -A1 'Subject Alternative Name' | tail -1 | sed 's/^ */    이름: /'; openssl verify -CAfile ca.crt "$c.crt" | sed 's/^/    /'; }
done
ls -l "$D" | sed 's/^/  /'
