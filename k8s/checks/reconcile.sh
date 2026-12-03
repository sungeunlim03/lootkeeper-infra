#!/usr/bin/env bash
# 컨트롤 노드에서 실행 (e2e_roundtrip.sh 가 호출): 대조 Job 실행 후 결과(JSON)를 출력
#   bash reconcile.sh <IMAGE> <RUN_ID> <EXPECT> <reconcile.py 경로> <ledger.jsonl 경로>
# Job 성공(종료 코드 0) = reconcile.py 판정 통과
set -euo pipefail
IMAGE="$1"; RUN_ID="$2"; EXPECT="$3"; SCRIPT="$4"; LEDGER="$5"
DIR="$(cd "$(dirname "$0")" && pwd)"
NS=lk-audit
kubectl -n $NS create configmap "e2e-$RUN_ID" --from-file=reconcile.py="$SCRIPT" --from-file=ledger.jsonl="$LEDGER" >/dev/null
sed -e "s#RUN_ID#$RUN_ID#g" -e "s#IMAGE_REF#$IMAGE#" -e "s#\"EXPECT\"#\"$EXPECT\"#" "$DIR/reconcile-job.yaml" | kubectl apply -f - >/dev/null
for _ in $(seq 1 60); do
  s=$(kubectl -n $NS get job "reconcile-$RUN_ID" -o jsonpath='{.status.succeeded}{"/"}{.status.failed}')
  case "$s" in 1/*|*/1) break ;; esac
  sleep 2
done
kubectl -n $NS logs "job/reconcile-$RUN_ID"
[ "$(kubectl -n $NS get job "reconcile-$RUN_ID" -o jsonpath='{.status.succeeded}')" = "1" ]
