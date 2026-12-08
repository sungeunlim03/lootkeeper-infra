"""복원 시험 진행기(tests/cloud/restoretest.py)와 복원 도구(config/db/restore-backup.sh) 시험 (실제 PostgreSQL 16, 로컬 단일 호스트)

클라우드 연결부(ssh·terraform)는 쓰지 않는다. 진행기의 판정·순서 코드(cmd_restore)는 클라우드와 같은 것을 쓰고,
복원 VM 에서 실행할 도구는 이 컨테이너에서 직접 실행한다. 전송(transfer)만 로컬 복사로 바꾼다.
ss 명령이 없는 환경이라 "5432 가 loopback 에만 열림" 확인에는 시험용 ss 대역(shim)을 쓴다 (클라우드에서는 실제 ss).

| 시험 | 확인할 결과 |
| U1~U8 순수 함수 | 출력 해석, 표 내용 비교(일치/불일치/비교 불가), 표식 비교, plan 대상 검사, IP 가리기, 고장 주입 판정 |
| E1 정상 복원 | 검증·복원·확인 통과, 표식 잃은 건수 0, 표 내용 일치, 판정 통과 |
| E2 plan | --apply 없으면 복원본 DB 와 결과 폴더가 그대로 |
| E3 고장 주입 5종 | corrupt·base-wal-missing·partial-missing·tail-wal-missing 은 verify-set 이, sync-leftover 는 쓰기 시험이 잡아야 함. 잃은 WAL 은 표식 비교에도 나타나야 함 (표 내용 해시는 기준 백업 뒤 바뀐 표가 없으면 같음) |
| E4 고장 난 점검 도구 | verify-set 이 항상 통과하는 고장 도구면 고장 주입 판정이 "잘못 통과함"으로 실패해야 함 |
| V1~V3 vm-up 확인 단계 | 정상이면 P1 기록, 확인 하나라도 실패하면 기록하지 않음, --p1-split 형식 검사 |
| E7 표식 | 정상 실행에서 복원본 표식이 db-1 보다 앞서면(또는 없으면) 통과하지 않음 |
| E5 내용 비교 | db-1 값이 복원본과 다르면 불일치로 실패, 시험 중 db-1 값이 바뀌면 비교 불가(통과 아님) |

실행: python3 tests/local/test_restoretest.py   (root, PostgreSQL 16 이 설치된 Linux)
"""
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "cloud"))
import restoretest as rt  # noqa: E402

PGB = "/usr/lib/postgresql/16/bin"
FX = Path("/tmp/lk-rtfx")
BASE = "20261208-120000"
PORT = "5441"


def sh(cmd, check=True):
    return subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, check=check)


def as_pg(cmd, check=True):
    return sh("runuser -u postgres -- bash -c %s" % shlex.quote(cmd), check=check)


def build_fixture():
    """운영과 같은 모양의 작은 DB: 기준 백업 + 수신기가 받은 WAL(.partial 포함) + 표식. 반환: 원본(db-1 역) 값."""
    shutil.rmtree(FX, ignore_errors=True)
    FX.mkdir(parents=True)
    sh("chown postgres:postgres %s && mkdir -p %s/bin" % (FX, FX))
    (FX / "bin" / "ss").write_text('#!/bin/sh\necho "LISTEN 0 244 127.0.0.1:5432 0.0.0.0:*"\n')
    os.chmod(FX / "bin" / "ss", 0o755)
    as_pg("%s/initdb -D %s/primary -A trust > /dev/null" % (PGB, FX))
    conf = "port = %s\nlisten_addresses = '127.0.0.1'\nunix_socket_directories = '%s'\nwal_level = replica\nmax_wal_senders = 10\nmax_replication_slots = 10\n" % (PORT, FX)
    as_pg("printf %%s %s >> %s/primary/postgresql.conf" % (shlex.quote(conf), FX))
    as_pg("%s/pg_ctl -D %s/primary -l %s/primary.log -w start > /dev/null" % (PGB, FX, FX))
    P = "%s/psql -h %s -p %s -X -Atq" % (PGB, FX, PORT)
    as_pg("%s -d postgres -c \"SELECT pg_create_physical_replication_slot('lk_backup', true)\" > /dev/null" % P)
    as_pg("mkdir -p %s/wal %s/base" % (FX, FX))
    as_pg("nohup %s/pg_receivewal -d 'host=127.0.0.1 port=%s user=postgres application_name=lk_backup' -D %s/wal --slot=lk_backup --synchronous > %s/rcv.log 2>&1 & echo $! > %s/rcv.pid" % (PGB, PORT, FX, FX, FX))
    time.sleep(2)
    as_pg("%s -d postgres -c 'CREATE DATABASE lootkeeper' -c 'CREATE DATABASE gamedb'" % P)
    as_pg("%s -d lootkeeper -c \"CREATE TABLE events(event_id text primary key, status text, received_at timestamptz default now()); INSERT INTO events SELECT 'e'||g,'delivered' FROM generate_series(1,200) g\"" % P)
    as_pg("%s -d gamedb -c \"CREATE TABLE grants(event_id text primary key, user_id text); CREATE TABLE inventory(user_id text, item_id text, qty int, primary key(user_id,item_id)); INSERT INTO grants SELECT 'e'||g,'u'||(g%%5) FROM generate_series(1,50) g; INSERT INTO inventory SELECT 'u'||(g%%5),'i'||g,g FROM generate_series(1,50) g\"" % P)
    as_pg("%s/pg_basebackup -h %s -p %s -U postgres -D %s/base/%s -X stream -c fast -w --manifest-checksums=sha256 > /dev/null" % (PGB, FX, PORT, FX, BASE))
    as_pg("%s -d postgres -c 'CREATE DATABASE backup_probe'" % P)
    as_pg("%s -d backup_probe -c 'CREATE TABLE marks(n bigserial primary key, written_at timestamptz not null default clock_timestamp())'" % P)
    for _ in range(8):
        as_pg("%s -d backup_probe -c 'INSERT INTO marks DEFAULT VALUES'" % P)
        time.sleep(0.5)
    src_marks = rt.parse_marks(as_pg("%s -d backup_probe -c %s" % (P, shlex.quote(rt.PROBE_SQL))).stdout.strip())
    env = "PGHOST=%s PGPORT=%s" % (FX, PORT)
    shutil.copy(rt.RESTORE_SH, FX / "restore-backup.sh")
    hashes = sh("env %s bash %s/restore-backup.sh hashes" % (env, FX)).stdout
    sh("kill $(cat %s/rcv.pid)" % FX)
    time.sleep(1)
    as_pg("%s/pg_ctl -D %s/primary -m fast -w stop > /dev/null" % (PGB, FX))
    h = rt.parse_hashes(rt.parse_kv(hashes))
    assert all(v is not None for v in h.values()) and len(h) == 3, hashes
    return src_marks, h


class FakeCtx(rt.Ctx):
    """ssh·terraform 없이 복원 도구를 이 컨테이너에서 직접 실행하는 연결부."""

    def __init__(self):
        super().__init__()
        self.ips = {"db-1": "10.0.0.11", "db-2": "10.0.0.12", "restore": "192.0.2.2"}
        self.mask = rt.make_masker(self.ips)
        self.override = {}

    def load_ips(self, need_restore=False):
        return None

    def script(self, name, phase, args=(), env=None, timeout=900):
        e = dict(os.environ)
        e.update({"LK_ROLE_FILE": str(FX / "role"), "LK_SELF_IPS": "192.0.2.2", "LK_FORBID": "10.0.0.11 10.0.0.12 10.0.0.20",
                  "LK_DB1": "127.0.0.2", "PATH": str(FX / "bin") + ":" + os.environ["PATH"]})
        e.update(env or {})
        t0 = time.monotonic()
        fn = self.override.get(phase)
        if fn:
            return fn(list(args))
        r = subprocess.run(["bash", str(rt.RESTORE_SH), phase] + list(args), capture_output=True, text=True, env=e)
        return r.returncode, r.stdout + r.stderr, time.monotonic() - t0


class Args:
    def __init__(self, apply=True, inject=None):
        self.apply, self.inject, self.include_prod_guard = apply, inject, False


def local_transfer(ctx, base, manifest):
    t0 = time.monotonic()
    w = Path(rt.WORK)
    shutil.copytree(FX / "base" / base, w / "base" / base, copy_function=shutil.copy2)
    shutil.copytree(FX / "wal", w / "wal")
    r = subprocess.run("cd %s && find base wal -type f | sort | xargs sha256sum > manifest.sha256" % w, shell=True)
    return r.returncode == 0, time.monotonic() - t0


class UnitTests(unittest.TestCase):
    def test_u1_parse(self):
        kv = rt.parse_kv("GUARD_OK role=restore\n  PROMOTED yes\nHASH a.b 3 xx\nHASH c.d 4 yy\nHASH_ERR e.f\nlower case 1\n")
        self.assertEqual(rt.first(kv, "PROMOTED"), "yes")
        self.assertEqual(rt.parse_hashes(kv), {"a.b": "3 xx", "c.d": "4 yy", "e.f": None})
        self.assertNotIn("lower", kv)

    def test_u2_hash_verdict(self):
        names = ("lootkeeper.events", "gamedb.grants", "gamedb.inventory")
        a = {n: "5 aa%d" % i for i, n in enumerate(names)}
        self.assertEqual(rt.judge_hashes(a, dict(a), dict(a))[0], "일치")
        r = dict(a); r["gamedb.grants"] = "5 zz"
        self.assertEqual(rt.judge_hashes(a, dict(a), r)[0], "불일치")
        b = dict(a); b["lootkeeper.events"] = "6 bb"
        self.assertEqual(rt.judge_hashes(a, b, dict(a))[0], "비교 불가")
        r = dict(a); r["gamedb.inventory"] = None
        self.assertEqual(rt.judge_hashes(a, dict(a), r)[0], "비교 불가")
        self.assertEqual(rt.judge_hashes(a, dict(a), {})[0], "비교 불가")

    def test_u3_marks(self):
        m = rt.parse_marks("19|19|1|t|1796658980.656635")
        self.assertEqual(m["max"], 19)
        self.assertIsNone(rt.parse_marks(""))
        self.assertIsNone(rt.parse_marks("1|2|3"))
        src = {"max": 25, "epoch": 100.0}
        self.assertEqual(rt.rpo_numbers(src, {"max": 22, "min": 1, "contiguous": True, "epoch": 97.0})["lost_markers"], 3)
        self.assertIsNone(rt.rpo_numbers(src, {"max": 22, "min": 1, "contiguous": False, "epoch": 97.0})["lost_markers"])
        self.assertIsNone(rt.rpo_numbers(src, {"max": 22, "min": 3, "contiguous": True, "epoch": 97.0})["lost_markers"])
        self.assertIsNone(rt.rpo_numbers(src, None)["lost_markers"])

    def test_u3b_marks_pass(self):
        self.assertTrue(rt.marks_pass({"lost_markers": 0}))
        self.assertTrue(rt.marks_pass({"lost_markers": 3}))
        self.assertFalse(rt.marks_pass({"lost_markers": -1}))
        self.assertFalse(rt.marks_pass({"lost_markers": None}))
        self.assertFalse(rt.marks_pass({}))

    def test_u4_check_plan(self):
        ok = {"resource_changes": [{"address": "cloudstack_instance.restore[0]", "change": {"actions": ["create"]}},
                                   {"address": "x.y", "change": {"actions": ["no-op"]}}]}
        self.assertTrue(rt.check_plan(ok, "cloudstack_instance.restore[0]", "create"))
        with self.assertRaises(rt.Abort):
            rt.check_plan(ok, "cloudstack_instance.restore[0]", "delete")
        extra = {"resource_changes": ok["resource_changes"] + [{"address": "cloudstack_instance.vm[\"db-1\"]", "change": {"actions": ["delete", "create"]}}]}
        with self.assertRaises(rt.Abort):
            rt.check_plan(extra, "cloudstack_instance.restore[0]", "create")
        with self.assertRaises(rt.Abort):
            rt.check_plan({"resource_changes": []}, "cloudstack_instance.restore[0]", "create")
        with self.assertRaises(rt.Abort):
            rt.check_plan({}, "cloudstack_instance.restore[0]", "create")

    def test_u5_mask(self):
        mask = rt.make_masker({"db-1": "10.0.0.1", "db-2": "10.0.0.11", "restore": "10.0.0.111"})
        self.assertEqual(mask("a 10.0.0.111 b 10.0.0.11 c 10.0.0.1"), "a <RESTORE_IP> b <DB2_IP> c <DB1_IP>")

    def test_u6_inject_judge(self):
        self.assertTrue(rt.judge_inject("corrupt", {"verify-set": {"ok": False}})[0])
        self.assertFalse(rt.judge_inject("corrupt", {"verify-set": {"ok": True}})[0])
        self.assertFalse(rt.judge_inject("corrupt", {})[0])
        self.assertTrue(rt.judge_inject("sync-leftover", {"check": {"WRITE_OK": "no"}})[0])
        self.assertFalse(rt.judge_inject("sync-leftover", {"check": {"WRITE_OK": "yes"}})[0])

    def test_u7_paths(self):
        self.assertTrue(rt.MANIFEST_RE.match("/var/backups/lootkeeper-pg/freeze-20261208-120000.sha256"))
        self.assertFalse(rt.MANIFEST_RE.match("/var/backups/lootkeeper-pg/freeze-20261208-120000.sha256; rm -rf /"))
        self.assertFalse(rt.MANIFEST_RE.match("/etc/passwd"))
        self.assertTrue(rt.BASE_RE.match("20261208-120000"))
        self.assertFalse(rt.BASE_RE.match("../x"))

    def test_u8_command_set(self):
        self.assertEqual(set(rt.COMMANDS), {"status", "probe-setup", "probe-teardown", "vm-up", "vm-down", "capture", "restore", "guard-test"})


class StubCtx(rt.Ctx):
    """vm_checks 만 시험하는 가짜 연결부: 주어진 응답을 그대로 돌려준다."""

    def __init__(self, ci_out, role_out, guard):
        super().__init__()
        self.ips = {"db-1": "10.0.0.11", "restore": "192.0.2.2"}
        self.mask = rt.make_masker(self.ips)
        self.ci_out, self.role_out, self.guard = ci_out, role_out, guard

    def ssh(self, name, cmd, data=None, timeout=900):
        if "cloud-init" in cmd:
            return 0, self.ci_out, "", 0.1
        return 0, self.role_out, "", 0.1

    def script(self, name, phase, args=(), env=None, timeout=900):
        return self.guard


class VmChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rt-vm-"))
        rt.RESULTS = self.tmp
        rt.POINTER = self.tmp / ".rr-current.json"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_checks(self, ci="....\nstatus: done\n", role="restore\n  20000M\n", guard=(0, "GUARD_OK role=restore\n", 0.1)):
        ctx = StubCtx(ci, role, guard)
        rep = rt.Report(ctx, "vm-up")
        with redirect_stdout(io.StringIO()):
            rc = rt.vm_checks(ctx, rep, 22.0, 19.0, 58.0, 99.0)
        return rc

    def test_v1_ok_writes_pointer(self):
        self.assertEqual(self.run_checks(), 0)
        self.assertEqual(json.loads(rt.POINTER.read_text())["vm_up"]["p1_seconds"], 99.0)

    def test_v2_failures_do_not_write_pointer(self):
        self.assertEqual(self.run_checks(ci="status: error\n"), 1)
        self.assertEqual(self.run_checks(role="db-1\n  20000M\n"), 1)
        self.assertEqual(self.run_checks(role="restore\n  100M\n"), 1)
        self.assertEqual(self.run_checks(guard=(1, "GUARD_NG x\n", 0.1)), 1)
        self.assertFalse(rt.POINTER.exists())

    def test_v3_p1_split(self):
        self.assertEqual(rt.parse_p1_split("22,19,58"), (22.0, 19.0, 58.0))
        for bad in ("", "1,2", "a,b,c", "1,2,-3", "1,2,3,4"):
            with self.assertRaises(rt.Abort):
                rt.parse_p1_split(bad)


class E2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src_marks, cls.src_hash = build_fixture()
        cls.tmp = Path(tempfile.mkdtemp(prefix="rt-results-"))
        rt.RESULTS = cls.tmp
        rt.POINTER = cls.tmp / ".rr-current.json"
        rt.transfer = local_transfer
        cls.cap = {"dir": "rr-test-capture", "base": BASE, "manifest": "/var/backups/lootkeeper-pg/freeze-20261208-120000.sha256",
                   "src_marks": cls.src_marks, "src_hash_before": cls.src_hash, "src_hash_after_seal": cls.src_hash}
        rt.POINTER.write_text(json.dumps({"capture": cls.cap, "vm_up": {"dir": "rr-test-vm", "p1_seconds": 100.0}}))

    @classmethod
    def tearDownClass(cls):
        sh("pg_ctlcluster 16 main stop -m fast", check=False)
        shutil.rmtree(rt.WORK, ignore_errors=True)
        shutil.rmtree("/var/lib/postgresql/lk-restore-walstage", ignore_errors=True)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        (FX / "role").write_text("restore\n")
        rt.POINTER.write_text(json.dumps({"capture": self.cap, "vm_up": {"dir": "rr-test-vm", "p1_seconds": 100.0}}))
        for d in self.tmp.glob("rr-*"):
            shutil.rmtree(d)

    def run_restore(self, apply=True, inject=None, ctx=None):
        ctx = ctx or FakeCtx()
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = rt.cmd_restore(ctx, Args(apply, inject))
        dirs = sorted(self.tmp.glob("rr-*-restore*"))
        report = (dirs[-1] / "report.md").read_text() if dirs and (dirs[-1] / "report.md").exists() else ""
        result = json.loads((dirs[-1] / "result.json").read_text()) if dirs and (dirs[-1] / "result.json").exists() else {}
        return rc, buf.getvalue(), report, result

    def test_e1_normal(self):
        rc, out, report, result = self.run_restore()
        self.assertEqual(rc, 0, out)
        self.assertIn("판정: 통과", report)
        self.assertEqual(result["hash_verdict"], "일치")
        self.assertEqual(result["rpo"]["lost_markers"], 0)
        self.assertEqual(result["checks"]["WRITE_OK"], "yes")
        self.assertNotIn("10.0.0.", report)
        self.assertNotIn("192.0.2.", report)
        self.assertIn("RTO-B", report)

    def test_e2_plan_changes_nothing(self):
        self.run_restore()
        before = sh("runuser -u postgres -- psql -X -Atq -d backup_probe -c 'SELECT count(*) FROM marks'").stdout.strip()
        files_before = sh("find /var/lib/postgresql/16/main -type f | wc -l").stdout.strip()
        for d in self.tmp.glob("rr-*"):
            shutil.rmtree(d)
        rc, out, report, result = self.run_restore(apply=False)
        self.assertEqual(rc, 0)
        self.assertEqual(list(self.tmp.glob("rr-*")), [])
        self.assertEqual(sh("runuser -u postgres -- psql -X -Atq -d backup_probe -c 'SELECT count(*) FROM marks'").stdout.strip(), before)
        self.assertEqual(sh("find /var/lib/postgresql/16/main -type f | wc -l").stdout.strip(), files_before)

    def test_e3_inject_all(self):
        for mode in rt.INJECTS:
            rc, out, report, result = self.run_restore(inject=mode)
            self.assertEqual(rc, 0, "%s: %s" % (mode, out))
            self.assertIn("도구가 고장을 잡음", report, mode)
            self.assertTrue(result["pass"], mode)
            if mode in ("partial-missing", "tail-wal-missing"):
                # 표 3개는 기준 백업 전에 만들어져 보관 WAL 이 빠져도 해시는 같다 → 잃은 WAL 은 표식(marks)이 드러내야 함
                self.assertNotEqual(result["rpo"]["lost_markers"], 0, mode)

    def test_e4_broken_detector_is_caught(self):
        ctx = FakeCtx()
        ctx.override["verify-set"] = lambda a: (0, "SET_OK files=1\n", 0.1)
        rc, out, report, result = self.run_restore(inject="corrupt", ctx=ctx)
        self.assertEqual(rc, 1)
        self.assertIn("도구가 잘못 통과함", report)
        self.assertFalse(result["pass"])

    def test_e5_content_compare(self):
        bad = dict(self.src_hash)
        bad["lootkeeper.events"] = "200 deadbeef"
        rt.POINTER.write_text(json.dumps({"capture": dict(self.cap, src_hash_before=bad, src_hash_after_seal=bad)}))
        rc, out, report, result = self.run_restore()
        self.assertEqual(result["hash_verdict"], "불일치")
        self.assertEqual(rc, 1)
        changed = dict(self.src_hash)
        changed["gamedb.grants"] = "51 cafe"
        rt.POINTER.write_text(json.dumps({"capture": dict(self.cap, src_hash_after_seal=changed)}))
        rc, out, report, result = self.run_restore()
        self.assertEqual(result["hash_verdict"], "비교 불가")
        self.assertEqual(rc, 1)
        self.assertNotIn("판정: 통과", report)

    def test_e7_marks_required_in_normal_run(self):
        ahead = dict(self.src_marks, max=self.src_marks["max"] - 2)
        rt.POINTER.write_text(json.dumps({"capture": dict(self.cap, src_marks=ahead)}))
        rc, out, report, result = self.run_restore()
        self.assertEqual(rc, 1)
        self.assertIn("[NG] 표식 확인", report)
        self.assertNotIn("판정: 통과", report)

    def test_e6_wrong_role_refused(self):
        self.run_restore()
        files_before = sh("find /var/lib/postgresql/16/main -type f | wc -l").stdout.strip()
        (FX / "role").write_text("db-1\n")
        ctx = FakeCtx()
        with self.assertRaises(rt.Abort):
            with redirect_stdout(io.StringIO()):
                rt.cmd_restore(ctx, Args(True, None))
        self.assertEqual(sh("find /var/lib/postgresql/16/main -type f | wc -l").stdout.strip(), files_before)
        self.assertEqual(sh("runuser -u postgres -- psql -X -Atq -d backup_probe -c 'SELECT 1'").stdout.strip(), "1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
