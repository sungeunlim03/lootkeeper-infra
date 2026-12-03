#!/usr/bin/env bash
# 컨트롤 노드에서 실행 (deploy.sh pull-test 가 호출): 워커마다 이미지 pull·실행 확인
#   bash pull-test.sh <IMAGE> [기대 워커 수, 기본 3 = terraform variables.tf worker_size 기본값]
# 판정: 발견한 워커 수가 기대와 같고, 그 워커 전부에서 Pod 가 성공해야 통과 (0대 발견도 실패)
# 이전 시험 Pod(lk-check=pull)는 지우고 다시 만든다
set -euo pipefail
IMAGE="${1:?IMAGE 필요}"
EXPECTED="${2:-3}"
DIR="$(cd "$(dirname "$0")" && pwd)"
NS=lootkeeper
WORKERS=$(kubectl get nodes -l '!node-role.kubernetes.io/control-plane' -o jsonpath='{.items[*].metadata.name}')
FOUND=$(echo $WORKERS | wc -w | tr -d ' ')
if [ "$FOUND" -ne "$EXPECTED" ]; then
  echo "판정: 실패 - 워커 ${FOUND}대 발견 (기대 ${EXPECTED}대). 시험 Pod 를 만들지 않음"
  exit 1
fi
kubectl -n $NS delete pod -l lk-check=pull --ignore-not-found --wait=true >/dev/null
for n in $WORKERS; do
  sed -e "s#NODE_NAME#$n#" -e "s#NODE_SHORT#${n##*-}#" -e "s#IMAGE_REF#$IMAGE#" "$DIR/pull-test.yaml" | kubectl apply -f - >/dev/null
done
OK=0
for n in $WORKERS; do
  p="pod/pull-test-${n##*-}"
  t0=$(date +%s)
  if kubectl -n $NS wait --for=jsonpath='{.status.phase}'=Succeeded "$p" --timeout=180s >/dev/null 2>&1; then
    r="성공"; OK=$((OK + 1))
  else
    r="실패"
  fi
  id=$(kubectl -n $NS get "$p" -o jsonpath='{.status.containerStatuses[0].imageID}' 2>/dev/null || true)
  out=$(kubectl -n $NS logs "$p" 2>/dev/null | tail -1 || true)
  echo "$r  node=$n  출력=${out:-없음}  받은 이미지=${id##*@}  대기 $(( $(date +%s) - t0 ))초"
done
if [ "$OK" -eq "$EXPECTED" ]; then
  echo "판정: 통과 - 워커 ${EXPECTED}대 중 ${OK}대 pull·실행 성공"
else
  echo "판정: 실패 - 워커 ${EXPECTED}대 중 ${OK}대만 성공 → kubectl -n $NS describe pod -l lk-check=pull 의 Events 확인"
  exit 1
fi
