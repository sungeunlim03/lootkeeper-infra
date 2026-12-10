"""S2 부하 시험 진행기 (클라우드). 사용자 PC 에서 실행 (VPN 연결, python3 표준 라이브러리만, 3.9 문법)

  CTRL=<컨트롤 노드 IP> IMAGE=<digest 고정 이미지> python3 tests/load/s2run.py <명령> --label <이름> [옵션] [--apply]

명령
  steps   반복 조회 성능 시험: 지급 완료된 결제 ID 목록(tests/load/ids-s2.txt, 전·후 같은 목록)을 차례로 돌며
          100 → 300 → 600 → 1000 RPS 로 단계마다 60초(마지막 단계는 120초 더) lb https 로 상태 조회.
          그동안 모의 결제사가 웹훅을 초당 10건 따로 보낸다 (조회 폭주가 접수·지급을 방해하는지 보려고)
  outage  요구사항 S2 재현(docs/01 6장): item-server 10분 중단 → 웹훅 초당 41건 110초 + 150건 10초(첫 2분 6,010건,
          평균 50·최대 150) + 10건 480초 = 10,810건 → 그사이 지급 대기 결제 5,400건(절반)을 1,000 RPS 로 조회
          (ID 하나당 5.4초마다) → item-server 복구 → 새 웹훅 초당 10건을 600초 동안 계속 받으면서 밀린 지급이
          끝날 때까지 같은 ID 를 계속 조회 → 대조. 목표 처리량 = 10 + 10,810/600 ≈ 28.0건/초
  공통 옵션 --label: 결과 폴더 이름에 붙는 표시 (예: before, after-off, after-on). 비교할 때 이 이름으로 짝을 짓는다
  steps --redis-stop 60:60 : k6 시작 60초 뒤 cache VM 의 Redis 를 60초 멈췄다가 다시 켠다 (캐시 장애 시험, --rates 1000,1000,1000 과 함께)
  outage 는 복구 직후부터 tests/load/reflect_probe.py 로 '사용자 관점 반영 지연'(같은 프로세스가 앱 코드로 DB 와 캐시를
  번갈아 읽어, DB 와 '사용자에게 보일 값'이 지급 완료가 된 시각의 차이, status-api Pod 시계)을 대기 결제 20건에 대해 잰다
  캐시 모드는 사전 확인에서 lb 로 조회 1건을 보내 응답 헤더 X-LK-Cache 로 '관찰'한다 (배포 설정을 믿지 않고 보이는 것으로)

무엇을 어느 시계로 재는가 (서로 다른 기기 시각을 빼서 시간을 만들지 않는다)
  - k6: 조회 응답 시간·달성 RPS·버린 요청(dropped)·실패율 → k6 VM 안에서 잰 경과 시간
  - Prometheus: status-api 처리 시간 히스토그램 p95(앱 안 처리만, 줄 서서 기다린 시간은 빠짐), Pod 별 CPU, 웹훅 처리 p95
  - lb 접근 기록: 조회·웹훅의 rt·urt(lb 시계, 1초 해상도 구간 배정)
  - CPU 샘플러: k6 VM·lb·DB primary 의 CPU(steal 포함), DB 초당 트랜잭션 → 각 VM 시계
  - DB: 웹훅의 접수 → 지급 시간 = delivered_at − received_at (DB 시계끼리)
  단계 구간을 다른 기기에 옮길 때만 '시작·끝 표시' 4쌍으로 추정한 시계 차이를 쓴다(오차 = ssh 왕복의 절반 정도).
  그래서 구간마다 앞 5초·뒤 2초를 잘라 집계하고, 추정한 시계 차이를 결과에 함께 적는다.

공통 형식 (tests/cloud/faultrun.py 와 같음)
  - --apply 가 없으면 plan: 읽기만 하는 사전 확인과 할 일 목록만 보여 준다
  - 오류·Ctrl-C 때 이번 실행의 k6·발송·샘플러를 끄고 꺼졌는지 확인한다. outage 는 item-start 를 자동으로 한 번 실행한다
  - 판정은 '시험이 유효한가'(도구·데이터가 온전한가)와 '목표와 비교'를 나눈다. 목표 미달은 결과이지 도구 실패가 아니다
  - 결과: tests/load/results/<s2s|s2o>-<label>-MMDD-HHMMSS/ (report.md, obs.json, k6_*.json, cpu_*.tsv, lb.json, prom.json,
    db.json, ledger.jsonl, reconcile_*.json). 파일에 IP·비밀 값을 쓰지 않는다
"""
import argparse
import json
import math
import os
import random
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "cloud"))
import faultrun  # noqa: E402  (ssh·발송·대조 연결부를 같이 쓴다)
from faultrun import Abort, Recorder, kst, waiting  # noqa: E402

LABEL_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,23}$")
ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,128}$")
IDS_DEFAULT = ROOT / "tests" / "load" / "ids-s2.txt"
APPS = ("receiver", "dispatcher", "status-api", "item-server")
TRIM_HEAD, TRIM_TAIL = 5.0, 2.0
GEN_BUSY_LIMIT = 85.0          # k6 VM CPU 평균이 이보다 높으면 '발생기 포화 가능'
DROP_LIMIT = 0.01              # 목표 요청의 1% 넘게 버리면 '목표 RPS 미달'
LEDGER_CHUNK = 3000            # 대조 Job ConfigMap 1MiB 제한 때문에 사용자 단위로 나눠 대조
REMOTE_DIR = "lk-s2"           # 각 VM 의 홈 아래 작업 폴더 (k6 VM 은 ~/lk/load)


# ---------------------------------------------------------------- 순수 계산 (로컬 시험 대상)

def pct(vals, q):
    """최근접 순위법 백분위 (올림). 빈 목록이면 None"""
    if not vals:
        return None
    s = sorted(vals)
    return s[max(0, min(len(s) - 1, math.ceil(q * len(s)) - 1))]


def step_plan(rates, step_sec, hold_sec, prefix="st"):
    """k6 시나리오와 같은 규칙으로 단계 이름·시작 오프셋·길이를 만든다 (status_load.js buildScenarios 와 같아야 함)"""
    out, t = [], 0.0
    for i, r in enumerate(rates):
        dur = step_sec + (hold_sec if i == len(rates) - 1 else 0)
        out.append({"name": f"{prefix}{i}_{r:g}", "rate": r, "offset": t, "dur": float(dur)})
        t += dur
    return out


def clock_offset(marks_a, marks_b):
    """기기 B 시계 - 기기 A 시계 추정 (같은 PC 가 잰 표시 쌍들의 평균). 표시 = {pc_mid, remote, rtt}
    반환: (추정값, 오차 추정 = 두 기기 왕복 시간 절반의 합 중 최댓값)"""
    diffs, errs = [], []
    for a, b in zip(marks_a, marks_b):
        diffs.append((b["remote"] - b["pc_mid"]) - (a["remote"] - a["pc_mid"]))
        errs.append((a["rtt"] + b["rtt"]) / 2)
    if not diffs:
        raise Abort("시계 차이를 추정할 표시가 없음")
    return sum(diffs) / len(diffs), max(errs)


def windows_on(steps, t0_k6, offset, trim=True):
    """k6 시계로 정한 단계 구간을 다른 기기 시계로 옮긴다. trim 이면 앞 5초·뒤 2초를 자른다"""
    w = []
    for s in steps:
        a = t0_k6 + s["offset"] + offset + (TRIM_HEAD if trim else 0)
        b = t0_k6 + s["offset"] + s["dur"] + offset - (TRIM_TAIL if trim else 0)
        w.append({"name": s["name"], "start": a, "end": b})
    return w


def parse_cpu(text):
    rows = []
    for line in text.splitlines()[1:]:
        p = line.split("\t")
        if len(p) < 6:
            continue
        try:
            rows.append({"t": float(p[0]), "busy": float(p[1]), "user": float(p[2]), "system": float(p[3]),
                         "iowait": float(p[4]), "steal": float(p[5]), "pg": p[6].strip() if len(p) > 6 else ""})
        except ValueError:
            continue
    return rows


def cpu_stats(rows, w):
    sel = [r for r in rows if w["start"] <= r["t"] < w["end"]]
    expect = max(0.0, w["end"] - w["start"])
    st = {"rows": len(sel), "expected_rows": int(expect), "busy_avg": None, "busy_max": None, "steal_avg": None,
          "iowait_avg": None}
    if sel:
        st["busy_avg"] = round(sum(r["busy"] for r in sel) / len(sel), 1)
        st["busy_max"] = max(r["busy"] for r in sel)
        st["steal_avg"] = round(sum(r["steal"] for r in sel) / len(sel), 1)
        st["iowait_avg"] = round(sum(r["iowait"] for r in sel) / len(sel), 1)
    pg = []
    for r in sel:
        p = r["pg"].split()
        if len(p) == 3 and all(x.isdigit() for x in p):
            pg.append((r["t"], int(p[0]), int(p[1]), int(p[2])))
    st["pg_samples"] = len(pg)
    st["pg_errors"] = sum(1 for r in sel if r["pg"] in ("pg_error", "pg_empty"))
    if len(pg) >= 2 and pg[-1][0] > pg[0][0]:
        span = pg[-1][0] - pg[0][0]
        st["db_tps"] = round((pg[-1][1] - pg[0][1]) / span, 1)
        st["db_rows_fetched_per_s"] = round((pg[-1][2] - pg[0][2]) / span, 1)
        st["db_backends_max"] = max(x[3] for x in pg)
    return st


def chunk_ledger(rows, limit=LEDGER_CHUNK):
    """대조 Job 하나에 넣을 발송 기록을 사용자 단위로 나눈다 (한 사용자의 결제가 두 묶음에 갈라지면 가방 수량 대조가 틀어짐)"""
    by_user = {}
    for r in rows:
        by_user.setdefault(r["user_id"], []).append(r)
    chunks, cur = [], []
    for user in sorted(by_user):
        evs = by_user[user]
        if cur and len(cur) + len(evs) > limit:
            chunks.append(cur)
            cur = []
        cur.extend(evs)
    if cur:
        chunks.append(cur)
    return chunks


def k6_step(summary, name):
    for s in summary.get("steps", []):
        if s.get("name") == name:
            return s
    return None


def judge_steps(o):
    """시험 유효성 확인. 반환 (유효 여부, [(항목, 통과, 값)], 단계별 표시)"""
    checks = []
    steps = o["steps"]
    k6s = o["k6"]["summary"]
    miss = [s["name"] for s in steps if not (k6_step(k6s, s["name"]) and (k6_step(k6s, s["name"]).get("reqs") or 0) > 0)]
    checks.append(("k6 정상 종료·모든 단계 요약", o["k6"]["rc"] == 0 and not miss,
                   f"종료 코드 {o['k6']['rc']}" + (f", 요약 없는 단계 {miss}" if miss else "")))
    bad_rows = []
    for host, per in o["cpu"].items():
        for name, st in per.items():
            if st["rows"] < 0.8 * st["expected_rows"]:
                bad_rows.append(f"{host}/{name} {st['rows']}/{st['expected_rows']}")
            if host == "db" and st.get("pg_samples", 0) < 2:
                bad_rows.append(f"db/{name} DB 표본 {st.get('pg_samples', 0)}")
    checks.append(("CPU·DB 샘플러 기록 (구간마다 80% 이상)", not bad_rows, ", ".join(bad_rows) or "모두 충분"))
    lb_missing = [s["name"] for s in steps if (o["lb"].get(s["name"], {}).get("status", {}).get("count") or 0) == 0]
    checks.append(("lb 접근 기록에 단계별 조회 있음", not lb_missing, ", ".join(lb_missing) or "모두 있음"))
    prom_missing = [s["name"] for s in steps if o["prom"].get(s["name"], {}).get("status_p95") is None]
    checks.append(("Prometheus 단계별 조회 p95 있음", not prom_missing, ", ".join(prom_missing) or "모두 있음"))
    restarted = {a: n for a, n in o["restarts"].items() if n}
    checks.append(("시험 중 앱 재시작 없음", not restarted, str(restarted) if restarted else "없음"))
    bg = o["bg"]
    checks.append(("배경 웹훅 전부 접수", bg["acked"] == bg["sent"] and bg["sent"] > 0, f"{bg['acked']}/{bg['sent']}"))
    rec_ok = bool(o["reconcile"]) and all(r["rc"] == 0 for r in o["reconcile"])
    checks.append(("배경 웹훅 대조 일치 (사용자 단위 묶음)", rec_ok,
                   ", ".join(f"{r['name']} {r['expect']}건 종료 코드 {r['rc']}" for r in o["reconcile"]) or "대조 안 함"))
    checks.append(("끝난 뒤 대기 0·dead 증가 없음", o["post"]["waiting"] == 0 and o["post"]["dead"] == o["pre"]["dead"],
                   f"대기 {o['post']['waiting']}, dead {o['pre']['dead']} → {o['post']['dead']}"))
    # 교차 확인(경고만): k6 가 보낸 속도와 lb 가 받은 속도
    warn = []
    for s in steps:
        k = k6_step(k6s, s["name"]) or {}
        lbc = o["lb"].get(s["name"], {}).get("status", {}).get("count") or 0
        w = s["dur"] - TRIM_HEAD - TRIM_TAIL
        if k.get("reqs") and lbc:
            r_k6, r_lb = k["reqs"] / s["dur"], lbc / w
            if abs(r_lb - r_k6) > 0.1 * r_k6:
                warn.append(f"{s['name']} k6 {r_k6:.0f}/s vs lb {r_lb:.0f}/s")
    valid = all(c[1] for c in checks)
    flags = {}
    for s in steps:
        k = k6_step(k6s, s["name"]) or {}
        f = []
        target = s["rate"] * s["dur"]
        if (k.get("dropped") or 0) > DROP_LIMIT * target:
            f.append(f"목표 RPS 미달(버림 {k.get('dropped')}건)")
        gen = o["cpu"].get("k6", {}).get(s["name"], {}).get("busy_avg")
        if gen is not None and gen > GEN_BUSY_LIMIT:
            f.append(f"발생기 포화 가능(k6 VM CPU 평균 {gen}%) → 서비스 한계로 해석하지 않음")
        fr_ = k.get("failed_rate") or 0
        if fr_ > 0:
            n = round(fr_ * (k.get("reqs") or 0))
            codes = ", ".join(f"{'연결 오류' if c == '0' else c} {v}" for c, v in sorted((k.get("bad") or {}).items()) if v)
            f.append(f"실패 {n}건({fr_ * 100:.2f}%" + (f": {codes}" if codes else "") + ")")
        flags[s["name"]] = f
    return valid, checks, flags, warn


# ---------------------------------------------------------------- 클라우드 연결부 (faultrun.CloudOps 에 덧붙임)

class S2Ops(faultrun.CloudOps):
    via = "클라우드, 조회·웹훅 모두 lb(https, 시험용 CA 검증) 경유, 부하 발생은 k6 VM"

    def __init__(self):
        super().__init__(need_image=True)
        out = subprocess.run(["terraform", f"-chdir={ROOT / 'terraform'}", "output", "-json", "vm_ips"],
                             capture_output=True, text=True, check=True).stdout
        self.vms = json.loads(out)

    # ---- 공통 원격
    def host(self, role):
        if role == "k6":
            return f"ubuntu@{self.k6}"
        if role == "lb":
            return f"ubuntu@{self.lb}"
        if role == "db":
            return f"ubuntu@{self.primary_ip}"
        raise Abort(f"모르는 역할: {role}")

    def marker(self, role):
        """그 기기의 지금 시각(그 기기 시계)과, 이 PC 에서 잰 요청 전후 시각"""
        a = time.time()
        if role == "prom":
            # time() 은 결과가 scalar([시각, "값"])라 목록 모양이 다르다 → vector(time()) 로 다른 질의와 같은 모양으로 받는다
            # (12/10 첫 클라우드 실행에서 time() 결과를 목록으로 읽다 TypeError 로 멈춤. 가짜 연결부가 실제 모양을 흉내 내지 않았던 탓)
            v = self.prom_instant("vector(time())")
            remote = float(v[0]["value"][1]) if v else None
        else:
            remote = float(self._ssh(self.host(role), "date +%s.%N").strip())
        b = time.time()
        if remote is None:
            raise Abort("Prometheus 시각을 읽지 못함")
        return {"pc_mid": (a + b) / 2, "remote": remote, "rtt": b - a}

    def find_primary(self):
        roles = {}
        for name, ip in (("db-1", self.db1), ("db-2", self.db2)):
            v = self._ssh(f"ubuntu@{ip}", "sudo -u postgres psql -X -Atq -c 'SELECT pg_is_in_recovery()'").strip()
            roles[name] = v
        prim = [n for n, v in roles.items() if v == "f"]
        if len(prim) != 1:
            raise Abort(f"primary 가 정확히 1대가 아님: {roles}")
        self.primary = prim[0]
        self.primary_ip = self.db1 if prim[0] == "db-1" else self.db2
        return self.primary, roles

    def psql(self, sql_list, stdin=None, timeout=120):
        """primary 의 lootkeeper DB 에 여러 문장을 한 세션으로 (읽기·임시 표만). 구분자 탭"""
        args = " ".join("-c " + shlex.quote(s) for s in sql_list)
        return self._ssh(self.host("db"), f"sudo -u postgres psql -X -Atq -F $'\\t' -v ON_ERROR_STOP=1 -d lootkeeper {args}",
                         stdin=stdin, timeout=timeout)

    def ids_status(self, ids):
        """목록의 결제 ID 중 DB 에 있는 수·상태별 수"""
        out = self.psql(["CREATE TEMP TABLE i(id text)", "COPY i FROM STDIN",
                         "SELECT coalesce(e.status, 'missing'), count(*) FROM i LEFT JOIN events e ON e.event_id = i.id GROUP BY 1"],
                        stdin="\n".join(ids) + "\n")
        res = {}
        for line in out.splitlines():
            p = line.split("\t")
            if len(p) == 2 and p[1].isdigit():
                res[p[0]] = int(p[1])
        return res

    def pick_ids(self, n):
        out = self.psql([f"SELECT event_id FROM events WHERE status = 'delivered' ORDER BY event_id LIMIT {int(n)}"])
        return [x.strip() for x in out.splitlines() if x.strip()]

    def prefix_progress(self, prefixes):
        """접두어별 결제 (전체, 지급 완료, dead) 수 — 밀린 지급 소진 확인용"""
        conds = " OR ".join(f"event_id LIKE 'pay\\_{p}\\_%'" for p in prefixes)
        out = self.psql([f"SELECT count(*), count(*) FILTER (WHERE status = 'delivered'), count(*) FILTER (WHERE status = 'dead') "
                         f"FROM events WHERE {conds}"])
        a, b, c = [int(x) for x in out.strip().split("\t")]
        return {"total": a, "delivered": b, "dead": c}

    def delivery_stats(self, prefixes, windows):
        """접두어 결제의 접수 → 지급 시간(DB 시계끼리) 분포. windows 는 DB 시계 epoch 구간(received_at 기준)"""
        conds = " OR ".join(f"e.event_id LIKE 'pay\\_{p}\\_%'" for p in prefixes)
        vals = ", ".join(f"('{w['name']}', {w['start']:.3f}, {w['end']:.3f})" for w in windows)
        sql = ("SELECT w.name, count(e.*), count(e.delivered_at), "
               "percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM e.delivered_at - e.received_at)), "
               "percentile_cont(0.95) WITHIN GROUP (ORDER BY extract(epoch FROM e.delivered_at - e.received_at)), "
               "percentile_cont(0.99) WITHIN GROUP (ORDER BY extract(epoch FROM e.delivered_at - e.received_at)), "
               "max(extract(epoch FROM e.delivered_at - e.received_at)) "
               f"FROM (VALUES {vals}) AS w(name, a, b) LEFT JOIN events e ON ({conds}) "
               "AND extract(epoch FROM e.received_at) >= w.a AND extract(epoch FROM e.received_at) < w.b "
               "GROUP BY w.name")
        res = {}
        for line in self.psql([sql]).splitlines():
            p = line.split("\t")
            if len(p) == 7:
                f = lambda x: round(float(x), 3) if x else None  # noqa: E731
                res[p[0]] = {"received": int(p[1]), "delivered": int(p[2]), "p50": f(p[3]), "p95": f(p[4]),
                             "p99": f(p[5]), "max": f(p[6])}
        return res

    def drain_span(self, prefixes):
        """지급 완료 시각(DB 시계)의 처음·끝 간격과 건수 — 밀린 지급을 얼마 동안 몇 건 처리했는지"""
        conds = " OR ".join(f"event_id LIKE 'pay\\_{p}\\_%'" for p in prefixes)
        out = self.psql([f"SELECT count(*), extract(epoch FROM max(delivered_at) - min(delivered_at)) FROM events "
                         f"WHERE ({conds}) AND status = 'delivered'"])
        a, b = out.strip().split("\t")
        return {"delivered": int(a), "span_s": round(float(b), 3) if b else None}

    def cache_header(self, event_id):
        """lb 경유 조회 1건의 X-LK-Cache 헤더 (없으면 '없음' = 캐시 코드가 없는 이미지)"""
        req = urllib.request.Request(f"https://{self.lb}/status/{event_id}")
        try:
            with urllib.request.urlopen(req, context=self.ctx, timeout=8) as r:
                return r.headers.get("X-LK-Cache") or "없음"
        except urllib.error.HTTPError as e:
            return e.headers.get("X-LK-Cache") or f"HTTP {e.code}"

    def redis_ctl(self, action):
        """cache VM 의 Redis 를 멈추거나 켜고, 실제 상태로 확인한다 (명령 성공이 아니라 is-active 로)"""
        if "cache" not in self.vms:
            raise Abort("cache VM 이 없음 (terraform output vm_ips)")
        h = f"ubuntu@{self.vms['cache']}"
        if action == "stop":
            self._ssh(h, "set -e; [ \"$(cat /etc/lootkeeper-role)\" = cache ]; sudo systemctl stop redis-server; "
                         "if systemctl is-active --quiet redis-server; then exit 3; fi")
        elif action == "start":
            self._ssh(h, "set -e; sudo systemctl start redis-server; for i in $(seq 1 20); do "
                         "systemctl is-active --quiet redis-server && exit 0; sleep 0.5; done; exit 3")
        else:
            raise Abort(f"모르는 동작: {action}")

    def redis_active(self):
        """cache VM 의 redis-server 상태. ssh 자체가 실패하면(호스트 키 미등록 등) 빈 값 대신 '확인 실패'로 (12/10 before 에서 빈 값으로 보임)"""
        if "cache" not in self.vms:
            return "cache VM 없음"
        r = subprocess.run(["ssh", *self.SSH_OPT, f"ubuntu@{self.vms['cache']}", "systemctl is-active redis-server"],
                           capture_output=True, text=True, timeout=30)
        v = r.stdout.strip()
        if r.returncode == 255 or not v:
            return f"확인 실패(ssh 종료 코드 {r.returncode})"
        return v

    def probe_start(self, ids, interval=0.5, limit=900):
        code = "IDS = " + json.dumps(ids) + "\n" + (ROOT / "tests/load/reflect_probe.py").read_text(encoding="utf-8")
        h = subprocess.Popen(["ssh", *self.SSH_OPT, f"cloud@{self.ctrl}",
                              f"kubectl -n lootkeeper exec -i deploy/status-api -- python - {interval:g} {int(limit)}"],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        h.stdin.write(code)
        h.stdin.close()
        return h

    def probe_wait(self, h, timeout):
        try:
            out = h.stdout.read() if h.wait(timeout) is not None else ""
        except subprocess.TimeoutExpired:
            h.kill()
            raise Abort("반영 지연 측정기가 제한 시간 안에 끝나지 않음")
        if h.returncode != 0:
            raise Abort(f"반영 지연 측정기 실패 (종료 코드 {h.returncode}): {h.stderr.read()[-300:]}")
        return json.loads(out.strip().splitlines()[-1])

    # ---- Prometheus (Pod 안에서 wget, 결과는 JSON)
    def prom_instant(self, expr, at=None):
        q = "query=" + urllib.parse.quote(expr, safe="") + (f"&time={at:.3f}" if at is not None else "")
        raw = self._ssh(f"cloud@{self.ctrl}", "kubectl -n monitoring exec deploy/prometheus -- "
                        f"wget -qO- 'http://localhost:9090/api/v1/query?{q}'", timeout=60)
        d = json.loads(raw)
        if d.get("status") != "success":
            raise Abort(f"Prometheus 질의 실패: {d.get('error', '')[:200]}")
        return d["data"]["result"]

    # ---- 클러스터 상태
    def app_restarts(self):
        view = self.cluster_view()
        res = {a: 0 for a in APPS}
        ready = {a: 0 for a in APPS}
        names = {}
        for p in view["pods"]:
            if p["app"] in res:
                res[p["app"]] += p["restarts"]
                ready[p["app"]] += 1 if p["ready"] else 0
                names[p["name"]] = p["restarts"]
        return {"restarts": res, "ready": ready, "pods": names}

    def dispatcher_max_attempts(self):
        out = self._ssh(f"cloud@{self.ctrl}", "kubectl -n lootkeeper get deploy dispatcher -o "
                        "jsonpath='{.spec.template.spec.containers[0].env[?(@.name==\"MAX_ATTEMPTS\")].value}'").strip()
        return int(out) if out.isdigit() else None

    def k6_version(self):
        r = subprocess.run(["ssh", *self.SSH_OPT, self.host("k6"), "k6 version"], capture_output=True, text=True, timeout=30)
        return r.stdout.strip().splitlines()[0] if r.returncode == 0 and r.stdout.strip() else None

    def k6_running(self):
        r = subprocess.run(["ssh", *self.SSH_OPT, self.host("k6"), "pgrep -f '[k]6 run '"], capture_output=True,
                           text=True, timeout=30)
        if r.returncode not in (0, 1):
            raise Abort(f"k6 실행 여부 확인 실패 (종료 코드 {r.returncode})")
        return r.returncode == 0

    def samplers_running(self):
        found = []
        for role in ("k6", "lb", "db"):
            r = subprocess.run(["ssh", *self.SSH_OPT, self.host(role), "pgrep -f 'cpu_sampler[.]py --run '"],
                               capture_output=True, text=True, timeout=30)
            if r.returncode == 0:
                found.append(role)
            elif r.returncode != 1:
                raise Abort(f"{role} 샘플러 확인 실패 (종료 코드 {r.returncode})")
        return found

    # ---- k6 VM 준비·실행
    def k6_prepare(self, run_id, ids_name, ids):
        k6 = self.host("k6")
        self._ssh(k6, "mkdir -p ~/lk/load/runs")
        self._scp(str(ROOT / "tests/load/status_load.js"), f"{k6}:lk/load/status_load.js")
        self._ssh(k6, f"cat > ~/lk/load/runs/{run_id}.{ids_name}.txt", stdin="\n".join(ids) + "\n")

    def k6_start(self, run_id, tag, ids_name, rates, step_sec, hold_sec, prefix, max_vus=300):
        rates_s = ",".join(f"{r:g}" for r in rates)
        base = f"~/lk/load/runs/{run_id}.{tag}"
        cmd = (f"cd ~/lk/load && date +%s.%N > {base}.launch && "
               f"SSL_CERT_FILE=$HOME/lk/ca.crt BASE=https://{self.lb} IDS_FILE=runs/{run_id}.{ids_name}.txt "
               f"RATES={rates_s} STEP_SEC={int(step_sec)} HOLD_SEC={int(hold_sec)} MAX_VUS={int(max_vus)} "
               f"STEP_PREFIX={prefix} SUMMARY=runs/{run_id}.{tag}.summary.json "
               f"k6 run --quiet --no-color --tag run={run_id}-{tag} status_load.js > {base}.out 2>&1")
        return subprocess.Popen(["ssh", *self.SSH_OPT, self.host("k6"), cmd], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def k6_stop(self, run_id, tag, graceful=True):
        """이번 실행의 k6 를 멈추고 멈췄는지 확인. graceful 이면 SIGINT(요약은 남김) 뒤 최대 30초 기다림"""
        pat = f"[k]6 run .*--tag run={run_id}-{tag} "
        sig = "-INT" if graceful else "-TERM"
        r = subprocess.run(["ssh", *self.SSH_OPT, self.host("k6"),
                            f"pkill {sig} -f '{pat}'; rc=$?; [ $rc -le 1 ] || exit $rc; "
                            f"for i in $(seq 1 30); do pgrep -f '{pat}' >/dev/null || exit 0; sleep 1; done; "
                            f"pkill -KILL -f '{pat}'; sleep 1; if pgrep -f '{pat}' >/dev/null; then exit 3; fi; exit 4"],
                           capture_output=True, text=True, timeout=90)
        if r.returncode == 4:
            return "강제 종료(KILL)"
        if r.returncode != 0:
            raise Abort(f"k6 중지 확인 실패 (종료 코드 {r.returncode})")
        return "정상 종료"

    def _mask(self, text):
        """결과 파일에 남길 k6 출력의 IP 가림: lb·k6 는 이름으로, 그 밖의 IPv4 는 <IP>
        (12/11 redis-fault 2회차 k6 출력의 'read tcp <k6 IP>:포트->…' 에 k6 VM IP 가 그대로 남았다. 그때는 lb IP 만 가렸음)"""
        text = text.replace(self.lb, "<LB_IP>").replace(self.k6, "<K6_IP>")
        return re.sub(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", "<IP>", text)

    def k6_fetch(self, run_id, tag, out):
        k6 = self.host("k6")
        base = f"lk/load/runs/{run_id}.{tag}"
        launch = float(self._ssh(k6, f"cat ~/{base}.launch").strip())
        txt = self._ssh(k6, f"cat ~/{base}.out", timeout=60)
        (Path(out) / f"k6_{tag}.out.txt").write_text(self._mask(txt), encoding="utf-8")
        r = subprocess.run(["ssh", *self.SSH_OPT, k6, f"cat ~/{base}.summary.json"], capture_output=True, text=True,
                           timeout=120)
        if r.returncode != 0:
            return launch, None
        summ = json.loads(r.stdout)
        raw = self._mask(json.dumps(summ.pop("raw", {}), ensure_ascii=False))
        (Path(out) / f"k6_{tag}.raw.json").write_text(raw, encoding="utf-8")
        return launch, summ

    # ---- 샘플러
    def sampler_start(self, role, run_id, seconds):
        h = self.host(role)
        d = "lk/load" if role == "k6" else REMOTE_DIR
        self._ssh(h, f"mkdir -p ~/{d}")
        self._scp(str(ROOT / "tests/load/cpu_sampler.py"), f"{h}:{d}/cpu_sampler.py")
        pg = " --pg" if role == "db" else ""
        self._ssh(h, f"nohup timeout {int(seconds) + 60} python3 ~/{d}/cpu_sampler.py --run {run_id} --seconds {int(seconds)} "
                     f"--out ~/{d}/{run_id}.cpu.tsv{pg} >/dev/null 2>&1 < /dev/null &")
        # 확인은 따로 접속해서 한다: 띄운 셸 자신의 명령줄에도 'cpu_sampler.py --run ...' 이 있어 같은 셸에서 pgrep 하면
        # 샘플러가 바로 죽었어도 자기 자신이 걸려 '실행 중'으로 잘못 통과한다 (로컬 시험 U8)
        time.sleep(2)
        self._ssh(h, f"pgrep -f 'cpu_sampler[.]py --run {run_id} ' >/dev/null && test -s ~/{d}/{run_id}.cpu.tsv")

    def sampler_stop(self, role, run_id):
        pat = f"cpu_sampler[.]py --run {run_id} "
        r = subprocess.run(["ssh", *self.SSH_OPT, self.host(role),
                            f"pkill -f '{pat}'; rc=$?; [ $rc -le 1 ] || exit $rc; sleep 1; "
                            f"if pgrep -f '{pat}' >/dev/null; then exit 3; fi"], capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            raise Abort(f"{role} 샘플러 중지 확인 실패 (종료 코드 {r.returncode})")

    def sampler_fetch(self, role, run_id):
        d = "lk/load" if role == "k6" else REMOTE_DIR
        return self._ssh(self.host(role), f"cat ~/{d}/{run_id}.cpu.tsv", timeout=60)

    # ---- lb 접근 기록
    def lb_stats(self, windows):
        h = self.host("lb")
        self._ssh(h, f"mkdir -p ~/{REMOTE_DIR}")
        self._scp(str(ROOT / "tests/load/lb_log_stats.py"), f"{h}:{REMOTE_DIR}/lb_log_stats.py")
        out = self._ssh(h, f"sudo python3 ~/{REMOTE_DIR}/lb_log_stats.py --windows {shlex.quote(json.dumps(windows))}",
                        timeout=300)
        return json.loads(out)["windows"]

    # ---- 발송 (여러 묶음, 각자 진행 파일)
    LB_ALERT = "worker_connections are not enough"

    def lb_conn_alerts(self):
        """lb Nginx error.log(와 바로 앞 교체본 .1)에 있는 '연결 한도 초과' 줄 수. 시험 전후 차이로만 쓴다 (기기 시계와 무관)
        12/11 redis-fault 2회차에서 이 경고와 함께 lb 가 500 37건을 직접 돌려줬는데, 단계 앞 5초를 자르는 집계라 표에 안 보였다"""
        out = self._ssh(self.host("lb"), "sudo bash -c 'shopt -s nullglob; "
                        f"awk \"/{self.LB_ALERT}/{{n++}} END{{print n+0}}\" /var/log/nginx/error.log /var/log/nginx/error.log.[1]'")
        try:
            return int(out.strip())
        except ValueError:
            raise Abort(f"lb 경고 줄 수를 읽지 못함: {out.strip()[:80]}")

    def send_start_conc(self, run_id, n, rate, prefix, concurrency):
        if not self.k6_ready:
            raise Abort("발송 준비(prepare_sender)가 먼저 필요합니다")
        cmd = (f"~/lk-venv/bin/python ~/lk/tests/tools/mock_provider.py --url https://{self.lb} "
               f"--secret-file ~/lk/webhook.secret --ca-file ~/lk/ca.crt --count {int(n)} --rate {rate:g} "
               f"--prefix {prefix} --unique-users --max-duration 180 --concurrency {int(concurrency)} "
               f"--ledger ~/lk/runs/{run_id}.jsonl --progress ~/lk/runs/{run_id}.acked")
        return subprocess.Popen(["ssh", *self.SSH_OPT, self.host("k6"), cmd], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def reconcile_chunks(self, run_id, rows, out):
        res = []
        for i, chunk in enumerate(chunk_ledger(rows), 1):
            name = f"{run_id}-c{i}"
            p = Path(out) / f"ledger_c{i}.jsonl"
            p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in chunk), encoding="utf-8")
            rc, rep = self.reconcile(name, p, len(chunk))
            (Path(out) / f"reconcile_c{i}.json").write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
            res.append({"name": f"c{i}", "expect": len(chunk), "rc": rc})
        return res


# ---------------------------------------------------------------- 공통 동작

class Cleanup:
    """오류·중단 때 이번 실행이 띄운 것을 끈다. 끈 결과를 기록에 남기고, 못 끄면 '이럴 때만' 안내를 찍는다"""

    def __init__(self, ops, rec, run_id):
        self.ops, self.rec, self.run_id = ops, rec, run_id
        self.k6_tags, self.senders, self.samplers, self.faulted = [], [], [], False
        self.redis_stopped, self.probe = False, None

    def run(self):
        for tag in list(self.k6_tags):
            try:
                self.rec.mark(f"정리: k6({tag}) 중지 → {self.ops.k6_stop(self.run_id, tag, graceful=False)}")
            except BaseException as exc:  # noqa: BLE001
                self.rec.mark(f"정리 실패: k6({tag}) {exc}")
                print(f"\n!!! 이럴 때만 직접 실행: k6 VM 에서 pkill -f 'k6 run .*--tag run={self.run_id}-{tag} '\n", flush=True)
        for handle, prefix in list(self.senders):
            faultrun.safe_stop_sender(self.ops, self.rec, handle, prefix)
        for role in list(self.samplers):
            try:
                self.ops.sampler_stop(role, self.run_id)
                self.rec.mark(f"정리: {role} 샘플러 중지 확인")
            except BaseException as exc:  # noqa: BLE001
                self.rec.mark(f"정리 실패: {role} 샘플러 {exc}")
        if self.probe is not None and self.probe.poll() is None:
            self.probe.kill()
            self.rec.mark("정리: 반영 지연 측정기 연결 끊음 (Pod 안 측정기는 자기 제한 시간에 스스로 끝남)")
        if self.redis_stopped:
            try:
                self.ops.redis_ctl("start")
                self.rec.mark("정리: Redis 다시 켬 (is-active 확인)")
            except BaseException as exc:  # noqa: BLE001
                self.rec.mark(f"정리 실패: Redis 켜기 {exc}")
                print("\n!!! 이럴 때만 직접 실행: ssh ubuntu@<CACHE_IP> sudo systemctl start redis-server\n", flush=True)
        if self.faulted:
            faultrun.safe_recover(self.ops, self.rec, "item-start")


def precheck(ops, need_ids=None):
    """읽기만. 반환 (사전 상태, 문제 목록)"""
    problems = []
    q = ops.queue()
    if waiting(q) != 0:
        problems.append(f"대기 {waiting(q)}건 (0 이어야 함)")
    prim, roles = ops.find_primary()
    st = ops.app_restarts()
    for a in APPS:
        if st["ready"][a] != 2:
            problems.append(f"{a} Ready {st['ready'][a]}/2")
    if ops.sender_running():
        problems.append("k6 VM 에 이전 발송이 남아 있음")
    if ops.k6_running():
        problems.append("k6 VM 에 실행 중인 k6 가 있음")
    left = ops.samplers_running()
    if left:
        problems.append(f"이전 샘플러가 남아 있음: {left}")
    ver = ops.k6_version()
    if not ver:
        problems.append("k6 VM 에 k6 가 없음 → bash tests/load/setup-k6.sh")
    up = ops.prom_instant('sum by (app) (up{job="lootkeeper-pods"})')
    ups = {r["metric"].get("app"): float(r["value"][1]) for r in up}
    if ups.get("status-api") != 2:
        problems.append(f"Prometheus 가 status-api 2개를 읽지 못함: {ups.get('status-api')}")
    pre = {"queue": q, "dead": q["counts"]["dead"], "primary": prim, "roles": roles, "apps": st, "k6": ver,
           "max_attempts": ops.dispatcher_max_attempts(), "redis": ops.redis_active()}
    probe_id = (need_ids or ops.pick_ids(1) or ["none"])[0]
    pre["cache_observed"] = ops.cache_header(probe_id)
    if need_ids is not None:
        s = ops.ids_status(need_ids)
        pre["ids_status"] = s
        if s.get("delivered", 0) != len(need_ids):
            problems.append(f"결제 ID 목록 {len(need_ids)}개 중 지급 완료 {s.get('delivered', 0)}개 ({s})")
    return pre, problems


def load_ids(path):
    ids = [x.strip() for x in Path(path).read_text(encoding="utf-8").splitlines() if x.strip()]
    bad = [x for x in ids if not ID_RE.match(x)]
    if bad:
        raise Abort(f"결제 ID 형식이 이상한 줄 {len(bad)}개")
    if len(set(ids)) != len(ids):
        raise Abort("결제 ID 목록에 중복이 있음")
    return ids


def collect_prom(ops, windows_prom, out):
    """단계마다 구간 끝 시각(Prometheus 시계)에 '구간 길이' 범위로 계산. 반환 {단계: 값}"""
    res = {}
    for w in windows_prom:
        rng = max(10, int(w["end"] - w["start"]))
        at = w["end"]
        r = f"[{rng}s]"

        def one(expr):
            v = ops.prom_instant(expr, at)
            return v

        def scalar(expr):
            v = one(expr)
            if not v:
                return None
            x = float(v[0]["value"][1])
            return None if math.isnan(x) else x

        st = {
            "status_p95": scalar(f"histogram_quantile(0.95, sum by (le) (increase(lk_status_duration_seconds_bucket{r})))"),
            "status_p50": scalar(f"histogram_quantile(0.50, sum by (le) (increase(lk_status_duration_seconds_bucket{r})))"),
            "status_requests": scalar(f"sum(increase(lk_status_requests_total{r}))"),
            "status_results": {x["metric"].get("result", "?"): round(float(x["value"][1]))
                               for x in one(f"sum by (result) (increase(lk_status_requests_total{r}))")},
            "webhook_p95": scalar(f"histogram_quantile(0.95, sum by (le) (increase(lk_webhook_duration_seconds_bucket{r})))"),
            "pod_cpu_avg": {f"{x['metric'].get('app')}/{x['metric'].get('pod', '')[-5:]}": round(float(x["value"][1]) / rng, 3)
                            for x in one('sum by (app, pod) (increase(process_cpu_seconds_total{job="lootkeeper-pods",'
                                         f'app=~"status-api|receiver|dispatcher"}}{r}))')},
            "cache": {x["metric"].get("result", "?"): round(float(x["value"][1]))
                      for x in one(f"sum by (result) (increase(lk_cache_requests_total{r}))")},
            "stale_checks": {x["metric"].get("result", "?"): round(float(x["value"][1]))
                             for x in one(f"sum by (result) (increase(lk_cache_stale_checks_total{r}))")},
            "stale_age_p95": scalar(f"histogram_quantile(0.95, sum by (le) (increase(lk_cache_stale_age_seconds_bucket{r})))"),
            "range_s": rng,
        }
        res[w["name"]] = st
    (Path(out) / "prom.json").write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    return res


def analyze(ops, rec, steps, t0_k6, marks, cpu_text, out, lb_extra=None, db_prefixes=None):
    """단계 구간을 기기마다 옮겨 CPU·lb·Prometheus·DB 값을 모은다"""
    offs = {}
    for role in ("lb", "db", "prom"):
        offs[role] = clock_offset(marks["k6"], marks[role])
    clocks = {r: {"minus_k6_s": round(v[0], 3), "error_s": round(v[1], 3)} for r, v in offs.items()}
    rec.mark("시계 차이 추정(이 기기 − k6 VM): " + ", ".join(f"{r} {v['minus_k6_s']:+.3f}초(±{v['error_s']:.3f})"
                                                     for r, v in clocks.items()))
    cpu = {}
    for role in ("k6", "lb", "db"):
        rows = parse_cpu(cpu_text[role])
        (Path(out) / f"cpu_{role}.tsv").write_text(cpu_text[role], encoding="utf-8")
        off = 0.0 if role == "k6" else offs[role][0]
        cpu[role] = {w["name"]: cpu_stats(rows, w) for w in windows_on(steps, t0_k6, off)}
    lb_windows = windows_on(steps, t0_k6, offs["lb"][0]) + (lb_extra or [])
    lb = ops.lb_stats(lb_windows)
    (Path(out) / "lb.json").write_text(json.dumps(lb, ensure_ascii=False, indent=2), encoding="utf-8")
    prom = collect_prom(ops, windows_on(steps, t0_k6, offs["prom"][0]), out)
    db = {}
    if db_prefixes:
        db = ops.delivery_stats(db_prefixes, windows_on(steps, t0_k6, offs["db"][0]))
        (Path(out) / "db.json").write_text(json.dumps(db, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"clocks": clocks, "cpu": cpu, "lb": lb, "prom": prom, "db": db, "offsets": {k: v[0] for k, v in offs.items()}}


def fmt(v, unit="", nd=1, scale=1.0):
    if v is None:
        return "–"
    return f"{v * scale:.{nd}f}{unit}"


def step_table(steps, k6s, an, flags):
    lines = ["| 단계 | 목표 RPS | 달성 RPS(k6) | 버림 | 실패율 | k6 p50 / p95 / p99 | Grafana p95(앱 처리만) | lb rt p95 / urt p95 | "
             "status-api CPU(Pod 평균, 코어) | DB CPU 평균/최대 · TPS | lb CPU | k6 VM CPU | 캐시 적중(k6) · 헤더별 건수 | 표시 |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for s in steps:
        k = k6_step(k6s, s["name"]) or {}
        pr = an["prom"].get(s["name"], {})
        lbst = an["lb"].get(s["name"], {}).get("status", {})
        cpu_pods = ", ".join(f"{v:.2f}" for kname, v in sorted(pr.get("pod_cpu_avg", {}).items()) if kname.startswith("status-api"))
        dbc = an["cpu"]["db"].get(s["name"], {})
        lbc = an["cpu"]["lb"].get(s["name"], {})
        k6c = an["cpu"]["k6"].get(s["name"], {})
        lines.append(
            f"| {s['name']} | {s['rate']:g} | {fmt((k.get('reqs') or 0) / s['dur'], nd=0)} | {k.get('dropped', '–')} | "
            f"{fmt(k.get('failed_rate'), '%', 2, 100)} | {fmt(k.get('p50'), nd=1)} / {fmt(k.get('p95'), nd=1)} / {fmt(k.get('p99'), nd=1)} ms | "
            f"{fmt(pr.get('status_p95'), ' ms', 1, 1000)} | {fmt(lbst.get('rt_p95'), ' ms', 0, 1000)} / {fmt(lbst.get('urt_p95'), ' ms', 0, 1000)} | "
            f"{cpu_pods or '–'} | {fmt(dbc.get('busy_avg'), '%')}/{fmt(dbc.get('busy_max'), '%', 0)} · {fmt(dbc.get('db_tps'), nd=0)} | "
            f"{fmt(lbc.get('busy_avg'), '%')} | {fmt(k6c.get('busy_avg'), '%')} | {fmt(k.get('cache_hit_rate'), '%', 1, 100)}"
            f"{' · ' + ', '.join(f'{a}:{b}' for a, b in (k.get('cache') or {}).items() if b) if any((k.get('cache') or {}).values()) else ''} | "
            f"{'; '.join(flags.get(s['name'], [])) or '–'} |")
    return lines


def write_report(rec, title, scope, valid, checks, body):
    rows = rec.rows
    t0 = rows[0]["t"] if rows else time.time()
    lines = [f"# {title}", "", f"> 자동 생성. {scope}",
             "> 시각 표시는 실행한 PC 시계(KST). 응답 시간은 각 측정 위치의 경과 시간. 이 파일에는 IP·비밀 값이 없다.", "",
             "## 시험 유효성", "", "| 확인 | 결과 | 값 |", "|---|---|---|"]
    lines += [f"| {c[0]} | {'통과' if c[1] else '실패'} | {c[2]} |" for c in checks]
    lines += ["", f"**유효성 판정: {'유효' if valid else '무효(수치를 결과로 쓰지 않음)'}**", ""] + body
    lines += ["", "## 타임라인", "", "| KST | 경과 | 단계 |", "|---|---|---|"]
    for r in rows:
        el = int(r["t"] - t0)
        lines.append(f"| {r['kst']} | +{el // 60:02d}:{el % 60:02d} | {r['what']} |")
    rec.save("report.md", "\n".join(lines) + "\n")
    print("\n".join(lines[:lines.index("## 타임라인")]), flush=True)


def grafana_hint(an, t_first_k6, t_last_k6):
    """Grafana 절대 시각 범위 (Prometheus 시계, KST). 캡처할 때 이 범위로 고정"""
    off = an["offsets"]["prom"]
    a, b = t_first_k6 + off - 30, t_last_k6 + off + 30
    return f"Grafana 시간 범위(Prometheus 시계, KST): {time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(a + 9 * 3600))} ~ " \
           f"{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(b + 9 * 3600))}"


# ---------------------------------------------------------------- steps

def run_steps(ops, rec, cfg, run_id, pre):
    out = rec.out
    steps = step_plan(cfg.rates, cfg.step_sec, cfg.hold_sec)
    total = steps[-1]["offset"] + steps[-1]["dur"]
    ids = cfg.ids
    cl = Cleanup(ops, rec, run_id)
    obs = {"mode": "steps", "label": cfg.label, "steps": steps, "pre": {"dead": pre["dead"], "k6": pre["k6"],
           "primary": pre["primary"], "max_attempts": pre["max_attempts"], "cache_observed": pre["cache_observed"],
           "redis": pre["redis"]},
           "ids": {"count": len(ids), "file": cfg.ids_name}, "redis_stop": cfg.redis_stop}
    try:
        rec.mark(f"준비: 결제 ID {len(ids)}개(ID 하나당 약 {len(ids) / steps[-1]['rate']:.1f}초마다 조회 @ {steps[-1]['rate']:g} RPS)")
        ops.prepare_sender()
        ops.k6_prepare(run_id, "ids", ids)
        for role in ("k6", "lb", "db"):
            ops.sampler_start(role, run_id, total + 600)
            cl.samplers.append(role)
        rec.mark("CPU 샘플러 시작 (k6 VM·lb·DB primary, 각자 시계)")
        marks = {r: [ops.marker(r)] for r in ("k6", "lb", "db", "prom")}
        alerts0 = ops.lb_conn_alerts()
        bg_prefix = f"s2w{random.randint(0, 0xffffff):06x}"
        bg_n = int(round(cfg.bg_rate * total))
        bg = ops.send_start_conc(f"{run_id}-bg", bg_n, cfg.bg_rate, bg_prefix, 20)
        cl.senders.append((bg, bg_prefix))
        rec.mark(f"배경 웹훅 시작: {bg_n}건, 초당 {cfg.bg_rate:g}건 (접두어 {bg_prefix})")
        h = ops.k6_start(run_id, "load", "ids", cfg.rates, cfg.step_sec, cfg.hold_sec, "st", cfg.max_vus)
        t_launch = time.time()
        cl.k6_tags.append("load")
        # 시작 표시는 실행 직후에 남긴다 (12/10 까지는 Redis 정지·재시작을 기다린 뒤에 찍혀 시각이 늦게 보였다)
        rates_txt = ", ".join("%g" % s["rate"] for s in steps)
        rec.mark(f"k6 시작: {rates_txt} RPS, 단계 {cfg.step_sec}초 (+마지막 {cfg.hold_sec}초), 총 {total:.0f}초")
        if cfg.redis_stop:
            at, dur = cfg.redis_stop
            # k6 는 시작 직후 1~2초 준비한다. 경계는 결과에서 앞 5초를 잘라 흡수한다 (Redis 정지·재시작 시각은 타임라인에 남김)
            while time.time() < t_launch + at:
                time.sleep(0.2)
            ops.redis_ctl("stop")
            cl.redis_stopped = True
            rec.mark(f"Redis 정지 확인 (k6 실행 명령 뒤 약 {time.time() - t_launch:.1f}초, 이 PC 시계)")
            while time.time() < t_launch + at + dur:
                time.sleep(0.2)
            ops.redis_ctl("start")
            cl.redis_stopped = False
            rec.mark(f"Redis 다시 켬 확인 (k6 실행 명령 뒤 약 {time.time() - t_launch:.1f}초)")
        try:
            so, se = h.communicate(timeout=total + 240)
        except subprocess.TimeoutExpired:
            raise Abort("k6 가 예정 시간 + 240초 안에 끝나지 않음")
        rc = h.returncode
        cl.k6_tags.remove("load")
        rec.mark(f"k6 종료 (종료 코드 {rc})")
        alerts1 = ops.lb_conn_alerts()
        obs["lb_alerts"] = alerts1 - alerts0 if alerts1 >= alerts0 else None     # 줄어들면 로그 교체 → 판정 불가
        rec.mark("lb 연결 한도 경고(시험 중 늘어난 줄): " + ("판정 불가(로그 교체)" if obs["lb_alerts"] is None else f"{obs['lb_alerts']}줄"))
        launch, summ = ops.k6_fetch(run_id, "load", out)
        if summ is None:
            raise Abort("k6 요약 파일을 받지 못함 (k6_load.out.txt 확인)")
        rec.save("k6_load.json", summ)
        t0 = (summ.get("setup") or {}).get("t0") or launch
        obs["k6"] = {"rc": rc, "summary": summ, "launch_to_t0_s": round(t0 - launch, 3)}
        send = ops.send_wait(bg, f"{run_id}-bg", out)
        cl.senders.clear()
        obs["bg"] = {"sent": send.get("sent_events", 0), "acked": send.get("acked", 0), "rate": cfg.bg_rate,
                     "p95_ms_provider": send.get("latency_p95_ms"), "prefix": bg_prefix}
        rec.mark(f"배경 웹훅 끝: 접수 {obs['bg']['acked']}/{obs['bg']['sent']}, 결제사 측정 p95 {obs['bg']['p95_ms_provider']} ms")
        for r in ("k6", "lb", "db", "prom"):
            marks[r].append(ops.marker(r))
        cpu_text = {}
        for role in ("k6", "lb", "db"):
            ops.sampler_stop(role, run_id)
            cl.samplers.remove(role)
            cpu_text[role] = ops.sampler_fetch(role, run_id)
        rec.mark("샘플러 중지·기록 받음")
        ok, q = faultrun.wait_drained(ops, rec, pre["queue"]["counts"]["delivered"] + obs["bg"]["acked"], 300)
        obs["post"] = {"waiting": waiting(q), "dead": q["counts"]["dead"], "drained": ok}
        rec.mark(f"배경 웹훅 전부 지급: {'확인' if ok else '시간 초과'} (대기 {waiting(q)})")
        an = analyze(ops, rec, steps, t0, marks, cpu_text, out, db_prefixes=[bg_prefix])
        obs.update({k: an[k] for k in ("clocks", "cpu", "lb", "prom", "db")})
        rows = [json.loads(x) for x in (Path(out) / "ledger.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
        obs["reconcile"] = ops.reconcile_chunks(f"{run_id}-bg", rows, out)
        rec.mark("대조: " + ", ".join(f"{r['name']} {r['expect']}건 종료 코드 {r['rc']}" for r in obs["reconcile"]))
        post = ops.app_restarts()
        obs["restarts"] = {a: post["restarts"][a] - pre["apps"]["restarts"][a] for a in APPS}
        obs["grafana"] = grafana_hint(an, t0, t0 + total)
        rec.mark(obs["grafana"])
        return obs
    except BaseException:
        cl.run()
        raise


def report_steps(rec, obs, run_id, scope):
    valid, checks, flags, warn = judge_steps(obs)
    k6s = obs["k6"]["summary"]
    body = ["## 단계별 결과", "",
            f"- 결제 ID {obs['ids']['count']}개를 차례로 조회(목록 `{obs['ids']['file']}`). ID 하나의 재조회 간격 = ID 수 ÷ RPS",
            f"- dispatcher MAX_ATTEMPTS = {obs['pre']['max_attempts']}, DB primary = {obs['pre']['primary']}, k6 = {obs['pre']['k6']}",
            f"- 캐시: 사전 조회의 X-LK-Cache = {obs['pre']['cache_observed']}, Redis 서비스 = {obs['pre']['redis']}"
            + (f", Redis 정지 시험 {obs['redis_stop'][0]}초부터 {obs['redis_stop'][1]}초 (타임라인 참고)" if obs.get('redis_stop') else ""),
            f"- 구간 집계는 단계마다 앞 {TRIM_HEAD:g}초·뒤 {TRIM_TAIL:g}초를 자른 값 (k6 값은 단계 전체)",
            "- 시계 차이 추정(이 기기 − k6 VM): " + ", ".join(f"{r} {v['minus_k6_s']:+.3f}초(±{v['error_s']:.3f})"
                                                     for r, v in obs["clocks"].items()) + " — 구간을 옮기는 데만 씀",
            "- lb 연결 한도 경고(Nginx error.log 'worker_connections are not enough', 시험 전후 줄 수 차이, 자르지 않은 전체 시간): "
            + ("판정 불가(로그 교체)" if obs.get("lb_alerts") is None else f"{obs['lb_alerts']}줄"), ""]
    if obs.get("lb_alerts"):
        body += [f"**주의: 시험 중 lb 가 연결 한도에 닿음 ({obs['lb_alerts']}줄).** 이때 lb 가 요청을 끊거나 500 을 직접 돌려줄 수 있다 "
                 "(앱까지 가지 않음). 단계 앞뒤를 자른 lb 표에는 안 보일 수 있으니 k6 실패 건수(표시 칸)와 함께 본다.", ""]
    body += step_table(obs["steps"], k6s, obs, flags)
    body += ["", f"## 조회 폭주 중 웹훅 (배경 초당 {obs['bg']['rate']:g}건)", "",
             f"- 결제사(k6 VM) 측정 수신 응답 p95 {obs['bg']['p95_ms_provider']} ms (재시도 포함 모든 요청, 새 TLS 연결 포함)", "",
             "| 단계 | Grafana 웹훅 p95(앱 처리만) | lb 웹훅 rt p95 | DB 접수→지급 p50 / p95 / p99 (DB 시계끼리) | 건수 |",
             "|---|---|---|---|---|"]
    for s in obs["steps"]:
        pr = obs["prom"].get(s["name"], {})
        lw = obs["lb"].get(s["name"], {}).get("webhook", {})
        d = obs["db"].get(s["name"], {})
        body.append(f"| {s['name']} | {fmt(pr.get('webhook_p95'), ' ms', 1, 1000)} | {fmt(lw.get('rt_p95'), ' ms', 0, 1000)} | "
                    f"{fmt(d.get('p50'), ' s', 2)} / {fmt(d.get('p95'), ' s', 2)} / {fmt(d.get('p99'), ' s', 2)} | "
                    f"{d.get('delivered', '–')}/{d.get('received', '–')} |")
    if warn:
        body += ["", "**교차 확인 경고** (k6 가 보낸 속도와 lb 가 받은 속도 차이 10% 초과): " + "; ".join(warn)]
    body += ["", obs.get("grafana", ""), "",
             "파일: k6_load.json(단계 요약), k6_load.raw.json(k6 전체 요약), cpu_*.tsv(각 VM 시계), lb.json, prom.json, db.json, "
             "ledger.jsonl·ledger_c*.jsonl(배경 웹훅), reconcile_c*.json, obs.json"]
    title = f"S2 반복 조회 성능 시험 ({obs['label']}) RUN_ID={run_id}"
    write_report(rec, title, scope, valid, checks, body)
    return valid


# ---------------------------------------------------------------- outage

def acked_ids(ops, run_ids):
    res = []
    for r in run_ids:
        res.extend(ops.k6_acked(r))
    return res


def run_outage(ops, rec, cfg, run_id, pre):
    out = rec.out
    cl = Cleanup(ops, rec, run_id)
    phases = cfg.phases
    outage = sum(sec for _, sec in phases)
    est = outage + cfg.post_sec + cfg.drain_limit + 300
    obs = {"mode": "outage", "label": cfg.label, "phases": phases, "pre": {"dead": pre["dead"], "k6": pre["k6"],
           "primary": pre["primary"], "max_attempts": pre["max_attempts"], "cache_observed": pre["cache_observed"],
           "redis": pre["redis"]}}
    try:
        ops.prepare_sender()
        ops.k6_prepare(run_id, "none", [])
        for role in ("k6", "lb", "db"):
            ops.sampler_start(role, run_id, est)
            cl.samplers.append(role)
        marks = {r: [ops.marker(r)] for r in ("k6", "lb", "db", "prom")}
        rec.mark("CPU 샘플러 시작")
        ops.fault("item-stop")
        cl.faulted = True
        t_stop = rec.mark("item-server 중단 확인 (장애 시작, 이 PC 시계)")
        base = f"s2o{random.randint(0, 0xffff):04x}"
        senders, sender_runs, prefixes = [], [], []
        t = 0.0
        poll_started = None
        k6_wait = None
        for i, (rate, sec) in enumerate(phases):
            while time.time() < t_stop + t:
                if poll_started is None and len(acked_ids(ops, sender_runs)) >= cfg.poll_ids:
                    poll_started = _start_poll(ops, rec, cl, cfg, run_id, sender_runs, t_stop + outage)
                    k6_wait = poll_started[1]
                time.sleep(1.0)
            pfx = f"{base}p{i}"
            n = int(round(rate * sec))
            h = ops.send_start_conc(f"{run_id}-p{i}", n, rate, pfx, 40 if rate >= 50 else 20)
            senders.append((h, pfx))
            cl.senders.append((h, pfx))
            sender_runs.append(f"{run_id}-p{i}")
            prefixes.append(pfx)
            rec.mark(f"웹훅 묶음 {i}: 초당 {rate:g}건 × {sec}초 = {n}건 시작 (접두어 {pfx})")
            t += sec
        while time.time() < t_stop + outage - 1:
            if poll_started is None and len(acked_ids(ops, sender_runs)) >= cfg.poll_ids:
                poll_started = _start_poll(ops, rec, cl, cfg, run_id, sender_runs, t_stop + outage)
                k6_wait = poll_started[1]
            time.sleep(1.0)
        if poll_started is None:
            raise Abort(f"장애 동안 접수된 결제가 {cfg.poll_ids}건에 이르지 못해 조회를 시작하지 못함")
        try:
            k6_wait.communicate(timeout=120)
        except subprocess.TimeoutExpired:
            raise Abort("대기 구간 k6 가 예정보다 120초 넘게 끝나지 않음")
        cl.k6_tags.remove("wait")
        rec.mark(f"대기 구간 조회 끝 (k6 종료 코드 {k6_wait.returncode})")
        pre_rec = acked_ids(ops, sender_runs)
        rec.save("pre_recovery_acked.txt", "\n".join(pre_rec) + "\n")
        ops.fault("item-start")
        cl.faulted = False
        t_start = rec.mark(f"item-server 복구 확인 (장애 {time.time() - t_stop:.1f}초, 복구 전 접수 {len(pre_rec)}건)")
        post_pfx = f"{base}q"
        post_n = int(round(cfg.post_rate * cfg.post_sec))
        hpost = ops.send_start_conc(f"{run_id}-q", post_n, cfg.post_rate, post_pfx, 20)
        cl.senders.append((hpost, post_pfx))
        rec.mark(f"복구 뒤 새 웹훅: 초당 {cfg.post_rate:g}건 × {cfg.post_sec}초 = {post_n}건")
        hd = ops.k6_start(run_id, "drain", "poll", [cfg.poll_rate], cfg.drain_limit + 120, 0, "drain", cfg.max_vus)
        cl.k6_tags.append("drain")
        rec.mark("소진 구간 조회 시작 (같은 ID, 같은 RPS)")
        probe_ids = poll_started[0][:cfg.probe_ids]
        cl.probe = ops.probe_start(probe_ids, 0.5, cfg.drain_limit + 60)
        rec.mark(f"반영 지연 측정 시작: 대기 결제 {len(probe_ids)}건, 0.5초 간격, status-api Pod 안 (캐시 경로·우회 경로)")
        # 장애 중 접수분(묶음 0..n-1)이 모두 지급되면 소진 완료. 발송이 끝나기 전에는 판단하지 않음
        drained_at, prog = None, None
        while time.time() - t_start < cfg.drain_limit:
            done_send = all(h.poll() is not None for h, _ in senders)
            prog = ops.prefix_progress(prefixes)
            rec.poll({"counts": {"delivered": prog["delivered"], "pending": prog["total"] - prog["delivered"] - prog["dead"],
                                 "in_flight": 0, "dead": prog["dead"]}})
            if done_send and prog["total"] > 0 and prog["delivered"] + prog["dead"] == prog["total"]:
                drained_at = rec.mark(f"장애 중 접수분 처리 끝 확인: 지급 {prog['delivered']}, dead {prog['dead']} "
                                      f"(복구 확인 뒤 {time.time() - t_start:.1f}초, 5초 간격 확인)")
                break
            time.sleep(5.0)
        if drained_at is None:
            rec.mark(f"소진 시간 초과({cfg.drain_limit}초): {prog}")
        try:
            obs["reflect"] = ops.probe_wait(cl.probe, 120)
            cl.probe = None
            rec.mark(f"반영 지연 측정 끝: {obs['reflect']['done']}/{obs['reflect']['n']}건")
        except Abort as exc:
            obs["reflect"] = {"error": str(exc)}
            rec.mark(f"반영 지연 측정 실패: {exc}")
        time.sleep(30)
        t_k6stop = time.time()
        rec.mark(f"k6 소진 구간 중지 → {ops.k6_stop(run_id, 'drain', graceful=True)}")
        cl.k6_tags.remove("drain")
        sends = []
        for (h, pfx), runn in zip(senders, sender_runs):
            s = ops.send_wait(h, runn, out)
            (Path(out) / f"ledger_{pfx}.jsonl").write_text((Path(out) / "ledger.jsonl").read_text(encoding="utf-8"),
                                                          encoding="utf-8")
            sends.append({"prefix": pfx, **{k: s.get(k) for k in ("sent_events", "acked", "latency_p95_ms", "rate")}})
        s = ops.send_wait(hpost, f"{run_id}-q", out)
        (Path(out) / f"ledger_{post_pfx}.jsonl").write_text((Path(out) / "ledger.jsonl").read_text(encoding="utf-8"),
                                                           encoding="utf-8")
        sends.append({"prefix": post_pfx, **{k: s.get(k) for k in ("sent_events", "acked", "latency_p95_ms", "rate")}})
        cl.senders.clear()
        obs["sends"] = sends
        rec.mark("발송 끝: " + ", ".join(f"{x['prefix']} {x['acked']}/{x['sent_events']} p95 {x['latency_p95_ms']}ms" for x in sends))
        for r in ("k6", "lb", "db", "prom"):
            marks[r].append(ops.marker(r))
        cpu_text = {}
        for role in ("k6", "lb", "db"):
            ops.sampler_stop(role, run_id)
            cl.samplers.remove(role)
            cpu_text[role] = ops.sampler_fetch(role, run_id)
        okd, q = faultrun.wait_drained(ops, rec, 0, 300)
        obs["post"] = {"waiting": waiting(q), "dead": q["counts"]["dead"], "drained": okd}
        # 구간: k6 대기·소진(각자 k6 시계) + 출시 피크(묶음 0·1, 조회 없음 — PC 시계 오프셋으로 k6 시계에 옮김)
        lw, sw = ops.k6_fetch(run_id, "wait", out), ops.k6_fetch(run_id, "drain", out)
        if lw[1] is None or sw[1] is None:
            raise Abort("k6 요약 파일을 받지 못함")
        rec.save("k6_wait.json", lw[1])
        rec.save("k6_drain.json", sw[1])
        t0w = (lw[1].get("setup") or {}).get("t0") or lw[0]
        t0d = (sw[1].get("setup") or {}).get("t0") or sw[0]
        k6_minus_pc = sum(m["remote"] - m["pc_mid"] for m in marks["k6"]) / len(marks["k6"])
        peak_sec = phases[0][1] + (phases[1][1] if len(phases) > 1 else 0)
        drain_dur = (drained_at or time.time()) - t_start
        k6_drain_len = t_k6stop + k6_minus_pc - t0d   # k6 소진 구간이 실제로 돈 길이(k6 시계로 옮긴 PC 시각, 표시 오차 포함)
        steps = [{"name": "peak", "rate": 0, "offset": (t_stop + k6_minus_pc) - t0w, "dur": float(peak_sec)},
                 {"name": "wait0_" + f"{cfg.poll_rate:g}", "rate": cfg.poll_rate, "offset": 0.0, "dur": float(poll_started[2])},
                 {"name": "drain0_" + f"{cfg.poll_rate:g}", "rate": cfg.poll_rate, "offset": t0d - t0w,
                  "dur": float(max(10.0, k6_drain_len))}]
        an = analyze(ops, rec, steps, t0w, marks, cpu_text, out, db_prefixes=prefixes[:2] + [post_pfx])
        obs.update({k: an[k] for k in ("clocks", "cpu", "lb", "prom", "db")})
        obs["steps"] = steps
        obs["k6"] = {"wait": lw[1], "drain": sw[1], "rc_wait": k6_wait.returncode}
        obs["drain"] = {"pc_observed_s": round(drain_dur, 1) if drained_at else None,
                        "db_span": ops.drain_span(prefixes), "progress": prog,
                        "pre_recovery_acked": len(pre_rec), "outage_pc_s": round(t_start - t_stop, 1)}
        rows = []
        for pfx in prefixes + [post_pfx]:
            rows += [json.loads(x) for x in (Path(out) / f"ledger_{pfx}.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
        obs["reconcile"] = ops.reconcile_chunks(run_id, rows, out)
        rec.mark("대조: " + ", ".join(f"{r['name']} {r['expect']}건 종료 코드 {r['rc']}" for r in obs["reconcile"]))
        post = ops.app_restarts()
        obs["restarts"] = {a: post["restarts"][a] - pre["apps"]["restarts"][a] for a in APPS}
        last = steps[-1]
        obs["grafana"] = grafana_hint(an, t0w + steps[0]["offset"], t0w + last["offset"] + last["dur"])
        rec.mark(obs["grafana"])
        return obs
    except BaseException:
        cl.run()
        raise


def _start_poll(ops, rec, cl, cfg, run_id, sender_runs, t_recover):
    ids = acked_ids(ops, sender_runs)[:cfg.poll_ids]
    ops.k6_prepare(run_id, "poll", ids)
    dur = int(t_recover - time.time() - 8)
    if dur < 60:
        raise Abort(f"대기 구간 조회 시간이 너무 짧음({dur}초): --poll-ids 를 줄이거나 앞 묶음을 늘리세요")
    h = ops.k6_start(run_id, "wait", "poll", [cfg.poll_rate], dur, 0, "wait", cfg.max_vus)
    cl.k6_tags.append("wait")
    rec.mark(f"대기 구간 조회 시작: 지급 대기 결제 {len(ids)}건을 {cfg.poll_rate:g} RPS 로 {dur}초 "
             f"(ID 하나당 약 {len(ids) / cfg.poll_rate:.1f}초마다)")
    return ids, h, dur


def judge_outage(o, cfg):
    checks = []
    k6w, k6d = o["k6"]["wait"], o["k6"]["drain"]
    wname, dname = o["steps"][1]["name"], o["steps"][2]["name"]
    checks.append(("k6 대기·소진 구간 요약", bool(k6_step(k6w, wname)) and bool(k6_step(k6d, dname)),
                   f"대기 종료 코드 {o['k6']['rc_wait']}"))
    bad_rows = []
    for host, per in o["cpu"].items():
        for name, st in per.items():
            if st["rows"] < 0.8 * st["expected_rows"]:
                bad_rows.append(f"{host}/{name} {st['rows']}/{st['expected_rows']}")
    checks.append(("CPU 샘플러 기록 (구간마다 80% 이상)", not bad_rows, ", ".join(bad_rows) or "모두 충분"))
    restarted = {a: n for a, n in o["restarts"].items() if n}
    checks.append(("시험 중 앱 재시작 없음", not restarted, str(restarted) if restarted else "없음"))
    acked = all(x["acked"] == x["sent_events"] and x["sent_events"] for x in o["sends"])
    checks.append(("웹훅 전부 접수", acked, ", ".join(f"{x['acked']}/{x['sent_events']}" for x in o["sends"])))
    rec_ok = bool(o["reconcile"]) and all(r["rc"] == 0 for r in o["reconcile"])
    checks.append(("대조 일치 (사용자 단위 묶음)", rec_ok, ", ".join(f"{r['name']} {r['expect']}건 rc {r['rc']}" for r in o["reconcile"])))
    checks.append(("끝난 뒤 대기 0", o["post"]["waiting"] == 0, f"대기 {o['post']['waiting']}"))
    valid = all(c[1] for c in checks)
    slo = []
    dead_new = o["post"]["dead"] - o["pre"]["dead"]
    slo.append(("dead 증가 없음 (10분 장애를 재시도로 견딤)", dead_new == 0, f"{dead_new}건"))
    dr = o["drain"]["pc_observed_s"]
    need = round(cfg.post_rate + o["drain"]["pre_recovery_acked"] / 600.0, 1)
    slo.append((f"장애 중 누적분 10분(600초) 안에 소진 (새 유입 초당 {cfg.post_rate:g}건을 받으며, 필요 처리량 약 {need}건/초)",
                dr is not None and dr <= 600,
                f"관찰 {dr}초(5초 간격) / DB 지급 시각 처음~끝 {o['drain']['db_span'].get('span_s')}초, "
                f"{o['drain']['db_span'].get('delivered')}건"))
    peak = o["prom"].get("peak", {}).get("webhook_p95")
    slo.append(("출시 피크 수신 p95 ≤ 200ms (Grafana, 앱 처리만)", peak is not None and peak <= 0.2, fmt(peak, " ms", 1, 1000)))
    p95w = (k6_step(k6w, wname) or {}).get("p95")
    slo.append(("조회 1,000 RPS 달성 (대기 구간, 버림 1% 이하)",
                ((k6_step(k6w, wname) or {}).get("dropped") or 0) <= DROP_LIMIT * cfg.poll_rate * o["steps"][1]["dur"],
                f"버림 {(k6_step(k6w, wname) or {}).get('dropped')}, p95 {fmt(p95w, ' ms')}"))
    return valid, checks, slo


def report_outage(rec, obs, cfg, run_id, scope):
    valid, checks, slo = judge_outage(obs, cfg)
    k6m = {"steps": (obs["k6"]["wait"].get("steps") or []) + (obs["k6"]["drain"].get("steps") or [])}
    flags = {s["name"]: [] for s in obs["steps"]}
    body = ["## 목표와 비교 (결과이며 도구 판정이 아님)", "", "| 목표 | 충족 | 값 |", "|---|---|---|"]
    body += [f"| {c[0]} | {'예' if c[1] else '아니오'} | {c[2]} |" for c in slo]
    body += ["", f"- 캐시: 사전 조회의 X-LK-Cache = {obs['pre']['cache_observed']}, Redis 서비스 = {obs['pre']['redis']}",
             f"- dispatcher MAX_ATTEMPTS = {obs['pre']['max_attempts']}, 장애(이 PC 시계, item-stop 확인 → item-start 확인) "
                 f"{obs['drain']['outage_pc_s']}초, 복구 전 접수 {obs['drain']['pre_recovery_acked']}건",
             "- 묶음별 결제사 측정 수신 p95(재시도·새 TLS 연결 포함): "
             + ", ".join(f"{x['prefix']} {x['latency_p95_ms']} ms" for x in obs["sends"]),
             "- 시계 차이 추정(이 기기 − k6 VM): " + ", ".join(f"{r} {v['minus_k6_s']:+.3f}초(±{v['error_s']:.3f})"
                                                     for r, v in obs["clocks"].items()) + " — 구간을 옮기는 데만 씀", "",
             "## 구간별 (peak = 출시 피크 발송 구간, 조회 없음 / wait = 장애 중 대기 조회 / drain = 복구 뒤 소진 중 조회)", ""]
    body += step_table(obs["steps"], k6m, obs, flags)
    body += ["", "| 구간 | Grafana 웹훅 p95 | lb 웹훅 rt p95 · 응답 코드 | 캐시(서버) | 표본 기반 상태 불일치 검사(일치/불일치) | 불일치 응답의 지급 후 경과 p95 (DB 시계, 표본) |", "|---|---|---|---|---|---|"]
    for s in obs["steps"]:
        pr = obs["prom"].get(s["name"], {})
        lw = obs["lb"].get(s["name"], {}).get("webhook", {})
        body.append(f"| {s['name']} | {fmt(pr.get('webhook_p95'), ' ms', 1, 1000)} | {fmt(lw.get('rt_p95'), ' ms', 0, 1000)} · "
                    f"{lw.get('codes', {})} | {pr.get('cache') or '–'} | {pr.get('stale_checks') or '–'} | "
                    f"{fmt(pr.get('stale_age_p95'), ' s', 2)} |")
    rf = obs.get("reflect") or {}
    if rf.get("rows"):
        ds = [r["delay"] for r in rf["rows"] if r["delay"] is not None]
        inproc = rf.get("method") == "in-process"
        body += ["", "## 사용자 관점 반영 지연 (status-api Pod 안 측정기, 같은 프로세스·같은 시계)", "",
                 ("- 방법: 앱 코드로 DB 와 캐시를 직접 번갈아 읽음 (사용자에게 보일 값 = 캐시 적중이면 캐시 값, 아니면 DB 값). "
                  "lb·앱 대기열 시간은 들어가지 않음" if inproc else
                  "- 방법: 이 Pod 의 HTTP 로 캐시 경로·우회 경로 조회 (12/10 첫 판. 부하 중에는 앱 대기열 때문에 해상도가 크게 나빠짐)"),
                 f"- 대기 결제 {rf['n']}건 중 두 값 모두 완료를 본 건 {rf['done']}건. 조회 간격 {rf['interval']}초, "
                 f"가장 긴 한 바퀴 {rf['longest_round_s']}초 (= 측정 해상도)"
                 + (" → **해상도가 1초보다 나빠 지연 값은 쓰지 않음**" if rf["longest_round_s"] > 1.0 else ""),
                 f"- 지연({'보일 값 − DB' if inproc else '캐시 경로 − 우회 경로'}): 중앙값 {fmt(pct(ds, 0.5), ' s', 2)}, "
                 f"p95 {fmt(pct(ds, 0.95), ' s', 2)}, 최대 {fmt(max(ds) if ds else None, ' s', 2)} — 표본 {len(ds)}건이라 분포가 아니라 사례로 읽을 것"
                 + (f", 캐시 결과 {rf.get('cache_results')}" if rf.get("cache_results") else "")]
    elif rf.get("error"):
        body += ["", f"- 반영 지연 측정 실패: {rf['error']}"]
    body += ["", obs.get("grafana", ""), "",
             "파일: k6_wait.json·k6_drain.json, cpu_*.tsv, lb.json, prom.json, db.json, ledger_*.jsonl, reconcile_c*.json, "
             "pre_recovery_acked.txt, polls.tsv(장애 중 접수분 진행, 5초), obs.json"]
    title = f"S2 장애 중 조회 폭주·밀린 지급 시험 ({obs['label']}) RUN_ID={run_id}"
    write_report(rec, title, scope, valid, checks, body)
    return valid


# ---------------------------------------------------------------- 명령줄

PLAN_STEPS = """할 일 (--apply 일 때)
  1. 사전 확인(읽기만): 대기 0, 앱 4종 각 2/2, DB primary 1대, k6 설치, 남은 k6·발송·샘플러 없음, Prometheus status-api 2개,
     결제 ID 목록 {nids}개가 모두 지급 완료 상태
  2. k6 VM 에 시나리오·ID 목록, k6 VM·lb·DB primary 에 CPU 샘플러를 올리고 시작 (각자 시계, 최대 {smax}초 뒤 스스로 끝남)
  3. 시계 표시(4대) → 배경 웹훅 초당 {bg:g}건 × {total:.0f}초 시작 → k6: {rates} RPS, 단계 {step}초(마지막 +{hold}초){redis}
  4. k6·발송 끝 → 시계 표시 → 샘플러 중지 → 배경 웹훅 전부 지급 확인 → lb 접근 기록·Prometheus·DB 집계 → 대조 Job(사용자 단위 묶음)
  5. 판정: 시험 유효성(요약·샘플러·lb·Prometheus·재시작 없음·웹훅 전부 접수·대조 일치·대기 0)과, 단계별 표시(목표 RPS 미달·발생기 포화·오류)
  클러스터 변경: 없음 (부하만{redis2}). lk-audit 에 대조 ConfigMap·Job(1시간 뒤 삭제). 예상 시간 약 {mins}분"""

PLAN_OUTAGE = """할 일 (--apply 일 때)
  1. 사전 확인(읽기만): 대기 0, 앱 4종 각 2/2, DB primary 1대, k6 설치, 남은 k6·발송·샘플러 없음, dispatcher MAX_ATTEMPTS
  2. 샘플러 시작 → fault.sh item-stop (장애 시작)
  3. 웹훅 묶음 {phases} (장애 {outage}초 동안). 접수 {poll}건이 되면 그 결제 ID 로 {prate:g} RPS 조회 시작(복구 8초 전까지)
  4. 장애 {outage}초 → 복구 전 접수 목록 저장 → fault.sh item-start → 새 웹훅 초당 {post_rate:g}건 × {post}초 + 같은 ID 로 조회 계속
     + 대기 결제 {probe}건의 반영 지연 측정기(status-api Pod 안, 0.5초 간격, 캐시 경로·우회 경로)
  5. 장애 중 접수분이 모두 지급(또는 dead)될 때까지 5초마다 확인(최대 {drain}초) → 30초 더 조회 → k6 중지
  6. 발송 끝 → 샘플러 중지 → 전부 지급 → 집계 → 대조 Job(사용자 단위 묶음, 약 {nev}건)
  7. 판정: 시험 유효성 + 목표 비교(dead 증가 없음, 600초 안에 소진, 출시 피크 수신 p95 ≤ 200ms, 조회 RPS 달성)
  클러스터 변경: item-stop·item-start (오류·중단 시 item-start 자동 실행), lk-audit 에 대조 Job. 예상 시간 약 {mins}분"""


def parse_phases(s):
    out = []
    for part in s.split(","):
        r, sec = part.split(":")
        out.append((float(r), int(sec)))
    if not out or any(r <= 0 or r > 200 or sec <= 0 for r, sec in out):
        raise SystemExit("중단: --phases 는 '초당건수:초,...' (초당 0~200)")
    return out


def main(argv=None, ops=None):
    ap = argparse.ArgumentParser(description="S2 부하 시험 진행기 (plan 기본, --apply 로 실행)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    st = sub.add_parser("steps")
    st.add_argument("--rates", default="100,300,600,1000")
    st.add_argument("--step-sec", type=int, default=60)
    st.add_argument("--hold-sec", type=int, default=120)
    st.add_argument("--bg-rate", type=float, default=10.0)
    st.add_argument("--ids-file", default=str(IDS_DEFAULT))
    st.add_argument("--make-ids", type=int, default=0, help="목록 파일이 없을 때만: 지급 완료 결제에서 이 수만큼 골라 만든다")
    st.add_argument("--redis-stop", default="", help="k6 시작 뒤 몇 초에 Redis 를 몇 초 멈출지 '시작:길이' (예: 60:60)")
    ou = sub.add_parser("outage")
    ou.add_argument("--phases", default="41:110,150:10,10:480")
    ou.add_argument("--poll-ids", type=int, default=5400)
    ou.add_argument("--poll-rate", type=float, default=1000.0)
    ou.add_argument("--post-rate", type=float, default=10.0)
    ou.add_argument("--post-sec", type=int, default=600)
    ou.add_argument("--drain-limit", type=int, default=1200)
    ou.add_argument("--probe-ids", type=int, default=20, help="반영 지연을 잴 대기 결제 수")
    for p in (st, ou):
        p.add_argument("--label", required=True, help="결과 이름표 (예: before, after-off, after-on)")
        p.add_argument("--max-vus", type=int, default=300)
        p.add_argument("--apply", action="store_true")
        p.add_argument("--out", help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    if not LABEL_RE.match(a.label):
        raise SystemExit("중단: --label 은 영문 소문자·숫자·- 2~24자")
    if not (10 <= a.max_vus <= 1000):
        raise SystemExit("중단: --max-vus 10~1000")
    if a.cmd == "steps":
        a.rates = [float(x) for x in a.rates.split(",")]
        if not a.rates or any(not (0 < r <= 3000) for r in a.rates) or not (10 <= a.step_sec <= 600) or not (0 <= a.hold_sec <= 1200):
            raise SystemExit("중단: --rates 0~3000, --step-sec 10~600, --hold-sec 0~1200")
        if not (0 < a.bg_rate <= 50):
            raise SystemExit("중단: --bg-rate 0~50")
        if a.redis_stop:
            m = re.fullmatch(r"(\d+):(\d+)", a.redis_stop)
            total = sum(a.step_sec for _ in a.rates) + a.hold_sec
            if not m or int(m.group(2)) <= 0 or int(m.group(1)) + int(m.group(2)) > total - 10:
                raise SystemExit("중단: --redis-stop 은 '시작초:길이초' 이고 k6 가 끝나기 10초 전까지 다시 켜져야 함")
            a.redis_stop = (int(m.group(1)), int(m.group(2)))
        else:
            a.redis_stop = None
    else:
        a.phases = parse_phases(a.phases)
        if not (100 <= a.poll_ids <= 20000 and 0 < a.poll_rate <= 3000 and 0 < a.post_rate <= 50 and 60 <= a.post_sec <= 1800
                and 1 <= a.probe_ids <= 100 and a.probe_ids <= a.poll_ids):
            raise SystemExit("중단: --poll-ids 100~20000, --poll-rate 0~3000, --post-rate 0~50, --post-sec 60~1800, --probe-ids 1~100")
    tag = "s2s" if a.cmd == "steps" else "s2o"
    run_id = f"{tag}-{a.label}-{time.strftime('%m%d-%H%M%S')}"
    try:
        ops = ops or S2Ops()
        ids = None
        if a.cmd == "steps":
            p = Path(a.ids_file)
            if not p.is_file():
                if a.make_ids <= 0:
                    raise Abort(f"결제 ID 목록 {p} 가 없음. 처음 한 번만 --make-ids 4000 으로 만드세요 (전·후 같은 목록을 씀)")
                ops.find_primary()
                ids = ops.pick_ids(a.make_ids)
                if len(ids) != a.make_ids:
                    raise Abort(f"지급 완료 결제가 {a.make_ids}건보다 적음 ({len(ids)})")
                if a.apply:
                    p.write_text("\n".join(ids) + "\n", encoding="utf-8")
                    print(f"결제 ID 목록을 만들었습니다: {p} ({len(ids)}개) — 커밋해서 전·후 같은 목록을 쓰세요")
            else:
                ids = load_ids(p)
            a.ids, a.ids_name = ids, p.name
            steps = step_plan(a.rates, a.step_sec, a.hold_sec)
            total = steps[-1]["offset"] + steps[-1]["dur"]
            print(PLAN_STEPS.format(nids=len(ids), smax=int(total + 600), bg=a.bg_rate, total=total,
                                    rates=" → ".join(f"{r:g}" for r in a.rates), step=a.step_sec, hold=a.hold_sec,
                                    mins=int((total + 420) // 60) + 1,
                                    redis=(f"\n     k6 실행 명령 {a.redis_stop[0]}초 뒤 cache VM 의 Redis 정지 → {a.redis_stop[1]}초 뒤 다시 켬 "
                                           "(is-active 로 확인, 오류·중단 때도 다시 켬)" if a.redis_stop else ""),
                                    redis2=(", cache VM 의 Redis 정지·재시작 1회" if a.redis_stop else "")))
        else:
            outage = sum(sec for _, sec in a.phases)
            nev = int(sum(r * s for r, s in a.phases) + a.post_rate * a.post_sec)
            print(PLAN_OUTAGE.format(phases=" + ".join(f"{r:g}/s×{s}초" for r, s in a.phases), outage=outage,
                                     poll=a.poll_ids, prate=a.poll_rate, post_rate=a.post_rate, post=a.post_sec,
                                     drain=a.drain_limit, nev=nev, mins=int((outage + a.post_sec + 600) // 60) + 1,
                                     probe=a.probe_ids))
        pre, problems = precheck(ops, ids if a.cmd == "steps" else None)
        print(f"\n사전 확인 (읽기만): 대기 {waiting(pre['queue'])}, 지급 완료 {pre['queue']['counts']['delivered']}, dead {pre['dead']}, "
              f"primary {pre['primary']}, 앱 Ready {pre['apps']['ready']}, k6 {pre['k6']}, MAX_ATTEMPTS {pre['max_attempts']}, "
              f"캐시 헤더(관찰) {pre['cache_observed']}, Redis {pre['redis']}")
        if a.cmd == "steps" and a.redis_stop and pre["redis"] != "active":
            problems.append(f"Redis 정지 시험인데 Redis 가 active 가 아님 ({pre['redis']})")
        if a.cmd == "outage" and (pre["max_attempts"] or 20) < 40:
            print("  주의: MAX_ATTEMPTS 가 40 보다 작음 → 10분 장애 중 앞쪽 결제가 dead 가 될 수 있음(계산상). 결과의 dead 증가를 확인하세요")
        for pr in problems:
            print(f"  문제: {pr}")
        if not a.apply:
            print("\nplan 만 보여 줬습니다. 실행하려면 같은 명령 끝에 --apply 를 붙이세요."
                  + (" (지금 상태로는 실행해도 사전 확인에서 멈춥니다)" if problems else ""))
            return 1 if problems else 0
        if problems:
            raise Abort("사전 확인 실패: " + "; ".join(problems))
        rec = Recorder(a.out or ROOT / "tests" / "load" / "results" / run_id)
        print(f"\nRUN_ID={run_id} → {rec.out}")
        if a.cmd == "steps":
            obs = run_steps(ops, rec, a, run_id, pre)
            rec.save("obs.json", obs)
            scope = (f"S2 반복 조회 성능 시험 ({ops.via}). 지급 완료된 결제 {len(ids)}건을 반복 조회 — 실제 사용자 행동이 아니라 "
                     "같은 ID 를 되풀이하는 성능 시험. 장애 없음")
            ok = report_steps(rec, obs, run_id, scope)
        else:
            obs = run_outage(ops, rec, a, run_id, pre)
            rec.save("obs.json", obs)
            scope = (f"S2 요구사항 재현 ({ops.via}): item-server {sum(s for _, s in a.phases)}초 중단 중 출시 피크 발송·대기 결제 조회 폭주, "
                     "복구 뒤 새 유입을 받으며 밀린 지급 처리")
            ok = report_outage(rec, obs, a, run_id, scope)
        print(f"\n유효성: {'유효' if ok else '무효'}  ({rec.out / 'report.md'})")
        return 0 if ok else 1
    except Abort as exc:
        print(f"중단: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
