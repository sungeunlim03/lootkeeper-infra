"""DB 전환 진행기(tests/cloud/faultrun.py db) 시험 — 가짜 연결부, 클러스터·DB 없이 (Mac 에서도 실행 가능)

실제 전환 절차(config/db/failover.sh)는 tests/local/test_failover.sh 가 PostgreSQL 두 대로 시험한다.
여기서는 진행 순서·정리 동작·안내·판정이 "잘못 통과"하지 않는지만 본다.

| 시험 | 확인할 결과 |
|---|---|
| D1 정상 | 9개 확인 통과, 장애 전 2xx 목록을 장애 명령보다 먼저 저장, 접수·지급 재개 시각 기록, 결과 파일에 DB IP 없음 |
| D2 장애 전 2xx 가 승격한 db-2 에 없음 | RPO 확인 실패 |
| D3 db-1 차단 실패 | 중단, 발송 정리, 승격하지 않음, 'fence' 안내 |
| D4 승격 실패 | 중단, 발송 정리, db-1 되살림(unfence) 명령을 부르지 않음, 'promote' 안내 |
| D5 사전 확인 | db-2 동기 상대가 비어 있지 않음·synchronous_commit off·덮어쓰기·.pgpass 없음·앱 TLS 실패·대기 남음 → 거부 |
| D6 차단 뒤 시험 주문이 한 번도 2xx 를 못 받음 | 접수 재개 확인 실패 (시험 주문 제한 시간 안에 끝나지 않음) |
| D7 승격 뒤 지급이 한 번도 안 보임 | 지급 재개 확인 실패 |
| D8 plan | --apply 없으면 결과 폴더를 만들지 않고 failover.sh 를 부르지 않음 |

실행: python3 tests/local/test_faultrun_db.py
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

DB1, DB2 = "10.9.8.1", "10.9.8.2"
APPS = [a for a, _ in fr.NODE_APPS]


class Handle:
    def __init__(self, ops):
        self.ops, self.returncode = ops, None

    def poll(self):
        if self.ops.acked >= self.ops.n and self.ops.state == "promoted":
            self.returncode = 0
        return self.returncode


class FakeDbOps:
    via = "가짜 연결부"

    def __init__(self, n=30, **sc):
        self.n, self.sc = n, sc
        self.state = "normal"     # normal → fenced → promoted
        self.acked = 0
        self.delivered = 0
        self.base = 5000
        self.calls = []
        self.stopped = False
        self.sending = False
        self.acked_ids = []
        self.prefix = None
        self.probe_ids = []
        self.db1, self.db2 = DB1, DB2

    # 결제사 발송: 정상·승격 뒤에만 접수, 지급은 접수 뒤 조금씩
    def queue(self):
        if self.sending and self.state != "fenced" and self.acked < self.n:
            k = 1 if self.state == "normal" else 2
            for i in range(self.acked, min(self.n, self.acked + k)):
                self.acked_ids.append(f"pay_{self.prefix}_{i:06d}")
            self.acked = min(self.n, self.acked + k)
        if self.state != "fenced" and not (self.state == "promoted" and self.sc.get("no_delivery_after")):
            self.delivered = min(self.acked + len(self.probe_ids), self.delivered + 6)
        w = self.acked + len(self.probe_ids) - self.delivered + (3 if self.sc.get("waiting") else 0)
        return {"counts": {"pending": max(w, 0), "in_flight": 0, "delivered": self.base + self.delivered, "dead": 0},
                "oldest_waiting_seconds": 0.0}

    def cluster_view(self):
        return {"nodes": {"n1": "True"}, "pods": [{"app": a, "node": "n1", "ready": True, "restarts": 0, "name": a + str(i)}
                                                   for a in APPS for i in (1, 2)]}

    def sender_running(self):
        return False

    def retry_total(self):
        return 1.0

    def db_query(self, which, sql, db="postgres"):
        self.calls.append(("q", which, sql))
        if "pg_is_in_recovery" in sql:
            return {"db-1": "f", "db-2": "t"}[which]
        if "pg_stat_replication" in sql:
            return "streaming|sync|true"
        if "synchronous_standby_names" in sql:
            return {"db-1": "db2", "db-2": self.sc.get("db2_sync", "")}[which]
        if "SHOW synchronous_commit" in sql:
            return self.sc.get("sync_commit", "on")
        if "pg_db_role_setting" in sql:
            return self.sc.get("overrides", "0")
        if "FROM events" in sql:
            ids = list(self.acked_ids) + list(self.probe_ids)
            if self.sc.get("lose") and ids:
                ids = ids[1:]
            return "\n".join(ids)
        return ""

    def db1_has_pgpass(self):
        return "no" if self.sc.get("no_pgpass") else "yes"

    def app_tls_to_db2(self):
        return self.sc.get("app_tls", "t|True")

    def prepare_sender(self):
        pass

    def webhook_secret(self):
        return "x" * 16

    def lb_log_mark(self):
        return 0

    def lb_log_since(self, mark):
        return f'1.1.1.1 [2026-12-08T11:00:01+00:00] "POST /webhooks HTTP/1.1" 503 rt=0.01 up={DB1}:1 ust=503 urt=0.01 rid=a'

    def send_start(self, run_id, n, rate, prefix, progress=False):
        assert progress
        self.prefix, self.sending = prefix, True
        return Handle(self)

    def k6_acked(self, run_id):
        self.calls.append(("k6_acked", self.state))
        return list(self.acked_ids)

    def failover(self, stage):
        self.calls.append(("failover", stage))
        t = time.time()
        if stage == "fence-db1":
            if self.sc.get("fence_fail"):
                return 1, f"중단: db1 차단이 확인되지 않음 {DB1}"
            self.state = "fenced"
            time.sleep(0.1)   # 차단 중에도 시험 주문은 계속 보내진다 (503)
            return 0, f"T_FENCE_START {t:.3f}\nT_FENCED {time.time():.3f}\n  [OK] db1 차단 확인 {DB1}"
        if stage == "promote-db2":
            if self.sc.get("promote_fail"):
                return 1, "중단: pg_promote 실패"
            time.sleep(0.1)
            self.state = "promoted"
            t2 = time.time()
            return 0, f"T_PROMOTE_START {t:.3f}\nT_PROMOTED {t2:.3f}\nT_WRITE_OK {t2:.3f}"
        raise AssertionError("진행기가 부르면 안 되는 단계: " + stage)

    def post_webhook(self, secret, evt):
        if self.state == "fenced" or (self.state == "promoted" and self.sc.get("no_accept_after")):
            return 503
        if evt["event_id"] not in self.probe_ids:
            self.probe_ids.append(evt["event_id"])
        return 200

    def order_status(self, eid):
        if self.state == "promoted" and self.sc.get("no_delivery_after"):
            return {"status": "pending"}
        return {"status": "delivered"} if self.state != "fenced" else {"status": "pending"}

    def send_stop(self, handle, prefix):
        self.stopped = True

    def send_wait(self, handle, run_id, out):
        rows = [{"event_id": f"pay_{self.prefix}_{i:06d}", "acked": True, "attempts": 1} for i in range(self.n)]
        (Path(out) / "ledger.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        return {"sent_events": self.n, "acked": self.n}

    def reconcile(self, run_id, ledger_path, expect):
        rows = Path(ledger_path).read_text(encoding="utf-8").splitlines()
        ok = len(rows) == expect
        return (0 if ok else 1), {"ok": ok, "expectation": {"ok": ok, "counts": {"ledger_events": len(rows)}}}


class DbTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="db-test-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_db(self, ops, probe_limit=3.0):
        rec = fr.Recorder(self.tmp / "run")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            obs = fr.run_db(ops, rec, ops.n, 10.0, 0.0, 5.0, "df-test", interval=0.01, probe_every=0.02,
                            probe_limit=probe_limit)
        return rec, obs, buf.getvalue()

    def names(self, checks):
        return {c[0]: c[1] for c in checks}

    def test_d1_normal(self):
        ops = FakeDbOps()
        rec, obs, _ = self.run_db(ops)
        ok, checks = fr.judge_db(obs)
        self.assertTrue(ok, [c for c in checks if not c[1]])
        order = [c for c in ops.calls if c[0] in ("k6_acked", "failover")]
        self.assertEqual(order[0][0], "k6_acked")          # 목록을 먼저 받고
        self.assertEqual(order[1], ("failover", "fence-db1"))  # 그다음 장애
        m = fr.db_metrics(obs)
        self.assertIsNotNone(m["accept_resumed_s"])
        self.assertIsNotNone(m["delivery_resumed_s"])
        rec.save("obs.json", obs)
        with contextlib.redirect_stdout(io.StringIO()):
            fr.write_report(rec, obs, ok, checks, "t", "s")
        self.assertIn("사람의 장애 인지·판단 시간은 빠진", (rec.out / "report.md").read_text(encoding="utf-8"))
        self.assertTrue((rec.out / "pre_acked.txt").read_text().strip())

    def test_d2_lost_on_db2(self):
        ops = FakeDbOps(lose=True)
        rec, obs, _ = self.run_db(ops)
        ok, checks = fr.judge_db(obs)
        self.assertFalse(ok)
        self.assertFalse(self.names(checks)["장애 전 2xx 목록이 승격한 db-2 에 모두 있음 (RPO)"])

    def test_d3_fence_fail(self):
        ops = FakeDbOps(fence_fail=True)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self.assertRaises(fr.Abort):
            fr.run_db(ops, fr.Recorder(self.tmp / "r"), ops.n, 10.0, 0.0, 5.0, "df-t", interval=0.01, probe_every=0.02)
        self.assertTrue(ops.stopped)
        self.assertNotIn(("failover", "promote-db2"), ops.calls)
        self.assertIn("db-2 는 승격 전", buf.getvalue())

    def test_d4_promote_fail_never_unfence(self):
        ops = FakeDbOps(promote_fail=True)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self.assertRaises(fr.Abort):
            fr.run_db(ops, fr.Recorder(self.tmp / "r"), ops.n, 10.0, 0.0, 5.0, "df-t", interval=0.01, probe_every=0.02)
        self.assertTrue(ops.stopped)
        self.assertFalse(any(c[0] == "failover" and c[1].startswith("unfence") for c in ops.calls))
        self.assertIn("승격 여부 불명", buf.getvalue())

    def test_d5_precheck(self):
        cases = [({"db2_sync": "db1"}, "동기 상대"), ({"sync_commit": "off"}, "synchronous_commit"),
                 ({"overrides": "1"}, "덮어쓰기"), ({"no_pgpass": True}, ".pgpass"), ({"app_tls": "t|False"}, "TLS 접속")]
        for sc, want in cases:
            ops = FakeDbOps(**sc)
            pre, problems = fr.db_precheck(ops)
            self.assertTrue(any(want in p for p in problems), (sc, problems))
        pre, problems = fr.db_precheck(FakeDbOps(waiting=True))
        self.assertTrue(any("대기 중" in p for p in problems), problems)

    def test_d6_no_accept_after(self):
        ops = FakeDbOps(no_accept_after=True)
        rec, obs, _ = self.run_db(ops, probe_limit=0.5)
        ok, checks = fr.judge_db(obs)
        self.assertFalse(ok)
        self.assertFalse(self.names(checks)["접수 재개 확인 (차단 뒤 2xx 받은 시험 주문 ≥ 1)"])

    def test_d7_no_delivery_after(self):
        ops = FakeDbOps(no_delivery_after=True)
        rec, obs, _ = self.run_db(ops, probe_limit=0.5)
        ok, checks = fr.judge_db(obs)
        self.assertFalse(ok)
        self.assertFalse(self.names(checks)["지급 재개 확인 (승격 뒤 접수된 시험 주문의 지급 ≥ 1)"])

    def test_d8_plan_only(self):
        ops = FakeDbOps()
        out = self.tmp / "plan-out"
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            rc = fr.main(["db", "--out", str(out)], ops=ops)
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertFalse(out.exists())
        self.assertFalse(any(c[0] == "failover" for c in ops.calls))


if __name__ == "__main__":
    unittest.main(verbosity=2)
