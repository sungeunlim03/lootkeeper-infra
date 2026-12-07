"""k8s/checks/pull-test.sh 의 판정 로직 시험 (가짜 kubectl 사용, 클러스터 불필요).

워커가 0대이거나 기대보다 적으면 실패해야 하고, 기대 수만큼 모두 성공해야만 통과해야 한다.

| 경우 | 기대 |
| K1 워커 0대 | 실패 (시험 Pod 를 만들지 않음) |
| K2 워커 2대 (기대 3대) | 실패 |
| K3 워커 3대 모두 성공 | 통과 |
| K4 워커 3대 중 1대 pull 실패 | 실패 |

k8s/deploy.sh plan (가짜 ssh·scp·kubectl): 클러스터를 바꾸지 않고 kubectl diff 만 부르는지, diff 오류를 숨기지 않는지
| K5 차이 있음 | 종료 0, diff 만 호출(apply 없음), 이미지 자리표시자가 실제 digest 로 바뀐 파일로 비교 |
| K6 kubectl diff 오류 | 종료 코드 0 이 아님 |
| K7 IMAGE 형식 오류 | 원격 호출 전에 중단 |

실행: python3 -u tests/local/test_k8s_scripts.py
"""
import os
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
     case "$f" in *apps.yaml) echo "-  image: old"; echo "+  image: new"; exit "${FAKE_APPS_RC:-1}" ;; *) exit 0 ;; esac ;;
  *) echo "unexpected $*" >&2; exit 3 ;;
esac
'''
IMG = "ghcr.io/x/lootkeeper@sha256:" + "a" * 64


def run_plan(image=IMG, apps_rc="1"):
    with tempfile.TemporaryDirectory() as d:
        for name, body in (("ssh", PLAN_FAKE_SSH), ("scp", PLAN_FAKE_SCP), ("kubectl", PLAN_FAKE_KUBECTL)):
            f = Path(d) / name
            f.write_text(body)
            f.chmod(0o755)
        home = Path(d) / "home"
        home.mkdir()
        log = Path(d) / "calls.log"
        env = {**os.environ, "PATH": f"{d}:{os.environ['PATH']}", "HOME": str(home), "CTRL": "fake", "IMAGE": image,
               "FAKE_LOG": str(log), "FAKE_APPS_RC": apps_rc}
        r = subprocess.run(["bash", str(ROOT / "k8s" / "deploy.sh"), "plan"], env=env, capture_output=True, text=True,
                           timeout=30)
        seen = (home / "seen-plan-apps.yaml").read_text() if (home / "seen-plan-apps.yaml").exists() else ""
        return r.returncode, r.stdout + r.stderr, log.read_text() if log.exists() else "", seen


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
    only_diff = calls and all(c.startswith("diff -f ") for c in calls.strip().splitlines())
    check("K5 plan 차이 있음", rc == 0 and only_diff and calls.count("diff -f") == 3 and IMG in seen
          and "IMAGE_REF" not in seen and "차이가 있는 파일 1개" in out, f"종료 코드 {rc}, 호출 {calls.count('diff -f')}회")
    rc, out, calls, _ = run_plan(apps_rc="2")
    check("K6 plan diff 오류", rc != 0 and "kubectl diff 실패" in out, f"종료 코드 {rc}")
    rc, out, calls, _ = run_plan(image="ghcr.io/x/lootkeeper:latest")
    check("K7 plan IMAGE 형식 오류", rc == 1 and not calls and "digest" in out, f"종료 코드 {rc}")
    print(f"\n결과: {sum(results)}/{len(results)} 통과")
    raise SystemExit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
