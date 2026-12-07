#!/usr/bin/env bash
# 시연·장애 시험용 운영자 명령 (사용자 PC 에서 실행, VPN 연결 상태). 화면(상점)에는 장애 버튼을 두지 않는다
#
#   CTRL=<컨트롤 노드 IP> bash tests/demo/fault.sh <명령>
#
#   item-stop    지급 서버(item-server) 중단: replicas 0  → 지급 대기가 쌓이고, 인벤토리 조회도 "조회 불가"
#   item-start   지급 서버 복구: replicas 2               → dispatcher 재시도로 자동 지급
#   net-cut      dispatcher → item-server 통신만 차단하는 NetworkPolicy 로 교체 → item-server·인벤토리 조회는 정상, 지급만 멈춰야 함
#                (이 명령은 정책 내용까지만 확인한다. 실제 차단은 대기열 증가·지급 재시도 지표로 따로 확인)
#   net-restore  통신 복구 (k8s/netpol.yaml 다시 적용)
#   resend <주문번호>  같은 결제 알림을 한 번 더 보냄 (shop Pod 안에서만 가능) → receiver 가 duplicate 로 받아야 함
#   ledger [사용자ID]  상점(모의 결제사) 발송 기록을 JSON Lines 로 표준 출력에 (shop Pod 안에서만 가능, 바꾸는 것 없음)
#                → 대조 Job 입력. 예: ... fault.sh ledger s1_test > ledger.jsonl
#   status       item-server·NetworkPolicy·대기열 상태
#
# 명령마다 바꾼 시각(UTC·KST)을 찍는다 → 장애 타임라인과 Grafana 그래프를 맞춰 보기 위해
# 각 명령은 결과(Pod 수, 정책 내용, rollout)를 확인한 뒤에만 완료를 찍고, 실패하면 종료 코드 1
set -euo pipefail
CMD="${1:?명령 필요: item-stop | item-start | net-cut | net-restore | resend <주문번호> | ledger [사용자ID] | status}"
: "${CTRL:?CTRL(컨트롤 노드 IP) 환경 변수가 필요합니다}"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=10 "cloud@$CTRL")
stamp() { echo "[$(date -u +%H:%M:%SZ) / $(TZ=Asia/Seoul date +%H:%M:%S) KST] $*"; }
queue() { "${SSH[@]}" "kubectl -n lootkeeper exec deploy/status-api -- python -c \"import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8080/status/summary').read().decode())\""; }

# 원격 명령은 set -e 로 실행해 중간 실패를 숨기지 않는다. 완료 메시지는 결과를 확인한 뒤에만 찍는다
remote() { "${SSH[@]}" "set -euo pipefail; $1"; }

case "$CMD" in
  item-stop)
    remote "kubectl -n game scale deploy/item-server --replicas=0 >/dev/null
      for i in \$(seq 1 45); do n=\$(kubectl -n game get pods -l app=item-server --no-headers 2>/dev/null | wc -l); [ \$n -eq 0 ] && exit 0; sleep 2; done
      echo '실패: 90초 안에 item-server Pod 가 사라지지 않음' >&2; kubectl -n game get pods -l app=item-server >&2; exit 1"
    stamp "item-server 중단 확인 (replicas 0, Pod 0개)" ;;
  item-start)
    remote "kubectl -n game scale deploy/item-server --replicas=2 >/dev/null"
    stamp "item-server 복구 시작 (replicas 2)"
    remote "kubectl -n game rollout status deploy/item-server --timeout=120s"
    stamp "item-server Ready 확인" ;;
  net-cut)
    scp -q -o BatchMode=yes "$ROOT/k8s/demo/netpol-cut.yaml" "cloud@$CTRL:lk-netpol-cut.yaml"
    remote "kubectl apply -f ~/lk-netpol-cut.yaml >/dev/null
      froms=\$(kubectl -n game get networkpolicy item-server-ingress -o jsonpath='{.spec.ingress[0].from[*].podSelector.matchLabels.app}')
      echo \"허용 대상: \$froms\"
      case \" \$froms \" in *' dispatcher '*) echo '실패: 정책에 dispatcher 가 남아 있음' >&2; exit 1 ;; esac"
    stamp "dispatcher 를 뺀 NetworkPolicy 적용 확인 (실제 차단 여부는 대기열 증가·지급 재시도로 확인할 것)" ;;
  net-restore)
    scp -q -o BatchMode=yes "$ROOT/k8s/netpol.yaml" "cloud@$CTRL:lk-netpol.yaml"
    remote "kubectl apply -f ~/lk-netpol.yaml >/dev/null
      if kubectl -n game get networkpolicy item-server-ingress -o jsonpath='{.metadata.labels.lk-demo}' | grep -q .; then kubectl -n game label networkpolicy item-server-ingress lk-demo- >/dev/null; fi
      froms=\$(kubectl -n game get networkpolicy item-server-ingress -o jsonpath='{.spec.ingress[0].from[*].podSelector.matchLabels.app}')
      echo \"허용 대상: \$froms\"
      case \" \$froms \" in *' dispatcher '*) ;; *) echo '실패: 정책에 dispatcher 가 없음' >&2; exit 1 ;; esac"
    stamp "dispatcher 를 포함한 NetworkPolicy 적용 확인 (실제 복구 여부는 대기 건 지급으로 확인할 것)" ;;
  resend)
    ID="${2:?주문번호 필요 (화면의 shop_… 값)}"
    [[ "$ID" =~ ^shop_[0-9a-f]{20}$ ]] || { echo "중단: 주문번호 형식은 shop_ + 16진수 20자"; exit 1; }
    stamp "같은 결제 알림 재전송: $ID"
    remote "kubectl -n shop exec deploy/shop -- python -c \"import urllib.request;r=urllib.request.Request('http://127.0.0.1:8080/admin/resend/$ID',method='POST');print(urllib.request.urlopen(r).read().decode())\"" ;;
  ledger)
    U="${2:-}"
    Q=""
    if [ -n "$U" ]; then
      [[ "$U" =~ ^[A-Za-z0-9_-]{3,32}$ ]] || { echo "중단: 사용자 ID 는 영문·숫자·_- 3~32자" >&2; exit 1; }
      Q="?user_id=$U"
    fi
    remote "kubectl -n shop exec deploy/shop -- python -c \"import sys,urllib.request;sys.stdout.write(urllib.request.urlopen('http://127.0.0.1:8080/admin/ledger$Q').read().decode())\"" ;;
  status)
    stamp "상태"
    remote "kubectl -n game get deploy item-server; kubectl -n game get pods -l app=item-server -o wide; kubectl -n game get networkpolicy -L lk-demo"
    echo "대기열: $(queue)" ;;
  *) echo "알 수 없는 명령: $CMD"; exit 1 ;;
esac
