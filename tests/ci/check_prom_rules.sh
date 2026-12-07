#!/usr/bin/env bash
# Prometheus 기록 규칙 검사 (CI iac-check 의 monitoring 작업)
# 1. check_monitoring.py 로 prometheus.yaml 의 ConfigMap 에서 rules.yml 을 꺼낸다 (대시보드 참조·배치 검사도 같이)
# 2. promtool check rules  : 문법·PromQL 확인, 규칙이 1개 이상 읽혔는지 확인
# 3. promtool test rules   : tests/ci/prom_rules_test.yml 단위 시험 (예전 규칙이면 실패하도록 만든 값)
# promtool 은 클러스터와 같은 Prometheus 이미지(k8s/approved-images.txt 의 digest 고정 주소)를 docker 로 실행한다.
# 이미 설치된 promtool 을 쓰려면: PROMTOOL=promtool bash tests/ci/check_prom_rules.sh
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

python3 "$ROOT/tests/ci/check_monitoring.py" "$ROOT" --extract "$WORK"
cp "$ROOT/tests/ci/prom_rules_test.yml" "$WORK/"
n_tests=$(awk '/^  - interval:/ {n++} END {print n+0}' "$WORK/prom_rules_test.yml")
[ "$n_tests" -ge 1 ] || { echo "실패: 단위 시험 묶음 0개"; exit 1; }
# 이미지 안 사용자(nobody)도 읽을 수 있게
chmod 755 "$WORK"; chmod 644 "$WORK"/*

if [ -n "${PROMTOOL:-}" ]; then
  DIR="$WORK"
  pt() { $PROMTOOL "$@"; }
else
  IMG="$(sed -n 's/^IMAGE_PROMETHEUS=//p' "$ROOT/k8s/approved-images.txt")"
  [[ "$IMG" =~ @sha256:[0-9a-f]{64}$ ]] || { echo "실패: 승인 목록의 Prometheus 이미지가 digest 고정이 아님 ($IMG)"; exit 1; }
  DIR=/w
  pt() { docker run --rm --network none -v "$WORK:/w:ro" --entrypoint promtool "$IMG" "$@"; }
fi

pt --version
pt check rules "$DIR/rules.yml" | tee "$WORK/check.txt"
grep -Eq 'SUCCESS: [1-9][0-9]* rules found' "$WORK/check.txt" || { echo "실패: promtool 이 규칙을 찾지 못함"; exit 1; }
pt test rules "$DIR/prom_rules_test.yml" | tee "$WORK/test.txt"
grep -q 'SUCCESS' "$WORK/test.txt" || { echo "실패: 단위 시험 결과에 SUCCESS 가 없음"; exit 1; }
echo "통과: 기록 규칙 문법 검사, 단위 시험 묶음 ${n_tests}개"
