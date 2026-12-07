"""모니터링 설정 정적 검사 (CI iac-check 의 monitoring 작업, 로컬에서도 실행 가능)

통과 조건
1. k8s/monitoring/prometheus.yaml 의 ConfigMap 에서 prometheus.yml·rules.yml 을 꺼내 YAML 로 읽을 수 있고,
   prometheus.yml 의 rule_files 가 /etc/prometheus/rules.yml 하나이며, 기록 규칙이 1개 이상, 이름이 겹치지 않음
2. 대시보드(k8s/monitoring/dashboard-lootkeeper.json)가 JSON 으로 읽히고 패널이 1개 이상, 패널 id 가 겹치지 않음
3. 대시보드 쿼리에 쓴 기록 규칙 이름(lk:xxx)이 모두 rules.yml 에 있음 (오타·이름 변경으로 빈 칸이 되는 것 방지)
4. 패널 배치(gridPos)가 24칸 안이고 서로 겹치지 않음

--extract <폴더> 를 주면 rules.yml 을 그 폴더에 써 준다 (tests/ci/check_prom_rules.sh 가 promtool 시험에 씀)
실행: python3 tests/ci/check_monitoring.py [저장소 루트] [--extract 폴더]
"""
import json
import re
import sys
from pathlib import Path

import yaml


def fail(msg):
    print(f"실패: {msg}")
    raise SystemExit(1)


def main():
    args = sys.argv[1:]
    extract = None
    if "--extract" in args:
        i = args.index("--extract")
        extract = Path(args[i + 1])
        del args[i:i + 2]
    root = Path(args[0] if args else ".")
    prom = root / "k8s" / "monitoring" / "prometheus.yaml"
    dash = root / "k8s" / "monitoring" / "dashboard-lootkeeper.json"

    cms = [d for d in yaml.safe_load_all(prom.read_text(encoding="utf-8"))
           if d and d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "prometheus-config"]
    if len(cms) != 1:
        fail(f"prometheus-config ConfigMap 이 {len(cms)}개")
    data = cms[0]["data"]
    conf = yaml.safe_load(data["prometheus.yml"])
    if conf.get("rule_files") != ["/etc/prometheus/rules.yml"]:
        fail(f"rule_files 가 예상과 다름: {conf.get('rule_files')}")
    rules_text = data["rules.yml"]
    groups = yaml.safe_load(rules_text)["groups"]
    records = [r["record"] for g in groups for r in g["rules"] if "record" in r]
    if not records:
        fail("기록 규칙 0개")
    dup = sorted({r for r in records if records.count(r) > 1})
    if dup:
        fail(f"기록 규칙 이름 중복: {dup}")

    d = json.loads(dash.read_text(encoding="utf-8"))
    panels = d.get("panels") or []
    if not panels:
        fail("대시보드 패널 0개")
    ids = [p["id"] for p in panels]
    if len(ids) != len(set(ids)):
        fail(f"패널 id 중복: {ids}")
    used = set()
    for p in panels:
        for t in p.get("targets", []):
            for name in re.findall(r"\blk:[a-z0-9_]+", t.get("expr", "")):
                used.add(name)
                if name not in records:
                    fail(f"패널 {p['id']} '{p['title']}' 이 없는 기록 규칙을 씀: {name}")
    cells = {}
    for p in panels:
        g = p["gridPos"]
        if g["x"] < 0 or g["w"] <= 0 or g["x"] + g["w"] > 24:
            fail(f"패널 {p['id']} '{p['title']}' 이 24칸 밖: {g}")
        for x in range(g["x"], g["x"] + g["w"]):
            for y in range(g["y"], g["y"] + g["h"]):
                if (x, y) in cells:
                    fail(f"패널 {p['id']} '{p['title']}' 과 패널 {cells[(x, y)]} 이 겹침 (칸 {x},{y})")
                cells[(x, y)] = p["id"]

    if extract:
        extract.mkdir(parents=True, exist_ok=True)
        (extract / "rules.yml").write_text(rules_text, encoding="utf-8")
    print(f"통과: 기록 규칙 {len(records)}개, 패널 {len(panels)}개, 대시보드가 쓰는 규칙 {len(used)}개 모두 있음, 배치 겹침 없음")


if __name__ == "__main__":
    main()
