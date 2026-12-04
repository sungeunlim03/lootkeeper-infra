#!/usr/bin/env bash
# 컨트롤 노드에서 실행 (deploy.sh selfcheck 가 호출): 앱 계정 4개로 DB 접속·권한 확인 Job 실행
# Job 은 실행마다 새 이름(RUN_ID)으로 만들고, 끝난 Job 은 1시간 뒤 자동 삭제(ttlSecondsAfterFinished)
set -euo pipefail
IMAGE="${1:?IMAGE 필요}"
REQUIRE="${2:-}"   # 비우면 TLS 사용만 확인, "verify-full" 또는 "verify-full,hostssl"
DIR="$(cd "$(dirname "$0")" && pwd)"
RUN_ID=$(date +%H%M%S)
sed -e "s#RUN_ID#$RUN_ID#g" -e "s#IMAGE_REF#$IMAGE#" -e "s#SELFCHECK_REQUIRE_VALUE#$REQUIRE#" "$DIR/db-selfcheck.yaml" | kubectl apply -f - >/dev/null
echo "RUN_ID=$RUN_ID 시작 $(date '+%H:%M:%S'), 요구 조건: ${REQUIRE:-TLS 사용}"
fail=0
for j in lootkeeper/selfcheck-receiver lootkeeper/selfcheck-dispatcher lootkeeper/selfcheck-status game/selfcheck-item; do
  ns=${j%%/*}; job="${j##*/}-$RUN_ID"
  for _ in $(seq 1 60); do
    s=$(kubectl -n "$ns" get job "$job" -o jsonpath='{.status.succeeded}{"/"}{.status.failed}')
    case "$s" in 1/*|*/1) break ;; esac
    sleep 3
  done
  echo; kubectl -n "$ns" logs "job/$job" 2>&1 || true
  [ "$(kubectl -n "$ns" get job "$job" -o jsonpath='{.status.succeeded}')" = "1" ] || fail=1
done
echo
if [ $fail = 0 ]; then echo "판정: 계정 4개 모두 기대와 같음"; else echo "판정: 기대와 다른 항목 있음 (위 [NG] 줄)"; exit 1; fi
