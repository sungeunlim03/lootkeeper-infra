"""k8s/ 매니페스트의 컨테이너 image 검사 (CI iac-check 의 한 단계, 로컬에서도 실행 가능)

통과 조건
1. YAML 을 실제로 파싱해 Pod 를 만드는 모든 자원(Deployment·Job·Pod·DaemonSet·StatefulSet·CronJob)의
   containers·initContainers 의 image 를 모은다 (줄 단위 정규식은 흐름 표기 {image: x} 를 놓칠 수 있어서)
2. image 는 앱 자리표시자 IMAGE_REF 이거나, k8s/approved-images.txt 에 있는 자리표시자여야 한다
3. approved-images.txt 의 값은 이름:태그@sha256:<64자리 16진수> 형식이어야 한다 (digest 고정)
4. 찾은 image 가 0개면 실패 (검사가 아무것도 안 보고 통과하지 않게)

실행: python3 tests/ci/check_images.py [저장소 루트]
"""
import re
import sys
from pathlib import Path

import yaml

POD_KINDS = {"Pod", "Deployment", "Job", "DaemonSet", "StatefulSet", "ReplicaSet", "CronJob"}
PINNED = re.compile(r"^[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}$")


def pod_spec(doc):
    kind = doc.get("kind")
    spec = doc.get("spec") or {}
    if kind == "Pod":
        return spec
    if kind == "CronJob":
        return (((spec.get("jobTemplate") or {}).get("spec") or {}).get("template") or {}).get("spec") or {}
    return (spec.get("template") or {}).get("spec") or {}


def main(root):
    root = Path(root)
    approved, problems = {}, []
    for n, line in enumerate((root / "k8s" / "approved-images.txt").read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, _, val = line.partition("=")
        if not re.fullmatch(r"IMAGE_[A-Z0-9_]+", key) or key == "IMAGE_REF":
            problems.append(f"approved-images.txt:{n} 자리표시자 이름이 잘못됨: {key}")
        elif not PINNED.match(val):
            problems.append(f"approved-images.txt:{n} {key} 가 digest 고정이 아님: {val}")
        approved[key] = val
    found = []
    for f in sorted((root / "k8s").rglob("*.yaml")):
        try:
            docs = list(yaml.safe_load_all(f.read_text(encoding="utf-8")))
        except yaml.YAMLError as exc:
            problems.append(f"{f.relative_to(root)}: YAML 파싱 실패 ({exc.__class__.__name__})")
            continue
        for doc in docs:
            if not isinstance(doc, dict) or doc.get("kind") not in POD_KINDS:
                continue
            spec = pod_spec(doc)
            for c in (spec.get("initContainers") or []) + (spec.get("containers") or []):
                img = c.get("image")
                where = f"{f.relative_to(root)} {doc['kind']}/{(doc.get('metadata') or {}).get('name')} 컨테이너 {c.get('name')}"
                found.append((where, img))
                if img == "IMAGE_REF":
                    continue
                if img in approved:
                    continue
                problems.append(f"{where}: image '{img}' 는 IMAGE_REF 나 승인 목록의 자리표시자가 아님")
    for where, img in found:
        print(f"  {img:<20} {where}")
    print(f"image {len(found)}개 검사, 승인 목록 {len(approved)}개")
    if not found:
        problems.append("검사한 image 가 0개 (k8s/ 를 못 읽었거나 구조가 바뀜)")
    if problems:
        print("실패:")
        for p in problems:
            print("  - " + p)
        return 1
    print("통과")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "."))
