"""k8s/checks/pull-test.sh 의 판정 로직 시험 (가짜 kubectl 사용, 클러스터 불필요).

워커가 0대이거나 기대보다 적으면 실패해야 하고, 기대 수만큼 모두 성공해야만 통과해야 한다.

| 경우 | 기대 |
| K1 워커 0대 | 실패 (시험 Pod 를 만들지 않음) |
| K2 워커 2대 (기대 3대) | 실패 |
| K3 워커 3대 모두 성공 | 통과 |
| K4 워커 3대 중 1대 pull 실패 | 실패 |

k8s/deploy.sh plan (가짜 ssh·scp·kubectl): 클러스터를 바꾸지 않고 kubectl diff 만 부르는지, diff 오류를 숨기지 않는지
| K5 차이 있음 | 종료 0, diff·dry-run 만 호출(apply 없음), 앱·모니터링 파일 5개 + 대시보드 ConfigMap 비교, 자리표시자(IMAGE_REF·IMAGE_PROMETHEUS·PROM_CONFIG_SHA)가 실제 값으로 바뀐 파일로 비교 |
| K6 kubectl diff 오류 | 종료 코드 0 이 아님 |
| K7 IMAGE 형식 오류 | 원격 호출 전에 중단 |
| K8 대시보드 ConfigMap diff 오류 | 종료 코드 0 이 아님 |
| K20 CACHE_MODE (12/10) | 없으면 off, on 이면 on 으로 채운 파일로 비교 (자리표시자 CACHE_MODE_VALUE 가 남지 않음). 그 밖의 값은 원격 호출 전에 중단 |

deploy.sh rules (Prometheus 기록 규칙 확인, 가짜 ssh·kubectl·sleep, 규칙 응답은 저장소 규칙 이름으로 만든다)
| 경우 | 기대 |
| K9 모두 ok | 종료 0, 지금 값 출력 |
| K10 규칙 하나가 err | 다시 보지 않고 바로 실패 |
| K11 계속 평가 전(unknown) | 정해진 횟수 뒤 실패 |
| K12 처음 평가 전 → 다음 확인에서 ok | 종료 0 (2번째 확인) |
| K13 저장소 규칙 하나가 Prometheus 에 없음 | 실패 |
| K14 응답을 읽지 못함(빈 응답) | 실패 |
| K15 수집 대상 0개가 계속 (12/7 배포 직후 모습) | 정해진 횟수 뒤 실패, 규칙 확인으로 넘어가지 않음 |
| K16 대상 0개 → 다음 확인에서 모두 up | 종료 0 |
| K17 item-server 대상 없음 | 실패 |
| K18 dispatcher 대상 down | 실패 |
| K19 대상 응답을 읽지 못함 | 실패 |

실행: python3 -u tests/local/test_k8s_scripts.py
"""
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "k8s" / "checks" / "pull-test.sh"

# 가짜 kubectl: FAKE_NODES(노드 이름 목록), FAKE_FAIL(실패시킬 노드) 환경 변수로 동작을 정한다
FAKE = r'''#!/usr/bin/env bash
args="$*"
echo "$args" >> "$FAKE_LOG"
case "$args" in
  *"get nodes"*) printf '%s' "$FAKE_NODES" ;;
  *"delete pod"*) ;;
  *"apply -f -"*) cat >/dev/null ;;
  *" wait "*) for f in $FAKE_FAIL; do [[ "$args" == *"pull-test-${f##*-}"* ]] && exit 1; done; exit 0 ;;
  *imageID*) printf 'ghcr.io/x/lootkeeper@sha256:abc' ;;
  *" logs "*) echo "pull ok" ;;
esac
'''


def run(nodes, fail=""):
    with tempfile.TemporaryDirectory() as d:
        k = Path(d) / "kubectl"
        k.write_text(FAKE)
        k.chmod(0o755)
        log = Path(d) / "calls.log"
        env = {**os.environ, "PATH": f"{d}:{os.environ['PATH']}", "FAKE_NODES": nodes, "FAKE_FAIL": fail,
               "FAKE_LOG": str(log)}
        r = subprocess.run(["bash", str(SCRIPT), "ghcr.io/x/lootkeeper@sha256:abc", "3"], env=env,
                           capture_output=True, text=True, timeout=30)
        calls = log.read_text() if log.exists() else ""
        return r.returncode, r.stdout + r.stderr, calls


PLAN_FAKE_SSH = r'''#!/usr/bin/env bash
exec bash -c "${@: -1}"
'''
PLAN_FAKE_SCP = r'''#!/usr/bin/env bash
src="${@: -2:1}"; cp -r "$src" "$HOME/$(echo "${@: -1}" | sed 's/.*://')"
'''
PLAN_FAKE_KUBECTL = r'''#!/usr/bin/env bash
echo "$*" >> "$FAKE_LOG"
case "$*" in
  "diff -f "*) a="$*"; f="${a#diff -f }"; cp "$f" "$HOME/seen-$(basename "$f")"
     case "$f" in
       *plan-apps.yaml) echo "-  image: old"; echo "+  image: new"; exit "${FAKE_APPS_RC:-1}" ;;
       *plan-grafana-dashboards.yaml) exit "${FAKE_DASH_RC:-0}" ;;
       *) exit 0 ;;
     esac ;;
  "-n monitoring create configmap grafana-dashboards --from-file=lootkeeper.json="*" --dry-run=client -o yaml")
     a="$*"; f="${a#*lootkeeper.json=}"; f="${f%% *}"; echo "kind: ConfigMap"; echo "data: {lootkeeper.json: $(wc -c < "$f")}" ;;
  "-n monitoring exec deploy/prometheus -- wget -qO- http://localhost:9090/api/v1/rules")
     n=$(cat "$HOME/rules-n" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$HOME/rules-n"
     set -- $FAKE_RULES; shift $(( n > $# ? $# - 1 : n - 1 )); cat "$1" ;;
  "-n monitoring exec deploy/prometheus -- wget -qO- http://localhost:9090/api/v1/targets?state=active")
     n=$(cat "$HOME/targets-n" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$HOME/targets-n"
     set -- $FAKE_TARGETS; shift $(( n > $# ? $# - 1 : n - 1 )); cat "$1" ;;
  "-n monitoring exec deploy/prometheus -- sh -c "*)
     for q in lk:queue_waiting_total lk:item_server_up_pods; do
       printf '%s {"status":"success","data":{"result":[{"metric":{},"value":[1,"2"]}]}}\n' "$q"; done ;;
  *) echo "unexpected $*" >&2; exit 3 ;;
esac
'''
FAKE_SLEEP = "#!/usr/bin/env bash\nexit 0\n"
IMG = "ghcr.io/x/lootkeeper@sha256:" + "a" * 64


def run_plan(image=IMG, apps_rc="1", dash_rc="0", cache_mode=None):
    with tempfile.TemporaryDirectory() as d:
        for name, body in (("ssh", PLAN_FAKE_SSH), ("scp", PLAN_FAKE_SCP), ("kubectl", PLAN_FAKE_KUBECTL)):
            f = Path(d) / name
            f.write_text(body)
            f.chmod(0o755)
        home = Path(d) / "home"
        home.mkdir()
        log = Path(d) / "calls.log"
        env = {**os.environ, "PATH": f"{d}:{os.environ['PATH']}", "HOME": str(home), "CTRL": "fake", "IMAGE": image,
               "FAKE_LOG": str(log), "FAKE_APPS_RC": apps_rc, "FAKE_DASH_RC": dash_rc}
        env.pop("CACHE_MODE", None)
        if cache_mode is not None:
            env["CACHE_MODE"] = cache_mode
        r = subprocess.run(["bash", str(ROOT / "k8s" / "deploy.sh"), "plan"], env=env, capture_output=True, text=True,
                           timeout=30)
        seen = {f.name[5:]: f.read_text() for f in home.glob("seen-*")}
        return r.returncode, r.stdout + r.stderr, log.read_text() if log.exists() else "", seen


RECORDS = re.findall(r"^\s*- record: (\S+)\s*$", (ROOT / "k8s" / "monitoring" / "prometheus.yaml").read_text(encoding="utf-8"),
                     re.M)


def rules_json(health=None, drop=()):
    health = health or {}
    rules = [{"name": n, "type": "recording", "health": health.get(n, "ok"),
              "lastError": "parse error" if health.get(n) == "err" else ""} for n in RECORDS if n not in drop]
    return json.dumps({"status": "success", "data": {"groups": [{"name": "lootkeeper", "rules": rules}]}})


APPS = {"receiver": 2, "dispatcher": 2, "status-api": 2, "item-server": 2, "shop": 1}


def targets_json(apps=None, down=()):
    """apps: app 이름 → Pod 수 (기본 실제 구성). down: health 를 down 으로 할 app"""
    apps = APPS if apps is None else apps
    t = [{"labels": {"job": "prometheus"}, "health": "up"}] if "prometheus" not in down else []
    for a, n in apps.items():
        t += [{"labels": {"job": "lootkeeper-pods", "app": a}, "health": "down" if a in down else "up"} for _ in range(n)]
    return json.dumps({"status": "success", "data": {"activeTargets": t}})


def run_rules(responses, tries="3", targets=None):
    """responses: 차례로 돌려줄 규칙 응답(문자열) 목록. 마지막 것은 그 뒤로도 계속 돌려준다. targets 도 같은 방식"""
    targets = targets or [targets_json()]
    with tempfile.TemporaryDirectory() as d:
        for name, body in (("ssh", PLAN_FAKE_SSH), ("kubectl", PLAN_FAKE_KUBECTL), ("sleep", FAKE_SLEEP)):
            f = Path(d) / name
            f.write_text(body)
            f.chmod(0o755)
        home = Path(d) / "home"
        home.mkdir()
        files = []
        for i, body in enumerate(responses):
            f = Path(d) / f"rules-{i}.json"
            f.write_text(body)
            files.append(str(f))
        tfiles = []
        for i, body in enumerate(targets):
            f = Path(d) / f"targets-{i}.json"
            f.write_text(body)
            tfiles.append(str(f))
        log = Path(d) / "calls.log"
        env = {**os.environ, "PATH": f"{d}:{os.environ['PATH']}", "HOME": str(home), "CTRL": "fake",
               "FAKE_LOG": str(log), "FAKE_RULES": " ".join(files), "LK_RULE_TRIES": tries,
               "FAKE_TARGETS": " ".join(tfiles), "LK_TARGET_TRIES": tries}
        r = subprocess.run(["bash", str(ROOT / "k8s" / "deploy.sh"), "rules"], env=env, capture_output=True, text=True,
                           timeout=30)
        return r.returncode, r.stdout + r.stderr


def main():
    results = []

    def check(case, ok, detail):
        results.append(ok)
        print(f"{'PASS' if ok else 'FAIL'} {case}: {detail}")

    rc, out, calls = run("")
    check("K1 워커 0대", rc == 1 and "0대 발견" in out and "apply" not in calls, f"종료 코드 {rc}, {out.strip().splitlines()[-1]}")
    rc, out, calls = run("lk-node-a lk-node-b")
    check("K2 워커 2대 (기대 3대)", rc == 1 and "2대 발견" in out and "apply" not in calls, f"종료 코드 {rc}, {out.strip().splitlines()[-1]}")
    rc, out, _ = run("lk-node-a lk-node-b lk-node-c")
    check("K3 워커 3대 모두 성공", rc == 0 and "3대 중 3대" in out, f"종료 코드 {rc}, {out.strip().splitlines()[-1]}")
    rc, out, _ = run("lk-node-a lk-node-b lk-node-c", fail="lk-node-b")
    check("K4 3대 중 1대 실패", rc == 1 and "3대 중 2대만" in out, f"종료 코드 {rc}, {out.strip().splitlines()[-1]}")
    rc, out, calls, seen = run_plan()
    only_read = calls and all(c.startswith("diff -f ") or "--dry-run=client" in c for c in calls.strip().splitlines())
    prom = seen.get("plan-prometheus.yaml", "")
    sha = re.search(r"lootkeeper/config-sha256: ([0-9a-f]{64})", prom)
    check("K5 plan 차이 있음", rc == 0 and only_read and calls.count("diff -f") == 6 and IMG in seen.get("plan-apps.yaml", "")
          and "IMAGE_REF" not in seen.get("plan-apps.yaml", "x") and "IMAGE_PROMETHEUS" not in prom
          and "CACHE_MODE_VALUE" not in seen.get("plan-apps.yaml", "x")
          and '{name: CACHE_MODE, value: "off"}' in seen.get("plan-apps.yaml", "")
          and "PROM_CONFIG_SHA" not in prom and sha is not None and "@sha256:" in prom
          and "plan-grafana-dashboards.yaml" in seen and "차이가 있는 파일 1개" in out,
          f"종료 코드 {rc}, diff {calls.count('diff -f')}회, 비교한 파일 {sorted(seen)}")
    rc, out, calls, _ = run_plan(apps_rc="2")
    check("K6 plan diff 오류", rc != 0 and "kubectl diff 실패" in out, f"종료 코드 {rc}")
    rc, out, calls, seen = run_plan(cache_mode="on")
    rc2, out2, calls2, _ = run_plan(cache_mode="yes")
    check("K20 CACHE_MODE", rc == 0 and '{name: CACHE_MODE, value: "on"}' in seen.get("plan-apps.yaml", "")
          and rc2 == 1 and "CACHE_MODE 는 on 또는 off" in out2 and calls2 == "",
          f"on → 종료 코드 {rc}, 잘못된 값 → 종료 코드 {rc2}, 원격 호출 {len(calls2)}자")
    rc, out, calls, _ = run_plan(image="ghcr.io/x/lootkeeper:latest")
    check("K7 plan IMAGE 형식 오류", rc == 1 and not calls and "digest" in out, f"종료 코드 {rc}")
    rc, out, calls, _ = run_plan(dash_rc="2")
    check("K8 plan 대시보드 diff 오류", rc != 0 and "kubectl diff 실패: grafana-dashboards" in out, f"종료 코드 {rc}")

    first = RECORDS[0]
    rc, out = run_rules([rules_json()])
    check("K9 규칙 모두 ok", rc == 0 and "1번째 확인: 모두 ok" in out and "lk:item_server_up_pods" in out and len(RECORDS) >= 5,
          f"종료 코드 {rc}, 규칙 {len(RECORDS)}개")
    rc, out = run_rules([rules_json({first: "err"})])
    check("K10 규칙 하나 err (다시 보지 않고 바로 실패)", rc == 1 and "오류: parse error" in out and "다시" not in out, f"종료 코드 {rc}")
    rc, out = run_rules([rules_json({first: "unknown"})], tries="3")
    check("K11 계속 평가 전", rc == 1 and "3번 확인하는 동안 평가되지 않음" in out, f"종료 코드 {rc}")
    rc, out = run_rules([rules_json({first: "unknown"}), rules_json()])
    check("K12 평가 전 → ok", rc == 0 and "2번째 확인: 모두 ok" in out, f"종료 코드 {rc}")
    rc, out = run_rules([rules_json(drop=(RECORDS[-1],))])
    check("K13 규칙 하나 없음", rc == 1 and "저장소와 다름" in out and RECORDS[-1] in out, f"종료 코드 {rc}")
    rc, out = run_rules([""])
    check("K14 빈 응답", rc == 1 and "규칙 응답을 읽지 못함" in out, f"종료 코드 {rc}")

    rc, out = run_rules([rules_json()], targets=[targets_json(apps={}, down=("prometheus",))])
    check("K15 대상 0개가 계속 (12/7 배포 때 모습)", rc == 1 and "3번 확인하는 동안 모두 up 이 되지 않음" in out
          and "기록 규칙" not in out, f"종료 코드 {rc}")
    rc, out = run_rules([rules_json()], targets=[targets_json(apps={}, down=("prometheus",)), targets_json()])
    check("K16 대상 0개 → 모두 up", rc == 0 and "2번째 확인: 모두 up" in out and "item-server  2/2 up" in out, f"종료 코드 {rc}")
    rc, out = run_rules([rules_json()], targets=[targets_json(apps={k: v for k, v in APPS.items() if k != "item-server"})])
    check("K17 item-server 대상 없음", rc == 1 and "아직 없는 대상: ['item-server']" in out, f"종료 코드 {rc}")
    rc, out = run_rules([rules_json()], targets=[targets_json(down=("dispatcher",))])
    check("K18 dispatcher down", rc == 1 and "dispatcher   0/2 up" in out, f"종료 코드 {rc}")
    rc, out = run_rules([rules_json()], targets=[""])
    check("K19 대상 빈 응답", rc == 1 and "대상 응답을 읽지 못함" in out and "기록 규칙" not in out, f"종료 코드 {rc}")
    print(f"\n결과: {sum(results)}/{len(results)} 통과")
    raise SystemExit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
