"""워커 1대 장애 진행기(tests/cloud/faultrun.py node) 시험 — 가짜 연결부, 클러스터·DB 없이 (Mac 에서도 실행 가능)

실제 노드를 재부팅하지 않는다. 진행 순서·정리 동작·판정이 "잘못 통과"하지 않는지만 본다.
실제 동작(재부팅, NotReady 감지 시간, lb 우회)은 클라우드 실행에서만 확인된다.

| 시험 | 확인할 결과 |
|---|---|
| N1 정상 | 9개 확인 통과, 결과 파일(obs.json·report.md·nodes.tsv)에 대상 워커 IP 가 없음 |
| N2 재부팅 명령은 성공했지만 실제로는 안 일어남 | boot_id 가 그대로라 제한 시간에 중단, 발송은 정리됨 (잘못 통과하지 않음) |
| N3 노드가 돌아오지 않음 | 제한 시간에 중단, 발송 정리, "이럴 때만" 안내 |
| N4 사전 확인 | 컨트롤 노드·없는 노드·대상 노드에 앱 없음·대기 남음·NotReady 노드·앱 1/2·boot_id 못 읽음 → 거부 |
| N5 장애 중 지급 멈춤 | "남은 Pod 로 지급 계속" 실패. 노드가 돌아온 뒤의 지급은 장애 중으로 세지 않음(N5b) |
| N6 대상 노드 Pod 가 재시작되지 않음 | 복귀로 보지 않아 제한 시간에 중단 (통과 아님) |
| N7 장애 중 상태 조회 실패 | 세고 계속 진행, 통과 가능 |
| N8 대조 불일치 | 실패 |
| N9 lb 접근 기록 해석 | 대상 노드 시도·실패·재전송 수, 결과에 IP 없음 |
| N10 hostname 이 다른 노드 | 재부팅 예약 거부 → 중단, 발송 정리, 장애 시각 없음 |
| N11 plan | --apply 없으면 결과 폴더를 만들지 않고 재부팅하지 않음 |
| N12 낡은 상태 | 새 boot_id 를 읽어도 Kubernetes 가 재부팅 전 상태를 보여 주는 동안은 복귀로 기록하지 않음 (첫 클라우드 실행의 결함) |
| N13 boot_id 확인이 느림 | 2초 조회가 멈추지 않음 (첫 클라우드 실행에서 29초 끊김) |

실행: python3 tests/local/test_faultrun_node.py
"""
import contextlib
import io
import json
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "cloud"))
import faultrun as fr  # noqa: E402

NODE = "lk-x-node-aaa"
OTHER = ["lk-x-node-bbb", "lk-x-node-ccc"]
IP = "10.9.9.2"
DOWN_END = 6  # 가짜 노드가 재부팅 예약 뒤 cluster_view 1~5번째 조회 동안 내려가 있음
APPS = [a for a, _ in fr.NODE_APPS]
LB_LINES = "\n".join([
    f'10.0.0.5 [2026-12-08T11:00:01+00:00] "POST /webhooks HTTP/1.1" 200 rt=0.010 up={IP}:30080 ust=200 urt=0.010 rid=a',
    f'10.0.0.5 [2026-12-08T11:00:03+00:00] "POST /webhooks HTTP/1.1" 200 rt=2.010 up={IP}:30080, 10.9.9.3:30080 ust=502, 200 urt=2.000, 0.010 rid=b',
    f'10.0.0.5 [2026-12-08T11:00:09+00:00] "POST /webhooks HTTP/1.1" 502 rt=6.010 up={IP}:30080, 10.9.9.3:30080, 10.9.9.4:30080 ust=504, 502, 502 urt=2.0, 2.0, 2.0 rid=c',
    '10.0.0.5 [2026-12-08T11:00:10+00:00] "GET /status/summary HTTP/1.1" 200 rt=0.010 up=10.9.9.3:30081 ust=200 urt=0.010 rid=d',
    '10.0.0.5 [2026-12-08T11:00:11+00:00] "POST /webhooks HTTP/1.1" 200 rt=0.010 up=10.9.9.3:30080 ust=200 urt=0.010 rid=e',
])


class Handle:
    def __init__(self, ops):
        self.ops, self.returncode = ops, None

    def poll(self):
        if self.ops.acked >= self.ops.n and self.ops.views >= self.ops.sc.get("send_end_view", 3):
            self.returncode = 0
        return self.returncode


class FakeOps:
    via = "가짜 연결부"

    def __init__(self, n=20, **sc):
        self.n, self.sc = n, sc
        self.base = 1000
        self.delivered = 0
        self.acked = 0
        self.sending = False
        self.rebooted = False
        self.views = 0          # 재부팅 예약 뒤 cluster_view 호출 수
        self.boot = "11111111-1111-1111-1111-111111111111"
        self.stopped = False
        self.reboot_calls = 0
        self.q_after = 0
        self.t_recovered = None

    # 대기열: 발송 중이면 접수·지급이 늘어난다. 장애 구간 지급 멈춤(stall)은 선택
    def queue(self):
        if self.rebooted and self.sc.get("queue_fail") and 1 <= self.q_after <= 2:
            self.q_after += 1
            raise fr.Abort("lb 경유 조회 실패: /status/summary → HTTP 502")
        if self.rebooted:
            self.q_after += 1
        if self.sending:
            self.acked = min(self.n, self.acked + 3)
            in_fault = self.rebooted and not self.recovered()
            if not (in_fault and self.sc.get("stall")):
                self.delivered = min(self.acked, self.delivered + 2)
        w = self.acked - self.delivered
        return {"counts": {"pending": w, "in_flight": 0, "delivered": self.base + self.delivered,
                           "dead": 0}, "oldest_waiting_seconds": 0.0}

    def recovered(self):
        return self.rebooted and self.views >= DOWN_END and not self.sc.get("never") and not self.sc.get("no_reboot")

    def retry_total(self):
        return 5.0 + (3 if self.rebooted else 0)

    def sender_running(self):
        return self.sc.get("sender_running", False)

    def control_nodes(self):
        return {"lk-x-control-1"}

    def cluster_view(self):
        if self.rebooted:
            self.views += 1
        nodes = {"lk-x-control-1": "True", OTHER[0]: "True", OTHER[1]: "True", NODE: "True"}
        nodes.update(self.sc.get("extra_nodes", {}))
        stale = self.sc.get("stale", 0)
        down = self.rebooted and not self.sc.get("no_reboot") and (self.sc.get("never") or stale < self.views < DOWN_END)
        if self.recovered() and self.t_recovered is None:
            self.t_recovered = time.time()
        if down:
            nodes[NODE] = "Unknown"
        restart = 1 if self.recovered() and not self.sc.get("no_restart") else 0
        pods = []
        for i, app in enumerate(APPS):
            target_has = app not in self.sc.get("missing_on_node", [])
            pods.append({"app": app, "node": NODE if target_has else OTHER[1], "ready": not down and
                         not (app in self.sc.get("half_ready", [])), "restarts": restart, "name": f"{app}-t"})
            pods.append({"app": app, "node": OTHER[i % 2], "ready": True, "restarts": 0, "name": f"{app}-o"})
        return {"nodes": nodes, "pods": pods}

    def node_ip(self, node):
        return IP

    def boot_id(self, ip):
        if self.sc.get("no_boot"):
            return None
        if self.rebooted and not self.sc.get("no_reboot") and not self.sc.get("never") and self.views >= DOWN_END:
            return "22222222-2222-2222-2222-222222222222"
        if self.rebooted and self.sc.get("stale") and not self.sc.get("no_reboot") and not self.sc.get("never"):
            return "22222222-2222-2222-2222-222222222222"  # 노드는 이미 다시 켜졌지만 Kubernetes 는 아직 낡은 상태
        if self.rebooted and 1 <= self.views < DOWN_END and not self.sc.get("no_reboot"):
            return None
        return self.boot

    def node_reboot(self, ip, node):
        self.reboot_calls += 1
        if self.sc.get("wrong_host"):
            raise fr.Abort("재부팅 예약 실패 (종료 코드 9): hostname 이 대상 노드 이름과 다름")
        self.rebooted = True
        return "Running timer as unit: lk-fault-reboot.timer"

    def prepare_sender(self):
        pass

    def lb_log_mark(self):
        return 0

    def lb_log_since(self, mark):
        return LB_LINES

    def send_start(self, run_id, n, rate, prefix):
        self.sending = True
        return Handle(self)

    def send_stop(self, handle, prefix):
        self.stopped = True

    def send_wait(self, handle, run_id, out):
        rows = [{"event_id": f"e{i}", "acked": True, "attempts": 2 if i < 3 else 1} for i in range(self.n)]
        (Path(out) / "ledger.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        return {"sent_events": self.n, "acked": self.n}

    def reconcile(self, run_id, ledger_path, expect):
        if self.sc.get("mismatch"):
            return 1, {"ok": False, "expectation": {"ok": True, "counts": {}}, "acked_but_not_granted": ["e1"]}
        return 0, {"ok": True, "expectation": {"ok": True, "counts": {"delivered": expect}}}


class NodeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="node-test-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_node(self, ops, ready_limit=5.0):
        rec = fr.Recorder(self.tmp / "run")
        with contextlib.redirect_stdout(io.StringIO()):
            obs = fr.run_node(ops, rec, NODE, ops.n, 10.0, 0.0, ready_limit, 5.0, "wn-test", interval=0.0,
                              boot_every=0.001)
        return rec, obs

    def check_names(self, checks):
        return {c[0]: c[1] for c in checks}

    def test_n1_normal(self):
        ops = FakeOps()
        rec, obs = self.run_node(ops)
        ok, checks = fr.judge_node(obs)
        self.assertTrue(ok, [c for c in checks if not c[1]])
        self.assertEqual(len(checks), 9)
        rec.save("obs.json", obs)
        with contextlib.redirect_stdout(io.StringIO()):
            fr.write_report(rec, obs, ok, checks, "t", "s")
        for f in ("obs.json", "report.md", "nodes.tsv", "timeline.tsv"):
            self.assertNotIn(IP, (rec.out / f).read_text(encoding="utf-8"), f)
        self.assertIn("Unknown", (rec.out / "nodes.tsv").read_text(encoding="utf-8"))
        self.assertIn("재배치는 이 시험으로 확인하지 않음", (rec.out / "report.md").read_text(encoding="utf-8"))
        self.assertEqual(obs["ledger_stats"]["retried_events"], 3)

    def test_n2_reboot_did_not_happen(self):
        ops = FakeOps(no_reboot=True)
        with self.assertRaises(fr.Abort) as cm:
            self.run_node(ops, ready_limit=0.3)
        self.assertIn("돌아오지 않음", str(cm.exception))
        self.assertTrue(ops.stopped)

    def test_n3_never_recovers(self):
        ops = FakeOps(never=True)
        buf = io.StringIO()
        rec = fr.Recorder(self.tmp / "run")
        with contextlib.redirect_stdout(buf), self.assertRaises(fr.Abort):
            fr.run_node(ops, rec, NODE, ops.n, 10.0, 0.0, 0.3, 5.0, "wn-test", interval=0.0, boot_every=0.001)
        self.assertTrue(ops.stopped)
        self.assertIn("이럴 때만", buf.getvalue())

    def test_n4_precheck(self):
        cases = [
            ({}, "lk-x-control-1", "컨트롤 노드"),
            ({}, "lk-x-node-zzz", "클러스터에 없음"),
            ({"missing_on_node": ["item-server"]}, NODE, "item-server Pod 가 없음"),
            ({"extra_nodes": {"lk-x-node-ddd": "False"}}, NODE, "Ready 가 아닌 노드"),
            ({"half_ready": ["dispatcher"]}, NODE, "dispatcher Ready 1/2"),
            ({"no_boot": True}, NODE, "boot_id 를 읽지 못함"),
            ({"sender_running": True}, NODE, "발송이 아직 실행 중"),
        ]
        for sc, node, want in cases:
            ops = FakeOps(**sc)
            pre, problems = fr.node_precheck(ops, node)
            self.assertTrue(any(want in p for p in problems), (sc, node, problems))
            self.assertEqual(ops.reboot_calls, 0)
        ops = FakeOps()
        ops.delivered, ops.acked = 0, 5
        pre, problems = fr.node_precheck(ops, NODE)
        self.assertTrue(any("대기 중 이벤트" in p for p in problems), problems)
        with self.assertRaises(fr.Abort):
            fr.node_precheck(FakeOps(), "bad name; reboot")

    def test_n5_stall_fails(self):
        ops = FakeOps(stall=True, n=40)
        rec, obs = self.run_node(ops)
        ok, checks = fr.judge_node(obs)
        self.assertFalse(ok)
        self.assertFalse(self.check_names(checks)["장애 중에도 남은 Pod 로 지급 계속 (나빠진 상태로 보인 구간 안에서 지급 완료 증가 ≥ 1)"])

    def test_n5b_recovered_poll_not_counted(self):
        """노드가 돌아온 뒤(복귀 확인 직전)의 지급만 있으면 장애 중 지급으로 세지 않는다 (처음 판이 이것을 잘못 통과시킴)"""
        ops = FakeOps(stall=True, n=40)
        rec, obs = self.run_node(ops)
        self.assertEqual(obs["delivered_during_fault"], 0)
        self.assertGreater(obs["q_end"]["counts"]["delivered"], obs["q_fault"]["counts"]["delivered"])

    def test_n6_no_restart_not_recovered(self):
        """대상 노드 Pod 가 재시작되지 않으면 복귀로 보지 않는다 → 제한 시간에 중단 (통과하지 않음)"""
        ops = FakeOps(no_restart=True)
        with self.assertRaises(fr.Abort):
            self.run_node(ops, ready_limit=0.3)
        self.assertTrue(ops.stopped)
        same = [{"app": a, "name": a + "-t", "restarts": 0} for a in APPS]
        self.assertEqual(fr.restarted_apps(same, same), [])

    def test_n12_stale_view_not_recovery(self):
        """새 boot_id 를 읽었어도 Kubernetes 가 아직 재부팅 전 상태(2/2, 재시작 0)를 보여 주면 복귀로 기록하지 않는다
        (클라우드 첫 실행 wn-1208-203630 에서 이 결함으로 복귀 시각을 약 53초 일찍 기록함)"""
        ops = FakeOps(stale=2)
        rec, obs = self.run_node(ops)
        self.assertIsNotNone(obs["t_boot"])
        self.assertIsNotNone(ops.t_recovered)
        self.assertGreaterEqual(obs["t_full"], ops.t_recovered)
        self.assertGreaterEqual(obs["t_full"], obs["t_degraded_first"])

    def test_n13_boot_check_does_not_block_polling(self):
        """boot_id 확인이 오래 걸려도 2초 조회는 계속된다 (첫 클라우드 실행에서 29초 끊김)"""
        ops = FakeOps()
        orig = ops.boot_id
        polls = []

        def slow(ip):
            if ops.rebooted:
                polls.append(ops.views)
                time.sleep(0.3)
            return orig(ip)
        ops.boot_id = slow
        rec, obs = self.run_node(ops)
        rows = (rec.out / "nodes.tsv").read_text(encoding="utf-8").splitlines()[1:]
        self.assertGreaterEqual(len(rows), DOWN_END)

    def test_n7_status_failures_counted(self):
        ops = FakeOps(queue_fail=True)
        rec, obs = self.run_node(ops)
        self.assertGreaterEqual(obs["status_query_failures"], 1)
        ok, checks = fr.judge_node(obs)
        self.assertTrue(ok, [c for c in checks if not c[1]])

    def test_n8_reconcile_mismatch_fails(self):
        ops = FakeOps(mismatch=True)
        rec, obs = self.run_node(ops)
        ok, checks = fr.judge_node(obs)
        self.assertFalse(ok)

    def test_n9_parse_lb(self):
        st = fr.parse_lb(LB_LINES, IP)
        self.assertEqual(st["webhook_requests"], 4)
        self.assertEqual(st["worker_tries"], 3)
        self.assertEqual(st["worker_failed"], 2)
        self.assertEqual(st["retried_to_other_node"], 2)
        self.assertEqual(st["client_status"], {"200": 3, "502": 1})
        self.assertEqual(st["worker_fail_span_lb_clock"], 6.0)
        self.assertNotIn(IP, json.dumps(st))
        self.assertEqual(fr.parse_lb(LB_LINES, "10.9.9.99")["worker_tries"], 0)

    def test_n10_wrong_host(self):
        ops = FakeOps(wrong_host=True)
        rec = fr.Recorder(self.tmp / "run")
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(fr.Abort):
            fr.run_node(ops, rec, NODE, ops.n, 10.0, 0.0, 1.0, 5.0, "wn-test", interval=0.0, boot_every=0.001)
        self.assertTrue(ops.stopped)
        self.assertFalse(ops.rebooted)

    def test_n11_plan_only(self):
        ops = FakeOps()
        out = self.tmp / "plan-out"
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            rc = fr.main(["node", "--node", NODE, "--out", str(out)], ops=ops)
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertFalse(out.exists())
        self.assertEqual(ops.reboot_calls, 0)
        self.assertIn("재부팅 예약", buf.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
