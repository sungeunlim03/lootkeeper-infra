#!/usr/bin/env bash
# 컨트롤 노드에서 실행: 워커 노드의 내부 IP 를 한 줄에 하나씩 출력
kubectl get nodes -l '!node-role.kubernetes.io/control-plane' \
  -o jsonpath='{range .items[*]}{.status.addresses[?(@.type=="InternalIP")].address}{"\n"}{end}'
