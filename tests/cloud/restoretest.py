"""백업 → 임시 VM 복원 시험 진행기 (클라우드). 사용자 PC 에서 실행 (VPN 연결, python3 표준 라이브러리만 사용)

  python3 tests/cloud/restoretest.py <명령> [옵션] [--apply]

이 시험이 보여 주는 것: "WAL 수신을 멈춰 백업 자료의 시점을 고정하고, 그 자료만으로 별도 VM 에 복원하는 절차"가 동작하는가.
운영 장애 시험이 아니다. RTO 는 "DB 복원 완료까지"이고 서비스 복구(앱 재연결 등)는 포함하지 않는다. 백업 자료는 운영 DB 와 같은 장애 영역(db-2)에 있다.

명령 (이 순서)
  status                 읽기 전용 현황
  probe-setup            db-1 에 표식 DB(backup_probe)·표(marks) 만들기
  vm-up                  Terraform 으로 임시 VM(Small) 1대 만들고 접속·초기 설정 완료까지 (P1)
  capture                표식 기록 → 수신기 정지 → 기록기 정지 → setup-backup.sh seal → db-1 값 기록 (RPO 의 근거)
  restore [--inject 방식]  고정 자료만으로 임시 VM 에 복원 (P2a 전송, P2b 검증, P3 복원, P4 확인) → 표식·표 내용 비교
                         방식: corrupt | base-wal-missing | partial-missing | tail-wal-missing | sync-leftover (도구가 고장을 잡는지 보는 시험)
  guard-test [--include-prod-guard]  대상 확인 시험 (임시 VM 에서만 변경, 운영 VM 에는 읽기 전용 guard 단계만)
  vm-down                임시 VM 삭제 (저장된 plan 의 삭제 대상이 임시 VM 1대뿐일 때만) → plan 차이 없음 확인
  probe-teardown         기록기 정지·표식 DB 삭제

공통 형식
  - --apply 가 없으면 plan: 읽기 전용 확인과 할 일 목록만 보여 주고 끝난다
  - Terraform 은 plan 을 파일로 저장해 대상(임시 VM 1대)을 확인한 뒤 그 파일만 apply 한다. plan 파일은 저장소 밖 임시 폴더에 두고 끝나면 지운다
  - 시각 규칙: 절차 시간(P1~P4)은 이 PC 시계의 경과 시간. 표식(marks)의 시각은 db-1 시계 값 (서로 빼지 않는다).
    복원 VM 안에서 잰 T_* 는 그 VM 시계의 경과 시간 (참고)
  - 결과: tests/cloud/results/rr-<시각>-<명령>/ (report.md 등). 내부 IP 는 <DB1_IP> 처럼 가리고, 키·비밀번호는 다루지 않는다
macOS 기본 python3(3.9)에서 돌도록 표준 라이브러리와 3.9 문법만 쓴다.
"""
import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TF_DIR = ROOT / "terraform"
RESULTS = ROOT / "tests" / "cloud" / "results"
SETUP_SH = ROOT / "config" / "db" / "setup-backup.sh"
RESTORE_SH = ROOT / "config" / "db" / "restore-backup.sh"
BK = "/var/backups/lootkeeper-pg"
WORK = "/var/tmp/lk-restore-work"
WRITER = "lk-probe-writer"
RECEIVER = "lk-backup-receiver"
KNOWN_HOSTS = "/tmp/lk-restore-known-hosts"
POINTER = RESULTS / ".rr-current.json"
BASE_RE = re.compile(r"^\d{8}-\d{6}$")
MANIFEST_RE = re.compile(r"^/var/backups/lootkeeper-pg/freeze-\d{8}-\d{6}\.sha256$")
INJECTS = ("corrupt", "base-wal-missing", "partial-missing", "tail-wal-missing", "sync-leftover")
SSH_BASE = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "LogLevel=ERROR"]
PROBE_SQL = ("SELECT count(*), coalesce(max(n), 0), coalesce(min(n), 0), coalesce(max(n) - min(n) + 1 = count(*), true), "
             "coalesce(extract(epoch from max(written_at))::numeric(20,6)::text, '0') FROM marks")


class Abort(Exception):
    """사전 조건이 맞지 않거나 진행 중 확인이 실패해 멈춘다 (판정 실패와 구분)."""


# ---------------------------------------------------------------- 순수 함수 (로컬 단위 시험 대상)

def kst(t):
    return time.strftime("%H:%M:%S", time.gmtime(t + 9 * 3600))


def parse_kv(text):
    """'KEY 값' 줄을 모아 {KEY: [값, ...]} 로. 대문자 KEY 로 시작하지 않는 줄은 무시."""
    out = {}
    for line in text.splitlines():
        m = re.match(r"^\s*([A-Z][A-Z0-9_]+)(?: (.*))?$", line.rstrip())
        if m:
            out.setdefault(m.group(1), []).append(m.group(2) or "")
    return out


def first(kv, key, default=None):
    v = kv.get(key)
    return v[0] if v else default


def parse_hashes(kv):
    """HASH db.table 건수 md5 → {db.table: '건수 md5'}. HASH_ERR 가 있으면 값은 None."""
    out = {}
    for v in kv.get("HASH", []):
        name, _, rest = v.partition(" ")
        out[name] = rest
    for v in kv.get("HASH_ERR", []):
        out[v.strip()] = None
    return out


def judge_hashes(src_before, src_after, restored):
    """세 값(db-1 정지 직후, db-1 복원 뒤, 복원본) → (일치|불일치|비교 불가, 자세히)."""
    names = ("lootkeeper.events", "gamedb.grants", "gamedb.inventory")
    detail = []
    for n in names:
        a, b, r = src_before.get(n), src_after.get(n), restored.get(n)
        if a is None or b is None or r is None:
            return "비교 불가", ["%s: 한쪽 값을 읽지 못함" % n]
        detail.append("%s: db-1 %s / db-1(뒤) %s / 복원본 %s" % (n, a.split(" ")[0], b.split(" ")[0], r.split(" ")[0]))
    if any(src_before[n] != src_after[n] for n in names):
        return "비교 불가", detail + ["db-1 의 내용이 시험 중에 바뀜 → 복원본과 같은지 판단하지 않음"]
    if all(src_before[n] == restored[n] for n in names):
        return "일치", detail
    return "불일치", detail


def parse_marks(line):
    """'건수|최대n|최소n|연속(t/f)|epoch' → dict. 없으면 None."""
    if not line:
        return None
    p = line.strip().split("|")
    if len(p) != 5:
        return None
    return {"count": int(p[0]), "max": int(p[1]), "min": int(p[2]), "contiguous": p[3] == "t", "epoch": float(p[4])}


def rpo_numbers(src, restored):
    """db-1 의 마지막 표식과 복원본의 표식 비교. 시각은 둘 다 db-1 시계로 찍힌 값끼리만 뺀다."""
    if restored is None:
        return {"lost_markers": None, "note": "복원본에 표식 표가 없음"}
    if not (restored["contiguous"] and restored["min"] == 1):
        return {"lost_markers": None, "note": "복원본 표식이 1번부터 연속이 아님"}
    lost = src["max"] - restored["max"]
    return {"lost_markers": lost,
            "lost_seconds_db1_clock": round(src["epoch"] - restored["epoch"], 3),
            "note": "표식 번호 차이와 db-1 시계 값 차이. 번호 차이는 '잃은 초'가 아니라 잃은 표식 수"}


def marks_pass(rpo):
    """표식 확인 통과 조건: 복원본에 표식이 있고, 1번부터 연속이며, db-1 보다 앞서지 않음. 잃은 건수의 크기는 통과 여부가 아니라 보고 값."""
    lost = rpo.get("lost_markers")
    return lost is not None and lost >= 0


def check_plan(plan_json, address, action):
    """terraform show -json 결과가 '주소 하나에 action 하나, 나머지는 변경 없음'인지. 다르면 Abort."""
    changes = plan_json.get("resource_changes") or []
    hit = [c for c in changes if c.get("address") == address]
    if len(hit) != 1 or hit[0]["change"]["actions"] != [action]:
        raise Abort("plan 에 %s 의 %s 가 정확히 1개 있지 않음: %s" % (address, action, [(c["address"], c["change"]["actions"]) for c in changes]))
    others = [(c["address"], c["change"]["actions"]) for c in changes if c.get("address") != address and c["change"]["actions"] not in (["no-op"], ["read"])]
    if others:
        raise Abort("plan 에 다른 변경이 섞여 있음: %s" % others)
    return True


def judge_inject(mode, steps):
    """고장 주입 시험: 해당 고장을 잡아야 할 점검이 실제로 NG 를 냈는지 (잡았으면 도구 통과)."""
    if mode == "sync-leftover":
        flagged = steps.get("check", {}).get("WRITE_OK") == "no"
        return flagged, "복원 뒤 쓰기 시험(WRITE_OK)이 no 를 냄" if flagged else "쓰기 시험이 잡지 못함"
    flagged = steps.get("verify-set", {}).get("ok") is False
    return flagged, "verify-set 이 NG 를 냄" if flagged else "verify-set 이 잡지 못함"


def make_masker(ips):
    pairs = []
    for name, ip in ips.items():
        pairs.append((ip, "<%s_IP>" % re.sub(r"[^A-Za-z0-9]", "", name).upper()))
    pairs.sort(key=lambda x: -len(x[0]))

    def mask(text):
        for ip, ph in pairs:
            text = text.replace(ip, ph)
        return text
    return mask


# ---------------------------------------------------------------- 환경

class Ctx:
    def __init__(self):
        self.ips = {}
        self.mask = lambda s: s
        self.t0 = time.time()
        self.out = None

    def load_ips(self, need_restore=False):
        try:
            r = subprocess.run(["terraform", "-chdir=" + str(TF_DIR), "output", "-json", "vm_ips"], capture_output=True, text=True)
        except FileNotFoundError:
            raise Abort("terraform 명령을 찾을 수 없음")
        if r.returncode != 0:
            raise Abort("terraform output 실패 (terraform 폴더에서 init·인증이 되어 있어야 함): " + r.stderr.strip()[:200])
        self.ips = json.loads(r.stdout)
        for k in ("db-1", "db-2"):
            if k not in self.ips:
                raise Abort("vm_ips 에 %s 가 없음" % k)
        if need_restore and "restore" not in self.ips:
            raise Abort("임시 VM 이 없음 → vm-up 먼저")
        self.mask = make_masker(self.ips)

    def forbid(self):
        return " ".join(v for k, v in self.ips.items() if k != "restore")

    def opts(self, name):
        if name == "restore":
            return SSH_BASE + ["-o", "StrictHostKeyChecking=accept-new", "-o", "UserKnownHostsFile=" + KNOWN_HOSTS]
        return SSH_BASE

    def ssh(self, name, cmd, data=None, timeout=900):
        argv = ["ssh"] + self.opts(name) + ["ubuntu@" + self.ips[name], cmd]
        t0 = time.monotonic()
        r = subprocess.run(argv, input=data, capture_output=True, timeout=timeout, stdin=None if data is not None else subprocess.DEVNULL)
        return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace"), time.monotonic() - t0

    def psql(self, name, sql, db="postgres"):
        cmd = "sudo -u postgres psql -X -Atq -d %s -c %s" % (shlex.quote(db), shlex.quote(sql))
        rc, out, err, _ = self.ssh(name, cmd, timeout=120)
        if rc != 0:
            raise Abort("%s 에서 psql 실패: %s" % (name, self.mask(err.strip()[:200])))
        return out.strip()

    def script(self, name, phase, args=(), env=None, timeout=900):
        env = dict(env or {})
        env.setdefault("LK_FORBID", self.forbid())
        if "db-1" in self.ips:
            env.setdefault("LK_DB1", self.ips["db-1"])
        pre = " ".join("%s=%s" % (k, shlex.quote(v)) for k, v in env.items())
        cmd = "sudo env %s bash -s -- %s %s" % (pre, phase, " ".join(shlex.quote(a) for a in args))
        rc, out, err, sec = self.ssh(name, cmd, data=RESTORE_SH.read_bytes(), timeout=timeout)
        return rc, out + err, sec


class Report:
    def __init__(self, ctx, tag):
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(time.time() + 9 * 3600))
        self.dir = RESULTS / ("rr-%s-%s" % (stamp, tag))
        self.ctx = ctx
        self.lines = ["# %s (%s)" % (tag, stamp), ""]
        self.data = {}

    def say(self, text):
        print(text, flush=True)
        self.lines.append(self.ctx.mask(text))

    def raw(self, name, text):
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / name).write_text(self.ctx.mask(text), encoding="utf-8")

    def save(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "report.md").write_text("\n".join(self.lines) + "\n", encoding="utf-8")
        (self.dir / "result.json").write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            shown = self.dir.relative_to(ROOT)
        except ValueError:
            shown = self.dir
        print("결과 폴더: %s" % shown)


def read_pointer():
    if not POINTER.exists():
        return {}
    return json.loads(POINTER.read_text(encoding="utf-8"))


def write_pointer(update):
    cur = read_pointer()
    cur.update(update)
    POINTER.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------- terraform

def tf(args, **kw):
    return subprocess.run(["terraform", "-chdir=" + str(TF_DIR)] + args, capture_output=True, text=True, **kw)


def tf_plan_checked(extra, address, action, planfile):
    r = tf(["plan", "-input=false", "-no-color", "-out=" + planfile] + extra)
    if r.returncode != 0:
        raise Abort("terraform plan 실패: " + r.stderr.strip()[:300])
    js = tf(["show", "-json", planfile])
    if js.returncode != 0:
        raise Abort("terraform show 실패")
    check_plan(json.loads(js.stdout), address, action)
    summary = [ln for ln in r.stdout.splitlines() if ln.startswith("Plan:")]
    return summary[0] if summary else "Plan: ?"


def wait_ssh(ctx, limit):
    t0 = time.monotonic()
    while time.monotonic() - t0 < limit:
        rc, _, _, _ = ctx.ssh("restore", "true", timeout=30)
        if rc == 0:
            return time.monotonic() - t0
        time.sleep(5)
    raise Abort("임시 VM 에 %d초 안에 ssh 접속이 되지 않음" % limit)


def vm_checks(ctx, rep, t_apply, t_ssh, t_ci, p1):
    """임시 VM 이 쓸 수 있는 상태인지 확인하고 P1 을 기록한다 (vm-up 과 vm-up --finish 가 같이 쓴다)."""
    rc, out, err, _ = ctx.ssh("restore", "sudo cloud-init status --wait", timeout=900)
    ok = rc == 0 and "status: done" in out
    last = out.strip().splitlines()[-1] if out.strip() else err.strip()[:80]
    rep.say("[%s] cloud-init 종료 상태 확인 (%s)" % ("OK" if ok else "NG", ctx.mask(last.lstrip("."))))
    rc, out, _, _ = ctx.ssh("restore", "test -x /usr/lib/postgresql/16/bin/pg_ctl && cat /etc/lootkeeper-role && df -BM --output=avail / | tail -1", timeout=60)
    lines = out.split()
    ok2 = rc == 0 and len(lines) >= 2 and lines[0] == "restore" and int(re.sub(r"\D", "", lines[1]) or 0) >= 2048
    rep.say("[%s] PostgreSQL 16 설치·역할 파일 restore·여유 디스크 2GB 이상" % ("OK" if ok2 else "NG"))
    rc, out, _ = ctx.script("restore", "guard")
    ok3 = rc == 0 and "GUARD_OK" in out
    rep.say("[%s] 대상 확인(guard): %s" % ("OK" if ok3 else "NG", out.strip()))
    rep.data = {"p1_seconds": round(p1, 1), "apply_seconds": round(t_apply, 1), "ssh_wait_seconds": round(t_ssh, 1), "cloud_init_seconds": round(t_ci, 1)}
    if ok and ok2 and ok3:
        write_pointer({"vm_up": {"dir": rep.dir.name, **rep.data}})
    rep.save()
    return 0 if (ok and ok2 and ok3) else 1


def parse_p1_split(text):
    """'22,19,58' → (apply, ssh 대기, 초기 설정 대기) 초. 형식이 다르면 Abort."""
    try:
        v = [float(x) for x in text.split(",")]
    except ValueError:
        v = []
    if len(v) != 3 or any(x < 0 for x in v):
        raise Abort("--p1-split 은 '적용초,ssh대기초,초기설정대기초' 형식 (예: 22,19,58)")
    return v[0], v[1], v[2]


def cmd_vm_up(ctx, args):
    ctx.load_ips()
    if args.finish:
        if "restore" not in ctx.ips:
            raise Abort("임시 VM 이 없음 (--finish 는 이미 만들어진 VM 의 확인만 마침)")
        t_apply, t_ssh, t_ci = parse_p1_split(args.p1_split or "")
        rep = Report(ctx, "vm-up-finish")
        rep.say("[참고] P1 값은 앞서 같은 vm-up 실행의 콘솔 출력(확인 단계 오류 전)에서 옮겨 받은 값 (apply %.0f + ssh 대기 %.0f + 초기 설정 대기 %.0f)" % (t_apply, t_ssh, t_ci))
        return vm_checks(ctx, rep, t_apply, t_ssh, t_ci, t_apply + t_ssh + t_ci)
    if "restore" in ctx.ips:
        raise Abort("임시 VM 이 이미 있음 (vm-down 먼저, 또는 확인만 마치려면 --finish --p1-split)")
    rep = Report(ctx, "vm-up")
    with tempfile.TemporaryDirectory(prefix="lk-tfplan-") as d:
        planfile = os.path.join(d, "restore.tfplan")
        summary = tf_plan_checked(["-var", "restore_test_vm=true"], "cloudstack_instance.restore[0]", "create", planfile)
        rep.say("plan: %s (임시 VM 1대 생성만, 다른 변경 없음)" % summary)
        if not args.apply:
            rep.say("확인했으면 같은 명령 끝에 --apply 를 붙여 실행 (plan 파일은 저장소 밖 임시 폴더에 만들었다가 지움)")
            return 0
        t0 = time.monotonic()
        r = tf(["apply", "-input=false", "-no-color", planfile])
        t_apply = time.monotonic() - t0
        if r.returncode != 0:
            raise Abort("terraform apply 실패: " + r.stderr.strip()[:300])
    ctx.load_ips(need_restore=True)
    t_ssh = wait_ssh(ctx, 420)
    t_mid = time.monotonic()
    ctx.ssh("restore", "sudo cloud-init status --wait", timeout=900)
    t_ci = time.monotonic() - t_mid
    p1 = time.monotonic() - t0
    rep.say("[실행] 임시 VM 생성 완료. P1 = %.0f초 (terraform apply %.0f + ssh 접속 대기 %.0f + 초기 설정 대기 %.0f, 이 PC 시계 경과)" % (p1, t_apply, t_ssh, t_ci))
    return vm_checks(ctx, rep, t_apply, t_ssh, t_ci, p1)


def cmd_vm_down(ctx, args):
    ctx.load_ips()
    rep = Report(ctx, "vm-down")
    if "restore" not in ctx.ips:
        raise Abort("임시 VM 이 없음")
    with tempfile.TemporaryDirectory(prefix="lk-tfplan-") as d:
        planfile = os.path.join(d, "down.tfplan")
        summary = tf_plan_checked([], "cloudstack_instance.restore[0]", "delete", planfile)
        rep.say("plan: %s (임시 VM 1대 삭제만, 다른 변경 없음)" % summary)
        if not args.apply:
            rep.say("확인했으면 같은 명령 끝에 --apply 를 붙여 실행")
            return 0
        r = tf(["apply", "-input=false", "-no-color", planfile])
        if r.returncode != 0:
            raise Abort("terraform apply 실패: " + r.stderr.strip()[:300])
    r = tf(["plan", "-input=false", "-no-color", "-detailed-exitcode"])
    ok = r.returncode == 0
    rep.say("[%s] 삭제 뒤 terraform plan 차이 %s (종료 코드 %d, 0 이 차이 없음)" % ("OK" if ok else "NG", "없음" if ok else "있음", r.returncode))
    try:
        os.remove(KNOWN_HOSTS)
    except FileNotFoundError:
        pass
    rep.save()
    return 0 if ok else 1


# ---------------------------------------------------------------- 표식 DB·기록기

def writer_state(ctx):
    rc, out, _, _ = ctx.ssh("db-1", "systemctl is-active %s" % WRITER, timeout=30)
    return out.strip() or "없음"


def cmd_probe_setup(ctx, args):
    ctx.load_ips()
    rep = Report(ctx, "probe-setup")
    exists = ctx.psql("db-1", "SELECT count(*) FROM pg_database WHERE datname = 'backup_probe'")
    rep.say("현재: backup_probe DB %s" % ("있음" if exists == "1" else "없음"))
    if not args.apply:
        rep.say("plan: db-1 에 DB backup_probe 와 표 marks(n bigserial, written_at default clock_timestamp()) 를 만든다 (동기 복제로 db-2 에도 반영됨, 용량은 무시할 만큼 작음)")
        rep.say("확인했으면 같은 명령 끝에 --apply 를 붙여 실행")
        return 0
    if exists != "1":
        ctx.psql("db-1", "CREATE DATABASE backup_probe")
    ctx.psql("db-1", "CREATE TABLE IF NOT EXISTS marks(n bigserial primary key, written_at timestamptz not null default clock_timestamp())", db="backup_probe")
    got = ctx.psql("db-1", "SELECT count(*) FROM information_schema.tables WHERE table_name = 'marks'", db="backup_probe")
    ok = got == "1"
    rep.say("[%s] backup_probe.marks 표 확인" % ("OK" if ok else "NG"))
    rep.save()
    return 0 if ok else 1


def cmd_probe_teardown(ctx, args):
    ctx.load_ips()
    rep = Report(ctx, "probe-teardown")
    rep.say("현재: 기록기 %s" % writer_state(ctx))
    if not args.apply:
        rep.say("plan: 기록기 정지(있으면) → DB backup_probe 삭제")
        rep.say("확인했으면 같은 명령 끝에 --apply 를 붙여 실행")
        return 0
    ctx.ssh("db-1", "sudo systemctl stop %s" % WRITER, timeout=60)
    ctx.psql("db-1", "DROP DATABASE IF EXISTS backup_probe")
    left = ctx.psql("db-1", "SELECT count(*) FROM pg_database WHERE datname = 'backup_probe'")
    ok = left == "0"
    rep.say("[%s] backup_probe 삭제 확인" % ("OK" if ok else "NG"))
    rep.save()
    return 0 if ok else 1


def start_writer(ctx):
    inner = ('while :; do psql -X -Atq -d backup_probe -c "INSERT INTO marks DEFAULT VALUES" > /dev/null || exit 1; sleep 1; done')
    cmd = "sudo systemd-run --unit=%s --collect --property=User=postgres /bin/bash -c %s" % (WRITER, shlex.quote(inner))
    rc, out, err, _ = ctx.ssh("db-1", cmd, timeout=60)
    if rc != 0:
        raise Abort("기록기를 시작하지 못함: " + ctx.mask(err.strip()[:200]))


# ---------------------------------------------------------------- capture

def precheck_capture(ctx, rep):
    r1 = ctx.psql("db-1", "SELECT pg_is_in_recovery()")
    r2 = ctx.psql("db-2", "SELECT pg_is_in_recovery()")
    sync = ctx.psql("db-1", "SELECT sync_state FROM pg_stat_replication WHERE application_name = 'db2'")
    rcv = ctx.ssh("db-2", "systemctl is-active %s" % RECEIVER, timeout=30)[1].strip()
    probe = ctx.psql("db-1", "SELECT count(*) FROM pg_database WHERE datname = 'backup_probe'")
    rep.say("db-1 recovery=%s(f), db-2 recovery=%s(t), 복제=%s(sync), 수신기=%s(active), backup_probe=%s(1)" % (r1, r2, sync, rcv, probe))
    if not (r1 == "f" and r2 == "t" and sync == "sync" and rcv == "active" and probe == "1"):
        raise Abort("역할·복제·수신기·표식 DB 상태가 예상과 다름 (probe-setup 이나 setup-backup.sh status 확인)")
    base = ctx.ssh("db-2", "sudo ls -1 %s/base | grep -E '^[0-9]{8}-[0-9]{6}$' | sort | tail -1" % BK, timeout=30)[1].strip()
    if not BASE_RE.match(base):
        raise Abort("기준 백업이 없음 → setup-backup.sh base")
    rep.say("기준 백업 이름표: %s" % base)
    return base


def cmd_capture(ctx, args):
    ctx.load_ips()
    rep = Report(ctx, "capture")
    base = precheck_capture(ctx, rep)
    rep.say("현재 기록기: %s" % writer_state(ctx))
    if not args.apply:
        rep.say("plan: (1) 기록기 시작(1초에 1건) → 표식 20건 이상 대기 (2) 복제 지연 5회 표본 (3) 수신기 정지 → 기록기 정지 (이 PC 시계로 각각 기록)")
        rep.say("      (4) db-1 의 마지막 표식·표 내용 해시 기록 (5) setup-backup.sh seal --apply 로 자료 고정 (6) db-1 해시 한 번 더")
        rep.say("      이 뒤 수신기는 멈춘 채 남는다 (복원 시험 후 setup-backup.sh remove). 확인했으면 같은 명령 끝에 --apply")
        return 0
    if writer_state(ctx) != "active":
        start_writer(ctx)
    t0 = time.monotonic()
    while time.monotonic() - t0 < 90:
        m = parse_marks(ctx.psql("db-1", PROBE_SQL, db="backup_probe"))
        if m and m["count"] >= 20:
            break
        time.sleep(3)
    else:
        raise Abort("표식이 90초 안에 20건이 되지 않음 (기록기 확인)")
    rep.say("[실행] 기록기 동작 확인: 표식 %d건" % m["count"])
    lag = []
    for _ in range(5):
        lag.append(ctx.psql("db-1", "SELECT coalesce(flush_lag::text, '-') || ' / ' || pg_wal_lsn_diff(sent_lsn, flush_lsn) FROM pg_stat_replication WHERE application_name = 'lk_backup'"))
        time.sleep(1)
    rep.say("[참고] lk_backup 복제 지연 표본(flush_lag / 보낸-받은 바이트): " + "; ".join(lag))
    s = time.time()
    m0 = time.monotonic()
    rc, out, err, _ = ctx.ssh("db-2", "sudo systemctl stop %s" % RECEIVER, timeout=60)
    t_recv = time.time()
    if rc != 0:
        raise Abort("수신기 정지 실패: " + ctx.mask(err.strip()[:200]))
    rc, out, err, _ = ctx.ssh("db-1", "sudo systemctl stop %s" % WRITER, timeout=60)
    t_writer = time.time()
    if rc != 0:
        raise Abort("기록기 정지 실패 (수신기는 이미 멈춤): " + ctx.mask(err.strip()[:200]))
    delay = time.monotonic() - m0
    rep.say("[실행] 수신기 정지 %s KST → 기록기 정지 %s KST (이 PC 시계, 정지 명령 사이 경과 %.1f초 = 절차가 만든 간격의 상한 근거)" % (kst(t_recv), kst(t_writer), delay))
    src_marks = parse_marks(ctx.psql("db-1", PROBE_SQL, db="backup_probe"))
    rc, out, _ = ctx.script("db-1", "hashes")
    src_hash1 = parse_hashes(parse_kv(out))
    rep.say("[실행] db-1 마지막 표식 번호 %d (표식 %d건, db-1 시계 값은 result.json)" % (src_marks["max"], src_marks["count"]))
    r = subprocess.run(["bash", str(SETUP_SH), "seal", ctx.ips["db-1"], ctx.ips["db-2"], "--apply"], capture_output=True, text=True)
    rep.raw("seal-output.txt", r.stdout + r.stderr)
    if r.returncode != 0:
        raise Abort("seal 실패 (수신기·기록기는 이미 멈춤, seal-output.txt 확인 후 setup-backup.sh seal 을 다시 실행할 수 있음)")
    seal_base = re.search(r"^SEAL_BASE (\S+)$", r.stdout, re.M)
    manifest = re.search(r"^\s*MANIFEST (\S+)$", r.stdout, re.M)
    files = re.search(r"^\s*FILES (\d+)$", r.stdout, re.M)
    if not (seal_base and manifest and BASE_RE.match(seal_base.group(1)) and MANIFEST_RE.match(manifest.group(1))):
        raise Abort("seal 출력에서 기준 백업 이름·manifest 경로를 읽지 못함")
    rep.say("[OK] seal 통과: 기준 백업 %s, manifest 파일 %s개" % (seal_base.group(1), files.group(1) if files else "?"))
    rc, out, _ = ctx.script("db-1", "hashes")
    src_hash2 = parse_hashes(parse_kv(out))
    src_marks2 = parse_marks(ctx.psql("db-1", PROBE_SQL, db="backup_probe"))
    changed = src_marks2["max"] != src_marks["max"]
    rep.say("[%s] 정지 뒤 db-1 표식이 늘지 않음 (기록기 정지 확인)" % ("NG" if changed else "OK"))
    rep.data = {"base": seal_base.group(1), "manifest": manifest.group(1), "src_marks": src_marks, "src_hash_before": src_hash1,
                "src_hash_after_seal": src_hash2, "recv_stop_epoch": round(t_recv, 3), "writer_stop_epoch": round(t_writer, 3),
                "procedure_gap_seconds_mac": round(delay, 2), "lag_samples": lag}
    write_pointer({"capture": {"dir": rep.dir.name, "base": seal_base.group(1), "manifest": manifest.group(1),
                               "src_marks": src_marks, "src_hash_before": src_hash1, "src_hash_after_seal": src_hash2}})
    rep.save()
    return 1 if changed else 0


# ---------------------------------------------------------------- restore

def transfer(ctx, base, manifest):
    src = ["ssh"] + ctx.opts("db-2") + ["ubuntu@" + ctx.ips["db-2"], "sudo tar -C %s -cf - base/%s wal" % (BK, base)]
    dst = ["ssh"] + ctx.opts("restore") + ["ubuntu@" + ctx.ips["restore"], "sudo tar -C %s --no-same-owner -xf -" % WORK]
    t0 = time.monotonic()
    ps = subprocess.Popen(src, stdout=subprocess.PIPE)
    pd = subprocess.Popen(dst, stdin=ps.stdout)
    ps.stdout.close()
    rd = pd.wait()
    rs = ps.wait()
    rc, out, err, _ = ctx.ssh("db-2", "sudo cat %s" % manifest, timeout=60)
    if rc != 0:
        raise Abort("manifest 를 읽지 못함")
    rc2, _, _, _ = ctx.ssh("restore", "sudo tee %s/manifest.sha256 > /dev/null" % WORK, data=out.encode("utf-8"), timeout=60)
    return rs == 0 and rd == 0 and rc2 == 0, time.monotonic() - t0


def cmd_restore(ctx, args):
    ctx.load_ips(need_restore=True)
    cap = read_pointer().get("capture")
    if not cap:
        raise Abort("고정된 자료가 없음 → capture 먼저")
    mode = args.inject
    if mode and mode not in INJECTS:
        raise Abort("알 수 없는 고장 주입 방식: %s (%s)" % (mode, ", ".join(INJECTS)))
    rep = Report(ctx, "restore" + ("-" + mode if mode else ""))
    base, manifest = cap["base"], cap["manifest"]
    rc, out, _ = ctx.script("restore", "guard")
    rep.say("대상 확인: %s" % out.strip())
    if rc != 0:
        raise Abort("임시 VM 이 대상 확인을 통과하지 못함")
    rep.say("고정 자료: 기준 백업 %s (capture 기록 %s)" % (base, cap["dir"]))
    if not args.apply:
        rep.say("plan: P2a 전송(db-2 → 이 PC 파이프 → 임시 VM, 이 PC 에 파일을 남기지 않음) → P2b 검증(해시·파일 목록)"
                + (" → 고장 주입(%s) 후 검증" % mode if mode else "") + " → P3 복원 → P4 확인 → db-1 값과 비교")
        rep.say("      임시 VM 의 PostgreSQL 데이터를 지우고 다시 만든다 (임시 VM 에만). 확인했으면 같은 명령 끝에 --apply")
        return 0
    steps = {}
    ok_all = True
    rc, out, _ = ctx.script("restore", "prepare", [WORK])
    rep.say("[%s] prepare: %s" % ("OK" if rc == 0 else "NG", out.strip()))
    if rc != 0:
        raise Abort("작업 폴더 준비 실패")
    ok, sec = transfer(ctx, base, manifest)
    steps["p2a"] = round(sec, 2)
    rep.say("[%s] P2a 전송 %.1f초 (이 PC 시계)" % ("OK" if ok else "NG", sec))
    if not ok:
        raise Abort("전송 실패")
    if mode:
        rc, out, _ = ctx.script("restore", "inject", [mode, WORK, base])
        rep.say("[주입] %s" % (out.strip().splitlines()[-1] if out.strip() else "출력 없음"))
        if rc != 0:
            raise Abort("고장 주입 단계가 실패 (%s)" % mode)
    rc, out, sec = ctx.script("restore", "verify-set", [WORK])
    steps["p2b"] = round(sec, 2)
    vs_ok = rc == 0 and "SET_OK" in out
    steps["verify-set"] = {"ok": vs_ok}
    rep.say("[%s] P2b 검증 %.1f초: %s" % ("OK" if vs_ok else "NG", sec, ctx.mask(out.strip().splitlines()[0] if out.strip() else "")))
    rep.raw("verify-set.txt", out)
    if not vs_ok and not mode:
        raise Abort("검증 실패 — 정상 시험에서는 복원하지 않고 멈춤 (verify-set.txt)")
    rc, out, sec = ctx.script("restore", "restore", [WORK, base, "600"], timeout=900)
    steps["p3_mac"] = round(sec, 2)
    kv = parse_kv(out)
    rep.raw("restore-output.txt", out)
    promoted = rc == 0 and first(kv, "PROMOTED") == "yes" and "REPLAY_OK" in kv
    rep.say("[%s] P3 복원 %.1f초 (이 PC 시계 ssh 전체), 복원 VM 안 시계: 준비 %s초·복사 %s초·복구 %s초" % (
        "OK" if promoted else "NG", sec, first(kv, "T_WAL_STAGE", "?"), first(kv, "T_COPY", "?"), first(kv, "T_RECOVER", "?")))
    if not promoted:
        rep.say("      %s" % ctx.mask(" / ".join(l.strip() for l in out.strip().splitlines()[-3:])))
    rc, out, sec = ctx.script("restore", "check")
    steps["p4"] = round(sec, 2)
    rep.raw("check-output.txt", out)
    ck = parse_kv(out)
    checks = {k: first(ck, k) for k in ("IN_RECOVERY", "WRITE_OK", "STANDBY_SIGNAL", "PRIMARY_CONNINFO", "LISTEN", "REACH_DB1")}
    steps["check"] = {"WRITE_OK": checks["WRITE_OK"]}
    good = {"IN_RECOVERY": "f", "WRITE_OK": "yes", "STANDBY_SIGNAL": "absent", "PRIMARY_CONNINFO": "empty"}
    check_ok = all(checks[k] == v for k, v in good.items()) and (checks["LISTEN"] or "").startswith("loopback-only") \
        and (checks["REACH_DB1"] or "").split(" ")[0] in ("blocked", "refused")
    rep.say("[%s] P4 확인 %.1f초: %s" % ("OK" if check_ok else "NG", sec, ", ".join("%s=%s" % (k, v) for k, v in checks.items())))
    restored_marks = parse_marks(first(ck, "MARKS"))
    rpo = rpo_numbers(cap["src_marks"], restored_marks)
    verdict, detail = judge_hashes(cap["src_hash_before"], cap["src_hash_after_seal"], parse_hashes(ck))
    rep.say("[%s] 표 내용 비교: %s" % ({"일치": "OK", "불일치": "NG", "비교 불가": "보류"}[verdict], verdict))
    for d in detail:
        rep.say("      " + d)
    rep.say("[참고] 표식: db-1 마지막 번호 %d, 복원본 %s → 잃은 표식 %s건, db-1 시계 값 차이 %s초 (%s)" % (
        cap["src_marks"]["max"], restored_marks["max"] if restored_marks else "없음", rpo.get("lost_markers"), rpo.get("lost_seconds_db1_clock"), rpo["note"]))
    rto_a = steps["p2a"] + steps["p2b"] + steps["p3_mac"] + steps["p4"]
    up = read_pointer().get("vm_up", {})
    rep.say("[참고] RTO-A(P2a+P2b+P3+P4, DB 복원 완료까지, 이 PC 시계 경과) = %.1f초" % rto_a
            + ("" if not up else ", RTO-B(+P1 %.0f초) = %.1f초" % (up["p1_seconds"], rto_a + up["p1_seconds"])))
    if mode:
        flagged, why = judge_inject(mode, steps)
        rep.say("[%s] 고장 주입 시험(%s): %s → %s" % ("OK" if flagged else "NG", mode, why, "도구가 고장을 잡음" if flagged else "도구가 잘못 통과함"))
        ok_all = flagged
        rep.say("      (고장 주입 결과이므로 위 복원 수치는 정상 결과가 아님)")
    else:
        mk_ok = marks_pass(rpo)
        rep.say("[%s] 표식 확인: %s" % ("OK" if mk_ok else "NG", "복원본에 표식이 있고 1번부터 연속, db-1 보다 앞서지 않음" if mk_ok else "복원본에 표식이 없거나 번호가 이상함 (%s)" % rpo["note"]))
        ok_all = vs_ok and promoted and check_ok and verdict == "일치" and mk_ok
        rep.say("판정: %s" % ("통과 (DB 복원 완료까지, 서비스 복구는 범위 밖)" if ok_all else "실패 또는 보류 (위 NG·보류 확인)"))
    rep.data = {"steps": steps, "checks": checks, "marks_restored": restored_marks, "rpo": rpo, "hash_verdict": verdict,
                "rto_a_seconds": round(rto_a, 1), "inject": mode, "pass": ok_all}
    rep.save()
    return 0 if ok_all else 1


# ---------------------------------------------------------------- guard-test

def cmd_guard_test(ctx, args):
    ctx.load_ips(need_restore=True)
    rep = Report(ctx, "guard-test")
    rep.say("(복원본 DB 가 그대로인지 보려면 restore 시험 뒤에 실행)")
    rep.say("plan: (a) 임시 VM: guard 통과 확인, 역할 파일을 일부러 틀리게(임시 파일) 하면 guard·prepare·restore 가 거부(종료 코드 1·2)하고 기존 복원본이 그대로인지,"
            " 주소를 운영 VM 주소로 속이면 guard 가 거부하는지")
    if args.include_prod_guard:
        rep.say("      (b) db-1·db-2 에 읽기 전용 guard 단계만 실행해 거부(종료 코드 1)되는지 (restore 등 다른 단계는 운영 VM 에 보내지 않음)")
    if not args.apply:
        rep.say("확인했으면 같은 명령 끝에 --apply 를 붙여 실행")
        return 0
    ok_all = True

    def expect(label, rc_got, want, out):
        nonlocal ok_all
        good = rc_got in want
        ok_all = ok_all and good
        rep.say("[%s] %s → 종료 코드 %s (기대 %s): %s" % ("OK" if good else "NG", label, rc_got, "/".join(map(str, want)), ctx.mask(out.strip().splitlines()[0] if out.strip() else "")))

    rc, out, _ = ctx.script("restore", "guard")
    expect("임시 VM, 정상 guard", rc, (0,), out)
    snap_cmd = "sudo -u postgres psql -X -Atq -d postgres -c 'SELECT 1' && sudo ls /var/lib/postgresql/16/main | wc -l"
    snap_before = ctx.ssh("restore", snap_cmd, timeout=60)[1].strip()
    ctx.ssh("restore", "echo wrong | sudo tee /tmp/lk-role-wrong > /dev/null", timeout=30)
    wrong = {"LK_ROLE_FILE": "/tmp/lk-role-wrong"}
    for phase, a in (("guard", []), ("prepare", [WORK]), ("restore", [WORK, "x", "10"])):
        rc, out, _ = ctx.script("restore", phase, a, env=wrong)
        expect("임시 VM, 역할 파일 틀림, %s" % phase, rc, (1, 2), out)
    rc, out, _ = ctx.script("restore", "guard", env={"LK_SELF_IPS": ctx.ips["db-1"]})
    expect("임시 VM, 주소가 운영 VM 과 같다고 속임", rc, (1,), out)
    rc, out, _ = ctx.script("restore", "guard", env={"LK_FORBID": " "})
    expect("임시 VM, 운영 주소 목록이 비어 있음", rc, (1,), out)
    snap_after = ctx.ssh("restore", snap_cmd, timeout=60)[1].strip()
    same = snap_before == snap_after and snap_before != ""
    ok_all = ok_all and same
    rep.say("[%s] 거부 뒤 복원본 DB 가 그대로 (접속·파일 수 %s → %s)" % ("OK" if same else "NG", snap_before.replace("\n", " "), snap_after.replace("\n", " ")))
    ctx.ssh("restore", "sudo rm -f /tmp/lk-role-wrong", timeout=30)
    if args.include_prod_guard:
        for name in ("db-1", "db-2"):
            rc, out, _ = ctx.script(name, "guard")
            expect("%s, 읽기 전용 guard 만" % name, rc, (1,), out)
    rep.data = {"pass": ok_all}
    rep.save()
    return 0 if ok_all else 1


def cmd_status(ctx, args):
    ctx.load_ips()
    print("임시 VM:", "있음" if "restore" in ctx.ips else "없음")
    print("기록기:", writer_state(ctx))
    print("수신기:", ctx.ssh("db-2", "systemctl is-active %s" % RECEIVER, timeout=30)[1].strip() or "없음")
    print("backup_probe:", "있음" if ctx.psql("db-1", "SELECT count(*) FROM pg_database WHERE datname = 'backup_probe'") == "1" else "없음")
    p = read_pointer()
    print("최근 vm-up:", p.get("vm_up", {}).get("dir", "없음"), "/ 최근 capture:", p.get("capture", {}).get("dir", "없음"))
    return 0


COMMANDS = {"status": cmd_status, "probe-setup": cmd_probe_setup, "probe-teardown": cmd_probe_teardown, "vm-up": cmd_vm_up,
            "vm-down": cmd_vm_down, "capture": cmd_capture, "restore": cmd_restore, "guard-test": cmd_guard_test}


def main(argv=None):
    ap = argparse.ArgumentParser(description="백업 → 임시 VM 복원 시험 진행기")
    ap.add_argument("command", choices=sorted(COMMANDS))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--inject", default=None)
    ap.add_argument("--include-prod-guard", action="store_true")
    ap.add_argument("--finish", action="store_true")
    ap.add_argument("--p1-split", default=None)
    args = ap.parse_args(argv)
    ctx = Ctx()
    try:
        return COMMANDS[args.command](ctx, args)
    except Abort as e:
        print("중단: %s" % ctx.mask(str(e)))
        return 2
    except KeyboardInterrupt:
        print("중단(Ctrl-C): 진행 중이던 단계 이후 상태는 status 로 확인")
        return 130


if __name__ == "__main__":
    sys.exit(main())
