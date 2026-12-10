"""S2 부하 시험 진행기(tests/load/s2run.py)·보조 도구 시험 — 가짜 연결부, 클러스터 없이 (Mac 에서도 실행 가능)

실제 부하를 걸지 않는다. 집계 계산, 진행 순서, 오류 때 정리, 유효성 판정이 "잘못 통과"하지 않는지만 본다.
실제 수치(RPS, p95, CPU)와 k6 자체 동작은 클라우드 실행에서만 확인된다.

| 시험 | 확인할 결과 |
|---|---|
| L1 steps 정상 | 유효, report.md·obs.json 생성, 결과 파일에 가짜 IP 없음, 정리 동작 없음 |
| L2~L11 고장 주입 (steps) | k6 비정상 종료 / 단계 요약 누락 / 샘플러 기록 부족 / DB 표본 없음 / lb 기록 없음 / Prometheus p95 없음 / 앱 재시작 / 배경 웹훅 미접수 / 대조 불일치 / dead 증가 → 모두 "무효" |
| L12 단계 표시 | 버림 2% → 목표 RPS 미달, k6 VM CPU 90% → 발생기 포화 가능, 실패 5% → 오류 (유효성과 별개) |
| L13 교차 확인 | lb 가 받은 속도가 k6 의 70% → 경고 |
| L14 steps 오류 중 정리 | k6 가 예정 시간에 안 끝남 → k6·배경 발송·샘플러 3대 정리, 실패로 끝남 |
| L15 outage 정상 | item-stop → 묶음 발송 → 접수 5,400건 뒤 조회 → item-start 1회 → 소진 확인 → 대조, 유효 |
| L16 outage 오류 중 정리 | 복구 전 오류 → item-start 자동 1회, k6·발송·샘플러 정리 / 복구 뒤 오류 → item-start 를 두 번 하지 않음 |
| L17 outage dead 증가 | 유효하지만 목표 "dead 증가 없음" 아니오 |
| L18 plan | --apply 없으면 결과 폴더·k6·발송 없음. 사전 확인 문제가 있으면 종료 코드 1, --apply 면 시작하지 않고 2 |
| L19 Redis 정지 시험 | stop → start 순서, 타임라인·보고서에 남음. 정지 중 오류면 정리에서 Redis 를 다시 켬 |
| L20 반영 지연 측정 | outage 보고서에 지연 중앙값·p95·표본 수. 측정기가 실패해도 시험은 끝까지 가고 실패를 적음 |
| U1 단계 이름 | 진행기 step_plan 과 k6 시나리오(status_load.js) 이름·시작·길이가 같음 (node 가 있을 때, k6 모듈은 가짜) |
| U2 시계 | 시계 차이 추정·구간 옮기기·앞뒤 자르기 계산 |
| U3 CPU 집계 | 구간 안 행만, DB 초당 트랜잭션 |
| U4 대조 묶음 | 한 사용자의 결제가 두 묶음에 갈라지지 않음, 묶음 크기 제한 |
| U5 lb 기록 집계 | 구간 배정, /status/summary 제외, 재전송·코드·백분위, 출력에 IP 없음 |
| U6 백분위 | 최근접 순위(올림) |
| U7 psql ID 확인 | 한 세션에 임시 표 + COPY + 집계 (로컬 PostgreSQL 이 있을 때만) |
| U8 샘플러 | 실제로 1초마다 기록. 띄운 셸 안에서 pgrep 하면 샘플러가 죽어도 자기 자신이 걸려 잘못 통과함을 재현 |
| U9 k6 결과 받기 | 받은 k6 출력·요약에서 lb IP 를 가림 |
| (L1 에 포함) Prometheus 시각 표시 | 실제 S2Ops.marker 를 거침. time() 의 scalar 모양을 목록으로 읽던 결함(12/10 첫 클라우드 실행)을 다시 만들면 실패 |

실행: python3 tests/local/test_s2run.py
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "load"))
sys.path.insert(0, str(ROOT / "tests" / "cloud"))
import faultrun as fr  # noqa: E402
import lb_log_stats as lbs  # noqa: E402
import s2run as s2  # noqa: E402

FAKE_IPS = ["10.9.9.57", "10.9.9.56", "10.9.9.59", "10.9.9.33"]


class FakeClock:
    """time.time·time.sleep 을 가짜로: sleep 하면 시계만 앞으로 간다 (600초 장애 시험도 바로 끝남)"""

    def __init__(self, start=1_800_000_000.0):
        self.now = start

    def time(self):
        return self.now

    def sleep(self, s):
        self.now += max(0.0, s)

    def install(self):
        fake = types.SimpleNamespace(time=self.time, sleep=self.sleep, strftime=time.strftime, gmtime=time.gmtime,
                                     perf_counter=time.perf_counter)
        self._old = (s2.time, fr.time)
        s2.time = fake
        fr.time = fake

    def uninstall(self):
        s2.time, fr.time = self._old


class Proc:
    """Popen 흉내: communicate 를 부르면 정해 둔 시간만큼 가짜 시계를 돌린다"""

    def __init__(self, clock, dur, rc=0, hang=False, on_done=None):
        self.clock, self.dur, self.rc, self.hang, self.on_done = clock, dur, rc, hang, on_done
        self.start = clock.time()
        self.returncode = None

    def poll(self):
        if self.returncode is None and self.clock.time() - self.start >= self.dur and not self.hang:
            self.returncode = self.rc
            if self.on_done:
                self.on_done()
        return self.returncode

    def communicate(self, timeout=None):
        if self.hang:
            self.clock.sleep(timeout or 0)
            raise subprocess.TimeoutExpired("k6", timeout)
        left = self.start + self.dur - self.clock.time()
        if left > 0:
            self.clock.sleep(left)
        self.poll()
        return "", ""

    def terminate(self):
        self.returncode = -15

    def kill(self):
        self.returncode = -9

    def wait(self, t=None):
        return self.returncode


def cpu_text(t0, t1, busy=40.0, pg=False):
    lines = ["epoch\tbusy\tuser\tsystem\tiowait\tsteal\tpg"]
    t, xact = t0, 1000
    i = 0
    while t < t1:
        p = ""
        if pg and i % 5 == 0:
            xact += 500
            p = f"{xact} {xact * 2} 12"
        lines.append(f"{t:.3f}\t{busy}\t{busy - 10}\t10\t0.0\t0.5\t{p}")
        t += 1.0
        i += 1
    return "\n".join(lines) + "\n"


class FakeOps:
    """S2Ops 와 같은 이름의 메서드. sc 로 고장을 주입한다"""

    via = "로컬 가짜 연결부"

    def __init__(self, clock, sc=None):
        self.clock, self.sc = clock, sc or {}
        self.calls = []
        self.delivered = 4164
        self.dead = 0
        self.k6_ready = False
        self.acked_files = {}
        self.item_stopped = False
        self.events = {}        # 접두어 → (전체, 지급)
        self.sender_counts = {}

    # 공통
    def log(self, *a):
        self.calls.append(a)

    def queue(self):
        return {"counts": {"pending": self.sc.get("waiting", 0), "in_flight": 0, "delivered": self.delivered, "dead": self.dead},
                "oldest_waiting_seconds": 0.0}

    def find_primary(self):
        self.primary, self.primary_ip = "db-1", FAKE_IPS[1]
        return "db-1", {"db-1": "f", "db-2": "t"}

    def app_restarts(self):
        self.log("app_restarts")
        n = len([c for c in self.calls if c[0] == "app_restarts"])
        r = {a: 0 for a in s2.APPS}
        if self.sc.get("restart") and n > 1:
            r["status-api"] = 1
        return {"restarts": r, "ready": {a: self.sc.get("ready", 2) for a in s2.APPS}, "pods": {}}

    def sender_running(self):
        return False

    def k6_running(self):
        return False

    def samplers_running(self):
        return []

    def k6_version(self):
        return None if self.sc.get("no_k6") else "k6 v1.0.0 (fake)"

    def cache_header(self, event_id):
        return self.sc.get("cache_hdr", "없음")

    def redis_active(self):
        return self.sc.get("redis", "active")

    def lb_conn_alerts(self):
        self.log("lb_alerts")
        n = len(self.calls_of("lb_alerts"))
        base = self.sc.get("lb_alerts_base", 5)
        if n == 1:
            return base
        return self.sc.get("lb_alerts_after", base + self.sc.get("lb_alerts", 0))

    def redis_ctl(self, action):
        self.log("redis", action)
        if self.sc.get("redis_fail") == action:
            raise fr.Abort("가짜: Redis " + action + " 실패")

    def probe_start(self, ids, interval=0.5, limit=900):
        self.log("probe_start", len(ids))
        return Proc(self.clock, 5)

    def probe_wait(self, h, timeout):
        if self.sc.get("probe_fail"):
            raise fr.Abort("가짜: 측정기 실패")
        rows = [{"id": f"x{i}", "t_bypass": 1.0, "t_cache": 1.0 + 0.5 * i, "delay": 0.5 * i} for i in range(20)]
        return {"n": 20, "done": 20, "rows": rows, "rounds": 100, "interval": 0.5, "longest_round_s": 0.62}

    def dispatcher_max_attempts(self):
        return self.sc.get("max_attempts", 40)

    def ids_status(self, ids):
        if self.sc.get("ids_not_delivered"):
            return {"delivered": len(ids) - 3, "missing": 3}
        return {"delivered": len(ids)}

    def pick_ids(self, n):
        return [f"pay_old_{i:06d}" for i in range(n)]

    def prom_instant(self, expr, at=None):
        self.log("prom", expr)
        if expr.startswith("sum by (app) (up"):
            return [{"metric": {"app": "status-api"}, "value": [0, "2"]}]
        if expr == "time()":
            return [0, str(self.clock.time() + 0.8)]          # Prometheus 의 실제 scalar 모양 (목록 안 dict 가 아님)
        if expr == "vector(time())":
            return [{"metric": {}, "value": [0, str(self.clock.time() + 0.8)]}]
        if "lk_status_duration_seconds_bucket" in expr:
            if self.sc.get("no_prom_p95"):
                return [{"value": [0, "NaN"]}]
            return [{"value": [0, "0.012"]}]
        if "lk_webhook_duration_seconds_bucket" in expr:
            return [{"value": [0, "0.045"]}]
        if "sum(increase(lk_status_requests_total" in expr:
            return [{"value": [0, "53000"]}]
        if "process_cpu_seconds_total" in expr:
            return [{"metric": {"app": "status-api", "pod": "status-api-aaaaa"}, "value": [0, "20"]}]
        return []

    # 시계 표시: 기기마다 시계가 조금씩 다르다
    SKEW = {"k6": 0.0, "lb": 1.5, "db": -0.7, "prom": 0.8}

    def marker(self, role):
        if role == "prom":
            # 실제 S2Ops.marker 의 Prometheus 처리를 그대로 거친다 (가짜 prom_instant 가 실제 응답 모양을 흉내 냄)
            return s2.S2Ops.marker(self, role)
        return {"pc_mid": self.clock.time(), "remote": self.clock.time() + self.SKEW[role], "rtt": 0.05}

    # 발송
    def prepare_sender(self):
        self.k6_ready = True

    def send_start_conc(self, run_id, n, rate, prefix, conc):
        self.log("send_start", run_id, n, rate, prefix)
        dur = n / rate
        acked = n - self.sc.get("bg_unacked", 0)
        self.sender_counts[run_id] = (n, acked, prefix)
        self.events[prefix] = [n, 0]
        start = self.clock.time()
        self.acked_files[run_id] = (start, rate, acked, prefix)
        return Proc(self.clock, dur)

    def k6_acked(self, run_id):
        start, rate, acked, prefix = self.acked_files[run_id]
        k = min(acked, int((self.clock.time() - start) * rate))
        return [f"pay_{prefix}_{i:06d}" for i in range(k)]

    def send_wait(self, h, run_id, out):
        h.communicate()
        n, acked, prefix = self.sender_counts[run_id]
        rows = [{"event_id": f"pay_{prefix}_{i:06d}", "game_id": "game-a", "user_id": f"user_{prefix}_{i % 50:05d}",
                 "item_id": "gem_pack_100", "qty": 1, "acked": i < acked, "attempts": 1} for i in range(n)]
        (Path(out) / "ledger.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        if self.sc.get("dead_after"):
            self.dead += 1                      # 배경 웹훅 중 1건이 dead 가 된 경우
        if not self.item_stopped:
            self.delivered += acked
        else:
            self.pending_after = getattr(self, "pending_after", 0) + acked
        return {"sent_events": n, "acked": acked, "latency_p95_ms": 80.0}

    def send_stop(self, handle, prefix):
        self.log("send_stop", prefix)

    # k6
    def k6_prepare(self, run_id, name, ids):
        self.log("k6_prepare", name, len(ids))

    def k6_start(self, run_id, tag, ids_name, rates, step_sec, hold_sec, prefix, max_vus=300):
        self.log("k6_start", tag, tuple(rates), step_sec, hold_sec, prefix)
        steps = s2.step_plan(rates, step_sec, hold_sec, prefix)
        total = steps[-1]["offset"] + steps[-1]["dur"]
        self.k6_t0 = getattr(self, "k6_t0", {})
        self.k6_t0[tag] = (self.clock.time() + 1.0, steps)
        hang = self.sc.get("k6_hang") and tag == "load"
        return Proc(self.clock, total + 6, rc=self.sc.get("k6_rc", 0), hang=hang)

    def k6_stop(self, run_id, tag, graceful=True):
        self.log("k6_stop", tag, graceful)
        if tag in getattr(self, "k6_t0", {}):
            t0, steps = self.k6_t0[tag]
            self.k6_stopped_at = getattr(self, "k6_stopped_at", {})
            self.k6_stopped_at[tag] = self.clock.time()
        return "정상 종료"

    def k6_fetch(self, run_id, tag, out):
        t0, steps = self.k6_t0[tag]
        res = []
        for s in steps:
            if self.sc.get("missing_step") and s["name"].startswith("st2"):
                continue
            dur = s["dur"]
            if tag == "drain":
                dur = self.k6_stopped_at["drain"] - t0
            reqs = int(s["rate"] * dur)
            dropped = int(reqs * self.sc.get("dropped_frac", 0.0))
            res.append({"name": s["name"], "reqs": reqs - dropped, "dropped": dropped,
                        "failed_rate": self.sc.get("failed_rate", 0.0), "p50": 8.0, "p95": 20.0, "p99": 45.0, "max": 300.0,
                        "cache_hit_rate": None, "bad": dict(self.sc.get("bad", {})) if s["name"].startswith("st3") else {}})
        return t0 - 1.0, {"steps": res, "setup": {"t0": t0, "ids": 4000}}

    # 샘플러
    def sampler_start(self, role, run_id, seconds):
        self.log("sampler_start", role)
        self.samp_t0 = getattr(self, "samp_t0", {})
        self.samp_t0[role] = self.clock.time()

    def sampler_stop(self, role, run_id):
        self.log("sampler_stop", role)
        self.samp_t1 = getattr(self, "samp_t1", {})
        self.samp_t1[role] = self.clock.time()

    def sampler_fetch(self, role, run_id):
        t0 = self.samp_t0[role] + self.SKEW[role]
        t1 = self.samp_t1[role] + self.SKEW[role]
        if self.sc.get("short_rows") == role:
            t1 = t0 + (t1 - t0) * 0.3
        busy = self.sc.get("k6_busy", 40.0) if role == "k6" else 30.0
        txt = cpu_text(t0, t1, busy, pg=(role == "db" and not self.sc.get("no_pg")))
        return txt

    # lb·DB 집계
    def lb_stats(self, windows):
        out = {}
        for w in windows:
            dur = w["end"] - w["start"]
            if self.sc.get("lb_missing") and w["name"].startswith("st1"):
                out[w["name"]] = {"status": {"count": 0}, "webhook": {"count": 0}}
                continue
            rate = float(w["name"].split("_")[-1]) if "_" in w["name"] else 0
            frac = self.sc.get("lb_frac", 1.0)
            out[w["name"]] = {"status": {"count": int(rate * dur * frac), "codes": {"200": int(rate * dur)}, "rt_p95": 0.02,
                                         "urt_p95": 0.015},
                              "webhook": {"count": int(10 * dur), "codes": {"202": int(10 * dur)}, "rt_p95": 0.05}}
        return out

    def delivery_stats(self, prefixes, windows):
        return {w["name"]: {"received": 500, "delivered": 500, "p50": 0.6, "p95": 1.2, "p99": 2.0, "max": 3.0} for w in windows}

    def prefix_progress(self, prefixes):
        if self.sc.get("progress_error"):
            raise fr.Abort("가짜: DB 조회 실패")
        total = sum(self.events[p][0] for p in prefixes)
        # 복구 뒤 초당 40건씩 지급된다고 가정
        since = self.clock.time() - getattr(self, "t_item_start", self.clock.time())
        deliv = min(total, int(max(0, since) * 40)) if not self.item_stopped else 0
        dead = self.sc.get("dead_new", 0) if deliv == total else 0
        return {"total": total, "delivered": deliv - dead, "dead": dead}

    def drain_span(self, prefixes):
        return {"delivered": 11800, "span_s": 290.0}

    def fault(self, cmd):
        self.log("fault", cmd)
        if self.sc.get("fault_error") == cmd:
            raise fr.Abort("가짜: 장애 명령 실패")
        if cmd == "item-stop":
            self.item_stopped = True
        elif cmd == "item-start":
            self.item_stopped = False
            self.t_item_start = self.clock.time()
            if self.sc.get("dead_new"):
                self.dead += self.sc["dead_new"]

    def reconcile_chunks(self, run_id, rows, out):
        chunks = s2.chunk_ledger(rows)
        res = []
        for i, c in enumerate(chunks, 1):
            rc = 1 if (self.sc.get("reconcile_fail") and i == 1) else 0
            res.append({"name": f"c{i}", "expect": len(c), "rc": rc})
        return res

    def calls_of(self, name):
        return [c for c in self.calls if c[0] == name]


def cfg_steps(**kw):
    d = dict(rates=[100.0, 300.0, 600.0, 1000.0], step_sec=60, hold_sec=120, bg_rate=10.0, label="before", max_vus=300,
             ids=[f"pay_old_{i:06d}" for i in range(4000)], ids_name="ids-s2.txt", redis_stop=None)
    d.update(kw)
    return types.SimpleNamespace(**d)


def cfg_outage(**kw):
    d = dict(phases=[(41.0, 110), (150.0, 10), (10.0, 480)], poll_ids=5400, poll_rate=1000.0, post_rate=10.0, post_sec=600,
             drain_limit=1200, label="before", max_vus=300, probe_ids=20)
    d.update(kw)
    return types.SimpleNamespace(**d)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.clock = FakeClock()
        self.clock.install()

    def tearDown(self):
        self.clock.uninstall()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_steps(self, sc=None, **kw):
        ops = FakeOps(self.clock, sc)
        rec = fr.Recorder(self.tmp / "r")
        cfg = cfg_steps(**kw)
        with contextlib.redirect_stdout(io.StringIO()):
            pre, problems = s2.precheck(ops, cfg.ids)
            self.assertEqual(problems, [])
            obs = s2.run_steps(ops, rec, cfg, "s2s-test", pre)
            valid = s2.report_steps(rec, obs, "s2s-test", "로컬")
        return ops, obs, valid

    def run_outage(self, sc=None, **kw):
        ops = FakeOps(self.clock, sc)
        rec = fr.Recorder(self.tmp / "o")
        cfg = cfg_outage(**kw)
        with contextlib.redirect_stdout(io.StringIO()):
            pre, problems = s2.precheck(ops, None)
            self.assertEqual(problems, [])
            obs = s2.run_outage(ops, rec, cfg, "s2o-test", pre)
            valid = s2.report_outage(rec, obs, cfg, "s2o-test", "로컬")
        return ops, obs, valid, cfg


class StepsTests(Base):
    def test_L1_normal(self):
        ops, obs, valid = self.run_steps()
        self.assertTrue(valid)
        rep = (self.tmp / "r" / "report.md").read_text(encoding="utf-8")
        self.assertIn("유효성 판정: 유효", rep)
        for f in (self.tmp / "r").iterdir():
            txt = f.read_text(encoding="utf-8")
            for ip in FAKE_IPS:
                self.assertNotIn(ip, txt, f.name)
        self.assertEqual(len(ops.calls_of("sampler_stop")), 3)
        self.assertEqual(ops.calls_of("k6_stop"), [])          # 정상 종료면 정리 동작 없음
        self.assertEqual(ops.calls_of("send_stop"), [])
        # 단계 4개, 각 단계 k6·lb·Prometheus 값이 표에 있음
        for name in ("st0_100", "st1_300", "st2_600", "st3_1000"):
            self.assertIn(f"| {name} |", rep)
        # 시계 차이 추정이 가짜 시계 차이와 맞음 (lb +1.5, db -0.7)
        self.assertAlmostEqual(obs["clocks"]["lb"]["minus_k6_s"], 1.5, places=2)
        self.assertAlmostEqual(obs["clocks"]["db"]["minus_k6_s"], -0.7, places=2)

    def assertInvalid(self, sc, word):
        ops, obs, valid = self.run_steps(sc)
        self.assertFalse(valid, sc)
        rep = (self.tmp / "r" / "report.md").read_text(encoding="utf-8")
        self.assertIn("무효", rep)
        self.assertIn(word, rep)

    def test_L2_k6_rc(self):
        self.assertInvalid({"k6_rc": 1}, "종료 코드 1")

    def test_L3_missing_step(self):
        self.assertInvalid({"missing_step": True}, "요약 없는 단계")

    def test_L4_short_rows(self):
        self.assertInvalid({"short_rows": "lb"}, "lb/st")

    def test_L5_no_pg(self):
        self.assertInvalid({"no_pg": True}, "DB 표본 0")

    def test_L6_lb_missing(self):
        self.assertInvalid({"lb_missing": True}, "st1_300")

    def test_L7_prom_missing(self):
        self.assertInvalid({"no_prom_p95": True}, "Prometheus 단계별 조회 p95 있음 | 실패")

    def test_L8_restart(self):
        self.assertInvalid({"restart": True}, "status-api")

    def test_L9_unacked(self):
        self.assertInvalid({"bg_unacked": 3}, "배경 웹훅 전부 접수 | 실패")

    def test_L10_reconcile(self):
        self.assertInvalid({"reconcile_fail": True}, "종료 코드 1")

    def test_L11_dead(self):
        self.assertInvalid({"dead_after": True}, "dead 0 → 1")

    def test_L12_flags(self):
        ops, obs, valid = self.run_steps({"dropped_frac": 0.02, "k6_busy": 90.0, "failed_rate": 0.05})
        self.assertTrue(valid)
        rep = (self.tmp / "r" / "report.md").read_text(encoding="utf-8")
        self.assertIn("목표 RPS 미달", rep)
        self.assertIn("발생기 포화 가능", rep)
        self.assertIn("실패 ", rep)
        self.assertIn("(5.00%)", rep)

    def test_L13_crosscheck(self):
        ops, obs, valid = self.run_steps({"lb_frac": 0.7})
        rep = (self.tmp / "r" / "report.md").read_text(encoding="utf-8")
        self.assertIn("교차 확인 경고", rep)

    def test_L14_cleanup(self):
        with self.assertRaises(fr.Abort):
            self.run_steps({"k6_hang": True})
        # run_steps 가 예외로 끝나 FakeOps 를 못 돌려받으므로 다시 만들어 확인
        ops = FakeOps(self.clock, {"k6_hang": True})
        rec = fr.Recorder(self.tmp / "r2")
        with contextlib.redirect_stdout(io.StringIO()):
            pre, _ = s2.precheck(ops, cfg_steps().ids)
            with self.assertRaises(fr.Abort):
                s2.run_steps(ops, rec, cfg_steps(), "s2s-x", pre)
        self.assertEqual([c[1] for c in ops.calls_of("k6_stop")], ["load"])
        self.assertEqual(len(ops.calls_of("send_stop")), 1)
        self.assertEqual(sorted(c[1] for c in ops.calls_of("sampler_stop")), ["db", "k6", "lb"])
        self.assertEqual(ops.calls_of("fault"), [])          # steps 는 장애 명령을 쓰지 않음


class OutageTests(Base):
    def test_L15_normal(self):
        ops, obs, valid, cfg = self.run_outage()
        self.assertTrue(valid)
        faults = [c[1] for c in ops.calls_of("fault")]
        self.assertEqual(faults, ["item-stop", "item-start"])
        names = [c[0] for c in ops.calls]
        self.assertLess(names.index("fault"), names.index("send_start"))     # 장애 먼저, 그다음 발송
        k6s = ops.calls_of("k6_start")
        self.assertEqual([c[1] for c in k6s], ["wait", "drain"])
        prep = [c for c in ops.calls_of("k6_prepare") if c[1] == "poll"]
        self.assertEqual(prep[0][2], 5400)                                  # 접수된 5,400건으로 조회
        self.assertLess(k6s[0][3], 600)                                     # 대기 구간은 복구 전에 끝남
        rep = (self.tmp / "o" / "report.md").read_text(encoding="utf-8")
        self.assertIn("dead 증가 없음", rep)
        self.assertIn("| peak |", rep)
        self.assertIn("| wait0_1000 |", rep)
        self.assertIn("| drain0_1000 |", rep)
        self.assertTrue(obs["drain"]["pc_observed_s"] and obs["drain"]["pc_observed_s"] < 600)

    def test_L16_cleanup_before_recovery(self):
        ops = FakeOps(self.clock, {"k6_rc": 0})
        ops.k6_fetch_orig = ops.k6_fetch
        rec = fr.Recorder(self.tmp / "o2")
        cfg = cfg_outage()

        def boom(*a, **k):
            raise fr.Abort("가짜: 대기 구간 k6 실패")
        orig_start = ops.k6_start

        def k6_start(run_id, tag, *a, **k):
            h = orig_start(run_id, tag, *a, **k)
            if tag == "wait":
                h.hang = True
            return h
        ops.k6_start = k6_start
        with contextlib.redirect_stdout(io.StringIO()):
            pre, _ = s2.precheck(ops, None)
            with self.assertRaises(fr.Abort):
                s2.run_outage(ops, rec, cfg, "s2o-x", pre)
        self.assertEqual([c[1] for c in ops.calls_of("fault")], ["item-stop", "item-start"])   # 자동 복구 1회
        self.assertIn("wait", [c[1] for c in ops.calls_of("k6_stop")])
        self.assertEqual(len(ops.calls_of("send_stop")), 3)
        self.assertEqual(len(ops.calls_of("sampler_stop")), 3)

    def test_L16b_cleanup_after_recovery(self):
        ops = FakeOps(self.clock, {"progress_error": True})
        rec = fr.Recorder(self.tmp / "o3")
        with contextlib.redirect_stdout(io.StringIO()):
            pre, _ = s2.precheck(ops, None)
            with self.assertRaises(fr.Abort):
                s2.run_outage(ops, rec, cfg_outage(), "s2o-y", pre)
        self.assertEqual([c[1] for c in ops.calls_of("fault")], ["item-stop", "item-start"])   # 두 번 하지 않음
        self.assertIn("drain", [c[1] for c in ops.calls_of("k6_stop")])

    def test_L17_dead(self):
        ops, obs, valid, cfg = self.run_outage({"dead_new": 7})
        self.assertTrue(valid)
        rep = (self.tmp / "o" / "report.md").read_text(encoding="utf-8")
        self.assertIn("| dead 증가 없음 (10분 장애를 재시도로 견딤) | 아니오 | 7건 |", rep)


class LbAlertTests(Base):
    def test_L21_alerts(self):
        """lb 연결 한도 경고가 늘면 보고서 맨 앞쪽에 주의, 단계 표시에 실패 건수·코드"""
        bad = {"0": 56, "500": 37}
        ops, obs, valid = self.run_steps({"lb_alerts": 90, "failed_rate": 0.002, "bad": bad})
        self.assertTrue(valid)                      # 시험 자체는 유효 (결과로 드러내는 것)
        self.assertEqual(obs["lb_alerts"], 90)
        rep = (self.tmp / "r" / "report.md").read_text(encoding="utf-8")
        self.assertIn("lb 연결 한도 경고(Nginx error.log", rep)
        self.assertIn("90줄", rep)
        self.assertIn("주의: 시험 중 lb 가 연결 한도에 닿음", rep)
        self.assertIn("연결 오류 56", rep)
        self.assertIn("500 37", rep)
        self.assertEqual(len(ops.calls_of("lb_alerts")), 2)

    def test_L21b_no_alerts(self):
        ops, obs, valid = self.run_steps()
        rep = (self.tmp / "r" / "report.md").read_text(encoding="utf-8")
        self.assertIn("시험 전후 줄 수 차이, 자르지 않은 전체 시간): 0줄", rep)
        self.assertNotIn("주의: 시험 중 lb", rep)
        self.assertNotIn("실패 ", rep.split("## 단계별 결과")[1].split("## 조회 폭주")[0].replace("실패율", ""))

    def test_L21c_rotated(self):
        ops, obs, valid = self.run_steps({"lb_alerts_base": 50, "lb_alerts_after": 3})
        self.assertIsNone(obs["lb_alerts"])
        rep = (self.tmp / "r" / "report.md").read_text(encoding="utf-8")
        self.assertIn("판정 불가(로그 교체)", rep)


class CacheRunTests(Base):
    def test_L19_redis_stop(self):
        ops, obs, valid = self.run_steps(rates=[1000.0, 1000.0, 1000.0], step_sec=60, hold_sec=0, redis_stop=(60, 60))
        self.assertTrue(valid)
        self.assertEqual([c[1] for c in ops.calls_of("redis")], ["stop", "start"])
        rep = (self.tmp / "r" / "report.md").read_text(encoding="utf-8")
        self.assertIn("Redis 정지 확인", rep)
        self.assertIn("Redis 정지 시험 60초부터 60초", rep)

    def test_L19c_timeline_order(self):
        """k6 시작 표시가 Redis 정지보다 먼저 (12/10 실행에서는 재시작 뒤에 찍혔다)"""
        self.run_steps(rates=[1000.0, 1000.0, 1000.0], step_sec=60, hold_sec=0, redis_stop=(60, 60))
        tl = (self.tmp / "r" / "timeline.tsv").read_text(encoding="utf-8")
        self.assertLess(tl.index("k6 시작"), tl.index("Redis 정지 확인"))

    def test_L19b_redis_restart_on_error(self):
        ops = FakeOps(self.clock, {"redis_fail": "start"})
        rec = fr.Recorder(self.tmp / "r3")
        cfg = cfg_steps(rates=[1000.0, 1000.0, 1000.0], step_sec=60, hold_sec=0, redis_stop=(60, 60))
        with contextlib.redirect_stdout(io.StringIO()):
            pre, _ = s2.precheck(ops, cfg.ids)
            with self.assertRaises(fr.Abort):
                s2.run_steps(ops, rec, cfg, "s2s-z", pre)
        self.assertEqual([c[1] for c in ops.calls_of("redis")], ["stop", "start", "start"])   # 정리에서 한 번 더 켜 봄
        self.assertIn("load", [c[1] for c in ops.calls_of("k6_stop")])

    def test_L20_reflect(self):
        ops, obs, valid, cfg = self.run_outage()
        rep = (self.tmp / "o" / "report.md").read_text(encoding="utf-8")
        self.assertIn("사용자 관점 반영 지연", rep)
        self.assertIn("표본 20건", rep)
        self.assertEqual(ops.calls_of("probe_start")[0][1], 20)

    def test_L20b_reflect_fail(self):
        ops, obs, valid, cfg = self.run_outage({"probe_fail": True})
        self.assertTrue(valid)
        rep = (self.tmp / "o" / "report.md").read_text(encoding="utf-8")
        self.assertIn("반영 지연 측정 실패", rep)


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.ids = self.tmp / "ids.txt"
        self.ids.write_text("\n".join(f"pay_old_{i:06d}" for i in range(4000)) + "\n", encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_L18_plan(self):
        clock = FakeClock()
        ops = FakeOps(clock)
        out = self.tmp / "res"
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            rc = s2.main(["steps", "--label", "before", "--ids-file", str(self.ids), "--out", str(out)], ops=ops)
        self.assertEqual(rc, 0)
        self.assertFalse(out.exists())
        self.assertEqual(ops.calls_of("k6_start"), [])
        self.assertEqual(ops.calls_of("send_start"), [])
        self.assertIn("plan 만", buf.getvalue())
        ops2 = FakeOps(clock, {"no_k6": True, "ids_not_delivered": True})
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            rc = s2.main(["steps", "--label", "before", "--ids-file", str(self.ids), "--out", str(out)], ops=ops2)
        self.assertEqual(rc, 1)
        self.assertIn("k6 가 없음", buf.getvalue())
        self.assertIn("지급 완료 3997개", buf.getvalue())
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            rc = s2.main(["steps", "--label", "before", "--ids-file", str(self.ids), "--out", str(out), "--apply"], ops=ops2)
        self.assertEqual(rc, 2)
        self.assertIn("사전 확인 실패", err.getvalue())
        self.assertFalse(out.exists())
        self.assertEqual(ops2.calls_of("k6_start"), [])

    def test_L18b_bad_args(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            s2.main(["steps", "--label", "Before!", "--ids-file", str(self.ids)], ops=FakeOps(FakeClock()))
        with self.assertRaises(SystemExit):
            s2.main(["steps", "--label", "x1", "--rates", "100,5000", "--ids-file", str(self.ids)], ops=FakeOps(FakeClock()))


class UnitTests(unittest.TestCase):
    def test_U1_step_names_match_k6(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node 없음 (Mac 에 없으면 건너뜀, Claude 작업 공간에서 확인)")
        tmp = Path(tempfile.mkdtemp())
        try:
            mod = tmp / "node_modules" / "k6"
            mod.mkdir(parents=True)
            (mod / "package.json").write_text(json.dumps({"name": "k6", "type": "module", "exports": {
                "./http": "./http.js", "./execution": "./execution.js", "./data": "./data.js", "./metrics": "./metrics.js"}}))
            (mod / "http.js").write_text("export default { get: (u, p) => { globalThis.__GOT.push([u, p.tags.name]); "
                                         "return { status: globalThis.__STATUS, headers: globalThis.__HDR }; } };\n")
            (mod / "execution.js").write_text("export default { get scenario() { return { iterationInTest: globalThis.__IT }; } };\n")
            (mod / "data.js").write_text("export class SharedArray { constructor(n, f) { return f(); } }\n")
            (mod / "metrics.js").write_text("export class Counter { constructor(n){this.n=n;} add(v,t){ globalThis.__M.push([this.n,v,t]); } }\n"
                                            "export class Rate { constructor(n){this.n=n;} add(v,t){ globalThis.__M.push([this.n,v,t]); } }\n")
            shutil.copy(ROOT / "tests/load/status_load.js", tmp / "status_load.mjs")
            (tmp / "ids.txt").write_text("a1\na2\na3\n")
            (tmp / "run.mjs").write_text(
                "globalThis.__ENV = {BASE: 'https://lb', IDS_FILE: 'ids.txt', RATES: '100,300', STEP_SEC: '60', HOLD_SEC: '120', "
                "SUMMARY: 'out.json'};\n"
                "import fs from 'fs';\n"
                "globalThis.open = (p) => fs.readFileSync(p, 'utf8');\n"
                "globalThis.__GOT = []; globalThis.__M = []; globalThis.__IT = 4; globalThis.__STATUS = 503; globalThis.__HDR = {'X-Lk-Cache': 'hit'};\n"
                "const m = await import('./status_load.mjs');\n"
                "m.poll();\n"
                "const sc = m.options.scenarios;\n"
                "const names = Object.keys(sc).map(k => [k, sc[k].startTime, sc[k].duration, sc[k].rate]);\n"
                "const data = {metrics: {'http_reqs{step:st0_100}': {values: {count: 5990}}, "
                "'http_req_duration{step:st0_100}': {values: {'p(95)': 12.5, med: 4, 'p(99)': 30, max: 99}}, "
                "'lk_bad_status{step:st0_100,code:500}': {values: {count: 37}}, 'lk_bad_status{step:st0_100,code:0}': {values: {count: 0}}, "
                "'lk_bad_status{step:st1_300,code:502}': {values: {count: 4}}}, setup_data: {t0: 1}};\n"
                "const s = m.handleSummary(data);\n"
                "console.log(JSON.stringify({names, got: globalThis.__GOT, metrics: globalThis.__M, "
                "th: Object.keys(m.options.thresholds).length, summary: JSON.parse(s['out.json']).steps}));\n")
            r = subprocess.run([node, "run.mjs"], cwd=tmp, capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            d = json.loads(r.stdout.strip().splitlines()[-1])
            py = s2.step_plan([100, 300], 60, 120)
            self.assertEqual([n[0] for n in d["names"]], [s["name"] for s in py])
            self.assertEqual([n[1] for n in d["names"]], [f"{s['offset']:g}s" for s in py])
            self.assertEqual([n[2] for n in d["names"]], [f"{s['dur']:g}s" for s in py])
            self.assertEqual(d["got"], [["https://lb/status/a2", "status"]])          # 4 % 3 = 1 → 두 번째 ID
            self.assertIn(["lk_bad_status", 1, {"code": "503"}], d["metrics"])
            self.assertIn(["lk_cache_hit", True, None], [[x[0], x[1], x[2] if len(x) > 2 else None] for x in d["metrics"]])
            self.assertEqual(d["summary"][0]["reqs"], 5990)
            self.assertEqual(d["summary"][0]["p95"], 12.5)
            self.assertEqual(d["summary"][0]["bad"], {"500": 37, "0": 0})               # 다른 단계 코드가 섞이지 않음
            self.assertEqual(d["summary"][1]["bad"], {"502": 4})
            self.assertEqual(d["summary"][1]["reqs"], None)                            # 없는 값은 None (0 으로 꾸미지 않음)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_U2_clock(self):
        a = [{"pc_mid": 100.0, "remote": 100.0, "rtt": 0.1}, {"pc_mid": 200.0, "remote": 200.0, "rtt": 0.1}]
        b = [{"pc_mid": 100.05, "remote": 102.05, "rtt": 0.3}, {"pc_mid": 200.0, "remote": 202.0, "rtt": 0.1}]
        off, err = s2.clock_offset(a, b)
        self.assertAlmostEqual(off, 2.0)
        self.assertAlmostEqual(err, 0.2)
        w = s2.windows_on(s2.step_plan([100], 60, 0), 1000.0, 2.0)
        self.assertEqual((w[0]["start"], w[0]["end"]), (1000.0 + 2 + 5, 1000.0 + 2 + 60 - 2))
        with self.assertRaises(fr.Abort):
            s2.clock_offset([], [])

    def test_U3_cpu(self):
        txt = cpu_text(0.0, 20.0, 50.0, pg=True)
        rows = s2.parse_cpu(txt)
        st = s2.cpu_stats(rows, {"start": 5.0, "end": 15.0})
        self.assertEqual(st["rows"], 10)
        self.assertEqual(st["busy_avg"], 50.0)
        self.assertEqual(st["pg_samples"], 2)
        self.assertAlmostEqual(st["db_tps"], 100.0)     # 5초에 500건
        st2 = s2.cpu_stats(rows, {"start": 100.0, "end": 110.0})
        self.assertEqual(st2["rows"], 0)
        self.assertIsNone(st2["busy_avg"])

    def test_U4_chunks(self):
        rows = [{"event_id": f"e{i}", "user_id": f"u{i % 997}"} for i in range(7000)]
        chunks = s2.chunk_ledger(rows, 3000)
        self.assertEqual(sum(len(c) for c in chunks), 7000)
        self.assertTrue(all(len(c) <= 3000 for c in chunks))
        owner = {}
        for i, c in enumerate(chunks):
            for r in c:
                self.assertEqual(owner.setdefault(r["user_id"], i), i)

    def test_U5_lb(self):
        lines = [
            '10.0.0.10 [2026-12-10T01:00:01+00:00] "GET /status/pay_a HTTP/1.1" 200 rt=0.010 up=10.9.9.1:30081 ust=200 urt=0.008 rid=a\n',
            '10.0.0.10 [2026-12-10T01:00:02+00:00] "GET /status/pay_b HTTP/1.1" 200 rt=0.030 up=10.9.9.2:30081 ust=200 urt=0.020 rid=b\n',
            '10.0.0.10 [2026-12-10T01:00:03+00:00] "GET /status/pay_c HTTP/1.1" 503 rt=2.100 up=10.9.9.1:30081, 10.9.9.3:30081 ust=502, 503 urt=2.000, 0.100 rid=c\n',
            '10.0.0.10 [2026-12-10T01:00:04+00:00] "GET /status/summary HTTP/1.1" 200 rt=0.010 up=10.9.9.1:30081 ust=200 urt=0.008 rid=d\n',
            '10.0.0.10 [2026-12-10T01:00:05+00:00] "POST /webhooks HTTP/1.1" 202 rt=0.050 up=10.9.9.2:30080 ust=202 urt=0.040 rid=e\n',
            '10.0.0.10 [2026-12-10T01:00:20+00:00] "GET /status/pay_d HTTP/1.1" 200 rt=0.010 up=10.9.9.1:30081 ust=200 urt=0.008 rid=f\n',
            'garbage line\n',
        ]
        from datetime import datetime
        t = datetime.fromisoformat("2026-12-10T01:00:00+00:00").timestamp()
        out = lbs.collect(lines, [{"name": "w1", "start": t, "end": t + 10}, {"name": "w2", "start": t + 10, "end": t + 30}])
        st = out["w1"]["status"]
        self.assertEqual(st["count"], 3)
        self.assertEqual(st["codes"], {"200": 2, "503": 1})
        self.assertEqual(st["retried"], 1)
        self.assertEqual(st["rt_p95"], 2.1)
        self.assertEqual(st["urt_p95"], 0.1)              # 재전송이면 마지막 시도 값
        self.assertEqual(out["w1"]["webhook"]["count"], 1)
        self.assertEqual(out["w2"]["status"]["count"], 1)
        self.assertNotIn("10.9.9", json.dumps(out))

    def test_U6_pct(self):
        self.assertIsNone(s2.pct([], 0.95))
        self.assertEqual(s2.pct(list(range(1, 101)), 0.95), 95)
        self.assertEqual(s2.pct([5], 0.95), 5)
        self.assertEqual(lbs.pct(list(range(1, 21)), 0.95), 19)

    def test_U7_psql_ids(self):
        initdb = shutil.which("initdb") or next(iter(sorted(Path("/usr/lib/postgresql").glob("*/bin/initdb"))), None) \
            if Path("/usr/lib/postgresql").exists() else shutil.which("initdb")
        if not initdb or os.geteuid() == 0 and not shutil.which("runuser"):
            self.skipTest("PostgreSQL 없음")
        bindir = Path(initdb).parent
        tmp = Path(tempfile.mkdtemp())
        user = []
        if os.geteuid() == 0:
            subprocess.run(["chown", "nobody", str(tmp)], check=True)
            user = ["runuser", "-u", "nobody", "--"]
        data, sock = tmp / "d", tmp
        try:
            subprocess.run(user + [str(bindir / "initdb"), "-D", str(data), "-A", "trust", "-U", "postgres"], check=True,
                           capture_output=True)
            subprocess.run(user + [str(bindir / "pg_ctl"), "-D", str(data), "-o", f"-k {sock} -c listen_addresses=''",
                                   "-l", str(tmp / "log"), "-w", "start"], check=True, capture_output=True)
            env = {**os.environ, "PGHOST": str(sock), "PGUSER": "postgres"}
            psql = str(bindir / "psql")
            subprocess.run(user + [psql, "-X", "-q", "-c", "CREATE DATABASE lootkeeper"], check=True, env=env, capture_output=True)
            subprocess.run(user + [psql, "-X", "-q", "-d", "lootkeeper", "-c",
                                   "CREATE TABLE events(event_id text primary key, status text); "
                                   "INSERT INTO events VALUES ('a','delivered'),('b','delivered'),('c','pending')"],
                           check=True, env=env, capture_output=True)
            # 진행기가 ssh 로 보내는 것과 같은 모양의 명령줄을 bash 로 실행
            ops = s2.S2Ops.__new__(s2.S2Ops)
            captured = {}

            def fake_ssh(host, cmd, stdin=None, timeout=120):
                cmd = cmd.replace("sudo -u postgres psql", " ".join(user) + " " + psql)
                r = subprocess.run(["bash", "-c", cmd], input=stdin, capture_output=True, text=True, env=env, timeout=60)
                captured["rc"] = r.returncode
                if r.returncode != 0:
                    raise fr.Abort(r.stderr)
                return r.stdout
            ops._ssh = fake_ssh
            ops.primary_ip = "x"
            ops.host = lambda role: "x"
            res = ops.ids_status(["a", "b", "c", "zz"])
            self.assertEqual(res, {"delivered": 2, "pending": 1, "missing": 1})
            self.assertEqual(ops.prefix_progress.__name__, "prefix_progress")
        finally:
            subprocess.run(user + [str(bindir / "pg_ctl"), "-D", str(data), "-m", "immediate", "stop"], capture_output=True)
            shutil.rmtree(tmp, ignore_errors=True)

    def test_U8_sampler(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            out = tmp / "c.tsv"
            r = subprocess.run([sys.executable, str(ROOT / "tests/load/cpu_sampler.py"), "--run", "u8", "--seconds", "3",
                                "--out", str(out)], capture_output=True, text=True, timeout=30)
            if r.returncode != 0 and "/proc/stat" in r.stderr:
                self.skipTest("/proc/stat 없음 (Mac) — 샘플러는 Linux VM 전용")
            self.assertEqual(r.returncode, 0, r.stderr)
            rows = s2.parse_cpu(out.read_text())
            self.assertGreaterEqual(len(rows), 2)
            # 띄운 셸 안에서 pgrep 하면: 샘플러가 바로 실패해도(없는 파일 실행) 셸 자신의 명령줄이 걸려 '실행 중'으로 보인다
            if shutil.which("pgrep"):
                bad = subprocess.run(["bash", "-c", "nohup python3 /nonexistent/cpu_sampler.py --run zz9 --seconds 5 >/dev/null 2>&1 & "
                                      "sleep 1; pgrep -f 'cpu_sampler[.]py --run zz9 ' >/dev/null"], timeout=30)
                self.assertEqual(bad.returncode, 0)                    # 잘못 통과 재현
                sep = subprocess.run(["bash", "-c", "pgrep -f 'cpu_sampler[.]py --run zz9 ' >/dev/null"], timeout=30)
                self.assertEqual(sep.returncode, 1)                    # 따로 확인하면 없음으로 보임 (진행기가 쓰는 방식)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_U9_k6_fetch_masks_ip(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            ops = s2.S2Ops.__new__(s2.S2Ops)
            ops.lb, ops.k6 = "10.9.9.57", "10.9.9.59"
            ops.host = lambda role: "ubuntu@10.9.9.59"
            outs = {"launch": "1800000000.5\n", "out": "GET https://10.9.9.57/status/x 에러\n"
                                                        "read tcp 10.9.9.59:40168->10.9.9.57:443: reset, 노드 10.9.9.35\n"}
            ops._ssh = lambda h, cmd, stdin=None, timeout=120: outs["launch"] if cmd.endswith(".launch") else outs["out"]
            summ = json.dumps({"steps": [], "setup": {"t0": 1.0}, "raw": {"note": "https://10.9.9.57/status/y"}})
            orig = s2.subprocess.run
            s2.subprocess.run = lambda *a, **k: types.SimpleNamespace(returncode=0, stdout=summ, stderr="")
            try:
                launch, got = ops.k6_fetch("r", "load", tmp)
            finally:
                s2.subprocess.run = orig
            self.assertEqual(launch, 1800000000.5)
            for f in tmp.iterdir():
                txt = f.read_text()
                for ip in ("10.9.9.57", "10.9.9.59", "10.9.9.35"):
                    self.assertNotIn(ip, txt, f.name)                    # lb 뿐 아니라 k6 VM·그 밖의 IP 도 가림
            self.assertNotIn("raw", got)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
