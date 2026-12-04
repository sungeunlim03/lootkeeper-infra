#!/usr/bin/env bash
# LootKeeper K8s 배포 (사용자 PC 에서 실행, VPN 연결 상태)
#
#   CTRL=<컨트롤 노드 IP> IMAGE=ghcr.io/<owner>/lootkeeper@sha256:<digest> bash k8s/deploy.sh <단계>
#
#   prepare   : 네임스페이스, DB 주소 ConfigMap, 앱별 Secret 생성·갱신
#   pull-test : 워커마다 이미지 pull·실행 확인
#   selfcheck : 앱 계정 4개로 Pod 에서 DB 접속·출발지·권한·TLS 확인 (SELFCHECK_REQUIRE=verify-full,hostssl 로 엄격하게)
#   apps      : 앱 배포 (receiver·dispatcher·status-api·item-server)
#   status    : 배포 상태 보기
#
# 비밀 값 처리
# - 비밀번호·서명 키는 저장소 밖 secrets/ 에서 읽어 ssh 표준 입력으로만 넘긴다 (명령 인자·화면·저장소에 남기지 않음)
# - 클러스터에서는 앱별 Secret 으로 저장된다. etcd 저장 시 암호화 여부는 클러스터 설정에 달려 있다(별도 확인)
# - Secret 은 server-side apply 로 만든다: 일반 apply 처럼 last-applied 주석에 값 사본을 남기지 않기 위해
# - 컨트롤 노드에 ~/lk-k8s 폴더(매니페스트 사본)를 만든다. 비밀 값은 이 폴더에 쓰지 않는다
set -euo pipefail

STEP="${1:?단계 필요: prepare | pull-test | selfcheck | apps | status}"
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
    if [ ! -f "$WH_ENV" ]; then
      (umask 077; echo "WEBHOOK_SECRET=$(openssl rand -hex 32)" > "$WH_ENV")
      echo "새로 만듦: secrets/webhook.env (권한 600)"
    fi
    for f in "$DB_ENV" "$WH_ENV"; do
      git -C "$ROOT" check-ignore -q "$f" || { echo "중단: $f 가 Git 무시 대상이 아닙니다"; exit 1; }
    done
    # shellcheck disable=SC1090
    . "$DB_ENV"; . "$WH_ENV"
    HOSTS=$(terraform -chdir="$ROOT/terraform" output -json vm_ips | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["db-1"] + "," + d["db-2"])')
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
      for ns in lootkeeper game lk-audit; do
        "${SSH[@]}" "kubectl -n $ns create configmap lk-db-ca --from-file=ca.crt=/dev/stdin --dry-run=client -o yaml | kubectl apply -f - >/dev/null && echo '  ConfigMap $ns/lk-db-ca 적용'" < "$CA"
      done
    else
      echo "  중단: secrets/tls/ca.crt 없음 (config/tls/make-certs.sh 먼저). 앱은 verify-full 로 접속하므로 CA 가 필요"; exit 1
    fi
    echo "== 앱별 Secret (각 앱은 자기 비밀번호만 받는다)"
    put_secret lootkeeper lk-receiver-db   password "$RECEIVER_PW"
    put_secret lootkeeper lk-dispatcher-db password "$DISPATCHER_PW"
    put_secret lootkeeper lk-status-db     password "$STATUS_PW"
    put_secret game       game-item-db     password "$ITEM_PW"
    put_secret lootkeeper lk-webhook       secrets  "$WEBHOOK_SECRET"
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
  apps)
    need_image; sync_manifests
    "${SSH[@]}" "sed 's#IMAGE_REF#$IMAGE#' ~/lk-k8s/apps.yaml | kubectl apply -f -"
    for d in lootkeeper/receiver lootkeeper/dispatcher lootkeeper/status-api game/item-server; do
      "${SSH[@]}" "kubectl -n ${d%%/*} rollout status deploy/${d##*/} --timeout=180s"
    done
    ;;
  status)
    "${SSH[@]}" "kubectl get pods,svc -n lootkeeper -o wide; echo; kubectl get pods,svc -n game -o wide"
    ;;
  *)
    echo "알 수 없는 단계: $STEP"; exit 1 ;;
esac
