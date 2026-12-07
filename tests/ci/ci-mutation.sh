#!/usr/bin/env bash
# CI(iac-check) 잘못 통과 방지 시험: 일부러 결함을 하나씩 넣은 브랜치를 올려, 각 결함이 기대한 단계에서 실패하는지 본다.
# - 결함마다 main 에서 새 브랜치를 따로 만든다 (결함이 섞이지 않게). main 은 바꾸지 않는다
# - image 빌드 워크플로는 main 에서만 돌므로 이미지는 만들어지지 않는다
# 사용: bash tests/ci/ci-mutation.sh                     → 모든 경우의 브랜치 생성·push
#       bash tests/ci/ci-mutation.sh m7-prom-queue ...    → 고른 경우만
#       bash tests/ci/ci-mutation.sh --cleanup           → 로컬·원격 시험 브랜치 삭제 (모든 경우)
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
PFX=ci-mutation
ALL="m1-fmt m2-validate m3-tflint m4-trivy m5-image m6-image-flow m7-prom-queue m8-prom-p95 m9-prom-itemup m10-dash-ref"
CASES="$ALL"

if [ $# -gt 0 ] && [ "$1" != "--cleanup" ]; then
  for c in "$@"; do
    case " $ALL " in *" $c "*) ;; *) echo "중단: 모르는 경우 $c (가능: $ALL)"; exit 1 ;; esac
  done
  CASES="$*"
fi

if [ "${1:-}" = "--cleanup" ]; then
  git switch main
  for c in $CASES; do
    git branch -D "$PFX/$c" 2>/dev/null && echo "로컬 삭제 $PFX/$c" || true
    git push origin --delete "$PFX/$c" 2>/dev/null && echo "원격 삭제 $PFX/$c" || true
  done
  exit 0
fi

[ "$(git branch --show-current)" = main ] || { echo "중단: main 에서 실행"; exit 1; }
[ -z "$(git status --porcelain --untracked-files=no)" ] || { echo "중단: 커밋하지 않은 변경이 있음"; exit 1; }
git fetch -q origin main
[ "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)" ] || { echo "중단: main 이 origin/main 과 다름 (push 먼저)"; exit 1; }
BASE=$(git rev-parse --short HEAD)

mutate() {
  case "$1" in
    m1-fmt)
      perl -pi -e 's/^  value       = cloudstack_kubernetes_cluster\.main\.name$/  value = cloudstack_kubernetes_cluster.main.name/' terraform/outputs.tf
      grep -q '^  value = cloudstack_kubernetes_cluster.main.name$' terraform/outputs.tf
      F=terraform/outputs.tf; WHY="정렬이 깨진 줄 (fmt 가 잡아야 함)"; EXP="terraform 작업 / terraform fmt" ;;
    m2-validate)
      printf '\noutput "ci_mutation_undeclared" {\n  description = "CI 시험: 선언하지 않은 변수 참조"\n  value       = var.ci_mutation_not_declared\n}\n' >> terraform/outputs.tf
      F=terraform/outputs.tf; WHY="선언하지 않은 변수 참조 (validate 가 잡아야 함)"; EXP="terraform 작업 / terraform validate" ;;
    m3-tflint)
      printf '\nvariable "ci_mutation_unused" {\n  description = "CI 시험: 쓰지 않는 변수"\n  type        = string\n  default     = "x"\n}\n' >> terraform/variables.tf
      F=terraform/variables.tf; WHY="쓰지 않는 변수 (tflint 가 잡아야 함, fmt·validate 는 통과)"; EXP="terraform 작업 / tflint" ;;
    m4-trivy)
      printf 'apiVersion: v1\nkind: Pod\nmetadata:\n  name: ci-mutation\n  namespace: lootkeeper\nspec:\n  containers:\n    - name: c\n      image: IMAGE_REF\n      securityContext:\n        privileged: true\n' > k8s/ci-mutation-privileged.yaml
      F=k8s/ci-mutation-privileged.yaml; WHY="privileged 컨테이너 (예외 밖 발견, trivy 판정이 잡아야 함)"; EXP="trivy 작업 / trivy 판정" ;;
    m5-image)
      perl -pi -e 's/^      image: IMAGE_REF$/      image: ghcr.io\/sungeunlim03\/lootkeeper:latest/' k8s/checks/pull-test.yaml
      grep -q 'lootkeeper:latest' k8s/checks/pull-test.yaml
      F=k8s/checks/pull-test.yaml; WHY=":latest 태그 (KSV-0013 예외 경로라 trivy 판정은 못 잡음 → image 검사가 잡아야 함)"; EXP="trivy 작업 / image 검사" ;;
    m6-image-flow)
      printf -- '---\napiVersion: v1\nkind: Pod\nmetadata: {name: ci-mutation-flow, namespace: shop}\nspec: {containers: [{name: c, image: "busybox:latest"}]}\n' >> k8s/shop.yaml
      F=k8s/shop.yaml; WHY="한 줄 흐름 표기 image (예전 줄 단위 검사가 놓치던 형태, YAML 파싱 검사가 잡아야 함)"; EXP="trivy 작업 / image 검사" ;;
    m7-prom-queue)
      perl -pi -e 's/expr: max\(sum by \(pod\) \(lk_queue_events\{status=~"pending\|in_flight"\}\)\)$/expr: sum(max by (status) (lk_queue_events{status=~"pending|in_flight"}))/' k8s/monitoring/prometheus.yaml
      grep -q 'expr: sum(max by (status) (lk_queue_events' k8s/monitoring/prometheus.yaml
      F=k8s/monitoring/prometheus.yaml; WHY="대기 건수를 예전 규칙(상태별 최댓값의 합)으로 되돌림 (promtool 단위 시험 Q1 이 잡아야 함)"; EXP="monitoring 작업 / 모니터링 검사" ;;
    m8-prom-p95)
      perl -pi -e 's/ and on\(\) \(sum\(increase\(lk_delivery_latency_seconds_count\[5m\]\)\) >= 20\)$//' k8s/monitoring/prometheus.yaml
      grep -q 'and on() (sum(increase(lk_delivery_latency_seconds_count' k8s/monitoring/prometheus.yaml && { echo "중단: 변형이 적용되지 않음"; exit 1; }
      F=k8s/monitoring/prometheus.yaml; WHY="p95 표본 수 조건 제거 (promtool 단위 시험 P2 가 잡아야 함)"; EXP="monitoring 작업 / 모니터링 검사" ;;
    m9-prom-itemup)
      perl -pi -e 's/expr: count\(up\{job="lootkeeper-pods", app="item-server"\} == 1\) or vector\(0\)$/expr: count(up{job="lootkeeper-pods", app="item-server"} == 1)/' k8s/monitoring/prometheus.yaml
      grep -q 'app="item-server"} == 1) or vector(0)' k8s/monitoring/prometheus.yaml && { echo "중단: 변형이 적용되지 않음"; exit 1; }
      F=k8s/monitoring/prometheus.yaml; WHY="item-server 응답 Pod 수에서 0 채움 제거 (promtool 단위 시험 U1 이 잡아야 함)"; EXP="monitoring 작업 / 모니터링 검사" ;;
    m10-dash-ref)
      perl -pi -e 's/"expr": "lk:queue_waiting_total"/"expr": "lk:queue_waiting_totl"/' k8s/monitoring/dashboard-lootkeeper.json
      grep -q 'lk:queue_waiting_totl' k8s/monitoring/dashboard-lootkeeper.json
      F=k8s/monitoring/dashboard-lootkeeper.json; WHY="대시보드가 없는 규칙 이름을 씀 (check_monitoring.py 가 잡아야 함)"; EXP="monitoring 작업 / 모니터링 검사" ;;
  esac
}

for c in $CASES; do
  git switch -q -c "$PFX/$c" main
  mutate "$c"
  git add "$F"
  git commit -q -m "CI 시험 $c: $WHY"
  git push -q -u origin "$PFX/$c"
  echo "$PFX/$c  커밋 $(git rev-parse --short HEAD)  기대 실패 단계: $EXP"
  git switch -q main
done
echo
echo "기준 커밋(main): $BASE. Actions 의 iac-check 에서 위 실행이 모두 빨간색이고, 실패 단계가 기대와 같은지 확인"
echo "확인 뒤 정리: bash tests/ci/ci-mutation.sh --cleanup"
