#!/usr/bin/env bash
# LootKeeper K8s 배포 (사용자 PC 에서 실행, VPN 연결 상태)
#
#   CTRL=<컨트롤 노드 IP> IMAGE=ghcr.io/<owner>/lootkeeper@sha256:<digest> bash k8s/deploy.sh <단계>
#
#   prepare   : 네임스페이스, DB 주소 ConfigMap, 앱별 Secret 생성·갱신
#   pull-test : 워커마다 이미지 pull·실행 확인
#   selfcheck : 앱 계정 4개로 Pod 에서 DB 접속·출발지·권한·TLS 확인 (SELFCHECK_REQUIRE=verify-full,hostssl 로 엄격하게)
#   apps      : 앱 배포 (receiver·dispatcher·status-api·item-server)
#   shop      : 시연 상점(shop 네임스페이스)과 item-server 접근 제한(NetworkPolicy) 적용
#   plan      : apps·shop 단계가 바꿀 내용을 kubectl diff 로 보여 준다 (클러스터는 바꾸지 않음)
#   resolve-images : k8s/approved-images.txt 의 이름:태그를 워커가 실제로 받아 digest 를 확인하고 그 파일에 적는다
#   monitoring: Prometheus·Grafana (승인 목록의 digest 고정 이미지로)
#   status    : 배포 상태 보기
#
# 비밀 값 처리
# - 비밀번호·서명 키는 저장소 밖 secrets/ 에서 읽어 ssh 표준 입력으로만 넘긴다 (명령 인자·화면·저장소에 남기지 않음)
# - 클러스터에서는 앱별 Secret 으로 저장된다. etcd 저장 시 암호화 여부는 클러스터 설정에 달려 있다(별도 확인)
# - Secret 은 server-side apply 로 만든다: 일반 apply 처럼 last-applied 주석에 값 사본을 남기지 않기 위해
# - 컨트롤 노드에 ~/lk-k8s 폴더(매니페스트 사본)를 만든다. 비밀 값은 이 폴더에 쓰지 않는다
set -euo pipefail

STEP="${1:?단계 필요: prepare | pull-test | selfcheck | plan | apps | shop | resolve-images | monitoring | status}"
: "${CTRL:?CTRL(컨트롤 노드 IP) 환경 변수가 필요합니다}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=10 "cloud@$CTRL")

need_image() {
  [[ "${IMAGE:-}" =~ ^ghcr\.io/[a-z0-9._-]+/lootkeeper@sha256:[0-9a-f]{64}$ ]] \
    || { echo "중단: IMAGE 는 digest 로 고정한 주소여야 합니다 (ghcr.io/<owner>/lootkeeper@sha256:...)"; exit 1; }
}

sync_manifests() {
  # 컨트롤 노드의 이전 사본(~/lk-k8s)을 지우고 저장소의 k8s/ 를 통째로 복사
  "${SSH[@]}" "rm -rf ~/lk-k8s"
  scp -q -o BatchMode=yes -r "$ROOT/k8s" "cloud@$CTRL:lk-k8s"
}

put_secret() {  # $1 네임스페이스  $2 Secret 이름  $3 키  $4 값(표준 입력으로만 전달)
  printf '%s' "$4" | "${SSH[@]}" "kubectl -n $1 create secret generic $2 --from-file=$3=/dev/stdin --dry-run=client -o yaml \
    | kubectl apply --server-side --force-conflicts --field-manager=lk-deploy -f - >/dev/null && echo '  Secret $1/$2 적용'"
}

case "$STEP" in
  prepare)
    DB_ENV="$ROOT/secrets/db.env"; WH_ENV="$ROOT/secrets/webhook.env"
    [ -f "$DB_ENV" ] || { echo "중단: secrets/db.env 가 없습니다 (config/db/setup-db.sh 가 만든 파일)"; exit 1; }
    GF_ENV="$ROOT/secrets/grafana.env"
    if [ ! -f "$WH_ENV" ]; then
      (umask 077; echo "WEBHOOK_SECRET=$(openssl rand -hex 32)" > "$WH_ENV")
      echo "새로 만듦: secrets/webhook.env (권한 600)"
    fi
    if [ ! -f "$GF_ENV" ]; then
      (umask 077; echo "GRAFANA_ADMIN_PASSWORD=$(openssl rand -hex 16)" > "$GF_ENV")
      echo "새로 만듦: secrets/grafana.env (권한 600, Grafana 관리자 비밀번호)"
    fi
    for f in "$DB_ENV" "$WH_ENV" "$GF_ENV"; do
      git -C "$ROOT" check-ignore -q "$f" || { echo "중단: $f 가 Git 무시 대상이 아닙니다"; exit 1; }
    done
    # shellcheck disable=SC1090
    . "$DB_ENV"; . "$WH_ENV"; . "$GF_ENV"
    VMS=$(terraform -chdir="$ROOT/terraform" output -json vm_ips)
    HOSTS=$(echo "$VMS" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["db-1"] + "," + d["db-2"])')
    LB=$(echo "$VMS" | python3 -c 'import json,sys; print(json.load(sys.stdin)["lb"])')
    echo "== 매니페스트 복사, 네임스페이스"
    sync_manifests
    "${SSH[@]}" "kubectl apply -f ~/lk-k8s/namespaces.yaml"
    echo "== DB 주소 ConfigMap (terraform output 의 db-1, db-2)"
    for ns in lootkeeper game lk-audit; do
      "${SSH[@]}" "kubectl -n $ns create configmap lk-db --from-literal=hosts=$HOSTS --dry-run=client -o yaml | kubectl apply -f - >/dev/null && echo '  ConfigMap $ns/lk-db 적용'"
    done
    echo "== DB 서버 인증서를 검증할 시험용 CA (공개 정보, ConfigMap lk-db-ca)"
    CA="$ROOT/secrets/tls/ca.crt"
    if [ -f "$CA" ]; then
      for ns in lootkeeper game lk-audit shop; do
        "${SSH[@]}" "kubectl -n $ns create configmap lk-db-ca --from-file=ca.crt=/dev/stdin --dry-run=client -o yaml | kubectl apply -f - >/dev/null && echo '  ConfigMap $ns/lk-db-ca 적용'" < "$CA"
      done
    else
      echo "  중단: secrets/tls/ca.crt 없음 (config/tls/make-certs.sh 먼저). 앱은 verify-full 로 접속하므로 CA 가 필요"; exit 1
    fi
    echo "== 공개 주소 ConfigMap lk-public (shop 은 lb https 로 결제 알림을 보내고, Grafana 는 /grafana/ 아래에서 열림)"
    for ns in shop monitoring; do
      "${SSH[@]}" "kubectl -n $ns create configmap lk-public --from-literal=lb_url=https://$LB --from-literal=grafana_url=https://$LB/grafana/ --dry-run=client -o yaml | kubectl apply -f - >/dev/null && echo '  ConfigMap $ns/lk-public 적용'"
    done
    echo "== 앱별 Secret (각 앱은 자기 비밀번호만 받는다)"
    put_secret lootkeeper lk-receiver-db   password "$RECEIVER_PW"
    put_secret lootkeeper lk-dispatcher-db password "$DISPATCHER_PW"
    put_secret lootkeeper lk-status-db     password "$STATUS_PW"
    put_secret game       game-item-db     password "$ITEM_PW"
    put_secret lootkeeper lk-webhook       secrets  "$WEBHOOK_SECRET"
    put_secret shop       shop-webhook     secrets  "$WEBHOOK_SECRET"   # 시연 상점 = 모의 결제사 (서명하는 쪽)
    put_secret monitoring grafana-admin    admin-password "$GRAFANA_ADMIN_PASSWORD"
    # 감사 계정은 config/db/add-audit-role.sh 를 적용한 뒤에만 있다. 대조 Job 네임스페이스에만 둔다
    if [ -n "${AUDIT_PW:-}" ]; then
      put_secret lk-audit lk-audit-db      password "$AUDIT_PW"
    else
      echo "  (AUDIT_PW 없음: lk-audit/lk-audit-db 는 add-audit-role.sh 적용 후 prepare 를 다시 실행하면 생김)"
    fi
    echo "== 확인 (값은 출력하지 않고 이름과 키 이름만)"
    "${SSH[@]}" "bash ~/lk-k8s/checks/list-secrets.sh"
    ;;
  pull-test)
    need_image; sync_manifests
    "${SSH[@]}" "bash ~/lk-k8s/checks/pull-test.sh '$IMAGE' ${WORKERS_EXPECTED:-3}"
    ;;
  selfcheck)
    need_image; sync_manifests
    "${SSH[@]}" "bash ~/lk-k8s/checks/selfcheck.sh '$IMAGE' '${SELFCHECK_REQUIRE:-}'"
    ;;
  plan)
    need_image; sync_manifests
    # kubectl diff 종료 코드: 0 = 차이 없음, 1 = 차이 있음(정상), 그 밖 = 오류 → 오류는 숨기지 않고 실패로 끝낸다
    "${SSH[@]}" "set -u; n=0
      for f in apps.yaml shop.yaml netpol.yaml; do
        echo \"== \$f\"
        sed 's#IMAGE_REF#$IMAGE#' ~/lk-k8s/\$f > ~/lk-k8s/plan-\$f
        rc=0; kubectl diff -f ~/lk-k8s/plan-\$f || rc=\$?
        case \$rc in 0) echo '   (차이 없음)' ;; 1) n=\$((n+1)) ;; *) echo \"kubectl diff 실패: \$f (종료 코드 \$rc)\" >&2; exit 2 ;; esac
      done
      echo \"== 차이가 있는 파일 \${n}개. 확인한 뒤 apps·shop 단계를 실행하세요\""
    ;;
  apps)
    need_image; sync_manifests
    "${SSH[@]}" "sed 's#IMAGE_REF#$IMAGE#' ~/lk-k8s/apps.yaml | kubectl apply -f -"
    for d in lootkeeper/receiver lootkeeper/dispatcher lootkeeper/status-api game/item-server; do
      "${SSH[@]}" "kubectl -n ${d%%/*} rollout status deploy/${d##*/} --timeout=180s"
    done
    ;;
  shop)
    need_image; sync_manifests
    "${SSH[@]}" "kubectl apply -f ~/lk-k8s/netpol.yaml && sed 's#IMAGE_REF#$IMAGE#' ~/lk-k8s/shop.yaml | kubectl apply -f -"
    "${SSH[@]}" "kubectl -n shop rollout status deploy/shop --timeout=180s"
    echo "== NetworkPolicy 적용 뒤 item-server 상태 (Ready 가 유지돼야 함: 노드의 상태 확인은 막히지 않아야 한다)"
    "${SSH[@]}" "sleep 15; kubectl -n game get pods -l app=item-server -o wide; kubectl -n game get networkpolicy"
    ;;
  resolve-images)
    sync_manifests
    LIST="$ROOT/k8s/approved-images.txt"
    # 한 줄로 이어 붙인다 (줄바꿈이 남으면 원격 셸이 두 번째 이미지를 명령으로 실행해 버린다: 12/7 실제 발생)
    REFS=$(grep -E '^IMAGE_[A-Z0-9_]+=' "$LIST" | sed -E 's/^[^=]+=//; s/@sha256:.*$//' | tr '\n' ' ' | sed 's/ *$//')
    NREF=$(echo "$REFS" | wc -w | tr -d ' ')
    for r in $REFS; do [[ "$r" =~ ^[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9._-]+$ ]] || { echo "중단: 이름:태그 형식이 아님: $r"; exit 1; }; done
    echo "== 워커에서 받아 digest 확인 (${NREF}개): $REFS"
    OUT=$("${SSH[@]}" "bash ~/lk-k8s/checks/resolve-digest.sh $REFS")
    echo "$OUT"
    NGOT=$(echo "$OUT" | grep -cE '@sha256:[0-9a-f]{64}$' || true)
    [ "$NGOT" = "$NREF" ] || { echo "중단: digest 를 ${NREF}개 중 ${NGOT}개만 얻음. 승인 목록은 바꾸지 않음"; exit 1; }
    echo "$OUT" | python3 -c '
import re, sys
path = sys.argv[1]
got = {}
for line in sys.stdin:
    line = line.strip()
    m = re.fullmatch(r"([^@]+)@(sha256:[0-9a-f]{64})", line)
    if m:
        got[m.group(1)] = line
lines = open(path, encoding="utf-8").read().splitlines()
out = []
for l in lines:
    k, sep, v = l.partition("=")
    ref = re.sub(r"@sha256:.*$", "", v) if sep else None
    out.append(f"{k}={got[ref]}" if sep and not l.startswith("#") and ref in got else l)
open(path, "w", encoding="utf-8").write("\n".join(out) + "\n")
print(f"k8s/approved-images.txt 에 {len(got)}개 기록. git diff k8s/approved-images.txt 로 확인 후 커밋")
' "$LIST"
    ;;
  monitoring)
    sync_manifests
    LIST="$ROOT/k8s/approved-images.txt"
    SEDS=""
    while IFS='=' read -r key val; do
      [[ "$key" =~ ^IMAGE_[A-Z0-9_]+$ ]] || continue
      [[ "$val" =~ ^[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}$ ]] \
        || { echo "중단: $key 가 digest 고정이 아님 ($val). bash k8s/deploy.sh resolve-images 먼저"; exit 1; }
      SEDS="$SEDS -e s#$key#$val#"
    done < "$LIST"
    "${SSH[@]}" "kubectl -n monitoring create configmap grafana-dashboards --from-file=lootkeeper.json=/dev/stdin --dry-run=client -o yaml | kubectl apply -f - >/dev/null && echo '  ConfigMap monitoring/grafana-dashboards 적용'" < "$ROOT/k8s/monitoring/dashboard-lootkeeper.json"
    "${SSH[@]}" "sed $SEDS ~/lk-k8s/monitoring/prometheus.yaml | kubectl apply -f - && sed $SEDS ~/lk-k8s/monitoring/grafana.yaml | kubectl apply -f -"
    for d in prometheus grafana; do
      "${SSH[@]}" "kubectl -n monitoring rollout status deploy/$d --timeout=240s"
    done
    echo "== Prometheus 가 읽고 있는 대상 (app 별 정상/전체)"
    "${SSH[@]}" "kubectl -n monitoring exec deploy/prometheus -- wget -qO- 'http://localhost:9090/api/v1/targets?state=active'" \
      | python3 -c 'import json,sys,collections
d=json.load(sys.stdin)["data"]["activeTargets"]
c=collections.defaultdict(lambda:[0,0])
for t in d:
    a=t["labels"].get("app", t["labels"].get("job"))
    c[a][1]+=1; c[a][0]+= t["health"]=="up"
for a,(u,n) in sorted(c.items()): print(f"  {a:<12} {u}/{n} up")'
    ;;
  status)
    "${SSH[@]}" "for ns in lootkeeper game shop monitoring; do kubectl get pods,svc -n \$ns -o wide; echo; done"
    ;;
  *)
    echo "알 수 없는 단계: $STEP"; exit 1 ;;
esac
