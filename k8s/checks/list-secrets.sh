#!/usr/bin/env bash
# 컨트롤 노드에서 실행: Secret 이름·키 이름만 보여 준다 (값과 base64 는 출력하지 않음)
# last-applied 주석이 없어야 한다 (일반 apply 는 이 주석에 값 사본을 남김)
set -euo pipefail
for ns in lootkeeper game lk-audit shop monitoring; do
  kubectl -n "$ns" get secret -o go-template='{{range .items}}  {{.metadata.namespace}}/{{.metadata.name}}  키: {{range $k, $v := .data}}{{$k}} {{end}} last-applied 주석: {{if .metadata.annotations}}{{if index .metadata.annotations "kubectl.kubernetes.io/last-applied-configuration"}}있음(확인 필요){{else}}없음{{end}}{{else}}없음{{end}}{{"\n"}}{{end}}'
done
