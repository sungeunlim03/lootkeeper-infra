#!/usr/bin/env bash
# 컨트롤 노드에서 실행 (deploy.sh resolve-images 가 호출): 태그로 지정한 이미지를 워커가 실제로 받게 하고,
# 받은 이미지의 digest 를 출력한다 → k8s/approved-images.txt 에 그 값을 적어 고정한다
#   bash resolve-digest.sh <이름:태그> [<이름:태그> ...]
# 이미지 안에서는 'sh -c "exit 0"' 만 실행한다 (Prometheus·Grafana 이미지 모두 sh 가 있음). 끝난 Pod 의 imageID 를 읽고 지운다
set -euo pipefail
NS=lootkeeper
for ref in "$@"; do
  name="resolve-$(echo "$ref" | tr -c 'a-z0-9' '-' | cut -c1-40 | sed 's/-*$//')"
  kubectl -n $NS delete pod "$name" --ignore-not-found --wait=true >/dev/null
  cat <<YAML | kubectl apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata: {name: $name, namespace: $NS, labels: {lk-check: resolve}}
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  securityContext: {runAsNonRoot: true, runAsUser: 65534, seccompProfile: {type: RuntimeDefault}}
  containers:
    - name: c
      image: $ref
      imagePullPolicy: Always
      command: ["sh", "-c", "exit 0"]
      resources: {requests: {cpu: 10m, memory: 16Mi}, limits: {cpu: 100m, memory: 64Mi}}
      securityContext: {allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: {drop: [ALL]}}
YAML
  id=""
  for _ in $(seq 1 60); do
    phase=$(kubectl -n $NS get pod "$name" -o jsonpath='{.status.phase}' 2>/dev/null || true)
    id=$(kubectl -n $NS get pod "$name" -o jsonpath='{.status.containerStatuses[0].imageID}' 2>/dev/null || true)
    [ -n "$id" ] && { [ "$phase" = Succeeded ] || [ "$phase" = Failed ]; } && break
    sleep 2
  done
  kubectl -n $NS delete pod "$name" --ignore-not-found --wait=false >/dev/null
  if [[ "$id" =~ @(sha256:[0-9a-f]{64})$ ]]; then
    echo "${ref}@${BASH_REMATCH[1]}"
  else
    echo "실패: $ref (imageID 를 얻지 못함: '${id}'). kubectl -n $NS describe pod 로 pull 오류 확인" >&2
    exit 1
  fi
done
