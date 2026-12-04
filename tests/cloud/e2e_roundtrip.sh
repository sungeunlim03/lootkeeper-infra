#!/usr/bin/env bash
# 정상 흐름 한 바퀴 시험 (클라우드). 사용자 PC 에서 실행 (VPN 연결)
#
#   CTRL=<컨트롤 노드 IP> IMAGE=<digest 고정 이미지> bash tests/cloud/e2e_roundtrip.sh [건수, 기본 100]
#   VIA=lb ... 를 앞에 붙이면 lb(Nginx) 를 https 로 거쳐 접수·조회한다. 시험용 CA(secrets/tls/ca.crt)로 서버 인증서를 검증 (기본: 워커 1대의 NodePort 직접, http)
#
# 흐름: 모의 결제사(k6 VM) → receiver(NodePort) → 중계 DB → dispatcher → item-server → 지급 DB
#       → status-api 로 처리 완료 확인 → 대조 Job(lk-audit, 읽기 전용) 으로 결제 ID별 대조
# 통과 조건 (모두 만족해야 함, 0건 통과 방지)
#   - 서로 다른 이벤트 N건 발송, N건 모두 2xx 접수
#   - status-api 에서 이번 실행분 N건이 처리 완료(delivered)로 보이고, 표본 1건 상태 조회가 delivered
#   - 대조: 발송·접수·저장·처리 완료·지급 건수가 모두 N, 사용자·상품·수량·인벤토리 불일치 0
# 기록: tests/cloud/results/<RUN_ID>/ (IP 는 파일에 쓰지 않음)
# 클러스터 변경: lk-audit 네임스페이스에 ConfigMap e2e-<RUN_ID> 와 Job 을 만든다 (Job 은 1시간 뒤 자동 삭제)
set -euo pipefail

N="${1:-100}"
: "${CTRL:?CTRL 필요}"; : "${IMAGE:?IMAGE 필요}"
[[ "$IMAGE" =~ @sha256:[0-9a-f]{64}$ ]] || { echo "중단: IMAGE 는 digest 고정 주소여야 합니다"; exit 1; }
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
RUN_ID=$(date +%m%d-%H%M%S)
OUT="$ROOT/tests/cloud/results/$RUN_ID"; mkdir -p "$OUT"
O=(-o BatchMode=yes -o ConnectTimeout=10 -o LogLevel=ERROR)
K6=$(terraform -chdir="$ROOT/terraform" output -json vm_ips | python3 -c 'import json,sys; print(json.load(sys.stdin)["k6"])')
on_k6() { ssh "${O[@]}" "ubuntu@$K6" "$@"; }
on_ctrl() { ssh "${O[@]}" "cloud@$CTRL" "$@"; }
log() { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*" | tee -a "$OUT/run.log"; }

log "RUN_ID=$RUN_ID 목표 ${N}건, 이미지 ${IMAGE##*@}"
on_ctrl "rm -rf ~/lk-k8s"; scp -q "${O[@]}" -r "$ROOT/k8s" "cloud@$CTRL:lk-k8s"
VIA="${VIA:-nodeport}"
if [ "$VIA" = "lb" ]; then
  LBIP=$(terraform -chdir="$ROOT/terraform" output -json vm_ips | python3 -c 'import json,sys; print(json.load(sys.stdin)["lb"])')
  RCV="https://$LBIP"; STA="https://$LBIP"
  CAF="$ROOT/secrets/tls/ca.crt"; [ -f "$CAF" ] || { echo "중단: secrets/tls/ca.crt 없음 (config/tls/make-certs.sh)"; exit 1; }
  log "접수·조회 주소: lb (Nginx, https, 시험용 CA 로 인증서 검증) 경유 → 워커 3대 NodePort 로 분산"
else
  W1=$(on_ctrl "bash ~/lk-k8s/checks/worker-ips.sh" | head -1)
  RCV="http://$W1:30080"; STA="http://$W1:30081"
  log "접수·조회 주소: 워커 1대의 NodePort 직접 (lb 미경유)"
fi

log "1. k6 VM 준비 (가상환경, 발송 도구, 서명 키 파일)"
on_k6 "mkdir -p ~/lk/app/lootkeeper ~/lk/tests/tools ~/lk/runs && { test -x ~/lk-venv/bin/python || python3 -m venv ~/lk-venv; } \
  && ~/lk-venv/bin/pip install -q 'httpx==0.29.0' 'psycopg[binary]==3.3.9' 'psycopg-pool==3.3.3'"
scp -q "${O[@]}" "$ROOT/app/lootkeeper/__init__.py" "$ROOT/app/lootkeeper/common.py" "ubuntu@$K6:lk/app/lootkeeper/"
scp -q "${O[@]}" "$ROOT/tests/tools/mock_provider.py" "ubuntu@$K6:lk/tests/tools/"
WH="$ROOT/secrets/webhook.env"; git -C "$ROOT" check-ignore -q "$WH" || { echo "중단: webhook.env 가 Git 무시 대상이 아님"; exit 1; }
WEBHOOK_SECRET=$(grep '^WEBHOOK_SECRET=' "$WH" | cut -d= -f2-)
printf '%s' "$WEBHOOK_SECRET" | on_k6 "umask 077; cat > ~/lk/webhook.secret"
CA_OPT=""; CURL_CA=""
if [ "$VIA" = "lb" ]; then
  on_k6 "cat > ~/lk/ca.crt" < "$CAF"     # CA 인증서는 공개 정보 (키가 아님)
  CA_OPT="--ca-file ~/lk/ca.crt"; CURL_CA="--cacert ~/lk/ca.crt"
fi

summary() { on_k6 "curl -s --max-time 5 $CURL_CA $STA/status/summary"; }
BEFORE=$(summary); echo "$BEFORE" > "$OUT/status_before.json"
log "2. 발송 전 상태: $BEFORE"

log "3. 발송 (서로 다른 이벤트 ${N}건, 실행별 사용자 ID)"
PREFIX="r${RUN_ID//-/}"
T_SEND=$(date +%s)
on_k6 "~/lk-venv/bin/python ~/lk/tests/tools/mock_provider.py --url $RCV --secret-file ~/lk/webhook.secret \
  --count $N --prefix $PREFIX --unique-users --ledger ~/lk/runs/$RUN_ID.jsonl $CA_OPT" | tee "$OUT/send_summary.json"
scp -q "${O[@]}" "ubuntu@$K6:lk/runs/$RUN_ID.jsonl" "$OUT/ledger.jsonl"

log "4. 처리 완료 대기 (status-api, 최대 180초)"
B_DEL=$(echo "$BEFORE" | python3 -c 'import json,sys; print(json.load(sys.stdin)["counts"]["delivered"])')
DONE=0
for i in $(seq 1 180); do
  S=$(summary || echo '{}')
  read -r DEL WAIT <<<"$(echo "$S" | python3 -c 'import json,sys
try:
    c=json.load(sys.stdin)["counts"]; print(c["delivered"], c["pending"]+c["in_flight"])
except Exception: print(-1, -1)')"
  echo "$(date +%H:%M:%S) delivered=$DEL waiting=$WAIT" >> "$OUT/status_poll.txt"
  if [ "$DEL" -ge $((B_DEL + N)) ] && [ "$WAIT" -eq 0 ]; then DONE=1; break; fi
  sleep 1
done
T_DONE=$(date +%s)
summary > "$OUT/status_after.json"
log "   처리 완료: $([ $DONE = 1 ] && echo 예 || echo 아니오), 발송 시작부터 $((T_DONE - T_SEND))초, 상태: $(cat "$OUT/status_after.json")"
SAMPLE=$(head -1 "$OUT/ledger.jsonl" | python3 -c 'import json,sys; print(json.load(sys.stdin)["event_id"])')
on_k6 "curl -s --max-time 5 $CURL_CA $STA/status/$SAMPLE" > "$OUT/status_sample.json"
log "   표본 상태 조회: $(cat "$OUT/status_sample.json")"

log "5. 대조 Job (lk-audit, 읽기 전용 감사 계정, 목표 ${N}건)"
on_ctrl "mkdir -p ~/lk-e2e/$RUN_ID"
scp -q "${O[@]}" "$ROOT/tests/tools/reconcile.py" "$OUT/ledger.jsonl" "cloud@$CTRL:lk-e2e/$RUN_ID/"
set +e
on_ctrl "bash ~/lk-k8s/checks/reconcile.sh '$IMAGE' '$RUN_ID' $N ~/lk-e2e/$RUN_ID/reconcile.py ~/lk-e2e/$RUN_ID/ledger.jsonl" > "$OUT/reconcile.json"
RC=$?
set -e
log "   대조 Job 종료 코드: $RC"

log "6. 판정"
python3 - "$OUT" "$N" "$RC" "$DONE" "$((T_DONE - T_SEND))" "$VIA" <<'PY'
import json, sys
out, n, rc, done, secs, via = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), sys.argv[4] == "1", int(sys.argv[5]), sys.argv[6]
send = json.loads(open(f"{out}/send_summary.json").read().strip().splitlines()[-1])
try:
    rec = json.load(open(f"{out}/reconcile.json"))
except ValueError:
    rec = {}
try:
    sample = json.load(open(f"{out}/status_sample.json"))
except ValueError:
    sample = {}
exp = rec.get("expectation", {})
checks = [
    ("발송 이벤트 = 목표", send.get("sent_events") == n, f"{send.get('sent_events')} / {n}"),
    ("2xx 접수 = 목표", send.get("acked") == n, f"{send.get('acked')} / {n} (요청 {send.get('requests')}회, p95 {send.get('latency_p95_ms')} ms)"),
    ("status-api 처리 완료 확인", done, f"발송 시작부터 {secs}초"),
    ("표본 상태 조회 = delivered", sample.get("status") == "delivered", f"{sample.get('status')} ({sample.get('message')})"),
    ("대조: 단계별 건수 = 목표", exp.get("ok") is True, json.dumps(exp.get("counts"), ensure_ascii=False)),
    ("대조: 결제 ID별 불일치 0", rec.get("ok") is True and rc == 0,
     f"필드 불일치 {len(rec.get('event_field_mismatch', []))}/{len(rec.get('grant_field_mismatch', []))}, "
     f"미지급 {len(rec.get('acked_but_not_granted', []))}, 인벤토리 불일치 {len(rec.get('inventory_mismatch', []))}"),
]
ok = all(c[1] for c in checks)
lines = [f"# 정상 흐름 한 바퀴 시험 (클라우드) RUN_ID={out.rstrip('/').split('/')[-1]}", "",
         "> 자동 생성. 범위: " + ("lb(Nginx, https, 시험용 CA 로 인증서 검증) 경유로 접수·조회" if via == "lb" else "워커 1대의 NodePort 로 직접 접수(lb 미경유)")
         + ", 장애 없음, 소량. 부하·장애 시험이 아님.", "",
         f"- 목표 {n}건, 이벤트 접두어 `{send.get('prefix')}`, 발송 {send.get('send_seconds')}초", "",
         "| 확인 | 결과 | 값 |", "|---|---|---|"]
lines += [f"| {c[0]} | {'통과' if c[1] else '실패'} | {c[2]} |" for c in checks]
lines += ["", f"**판정: {'통과' if ok else '실패'}**", "",
          "파일: send_summary.json(발송 결과), ledger.jsonl(결제사 발송 기록), status_poll.txt(처리 진행), "
          "status_sample.json(표본 조회), reconcile.json(대조 Job 출력), run.log"]
open(f"{out}/report.md", "w", encoding="utf-8").write("\n".join(lines) + "\n")
print("\n".join(lines))
sys.exit(0 if ok else 1)
PY
