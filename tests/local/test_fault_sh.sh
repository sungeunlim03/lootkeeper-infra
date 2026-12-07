#!/usr/bin/env bash
# tests/demo/fault.sh 판정 시험 (가짜 ssh·scp·kubectl·sleep, 클러스터 불필요)
# 각 명령이 실제로 바뀐 것을 확인한 뒤에만 완료를 찍고, 바뀌지 않았거나 명령이 실패하면 종료 코드 1 인지 본다
#   bash tests/local/test_fault_sh.sh   → 결과: tests/local/results/<시각>-fault/report.md
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)"
FT=$(mktemp -d); export FT HOME="$FT" CTRL=fake PATH="$R/tests/local/fault_fake:$PATH"
OUT="$R/tests/local/results/$(date +%Y%m%d-%H%M%S)-fault"; mkdir -p "$OUT"
cp "$R/k8s/demo/netpol-cut.yaml" "$FT/lk-netpol-cut.yaml"; cp "$R/k8s/netpol.yaml" "$FT/lk-netpol.yaml"
pass=0; total=0
{ echo "# fault.sh 판정 시험 ($(date -Iseconds))"; echo; echo "| 경우 | 기대 종료 코드 | 결과 | 마지막 출력 |"; echo "|---|---|---|---|"; } > "$OUT/report.md"
t() {
  local name="$1" want="$2" cmd="$3"; shift 3
  out=$(env "$@" bash "$R/tests/demo/fault.sh" "$cmd" 2>&1); rc=$?
  total=$((total+1)); if [ "$rc" = "$want" ]; then r=통과; pass=$((pass+1)); else r=실패; fi
  echo "[$r] $name rc=$rc (기대 $want)"
  echo "| $name | $want | $r (rc=$rc) | $(echo "$out" | tail -1 | sed 's/|/\\|/g') |" >> "$OUT/report.md"
}
t "F1 item-stop 정상"              0 item-stop   FT_X=1
t "F2 item-stop Pod 가 안 사라짐"   1 item-stop   FT_STUCK=1
t "F3 item-stop scale 실패"        1 item-stop   FT_SCALE_FAIL=1
t "F4 item-start 정상"             0 item-start  FT_X=1
t "F5 item-start rollout 실패"     1 item-start  FT_ROLLOUT_FAIL=1
cp "$R/k8s/netpol.yaml" "$FT/policy"
t "F6 net-cut 정상"                0 net-cut     FT_X=1
cp "$R/k8s/netpol.yaml" "$FT/policy"
t "F7 net-cut 적용이 반영 안 됨"    1 net-cut     FT_APPLY_NOOP=1
t "F8 net-cut apply 실패"          1 net-cut     FT_APPLY_FAIL=1
cp "$R/k8s/demo/netpol-cut.yaml" "$FT/policy"
t "F9 net-restore 정상"            0 net-restore FT_X=1
cp "$R/k8s/demo/netpol-cut.yaml" "$FT/policy"
t "F10 net-restore apply 실패"     1 net-restore FT_APPLY_FAIL=1
t "F11 net-restore 반영 안 됨"      1 net-restore FT_APPLY_NOOP=1
tl() {  # ledger: 종료 코드와 함께 표준 출력이 JSON 줄만인지, 원격에 넘긴 주소가 맞는지 본다
  local name="$1" want="$2" user="$3" want_q="$4"; shift 4
  rm -f "$FT/last_exec"
  out=$(env "$@" bash "$R/tests/demo/fault.sh" ledger $user 2>/dev/null); rc=$?
  ok=1
  [ "$rc" = "$want" ] || ok=0
  if [ "$want" = 0 ]; then
    echo "$out" | python3 -c 'import json,sys; [json.loads(l) for l in sys.stdin if l.strip()]' 2>/dev/null || ok=0
    grep -qF "admin/ledger$want_q'" "$FT/last_exec" 2>/dev/null || ok=0
  fi
  total=$((total+1)); if [ "$ok" = 1 ]; then r=통과; pass=$((pass+1)); else r=실패; fi
  echo "[$r] $name rc=$rc (기대 $want)"
  echo "| $name | $want | $r (rc=$rc) | $(echo "$out" | tail -1 | cut -c1-60 | sed 's/|/\\|/g') |" >> "$OUT/report.md"
}
tl "F12 ledger 전체"                0 ""        ""                FT_X=1
tl "F13 ledger 사용자 지정"          0 "s1_test" "?user_id=s1_test" FT_X=1
tl "F14 ledger 잘못된 사용자 ID"     1 "a;rm"    ""                FT_X=1
tl "F15 ledger Pod 안 호출 실패"     1 "s1_test" ""                FT_EXEC_FAIL=1
echo; echo "결과: $pass/$total 통과 ($OUT/report.md)"
{ echo; echo "결과: $pass/$total 통과"; } >> "$OUT/report.md"
rm -rf "$FT"
[ "$pass" = "$total" ]
