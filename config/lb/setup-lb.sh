#!/usr/bin/env bash
# lb VM 에 Nginx 진입점 설정 (워커 NodePort 로 분산, 서비스는 TLS 443)
#
#   bash config/lb/setup-lb.sh <LB_IP> "<WORKER1_IP> <WORKER2_IP> <WORKER3_IP>"           ← 바꿀 내용만 보여 줌 (plan)
#   bash config/lb/setup-lb.sh <LB_IP> "<WORKER1_IP> <WORKER2_IP> <WORKER3_IP>" --apply   ← 적용 + 자동 판정
#
# 필요: secrets/tls/lb.crt, lb.key, ca.crt (config/tls/make-certs.sh 로 먼저 만든다)
# 하는 일: 서버 인증서·키를 /etc/nginx/tls/ 에 설치(키는 ssh 표준 입력으로만, root 600),
#          /etc/nginx/conf.d/lootkeeper.conf 작성, 기본 사이트 비활성화,
#          /etc/nginx/nginx.conf 의 연결 한도(worker_connections·worker_rlimit_nofile) 조정 (12/11 추가, 아래 WORKER_CONN 설명),
#          nginx -t 확인 후 reload. 새 파일은 임시 폴더에 먼저 올리고, 기존 설정·인증서·키·기본 사이트 링크를 보관한 뒤 교체.
#          인증서·설정 설치, nginx -t, reload 중 하나라도 실패하면 보관본으로 모두 되돌리고 종료 코드 1
# 자동 판정 (사용자 PC → lb):
#   https(CA 로 검증): /lb-health 200, /status/summary 200, 서명 없는 POST /webhooks 401, GET /webhooks 403, 그 밖 404
#   CA 없이 접속 → 인증서 검증 실패, TLS 1.1 이하 → 거부, 협상된 TLS 버전 표시
#   http(80): /lb-health 200, 평문 웹훅 403, 상태 조회 308(https 로 안내)
#   시연 상점 /shop/·/shop/api/catalog 200, Pod 의 /admin·/metrics 는 lb 로 닿지 않음(404), /grafana/api/health 200
#   → shop·monitoring 을 먼저 배포한 뒤 실행 (k8s/deploy.sh shop, monitoring)
#   상태 조회 30회가 워커 3대에 모두 분산
set -euo pipefail
LB="${1:?LB_IP 필요}"; WORKERS="${2:?워커 IP 목록 필요}"; MODE="${3:-plan}"
[ "$MODE" = "plan" ] || [ "$MODE" = "--apply" ] || { echo "세 번째 인자는 없거나 --apply"; exit 1; }
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
TLS="$ROOT/secrets/tls"
for f in lb.crt lb.key ca.crt; do [ -f "$TLS/$f" ] || { echo "중단: secrets/tls/$f 가 없음 → bash config/tls/make-certs.sh 먼저"; exit 1; }; done
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=10 -o LogLevel=ERROR "ubuntu@$LB")
CONF=/etc/nginx/conf.d/lootkeeper.conf
# Nginx 연결 한도 (12/11 추가). Ubuntu 기본 nginx.conf 는 worker_connections 768 이고, lb 는 Small(1 vCPU)이라 worker 가 1개뿐이다.
# 프록시 요청 1건은 연결 2개(손님 쪽 + 워커 노드 쪽)를 쓴다. 목표 1000 RPS 에서 응답이 1초 걸리면 동시 요청 약 1000건 → 연결 약 2000개.
# 12/11 Redis 정지 시험 2회차에서 768 에 닿아 lb 가 500 37건과 연결 끊김을 직접 냈다(error.log 'worker_connections are not enough').
# → 4096 (필요 추정의 약 2배). 파일 수 한도는 연결 1개당 파일 1개 + 여유로 4배. 연결이 늘어도 메모리는 연결당 수십 KB 수준
WORKER_CONN=4096; NOFILE=16384
ALERT="worker_connections are not enough"
NW=$(echo $WORKERS | wc -w | tr -d ' ')

rcv=""; sta=""; shp=""; gfn=""
for w in $WORKERS; do
  rcv="$rcv    server $w:30080 max_fails=2 fail_timeout=10s;"$'\n'
  sta="$sta    server $w:30081 max_fails=2 fail_timeout=10s;"$'\n'
  shp="$shp    server $w:30082 max_fails=2 fail_timeout=10s;"$'\n'
  gfn="$gfn    server $w:30300 max_fails=2 fail_timeout=10s;"$'\n'
done
RENDERED=$(python3 -c 'import sys; t = open(sys.argv[1], encoding="utf-8").read(); print(t.replace("__RECEIVER_SERVERS__\n", sys.argv[2]).replace("__STATUS_SERVERS__\n", sys.argv[3]).replace("__SHOP_SERVERS__\n", sys.argv[4]).replace("__GRAFANA_SERVERS__\n", sys.argv[5]), end="")' \
  "$ROOT/config/lb/lootkeeper.conf.template" "$rcv" "$sta" "$shp" "$gfn")
# 주석 줄은 빼고 본다 (템플릿 첫 줄 설명에 자리표시자 이름이 적혀 있음: 12/7 이 검사가 그 주석에 걸려 잘못 중단)
if printf '%s\n' "$RENDERED" | grep -v '^[[:space:]]*#' | grep -qE '__[A-Z_]+__'; then echo "중단: 템플릿에 채우지 못한 자리표시자가 남음"; exit 1; fi

echo "== 현재 lb 상태"
"${SSH[@]}" "cat /etc/lootkeeper-role; nginx -v 2>&1; systemctl is-active nginx; ls /etc/nginx/sites-enabled/ 2>/dev/null | sed 's/^/sites-enabled: /'; \
  test -f $CONF && echo '기존 $CONF 있음' || echo '기존 $CONF 없음'; sudo test -f /etc/nginx/tls/lb.crt && echo '기존 인증서 있음' || echo '기존 인증서 없음'"
echo "설치할 인증서: $(openssl x509 -in "$TLS/lb.crt" -noout -subject | sed 's/^subject= *//'), 만료 $(openssl x509 -in "$TLS/lb.crt" -noout -enddate | cut -d= -f2)"
echo "== 현재 Nginx 연결 한도 (설정과 실행 중인 worker)"
"${SSH[@]}" "sudo nginx -T 2>/dev/null | grep -E '^[[:space:]]*(worker_processes|worker_connections|worker_rlimit_nofile)[[:space:]]' | sed 's/^[[:space:]]*/  /'; \
  for p in \$(pgrep -f 'nginx: worker process\$'); do sudo awk '/Max open files/{print \"  worker 파일 수 한도(soft): \" \$4}' /proc/\$p/limits; done"
echo "== error.log 의 연결 한도 경고 (분 단위 줄 수, lb 시계, 교체·압축본 포함)"
"${SSH[@]}" "sudo sh -c 'zcat -f /var/log/nginx/error.log*' | awk '/$ALERT/{c[substr(\$0,1,16)]++; n++} END{for(k in c) print \"  \" k \"  \" c[k] \"줄\"; if(!n) print \"  (없음)\"}' | sort"

if [ "$MODE" = "plan" ]; then
  echo
  echo "== plan: 적용하면 바뀌는 것 (아직 아무것도 바꾸지 않음)"
  echo "- /etc/nginx/tls/lb.crt (644), lb.key (root 600) 설치"
  echo "- $CONF 작성 (워커 ${NW}대):"
  printf '%s\n' "$RENDERED" | grep -v '^#' | sed '/^$/d; s/^/    /'
  echo "- /etc/nginx/sites-enabled/default 링크 제거 (이미 없으면 그대로)"
  echo "- /etc/nginx/nginx.conf: worker_connections → $WORKER_CONN, worker_rlimit_nofile → $NOFILE (사본을 고쳐 줄 수를 확인한 뒤에만 교체)"
  echo "- 기존 설정·nginx.conf·인증서·키·기본 사이트 링크를 /var/backups/lootkeeper-lb/<시각>/ 에 보관"
  echo "- nginx -t 통과 시 reload (재시작 아님). 설치·nginx -t·reload 중 하나라도 실패하면 보관본으로 모두 되돌리고 중단"
  echo
  echo "확인했으면 같은 명령 끝에 --apply 를 붙여 실행"
  exit 0
fi

echo
echo "== 적용 (한 단위: 실패하면 설정·인증서·키·기본 사이트 링크를 모두 적용 전으로 되돌림)"
# 1) 새 파일을 lb 의 임시 폴더(root 700)에 먼저 올린다. 이 단계에서 실패하면 운영 중인 파일은 아직 그대로
STAGE=/root/lk-lb-stage
"${SSH[@]}" "sudo rm -rf $STAGE && sudo install -d -m 700 $STAGE"
"${SSH[@]}" "sudo tee $STAGE/lb.crt >/dev/null" < "$TLS/lb.crt"
"${SSH[@]}" "sudo sh -c 'umask 077; cat > $STAGE/lb.key'" < "$TLS/lb.key"
printf '%s\n' "$RENDERED" | "${SSH[@]}" "sudo tee $STAGE/lootkeeper.conf >/dev/null"
echo "  새 파일 임시 폴더에 올림"
# 2) 보관 → 교체 → nginx -t → reload. 어느 단계든 실패하면 보관본으로 되돌리고 종료 코드 1
"${SSH[@]}" "sudo bash -s -- $STAGE $CONF $WORKER_CONN $NOFILE" <<'REMOTE'
set -u
STAGE="$1"; CONF="$2"; WC="$3"; NF="$4"; TLSDIR=/etc/nginx/tls; LINK=/etc/nginx/sites-enabled/default; NGX=/etc/nginx/nginx.conf
trap 'rm -rf "$STAGE"' EXIT   # 성공·실패·중단 어느 경우든 새 키 사본이 든 임시 폴더를 남기지 않음
# 실행마다 새 폴더 (같은 초에 두 번 실행해도 이전 실행의 "없었음" 표시가 섞이지 않게)
mkdir -p /var/backups/lootkeeper-lb
B=$(mktemp -d "/var/backups/lootkeeper-lb/$(date +%Y%m%d-%H%M%S)-XXXX") || { echo "  보관 폴더를 만들지 못함 → 아무것도 바꾸지 않고 중단"; exit 1; }
chmod 700 "$B"
# 보관: 파일이 있었는지까지 기록 (없던 파일은 복원 때 지운다)
# 보관이 하나라도 실패하면 운영 파일을 건드리기 전에 중단한다 (되돌릴 근거가 없는 교체는 하지 않음)
for f in "$CONF" "$TLSDIR/lb.crt" "$TLSDIR/lb.key" "$NGX"; do
  n=$(basename "$f")
  if [ -e "$f" ]; then cp -a "$f" "$B/$n" || { echo "  보관 실패: $f → 아무것도 바꾸지 않고 중단"; exit 1; }
  else touch "$B/$n.absent" || { echo "  보관 실패: $n.absent → 아무것도 바꾸지 않고 중단"; exit 1; }; fi
done
if [ -L "$LINK" ]; then readlink "$LINK" > "$B/default.link" || { echo "  보관 실패: 기본 사이트 링크 → 아무것도 바꾸지 않고 중단"; exit 1; }
else touch "$B/default.absent" || { echo "  보관 실패: 기본 사이트 링크 표시 → 아무것도 바꾸지 않고 중단"; exit 1; }; fi
echo "  보관: $B"
restore() {
  echo "  ↩ 되돌림: $1"
  for f in "$CONF" "$TLSDIR/lb.crt" "$TLSDIR/lb.key" "$NGX"; do
    n=$(basename "$f"); if [ -e "$B/$n.absent" ]; then rm -f "$f"; else cp -a "$B/$n" "$f"; fi
  done
  if [ -f "$B/default.link" ]; then ln -sfn "$(cat "$B/default.link")" "$LINK"; else rm -f "$LINK"; fi
  if nginx -t >/dev/null 2>&1 && systemctl reload nginx; then echo "  ↩ 적용 전 상태로 복구, nginx 동작 중"; else echo "  ↩ 복구 후에도 nginx 확인 실패 → 직접 확인 필요 (보관본 $B)"; fi
  exit 1
}
install -d -m 755 "$TLSDIR"
install -m 644 "$STAGE/lb.crt" "$TLSDIR/lb.crt" || restore "인증서 설치 실패"
install -m 600 "$STAGE/lb.key" "$TLSDIR/lb.key" || restore "키 설치 실패"
install -m 644 "$STAGE/lootkeeper.conf" "$CONF" || restore "설정 설치 실패"
# nginx.conf 연결 한도: 임시 폴더 사본을 고치고, 바뀐 줄이 정확히 1줄씩인지 확인한 뒤에만 교체
cp "$NGX" "$STAGE/nginx.conf" || restore "nginx.conf 사본 실패"
sed -i -E "s/^([[:space:]]*)worker_connections[[:space:]]+[0-9]+;/\1worker_connections $WC;/" "$STAGE/nginx.conf"
if grep -qE '^[[:space:]]*worker_rlimit_nofile[[:space:]]' "$STAGE/nginx.conf"; then
  sed -i -E "s/^([[:space:]]*)worker_rlimit_nofile[[:space:]]+[0-9]+;/\1worker_rlimit_nofile $NF;/" "$STAGE/nginx.conf"
else
  sed -i -E "/^worker_processes[[:space:]]/a worker_rlimit_nofile $NF;" "$STAGE/nginx.conf"
fi
nwc=$(grep -cE "^[[:space:]]*worker_connections $WC;" "$STAGE/nginx.conf"); nnf=$(grep -cE "^[[:space:]]*worker_rlimit_nofile $NF;" "$STAGE/nginx.conf")
[ "$nwc" = 1 ] && [ "$nnf" = 1 ] || restore "nginx.conf 수정 결과 확인 실패 (worker_connections ${nwc}줄, worker_rlimit_nofile ${nnf}줄)"
install -m 644 "$STAGE/nginx.conf" "$NGX" || restore "nginx.conf 설치 실패"
echo "  nginx.conf: worker_connections $WC, worker_rlimit_nofile $NF"
rm -f "$LINK"
if ! nginx -t 2>&1 | sed 's/^/  /'; then :; fi
nginx -t >/dev/null 2>&1 || restore "nginx -t 실패 (문법 오류 또는 인증서·키 불일치)"
systemctl reload nginx || restore "reload 실패"
systemctl is-active --quiet nginx || restore "reload 뒤 nginx 가 동작하지 않음"
echo "  reload 완료"
REMOTE
sleep 1

echo
echo "== 자동 판정 (이 PC → lb)"
fail=0
code() { curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$@"; }
chk() { local name="$1" want="$2" got="$3"; if [ "$got" = "$want" ]; then echo "  [OK] $name: $got"; else echo "  [NG] $name: $got (기대 $want)"; fail=1; fi; }
S="https://$LB"; CA=(--cacert "$TLS/ca.crt")
chk "https GET /lb-health"            200 "$(code "${CA[@]}" "$S/lb-health")"
chk "https GET /status/summary"       200 "$(code "${CA[@]}" "$S/status/summary")"
chk "https POST /webhooks (서명 없음)" 401 "$(code "${CA[@]}" -X POST "$S/webhooks")"
chk "https GET /webhooks"             403 "$(code "${CA[@]}" "$S/webhooks")"
chk "https GET / (그 밖의 경로)"       404 "$(code "${CA[@]}" "$S/")"
chk "http GET /lb-health"             200 "$(code "http://$LB/lb-health")"
chk "http POST /webhooks (평문 거부)"  403 "$(code -X POST "http://$LB/webhooks")"
chk "http GET /status/summary (안내)"  308 "$(code "http://$LB/status/summary")"
chk "https GET /shop/ (시연 상점)"       200 "$(code "${CA[@]}" "$S/shop/")"
chk "https GET /shop/api/catalog"       200 "$(code "${CA[@]}" "$S/shop/api/catalog")"
chk "https POST /admin/resend/x (막힘)"  404 "$(code "${CA[@]}" -X POST "$S/admin/resend/x")"
chk "https GET /metrics (막힘)"          404 "$(code "${CA[@]}" "$S/metrics")"
chk "https GET /grafana/api/health"     200 "$(code "${CA[@]}" "$S/grafana/api/health")"
wc_now=$("${SSH[@]}" "sudo nginx -T 2>/dev/null | awk '/^[[:space:]]*worker_connections $WORKER_CONN;/{n++} END{print n+0}'")
chk "nginx 설정 worker_connections $WORKER_CONN (줄 수)" 1 "$wc_now"
nf_now=$("${SSH[@]}" "for p in \$(pgrep -f 'nginx: worker process\$'); do sudo awk '/Max open files/{print \$4}' /proc/\$p/limits; done | sort -u | tr '\n' ' ' | sed 's/ \$//'")
chk "실행 중 worker 의 파일 수 한도(soft)" "$NOFILE" "$nf_now"
TLS_PY=$(mktemp)
cat > "$TLS_PY" <<'PY'
import socket, ssl, sys
host, ca = sys.argv[1], sys.argv[2]
def hs(ctx):
    try:
        with socket.create_connection((host, 443), 5) as s, ctx.wrap_socket(s, server_hostname=host) as t:
            return "ok " + t.version()
    except ssl.SSLCertVerificationError:
        return "cert_verify_failed"
    except ssl.SSLError as e:
        # 서버가 버전 거절 신호를 보낸 경우와, 이 PC 의 클라이언트가 그 버전을 아예 못 쓰는 경우를 구분한다
        if "ALERT_PROTOCOL_VERSION" in str(e):
            return "server_refused"
        if "NO_PROTOCOLS_AVAILABLE" in str(e) or "UNSUPPORTED_PROTOCOL" in str(e):
            return "client_unsupported"
        return "error " + str(e)[:80]
    except OSError as e:
        return "error " + type(e).__name__
good = ssl.create_default_context(cafile=ca)
noca = ssl.create_default_context()                      # 시스템 기본 신뢰 목록만 (시험용 CA 없음)
old = ssl.create_default_context(cafile=ca)
old.minimum_version = ssl.TLSVersion.MINIMUM_SUPPORTED
old.maximum_version = ssl.TLSVersion.TLSv1_1
try:
    old.set_ciphers("DEFAULT:@SECLEVEL=0")
except ssl.SSLError:
    pass
print(hs(good)); print(hs(noca)); print(hs(old))
PY
tls=$(python3 -W ignore "$TLS_PY" "$LB" "$TLS/ca.crt"); rm -f "$TLS_PY"
v_good=$(echo "$tls" | sed -n 1p); v_noca=$(echo "$tls" | sed -n 2p); v_old=$(echo "$tls" | sed -n 3p)
case "$v_good" in "ok TLSv1.3"|"ok TLSv1.2") echo "  [OK] 시험용 CA 로 검증한 TLS 연결: ${v_good#ok }";; *) echo "  [NG] 시험용 CA 로 검증한 TLS 연결: $v_good"; fail=1;; esac
[ "$v_noca" = "cert_verify_failed" ] && echo "  [OK] CA 없이 접속: 인증서 검증 실패" || { echo "  [NG] CA 없이 접속: $v_noca (검증 실패여야 함)"; fail=1; }
# Ubuntu 기본 nginx.conf 의 http 블록에는 "ssl_protocols TLSv1 TLSv1.1 TLSv1.2 TLSv1.3" 이 있다. 443 서버 블록의 설정이 이를 덮어쓰므로 우리 파일을 본다
proto=$("${SSH[@]}" "sudo grep -o 'ssl_protocols [^;]*' $CONF")
base=$("${SSH[@]}" "sudo grep -ho 'ssl_protocols [^;]*' /etc/nginx/nginx.conf" || true)
echo "  [참고] Ubuntu 기본 nginx.conf(http 블록): ${base:-없음} → 443 서버 블록 설정이 덮어씀"
case "$v_old" in
  server_refused) echo "  [OK] TLS 1.1 이하로 접속: 서버가 거부 (protocol version alert)";;
  client_unsupported) echo "  [참고] TLS 1.1 접속 시험: 판정 불가 (이 PC 의 클라이언트가 TLS 1.1 미지원) → 설정 확인만 완료, 실제 거부 시험은 미확인";;
  *) echo "  [NG] TLS 1.1 이하로 접속: $v_old (서버 거부여야 함)"; fail=1;;
esac
[ "$proto" = "ssl_protocols TLSv1.2 TLSv1.3" ] && echo "  [OK] lb 443 서버 블록 설정: $proto" || { echo "  [NG] lb 443 서버 블록 설정: ${proto:-없음}"; fail=1; }
echo "  상태 조회 30회(https) 보내고 lb 접근 로그로 어느 워커가 받았는지 집계"
for _ in $(seq 1 30); do curl -s -o /dev/null --max-time 5 "${CA[@]}" "$S/status/summary"; done
dist=$("${SSH[@]}" "sudo tail -n 30 /var/log/nginx/lootkeeper.access.log | grep -o 'up=[0-9.]*:30081' | sort | uniq -c")
echo "$dist" | sed 's/^/    /'
used=$(echo "$dist" | grep -c 'up=' || true)
if [ "$used" -eq "$NW" ]; then echo "  [OK] 워커 ${NW}대 모두 사용"; else echo "  [NG] 워커 ${used}대만 사용 (기대 ${NW})"; fail=1; fi
echo
if [ $fail = 0 ]; then echo "판정: 통과 - lb TLS·경로·분산 확인"; else echo "판정: 실패 (위 [NG] 항목)"; exit 1; fi
