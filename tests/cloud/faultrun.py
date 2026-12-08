"""장애 시험 진행기 (클라우드). 사용자 PC 에서 실행 (VPN 연결, python3 표준 라이브러리만 사용)

  CTRL=<컨트롤 노드 IP> IMAGE=<digest 고정 이미지> python3 tests/cloud/faultrun.py <명령> [옵션] [--apply]

명령
  bulk  --fault item|net   장애 중 대량 발송: 모의 결제사(k6 VM)가 초당 RATE 건으로 N건을 보내는 도중 장애를 넣고,
                           대기열이 쌓이는지·실제로 전달이 실패하는지(재시도 지표) 본 뒤 복구 → 전부 지급·대조.
                           item = item-server 중단(item-stop/item-start)
                           net  = dispatcher → item-server 통신만 차단(net-cut/net-restore). item-server 는 살아 있어야 함
  s1    --user <새 ID> --expect <건수>
                           S1 시연 진행: item-stop → (사람이 상점에서 구매) → 대기 확인 → item-start → 전부 지급 → 대조.
                           단계마다 Enter 로 넘어가고, 시각·대기열·재시도 지표를 기록한다 (캡처는 사람이 한다)
  node  --node <워커 노드 이름>
                           워커 1대 장애: 발송 도중 대상 워커를 재부팅(sudo systemctl reboot)하고, 노드·앱 Pod 상태와 대기열을
                           2초마다 기록. 재부팅 확인(boot_id 바뀜)·노드 Ready·앱 각 2/2 로 돌아오면 전부 지급 → 대조.
                           복구 명령은 없다(노드가 스스로 돌아옴). 돌아오지 않으면 멈추고 할 일을 알려 준다
  db                       DB primary 장애 → 수동 전환: 발송 도중 '이미 2xx 를 받은 목록'을 받아 저장한 뒤 db-1 을 차단(immediate 정지,
                           자동 시작 막음)하고 db-2 를 승격(config/db/failover.sh). 이 PC 가 2초마다 서명한 시험 주문(probe)을 보내
                           접수 재개·지급 재개를 같은 시계로 잰다. 승격한 db-2 에 장애 전 2xx 목록이 모두 있는지 확인 → 전부 지급 → 대조.
                           끝나면 db-2 단독 운영 상태로 멈춘다 (재합류·원래 역할 복귀는 failover.sh 로 따로). 옛 primary 를 자동으로 켜지 않는다
  shop-reconcile --user <ID> --expect <건수>
                           상점 발송 기록(shop /admin/ledger)으로 그 사용자의 주문을 주문 ID별로 대조 (장애 없음)

공통 형식
  - --apply 가 없으면 plan: 읽기 전용 사전 확인과 할 일 목록만 보여 주고 끝난다 (클러스터를 바꾸지 않음)
  - 판정은 "실제로 보이는 것"으로 한다: 장애 명령이 성공했다는 출력이 아니라
    장애 동안 지급 완료 수가 멈췄는지, 대기열이 늘었는지, 재시도 지표가 늘었는지, 복구 후 전부 지급·대조 일치인지
  - 장애를 넣은 뒤 오류·중단(Ctrl-C)이 나면 복구 명령을 자동으로 한 번 실행하고, 결과를 기록에 남긴 뒤 실패로 끝난다
  - 결과: tests/cloud/results/<RUN_ID>/ (report.md, timeline.tsv, polls.tsv, obs.json, ledger.jsonl, reconcile.json)
    파일에 IP·비밀 값을 쓰지 않는다. 시각은 이 PC 시계(KST), 주문의 접수·지급 시각은 DB 시계

macOS 기본 python3(3.9)에서 돌도록 표준 라이브러리와 3.9 문법만 쓴다.
"""
import argparse
import json
import os
import re
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
USER_RE = re.compile(r"^[A-Za-z0-9_-]{3,32}$")
RETRY_QUERY = 'sum(lk_dispatch_attempts_total{result="retry"})'
FAULTS = {"item": ("item-stop", "item-start"), "net": ("net-cut", "net-restore")}
NODE_APPS = (("receiver", "lootkeeper"), ("dispatcher", "lootkeeper"), ("status-api", "lootkeeper"), ("item-server", "game"))
NODE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,62}$")
WORKER_KNOWN_HOSTS = "/tmp/lk-worker-known-hosts"
LB_LOG = "/var/log/nginx/lootkeeper.access.log"


class Abort(Exception):
    """사전 조건이 맞지 않거나 진행 중 확인이 실패해 멈춘다 (판정 실패와 구분)."""


def kst(t):
    return time.strftime("%H:%M:%S", time.gmtime(t + 9 * 3600))


def db_epoch(iso):
    """status-api 의 시각(시간대 포함 ISO 문자열) → epoch. DB 시간대가 UTC 여도 KST 로 맞춰 표시하기 위해."""
    if not iso:
        return None
    from datetime import datetime
    return datetime.fromisoformat(iso).timestamp()


def waiting(q):
    return q["counts"]["pending"] + q["counts"]["in_flight"]


def total(q):
    """DB 에 저장된 전체 이벤트 수. 두 시점의 차이 = 그사이 접수된 건수 (시계 차이와 무관)."""
    return sum(q["counts"][k] for k in ("pending", "in_flight", "delivered", "dead"))


# ---------------------------------------------------------------- 기록

class Recorder:
    def __init__(self, out):
        self.out = Path(out)
        self.out.mkdir(parents=True, exist_ok=True)
        self.rows = []
        self.polls = []
        (self.out / "timeline.tsv").write_text("epoch\tKST\t단계\n", encoding="utf-8")
        (self.out / "polls.tsv").write_text("epoch\tKST\tdelivered\twaiting\tdead\n", encoding="utf-8")

    def mark(self, what):
        t = time.time()
        self.rows.append({"t": round(t, 3), "kst": kst(t), "what": what})
        with open(self.out / "timeline.tsv", "a", encoding="utf-8") as f:
            f.write(f"{t:.3f}\t{kst(t)}\t{what}\n")
        print(f"[{kst(t)} KST] {what}", flush=True)
        return t

    def poll(self, q):
        t = time.time()
        c = q["counts"]
        row = {"t": round(t, 3), "delivered": c["delivered"], "waiting": waiting(q), "dead": c["dead"]}
        self.polls.append(row)
        with open(self.out / "polls.tsv", "a", encoding="utf-8") as f:
            f.write(f"{t:.3f}\t{kst(t)}\t{c['delivered']}\t{waiting(q)}\t{c['dead']}\n")
        return row

    def save(self, name, data):
        path = self.out / name
        if isinstance(data, str):
            path.write_text(data, encoding="utf-8")
        else:
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return path


# ---------------------------------------------------------------- 클라우드 연결부

class CloudOps:
    """클라우드에서 실제로 보고 바꾸는 일. 로컬 시험(tests/local/test_faultrun.py)은 같은 이름의 메서드를 가진 LocalOps 로 바꿔 끼운다."""

    SSH_OPT = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "LogLevel=ERROR"]
    via = "클라우드, 결제 알림·상태 조회는 lb(https, 시험용 CA 검증) 경유"

    def __init__(self, need_image=True):
        self.ctrl = os.environ.get("CTRL", "")
        if not self.ctrl:
            raise Abort("CTRL(컨트롤 노드 IP) 환경 변수가 필요합니다")
        self.image = os.environ.get("IMAGE", "")
        if need_image and not re.fullmatch(r"ghcr\.io/[a-z0-9._-]+/lootkeeper@sha256:[0-9a-f]{64}", self.image):
            raise Abort("IMAGE 는 digest 로 고정한 주소여야 합니다 (ghcr.io/<owner>/lootkeeper@sha256:...)")
        out = subprocess.run(["terraform", f"-chdir={ROOT / 'terraform'}", "output", "-json", "vm_ips"],
                             capture_output=True, text=True, check=True).stdout
        vms = json.loads(out)
        self.lb, self.k6 = vms["lb"], vms["k6"]
        self.db1, self.db2 = vms["db-1"], vms["db-2"]
        self.ca = ROOT / "secrets" / "tls" / "ca.crt"
        if not self.ca.is_file():
            raise Abort("secrets/tls/ca.crt 없음 (config/tls/make-certs.sh)")
        self.ctx = ssl.create_default_context(cafile=str(self.ca))
        self.k6_ready = False

    # 원격 실행. 실패하면 stderr 마지막 줄과 함께 멈춘다 (실패를 숨기지 않음)
    def _ssh(self, host, cmd, stdin=None, timeout=120):
        r = subprocess.run(["ssh", *self.SSH_OPT, host, cmd], input=stdin, capture_output=True, text=True,
                           timeout=timeout)
        if r.returncode != 0:
            last = (r.stderr.strip().splitlines() or ["(stderr 없음)"])[-1]
            raise Abort(f"원격 명령 실패 (종료 코드 {r.returncode}): {last}")
        return r.stdout

    def _scp(self, *args):
        subprocess.run(["scp", "-q", *self.SSH_OPT, *args], check=True)

    def _get(self, path, allow_404=False):
        try:
            with urllib.request.urlopen(f"https://{self.lb}{path}", context=self.ctx, timeout=8) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if allow_404 and e.code == 404:
                return None
            raise Abort(f"lb 경유 조회 실패: {path.split('?')[0]} → HTTP {e.code}")

    def queue(self):
        return self._get("/status/summary")

    def order_status(self, event_id):
        return self._get(f"/status/{event_id}", allow_404=True)

    def inventory(self, user):
        d = self._get(f"/shop/api/inventory/{user}")
        return {i["item_id"]: i["qty"] for i in d["items"]}

    def item_ready(self):
        v = self._ssh(f"cloud@{self.ctrl}",
                      "kubectl -n game get deploy item-server -o jsonpath='{.status.readyReplicas}'").strip()
        return int(v) if v else 0

    def retry_total(self):
        q = urllib.parse.quote(RETRY_QUERY, safe="")
        raw = self._ssh(f"cloud@{self.ctrl}", "kubectl -n monitoring exec deploy/prometheus -- "
                        f"wget -qO- 'http://localhost:9090/api/v1/query?query={q}'")
        d = json.loads(raw)
        res = d.get("data", {}).get("result", [])
        if d.get("status") != "success" or len(res) != 1:
            raise Abort(f"Prometheus 재시도 지표를 읽지 못함 (status={d.get('status')}, 결과 {len(res)}개)")
        return float(res[0]["value"][1])

    def fault(self, cmd):
        r = subprocess.run(["bash", str(ROOT / "tests" / "demo" / "fault.sh"), cmd], capture_output=True, text=True,
                           env={**os.environ, "CTRL": self.ctrl}, timeout=300)
        if r.returncode != 0:
            raise Abort(f"fault.sh {cmd} 실패 (종료 코드 {r.returncode}): {(r.stderr or r.stdout).strip()[-300:]}")
        return r.stdout

    def shop_ledger(self, user):
        r = subprocess.run(["bash", str(ROOT / "tests" / "demo" / "fault.sh"), "ledger", user], capture_output=True,
                           text=True, env={**os.environ, "CTRL": self.ctrl}, timeout=120)
        if r.returncode != 0:
            raise Abort(f"fault.sh ledger 실패 (종료 코드 {r.returncode}): {r.stderr.strip()[-300:]}")
        return [json.loads(line) for line in r.stdout.splitlines() if line.strip()]

    def _prep_k6(self):
        if self.k6_ready:
            return
        k6 = f"ubuntu@{self.k6}"
        self._ssh(k6, "mkdir -p ~/lk/app/lootkeeper ~/lk/tests/tools ~/lk/runs && "
                      "{ test -x ~/lk-venv/bin/python || python3 -m venv ~/lk-venv; } && "
                      "~/lk-venv/bin/pip install -q 'httpx==0.29.0' 'psycopg[binary]==3.3.9' 'psycopg-pool==3.3.3'",
                  timeout=300)
        self._scp(str(ROOT / "app/lootkeeper/__init__.py"), str(ROOT / "app/lootkeeper/common.py"),
                  f"{k6}:lk/app/lootkeeper/")
        self._scp(str(ROOT / "tests/tools/mock_provider.py"), f"{k6}:lk/tests/tools/")
        wh = ROOT / "secrets" / "webhook.env"
        if subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", str(wh)]).returncode != 0:
            raise Abort("secrets/webhook.env 가 Git 무시 대상이 아님")
        secret = ""
        for line in wh.read_text(encoding="utf-8").splitlines():
            if line.startswith("WEBHOOK_SECRET="):
                secret = line.split("=", 1)[1].strip()
        if not secret:
            raise Abort("secrets/webhook.env 에 WEBHOOK_SECRET 이 없음")
        # 키는 ssh 표준 입력으로 넘겨 k6 VM 의 ~/lk/webhook.secret(권한 600)에 저장한다.
        # 명령 인자·화면·로그·저장소에는 나오지 않는다 (e2e_roundtrip.sh 와 같은 방식)
        self._ssh(k6, "umask 077; cat > ~/lk/webhook.secret", stdin=secret)
        self._ssh(k6, "cat > ~/lk/ca.crt", stdin=self.ca.read_text(encoding="utf-8"))  # CA 인증서는 공개 정보
        self.k6_ready = True

    def prepare_sender(self):
        """발송 준비(가상환경·도구·키 파일). 시험 시각을 재기 전에 끝낸다."""
        self._prep_k6()

    # 원격 발송 프로세스 찾기. 정규식의 [.] 은 pkill/pgrep 을 실행하는 셸 자신의 명령줄과는 맞지 않게 하려는 것
    @staticmethod
    def _sender_pattern(prefix=None):
        return "mock_provider[.]py .*--prefix " + (f"{prefix}( |$)" if prefix else "")

    def sender_running(self):
        r = subprocess.run(["ssh", *self.SSH_OPT, f"ubuntu@{self.k6}", f"pgrep -f '{self._sender_pattern()}'"],
                           capture_output=True, text=True, timeout=60)
        if r.returncode not in (0, 1):
            raise Abort(f"k6 VM 발송 프로세스 확인 실패 (종료 코드 {r.returncode})")
        return r.returncode == 0

    def send_start(self, run_id, n, rate, prefix, progress=False):
        if not self.k6_ready:
            raise Abort("발송 준비(prepare_sender)가 먼저 필요합니다")
        max_dur = 180
        cmd = (f"~/lk-venv/bin/python ~/lk/tests/tools/mock_provider.py --url https://{self.lb} "
               f"--secret-file ~/lk/webhook.secret --ca-file ~/lk/ca.crt --count {n} --rate {rate} "
               f"--prefix {prefix} --unique-users --max-duration {max_dur} --ledger ~/lk/runs/{run_id}.jsonl"
               + (f" --progress ~/lk/runs/{run_id}.acked" if progress else ""))
        return subprocess.Popen(["ssh", *self.SSH_OPT, f"ubuntu@{self.k6}", cmd], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def send_stop(self, handle, prefix):
        """이번 실행의 발송을 끝내고 정말 멈췄는지 확인. 로컬 ssh 만 끊으면 원격 프로세스가 남을 수 있어 원격에서도 끈다."""
        if handle.poll() is None:
            handle.terminate()
            try:
                handle.wait(10)
            except subprocess.TimeoutExpired:
                handle.kill()
                handle.wait(5)
        pat = self._sender_pattern(prefix)
        # pkill 종료 코드 1 = 끌 프로세스 없음(이미 끝남). 2 이상은 오류로 본다
        r = subprocess.run(["ssh", *self.SSH_OPT, f"ubuntu@{self.k6}",
                            f"pkill -f '{pat}'; rc=$?; [ $rc -le 1 ] || exit $rc; sleep 1; "
                            f"if pgrep -f '{pat}' >/dev/null; then echo '아직 실행 중' >&2; exit 3; fi"],
                           capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            raise Abort(f"k6 VM 발송 중지 확인 실패 (종료 코드 {r.returncode}): {r.stderr.strip()[-200:]}")

    def send_wait(self, handle, run_id, out):
        so, se = handle.communicate(timeout=900)
        if handle.returncode != 0:
            raise Abort(f"모의 결제사 실패 (종료 코드 {handle.returncode}): {se.strip()[-300:]}")
        self._scp(f"ubuntu@{self.k6}:lk/runs/{run_id}.jsonl", str(Path(out) / "ledger.jsonl"))
        return json.loads(so.strip().splitlines()[-1])

    def reconcile(self, run_id, ledger_path, expect):
        c = f"cloud@{self.ctrl}"
        self._ssh(c, "rm -rf ~/lk-k8s")
        self._scp("-r", str(ROOT / "k8s"), f"{c}:lk-k8s")
        self._ssh(c, f"mkdir -p ~/lk-e2e/{run_id}")
        self._scp(str(ROOT / "tests/tools/reconcile.py"), str(ledger_path), f"{c}:lk-e2e/{run_id}/")
        r = subprocess.run(["ssh", *self.SSH_OPT, c,
                            f"bash ~/lk-k8s/checks/reconcile.sh '{self.image}' '{run_id}' {int(expect)} "
                            f"~/lk-e2e/{run_id}/reconcile.py ~/lk-e2e/{run_id}/{Path(ledger_path).name}"],
                           capture_output=True, text=True, timeout=300)
        try:
            rep = json.loads(r.stdout)
        except ValueError:
            rep = {"raw_tail": r.stdout[-500:]}
        return r.returncode, rep

    def pause(self, msg, step):
        input(f"\n>>> {msg}\n    준비되면 Enter ")

    # ---- 워커 장애(node) 용. 워커 호스트 키는 지문을 두 경로로 맞춘 뒤 WORKER_KNOWN_HOSTS 에 기록해 둔 것만 믿는다
    WORKER_SSH_OPT = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "LogLevel=ERROR",
                      "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={WORKER_KNOWN_HOSTS}"]

    def cluster_view(self):
        """노드 Ready 상태와 앱 Pod(이름·노드·Ready·재시작 수)를 한 번에 읽는다. 필드 구분은 | (빈 값이 있어도 자리가 밀리지 않게)"""
        cmd = ("kubectl --request-timeout=8s get nodes -o jsonpath='{range .items[*]}N|{.metadata.name}|"
               "{.status.conditions[?(@.type==\"Ready\")].status}{\"\\n\"}{end}' && "
               "for ns in lootkeeper game; do kubectl --request-timeout=8s -n $ns get pods -o jsonpath='{range .items[*]}"
               "P|{.metadata.labels.app}|{.spec.nodeName}|{.status.containerStatuses[0].ready}|"
               "{.status.containerStatuses[0].restartCount}|{.metadata.name}{\"\\n\"}{end}' || exit 1; done")
        return parse_view(self._ssh(f"cloud@{self.ctrl}", cmd, timeout=40))

    def control_nodes(self):
        out = self._ssh(f"cloud@{self.ctrl}", "kubectl get nodes -l node-role.kubernetes.io/control-plane "
                                              "-o jsonpath='{.items[*].metadata.name}'")
        return set(out.split())

    def node_ip(self, node):
        if not NODE_RE.match(node):
            raise Abort("노드 이름 형식이 이상함")
        ip = self._ssh(f"cloud@{self.ctrl}", f"kubectl get node {node} -o "
                       "jsonpath='{.status.addresses[?(@.type==\"InternalIP\")].address}'").strip()
        if not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", ip):
            raise Abort("대상 노드의 내부 IP 를 읽지 못함")
        return ip

    def boot_id(self, ip):
        """재부팅 여부를 '명령 성공'이 아니라 커널 boot_id 가 바뀌었는지로 본다. 접속이 안 되면 None (재부팅 중일 수 있음)"""
        try:
            r = subprocess.run(["ssh", *self.WORKER_SSH_OPT, f"cloud@{ip}", "cat /proc/sys/kernel/random/boot_id"],
                               capture_output=True, text=True, timeout=15)
        except subprocess.TimeoutExpired:
            return None
        v = r.stdout.strip()
        return v if r.returncode == 0 and re.fullmatch(r"[0-9a-f-]{36}", v) else None

    def node_reboot(self, ip, node):
        """대상의 hostname 이 노드 이름과 같을 때만 2초 뒤 재부팅을 예약한다 (ssh 가 끊기기 전에 정상 종료하도록)"""
        cmd = (f'h=$(hostname); [ "$h" = "{node}" ] || {{ echo "hostname 이 대상 노드 이름과 다름" >&2; exit 9; }}; '
               "sudo systemd-run --on-active=2 --unit=lk-fault-reboot systemctl reboot")
        r = subprocess.run(["ssh", *self.WORKER_SSH_OPT, f"cloud@{ip}", cmd], capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            raise Abort(f"재부팅 예약 실패 (종료 코드 {r.returncode}): {r.stderr.strip()[-200:]}")
        return r.stdout.strip()

    # ---- DB 전환(db) 용
    def k6_acked(self, run_id):
        """모의 결제사가 지금까지 처음 2xx 를 받은 event_id 목록 (파일이 아직 없으면 0건)"""
        out = self._ssh(f"ubuntu@{self.k6}", f"if [ -f ~/lk/runs/{run_id}.acked ]; then cat ~/lk/runs/{run_id}.acked; fi")
        return [x.strip() for x in out.splitlines() if x.strip()]

    def db_query(self, which, sql, db="postgres"):
        host = self.db1 if which == "db-1" else self.db2
        return self._ssh(f"ubuntu@{host}", f"sudo -u postgres psql -X -Atq -d {db} -c \"{sql}\"", timeout=60).strip()

    def failover(self, stage):
        """config/db/failover.sh <stage> --apply. 출력은 IP 를 가려서 돌려준다 (결과 파일에 저장되므로)"""
        r = subprocess.run(["bash", str(ROOT / "config" / "db" / "failover.sh"), stage, self.db1, self.db2, "--apply"],
                           capture_output=True, text=True, timeout=300)
        out = (r.stdout + r.stderr).replace(self.db1, "<DB1_IP>").replace(self.db2, "<DB2_IP>")
        return r.returncode, out

    def db1_has_pgpass(self):
        return self._ssh(f"ubuntu@{self.db1}", "if sudo test -f /var/lib/postgresql/.pgpass; then echo yes; else echo no; fi").strip()

    def app_tls_to_db2(self):
        """status-api Pod 의 앱 계정(lk_status)으로 db-2 에만 접속해 TLS·역할을 읽는다 (읽기 전용). 반환 예: 't|True'"""
        code = ("import os,re,psycopg;d=os.environ['LK_DB_DSN'];"
                "d=re.sub(r'host=\\S+','host=" + self.db2 + "',d);d=d.replace('target_session_attrs=read-write','target_session_attrs=any');"
                "pw=open(os.environ['DB_PASSWORD_FILE']).read().strip();c=psycopg.connect(d,password=pw);"
                "r=c.execute('SELECT pg_is_in_recovery(), (SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid())').fetchone();"
                "print(str(r[0]).lower()[0]+'|'+str(r[1]))")
        return self._ssh(f"cloud@{self.ctrl}", f"kubectl -n lootkeeper exec deploy/status-api -- python -c \"{code}\"").strip()

    def webhook_secret(self):
        wh = ROOT / "secrets" / "webhook.env"
        if subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", str(wh)]).returncode != 0:
            raise Abort("secrets/webhook.env 가 Git 무시 대상이 아님")
        for line in wh.read_text(encoding="utf-8").splitlines():
            if line.startswith("WEBHOOK_SECRET="):
                v = line.split("=", 1)[1].strip().split(",")[0].strip()
                if v:
                    return v
        raise Abort("secrets/webhook.env 에 WEBHOOK_SECRET 이 없음")

    def post_webhook(self, secret, evt):
        """이 PC 에서 서명한 결제 알림 1건 (lb https, 시험용 CA 검증). 반환: HTTP 코드, 연결 실패는 None"""
        import hashlib
        import hmac
        body = json.dumps(evt, separators=(",", ":")).encode()
        ts = int(time.time())
        sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
        req = urllib.request.Request(f"https://{self.lb}/webhooks", data=body, method="POST",
                                     headers={"content-type": "application/json", "x-lk-timestamp": str(ts),
                                              "x-lk-signature": sig})
        try:
            with urllib.request.urlopen(req, context=self.ctx, timeout=8) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code
        except (urllib.error.URLError, OSError):
            return None

    def lb_log_mark(self):
        return int(self._ssh(f"ubuntu@{self.lb}", f"sudo wc -l < {LB_LOG}").strip())

    def lb_log_since(self, mark):
        return self._ssh(f"ubuntu@{self.lb}", f"sudo tail -n +{int(mark) + 1} {LB_LOG}", timeout=60)


# ---------------------------------------------------------------- 공통 동작

def safe_recover(ops, rec, cmd):
    """오류·중단 뒤 장애 상태로 남지 않게 복구 명령을 한 번 실행한다. 결과는 기록에 남긴다."""
    rec.mark(f"오류·중단으로 자동 복구 시도: {cmd}")
    try:
        ops.fault(cmd)
        rec.mark(f"자동 복구 명령 성공: {cmd} (지급 여부는 따로 확인할 것)")
    except BaseException as exc:  # noqa: BLE001 - 복구 실패도 반드시 알린다
        rec.mark(f"자동 복구 실패: {exc}")
        print(f"\n!!! 이럴 때만 직접 실행: CTRL=<컨트롤 노드 IP> bash tests/demo/fault.sh {cmd}\n", flush=True)


def safe_stop_sender(ops, rec, handle, prefix):
    """오류·중단·시간 초과 때 이번 실행의 발송을 끈다. 남은 발송이 다음 시험의 건수·대기열을 오염시키지 않게."""
    rec.mark("오류·중단으로 이번 실행의 발송 중지 시도")
    try:
        ops.send_stop(handle, prefix)
        rec.mark("발송 중지 확인 (이번 실행의 발송 프로세스 없음)")
    except BaseException as exc:  # noqa: BLE001
        rec.mark(f"발송 중지 확인 실패: {exc}")
        print(f"\n!!! 이럴 때만 직접 실행: k6 VM 에서 이번 실행(접두어 {prefix})의 mock_provider 를 멈추세요\n", flush=True)


def wait_drained(ops, rec, target_delivered, limit, interval=2.0):
    """delivered 가 target 이상이고 대기 0 이 될 때까지. 반환: (성공 여부, 마지막 조회)."""
    t0 = time.time()
    q = ops.queue()
    while True:
        rec.poll(q)
        if q["counts"]["delivered"] >= target_delivered and waiting(q) == 0:
            return True, q
        if time.time() - t0 > limit:
            return False, q
        time.sleep(interval)
        q = ops.queue()


# ---------------------------------------------------------------- bulk: 장애 중 대량 발송

def bulk_precheck(ops, fault):
    q0 = ops.queue()
    ready = ops.item_ready()
    retry0 = ops.retry_total()
    problems = []
    if waiting(q0) != 0:
        problems.append(f"대기 중 이벤트가 {waiting(q0)}건 있음 (0 이어야 이번 시험분만 셀 수 있음)")
    if ready < 1:
        problems.append("item-server Ready 0 (이전 장애가 남아 있음 → item-start / net-restore 먼저)")
    if ops.sender_running():
        problems.append("이전 시험의 모의 결제사 발송이 아직 실행 중 (끝나거나 멈춘 뒤 시작)")
    return {"queue": q0, "item_ready": ready, "retry_total": retry0}, problems


def run_bulk(ops, rec, fault, n, rate, fault_after, hold, drain_limit, run_id, quiet=10.0, interval=2.0,
             send_timeout=None, first_delivery_limit=60.0):
    """fault_after > 0 : 발송 도중 장애. 발송 시작 뒤 fault_after 초가 지나고, 이번 시험분이 실제로 1건 이상 지급된 것을
                         본 다음에 장애를 넣는다 (준비 시간 때문에 '발송 직후 장애'가 되는 것을 막기 위해)
       fault_after <= 0: 장애를 먼저 넣고 발송 (장애 전 이번 시험분 지급 0 이어야 함)
       send_timeout     : 발송 시작부터 모의 결제사 종료까지 최대 시간. 넘기면 발송을 끄고 복구한 뒤 실패로 끝낸다"""
    stop_cmd, start_cmd = FAULTS[fault]
    pre, problems = bulk_precheck(ops, fault)
    if problems:
        raise Abort("; ".join(problems))
    rec.save("status_before.json", pre["queue"])
    rec.mark(f"사전 확인: 대기 0, item-server Ready {pre['item_ready']}, 재시도 누계 {pre['retry_total']:g}, 남은 발송 없음")
    ops.prepare_sender()
    rec.mark("발송 준비 끝 (시험 시각은 여기부터)")
    d0 = pre["queue"]["counts"]["delivered"]
    send_timeout = send_timeout or (n / rate + 240)
    obs = {"mode": "bulk", "fault": fault, "n": n, "rate": rate, "fault_after": fault_after, "hold": hold,
           "send_timeout": send_timeout, "pre": pre}
    prefix = "f" + run_id.replace("-", "")
    active = False
    handle = None
    try:
        if fault_after <= 0:
            if fault == "net" and quiet > 0:
                # 바로 전 시험의 keep-alive 연결이 남아 있으면 정책을 바꿔도 그 연결로 지급될 수 있다(미확인 가설).
                # 그 영향을 빼려고 조용한 시간을 둔다. 발송 도중 차단은 --fault-after 로 따로 시험한다
                rec.mark(f"조용한 시간 {quiet:g}초 (이전 연결 정리 대기)")
                time.sleep(quiet)
        else:
            t_send0 = rec.mark(f"발송 시작: {n}건, 초당 {rate:g}건")
            handle = ops.send_start(run_id, n, rate, prefix)
            obs["t_send_start"] = t_send0
            while True:
                q = ops.queue()
                rec.poll(q)
                got = q["counts"]["delivered"] - d0
                if handle.poll() is not None:
                    raise Abort("장애를 넣기 전에 발송이 끝남 (건수를 늘리거나 속도를 낮추세요)")
                if got >= 1 and time.time() - t_send0 >= fault_after:
                    break
                if time.time() - t_send0 > fault_after + first_delivery_limit:
                    raise Abort(f"발송 시작 뒤 {fault_after + first_delivery_limit:g}초 안에 이번 시험분 지급이 보이지 않음")
                time.sleep(interval)
            rec.mark(f"장애 전 정상 지급 확인: 이번 시험분 {got}건")
        rec.mark(f"장애 명령: {stop_cmd}")
        active = True
        obs["fault_output"] = ops.fault(stop_cmd)
        t_fault = rec.mark(f"장애 확인: {stop_cmd}")
        obs["t_fault"] = t_fault
        q_fault = ops.queue()
        rec.poll(q_fault)
        obs["q_fault"] = q_fault
        if handle is None:
            obs["t_send_start"] = rec.mark(f"발송 시작 (장애 뒤): {n}건, 초당 {rate:g}건")
            handle = ops.send_start(run_id, n, rate, prefix)
        send_done = None
        while send_done is None or time.time() - t_fault < hold:
            if send_done is None and handle.poll() is not None:
                if handle.returncode != 0:
                    # ssh 연결 끊김(255) 등: 원격 발송이 남았을 수 있으니 기다리지 않고 오류로 → 아래에서 정리·복구
                    raise Abort(f"발송 연결이 종료 코드 {handle.returncode} 로 끝남")
                send_done = rec.mark("발송 끝 (모의 결제사 종료)")
            if send_done is None and time.time() - obs["t_send_start"] > send_timeout:
                raise Abort(f"발송이 {send_timeout:g}초 안에 끝나지 않음")
            rec.poll(ops.queue())
            time.sleep(interval)
        obs["t_send_end"] = send_done
        obs["send"] = ops.send_wait(handle, run_id, rec.out)
        rec.save("send_summary.json", obs["send"])
        obs["q_pre"] = ops.queue()
        rec.poll(obs["q_pre"])
        obs["retry_pre"] = ops.retry_total()
        obs["ready_pre"] = ops.item_ready()
        rec.mark(f"복구 직전: 대기 {waiting(obs['q_pre'])}건, 재시도 누계 {obs['retry_pre']:g}, "
                 f"item-server Ready {obs['ready_pre']}")
        rec.mark(f"복구 명령: {start_cmd}")
        obs["recover_output"] = ops.fault(start_cmd)
        active = False
        obs["t_recover"] = rec.mark(f"복구 확인: {start_cmd}")
        drained, q_end = wait_drained(ops, rec, d0 + n, drain_limit, interval)
        obs["t_drained"] = rec.mark("전부 지급 확인 (대기 0)") if drained else rec.mark(
            f"제한 {drain_limit}초 안에 전부 지급되지 않음")
        obs["drained"] = drained
        obs["q_end"] = q_end
        rec.save("status_after.json", q_end)
    except BaseException:
        # 발송을 시작한 적이 있으면 로컬 ssh 가 이미 끝났어도 원격 발송이 남아 있을 수 있다(연결만 끊긴 경우).
        # 그래서 로컬 상태와 관계없이 이번 실행의 접두어로 원격에서 확인·정리한다
        if handle is not None:
            safe_stop_sender(ops, rec, handle, prefix)
        if active:
            safe_recover(ops, rec, start_cmd)
        raise
    rec.mark("대조 Job 실행")
    rc, rep = ops.reconcile(run_id, rec.out / "ledger.jsonl", n)
    rec.save("reconcile.json", rep)
    obs["reconcile_rc"], obs["reconcile"] = rc, rep
    return obs


def judge_bulk(o):
    n, pre = o["n"], o["pre"]
    d0 = pre["queue"]["counts"]["delivered"]
    dead0 = pre["queue"]["counts"]["dead"]
    s = o.get("send", {})
    wpre = waiting(o["q_pre"])
    unsent = d0 + n - o["q_pre"]["counts"]["delivered"]
    rec = o.get("reconcile", {})
    exp = rec.get("expectation", {})
    stored_after_fault = total(o["q_pre"]) - total(o["q_fault"])
    checks = [
        ("발송 N건 모두 2xx 접수 (시험 전체)",
         s.get("sent_events") == n and s.get("acked") == n, f"발송 {s.get('sent_events')} / 접수 {s.get('acked')} / 목표 {n}"),
    ]
    before_fault = o["q_fault"]["counts"]["delivered"] - d0
    if o["fault_after"] > 0:
        checks += [
            ("발송 도중 장애: 장애 전 이번 시험분 정상 지급 ≥ 1", before_fault >= 1, f"장애 확인 때까지 지급 {before_fault}건"),
            ("발송 도중 장애: 장애 확인 뒤 추가 접수 ≥ 1 (DB 저장 건수 증가)", stored_after_fault >= 1,
             f"장애 확인 직후 → 복구 직전 저장 {stored_after_fault}건 증가"),
        ]
    else:
        checks += [
            ("장애 먼저: 장애 전 이번 시험분 지급 0", before_fault == 0, f"장애 확인 때까지 지급 {before_fault}건"),
            ("장애 먼저: 장애 확인 뒤 저장 = N", stored_after_fault == n, f"장애 확인 직후 → 복구 직전 저장 {stored_after_fault} / {n}"),
        ]
    checks += [
        ("장애 동안 지급 완료 수가 멈춤",
         o["q_pre"]["counts"]["delivered"] == o["q_fault"]["counts"]["delivered"],
         f"장애 확인 때 {o['q_fault']['counts']['delivered']} → 복구 직전 {o['q_pre']['counts']['delivered']}"),
        ("대기열 증가 = 아직 지급 안 된 이번 시험분 전부",
         wpre >= 1 and wpre == unsent and o["q_pre"]["counts"]["dead"] == dead0,
         f"복구 직전 대기 {wpre}건, 미지급 계산 {unsent}건, 확인 필요(dead) {dead0}→{o['q_pre']['counts']['dead']}"),
        ("실제 전달 실패: 재시도 지표 증가",
         o["retry_pre"] - pre["retry_total"] >= 1, f"재시도 누계 {pre['retry_total']:g} → {o['retry_pre']:g}"),
    ]
    if o["fault"] == "net":
        checks.append(("차단 중에도 item-server 는 살아 있음", o["ready_pre"] >= 1, f"Ready {o['ready_pre']}"))
    else:
        checks.append(("중단 중 item-server Ready 0", o["ready_pre"] == 0, f"Ready {o['ready_pre']}"))
    checks += [
        ("복구 후 전부 지급, 대기 0",
         o["drained"] and o["q_end"]["counts"]["delivered"] - d0 == n and waiting(o["q_end"]) == 0
         and o["q_end"]["counts"]["dead"] == dead0,
         f"지급 완료 증가 {o['q_end']['counts']['delivered'] - d0} / {n}, 대기 {waiting(o['q_end'])}"),
        ("대조: 단계별 건수 = N", exp.get("ok") is True, json.dumps(exp.get("counts"), ensure_ascii=False)),
        ("대조: 주문 ID별 누락·중복·불일치 0", rec.get("ok") is True and o["reconcile_rc"] == 0,
         f"미지급 {len(rec.get('acked_but_not_granted', []))}, 필드 불일치 "
         f"{len(rec.get('event_field_mismatch', []))}/{len(rec.get('grant_field_mismatch', []))}, "
         f"인벤토리 불일치 {len(rec.get('inventory_mismatch', []))} (종료 코드 {o['reconcile_rc']})"),
    ]
    return all(c[1] for c in checks), checks


# ---------------------------------------------------------------- node: 워커 1대 장애 (재부팅)

def parse_view(text):
    nodes, pods = {}, []
    for line in text.splitlines():
        p = line.strip().split("|")
        if p[0] == "N" and len(p) >= 3:
            nodes[p[1]] = p[2] or "Unknown"
        elif p[0] == "P" and len(p) >= 6:
            pods.append({"app": p[1], "node": p[2], "ready": p[3] == "true",
                         "restarts": int(p[4]) if p[4].isdigit() else 0, "name": p[5]})
    if not nodes:
        raise Abort("노드 목록을 읽지 못함")
    return {"nodes": nodes, "pods": pods}


def ready_counts(view):
    c = {a: 0 for a, _ in NODE_APPS}
    for p in view["pods"]:
        if p["app"] in c and p["ready"]:
            c[p["app"]] += 1
    return c


def pods_on(view, node):
    return [{"app": p["app"], "name": p["name"], "restarts": p["restarts"]} for p in view["pods"]
            if p["node"] == node and p["app"] in dict(NODE_APPS)]


def parse_lb(text, worker_ip):
    """lb 접근 기록 중 POST /webhooks 만 센다. 결과에는 IP 를 남기지 않는다 (시각은 lb 시계)."""
    from datetime import datetime
    st = {"webhook_requests": 0, "client_status": {}, "retried_to_other_node": 0, "worker_tries": 0, "worker_failed": 0,
          "worker_fail_first": None, "worker_fail_last": None}
    for line in text.splitlines():
        if '"POST /webhooks' not in line:
            continue
        st["webhook_requests"] += 1
        m = re.search(r'" (\d{3}) rt=', line)
        code = m.group(1) if m else "?"
        st["client_status"][code] = st["client_status"].get(code, 0) + 1
        up = re.search(r" up=(.*?) ust=", line)
        ust = re.search(r" ust=(.*?) urt=", line)
        addrs = [a.strip() for a in re.split(r"[,:] (?=\S)", up.group(1))] if up else []
        codes = [c.strip() for c in re.split(r"[,:] (?=\S)", ust.group(1))] if ust else []
        if len(addrs) > 1:
            st["retried_to_other_node"] += 1
        tm = re.search(r"\[(\S+)\]", line)
        for i, a in enumerate(addrs):
            if a.startswith(worker_ip + ":"):
                st["worker_tries"] += 1
                c = codes[i] if i < len(codes) else "-"
                if not c.startswith("2"):
                    st["worker_failed"] += 1
                    if tm:
                        t = datetime.fromisoformat(tm.group(1)).timestamp()
                        st["worker_fail_first"] = t if st["worker_fail_first"] is None else min(st["worker_fail_first"], t)
                        st["worker_fail_last"] = t if st["worker_fail_last"] is None else max(st["worker_fail_last"], t)
    span = None
    if st["worker_fail_first"] is not None:
        span = st["worker_fail_last"] - st["worker_fail_first"]
    st["worker_fail_span_lb_clock"] = span
    del st["worker_fail_first"], st["worker_fail_last"]
    return st


def ledger_stats(path):
    rows = [json.loads(x) for x in Path(path).read_text(encoding="utf-8").splitlines() if x.strip()]
    return {"events": len(rows), "acked": sum(1 for r in rows if r.get("acked")),
            "retried_events": sum(1 for r in rows if (r.get("attempts") or 0) > 1),
            "max_attempts": max([r.get("attempts") or 0 for r in rows] or [0])}


class BootWatcher(threading.Thread):
    """대상 워커의 boot_id 를 따로 확인한다. 재부팅 중 ssh 가 오래 기다려도 2초 조회가 멈추지 않게 (처음 판은 29초 끊김)"""

    def __init__(self, ops, ip, old, every=3.0):
        super().__init__(daemon=True)
        self.ops, self.ip, self.old, self.every = ops, ip, old, every
        self.t_changed = None
        self.new = None
        self._stop_ev = threading.Event()

    def run(self):
        while not self._stop_ev.is_set():
            b = self.ops.boot_id(self.ip)
            if b is not None and b != self.old:
                self.new, self.t_changed = b, time.time()
                return
            self._stop_ev.wait(self.every)

    def stop(self):
        self._stop_ev.set()


def restarted_apps(before_pods, after_pods):
    """대상 노드에서 재시작 수가 늘었거나 새로 생긴 Pod 의 앱 이름"""
    before = {p["name"]: p["restarts"] for p in before_pods}
    return sorted({p["app"] for p in after_pods if p["name"] not in before or p["restarts"] > before[p["name"]]})


def node_precheck(ops, node):
    problems = []
    if not NODE_RE.match(node):
        raise Abort("노드 이름 형식이 이상함")
    q0 = ops.queue()
    retry0 = ops.retry_total()
    view = ops.cluster_view()
    rc = ready_counts(view)
    if waiting(q0) != 0:
        problems.append(f"대기 중 이벤트가 {waiting(q0)}건 있음 (0 이어야 이번 시험분만 셀 수 있음)")
    if ops.sender_running():
        problems.append("이전 시험의 모의 결제사 발송이 아직 실행 중")
    not_ready = sorted(k for k, v in view["nodes"].items() if v != "True")
    if not_ready:
        problems.append(f"Ready 가 아닌 노드가 있음: {', '.join(not_ready)}")
    boot = None
    if node not in view["nodes"]:
        problems.append("대상 노드가 클러스터에 없음")
    elif node in ops.control_nodes():
        problems.append("컨트롤 노드는 대상이 될 수 없음")
    else:
        boot = ops.boot_id(ops.node_ip(node))
        if boot is None:
            problems.append(f"대상 워커에 ssh 로 boot_id 를 읽지 못함 (호스트 키를 {WORKER_KNOWN_HOSTS} 에 기록했는지, 접속되는지)")
    for app, _ in NODE_APPS:
        if rc[app] != 2:
            problems.append(f"{app} Ready {rc[app]}/2 (시작 전 2/2 여야 함)")
    on = pods_on(view, node)
    for app, _ in NODE_APPS:
        if not any(p["app"] == app for p in on):
            problems.append(f"대상 노드에 {app} Pod 가 없음 (2개 중 1개를 잃는 시험이 안 됨)")
    return {"queue": q0, "retry_total": retry0, "item_ready": rc["item-server"], "ready": rc, "boot_id": boot,
            "on_node": on, "nodes": view["nodes"]}, problems


def run_node(ops, rec, node, n, rate, fault_after, ready_limit, drain_limit, run_id, interval=2.0, send_timeout=None,
             first_delivery_limit=60.0, boot_every=3.0):
    pre, problems = node_precheck(ops, node)
    if problems:
        raise Abort("; ".join(problems))
    ip = ops.node_ip(node)  # 기록 파일(obs.json 등)에는 넣지 않는다
    rec.save("status_before.json", pre["queue"])
    rec.mark("사전 확인: 노드 모두 Ready, 앱 각 2/2, 대상 노드 Pod "
             + ", ".join(sorted(p["app"] for p in pre["on_node"])) + ", 대기 0, 남은 발송 없음")
    ops.prepare_sender()
    lb_mark = ops.lb_log_mark()
    rec.mark("발송 준비 끝 (시험 시각은 여기부터)")
    d0 = pre["queue"]["counts"]["delivered"]
    send_timeout = send_timeout or (n / rate + 240)
    obs = {"mode": "node", "node": node, "n": n, "rate": rate, "fault_after": fault_after, "ready_limit": ready_limit,
           "send_timeout": send_timeout, "pre": pre, "status_query_failures": 0}
    prefix = "w" + run_id.replace("-", "")
    nodes_tsv = rec.out / "nodes.tsv"
    nodes_tsv.write_text("epoch\tKST\t대상노드\t" + "\t".join(a for a, _ in NODE_APPS) + "\tdelivered\twaiting\n",
                         encoding="utf-8")
    handle = None
    watcher = None
    try:
        t_send0 = rec.mark(f"발송 시작: {n}건, 초당 {rate:g}건")
        obs["t_send_start"] = t_send0
        handle = ops.send_start(run_id, n, rate, prefix)
        while True:
            q = ops.queue()
            rec.poll(q)
            got = q["counts"]["delivered"] - d0
            if handle.poll() is not None:
                raise Abort("장애를 넣기 전에 발송이 끝남 (건수를 늘리거나 속도를 낮추세요)")
            if got >= 1 and time.time() - t_send0 >= fault_after:
                break
            if time.time() - t_send0 > fault_after + first_delivery_limit:
                raise Abort(f"발송 시작 뒤 {fault_after + first_delivery_limit:g}초 안에 이번 시험분 지급이 보이지 않음")
            time.sleep(interval)
        rec.mark(f"장애 전 정상 지급 확인: 이번 시험분 {got}건")
        rec.mark(f"장애 명령: 대상 워커 재부팅 예약 ({node}, 2초 뒤)")
        obs["fault_output"] = ops.node_reboot(ip, node)
        t_fault = rec.mark("재부팅 예약 확인 (이후 판단은 노드 상태·boot_id 로)")
        obs["t_fault"] = t_fault
        watcher = BootWatcher(ops, ip, pre["boot_id"], boot_every)
        watcher.start()
        q_fault = ops.queue()
        rec.poll(q_fault)
        obs["q_fault"] = q_fault
        min_ready = dict(pre["ready"])
        t_notready = t_ready_again = t_full = send_done = t_boot = t_deg = None
        deg_first = deg_last = None  # '나빠진 상태'(노드 Ready 아님 또는 앱 < 2/2)로 보인 조회의 지급 완료 수 (처음·마지막)
        deg_polls = 0
        while True:
            now = time.time()
            if send_done is None and handle.poll() is not None:
                if handle.returncode != 0:
                    raise Abort(f"발송 연결이 종료 코드 {handle.returncode} 로 끝남")
                send_done = rec.mark("발송 끝 (모의 결제사 종료)")
            if send_done is None and now - t_send0 > send_timeout:
                raise Abort(f"발송이 {send_timeout:g}초 안에 끝나지 않음")
            boot_known = watcher.t_changed  # 이 조회를 시작하기 전에 새 boot_id 를 읽었는지
            view = ops.cluster_view()
            rc = ready_counts(view)
            st = view["nodes"].get(node, "없음")
            if t_boot is None and boot_known is not None:
                t_boot = boot_known
                rec.mark(f"새 boot_id 읽음 (재부팅 예약 +{t_boot - t_fault:.0f}초, 별도 확인)")
            try:
                q = ops.queue()
                rec.poll(q)
            except Exception:  # noqa: BLE001 - 장애 중 상태 조회 실패는 관찰 대상이라 세고 계속한다
                q = None
                obs["status_query_failures"] += 1
            with open(nodes_tsv, "a", encoding="utf-8") as f:
                f.write(f"{now:.3f}\t{kst(now)}\t{st}\t" + "\t".join(str(rc[a]) for a, _ in NODE_APPS)
                        + (f"\t{q['counts']['delivered']}\t{waiting(q)}\n" if q else "\t-\t-\n"))
            for a in rc:
                min_ready[a] = min(min_ready[a], rc[a])
            degraded = st != "True" or any(v < 2 for v in rc.values())
            if degraded:
                deg_polls += 1
                if t_deg is None:
                    t_deg = rec.mark("나빠진 상태 처음 관찰 (노드 Ready 아님 또는 앱 < 2/2)")
                if q is not None:
                    deg_first = q["counts"]["delivered"] if deg_first is None else deg_first
                    deg_last = q["counts"]["delivered"]
            if st != "True" and t_notready is None:
                t_notready = rec.mark(f"대상 노드 Ready 아님 처음 관찰 ({st})")
            if t_notready is not None and st == "True" and t_ready_again is None:
                t_ready_again = rec.mark("대상 노드 다시 Ready")
            # 복귀 = 새 boot_id 를 읽은 뒤의 조회에서, 대상 노드 앱 4종이 재시작된 채로 Ready 이고 앱 각 2/2.
            # boot_id 만 보면 Kubernetes 가 아직 재부팅을 반영하지 않은 낡은 상태를 복귀로 볼 수 있다 (처음 판의 결함)
            full = (st == "True" and all(v == 2 for v in rc.values()) and boot_known is not None
                    and len(restarted_apps(pre["on_node"], pods_on(view, node))) == len(NODE_APPS))
            if full and t_full is None:
                t_full = rec.mark("복귀 확인: 대상 노드 앱 4종 재시작 뒤 Ready, 노드 Ready, 앱 각 2/2")
            if t_full is not None and send_done is not None:
                break
            if now - t_fault > ready_limit:
                raise Abort(f"재부팅 예약 뒤 {ready_limit:g}초 안에 노드·앱이 돌아오지 않음 (노드 {st}, Ready {rc})")
            time.sleep(interval)
        obs.update({"t_notready": t_notready, "t_ready_again": t_ready_again, "t_full": t_full, "t_send_end": send_done,
                    "t_boot": t_boot, "t_degraded_first": t_deg,
                    "boot_after": watcher.new, "min_ready": min_ready, "degraded_polls": deg_polls,
                    "delivered_during_fault": None if deg_first is None else deg_last - deg_first})
        obs["send"] = ops.send_wait(handle, run_id, rec.out)
        rec.save("send_summary.json", obs["send"])
        obs["ledger_stats"] = ledger_stats(rec.out / "ledger.jsonl")
        view = ops.cluster_view()
        obs["on_node_after"] = pods_on(view, node)
        obs["ready_end"] = ready_counts(view)
        obs["retry_end"] = ops.retry_total()
        drained, q_end = wait_drained(ops, rec, d0 + n, drain_limit, interval)
        obs["t_drained"] = rec.mark("전부 지급 확인 (대기 0)") if drained else rec.mark(
            f"제한 {drain_limit}초 안에 전부 지급되지 않음")
        obs["drained"] = drained
        obs["q_end"] = q_end
        rec.save("status_after.json", q_end)
        obs["lb"] = parse_lb(ops.lb_log_since(lb_mark), ip)
    except BaseException:
        if watcher is not None:
            watcher.stop()
        if handle is not None:
            safe_stop_sender(ops, rec, handle, prefix)
        if obs.get("t_fault") and not obs.get("t_full"):
            rec.mark("노드·앱이 돌아온 것을 확인하지 못한 채 중단")
            print("\n!!! 이럴 때만: 대상 노드가 계속 NotReady 이면 콘솔(컴퓨트 > 인스턴스)에서 그 워커 VM 상태를 확인하고, "
                  "정지돼 있으면 시작하세요. 그 뒤 bash k8s/deploy.sh status 로 앱 2/2 를 확인\n", flush=True)
        raise
    rec.mark("대조 Job 실행")
    rc_, rep = ops.reconcile(run_id, rec.out / "ledger.jsonl", n)
    rec.save("reconcile.json", rep)
    obs["reconcile_rc"], obs["reconcile"] = rc_, rep
    return obs


def node_report_lines(o):
    f = o["t_fault"]
    el = lambda t: f"+{t - f:.0f}초" if t else "관찰 안 됨"  # noqa: E731
    ls = o.get("ledger_stats", {})
    lb = o.get("lb", {})
    span = lb.get("worker_fail_span_lb_clock")
    return [
        "", "## 워커 장애 관찰 (값은 보고용, 통과 조건 아님)", "",
        f"- PC 시계, 재부팅 예약 기준 (조회 약 2~3초 간격): 새 boot_id 읽음 {el(o.get('t_boot'))}, "
        f"나빠진 상태 처음 관찰 {el(o.get('t_degraded_first'))}, 노드 Ready 아님 처음 관찰 {el(o.get('t_notready'))}, "
        f"다시 Ready {el(o.get('t_ready_again'))}, 복귀 확인(대상 노드 앱 재시작 뒤 Ready·앱 각 2/2) {el(o.get('t_full'))}",
        "- 장애 중 앱별 최소 Ready: " + ", ".join(f"{k} {v}" for k, v in o.get("min_ready", {}).items()),
        f"- '나빠진 상태'(노드 Ready 아님 또는 앱 < 2/2)로 보인 조회 {o.get('degraded_polls')}회, 그 첫 조회 → 마지막 조회 사이 "
        f"지급 완료 증가 {o.get('delivered_during_fault')}건 (Kubernetes 가 노드 이상을 표시하기 전 구간은 포함하지 않음)",
        f"- 결제사: 첫 시도에 2xx 를 못 받아 재시도한 이벤트 {ls.get('retried_events')}건, 최대 시도 {ls.get('max_attempts')}회",
        f"- lb 접근 기록(lb 시계, 이 시험 구간): POST /webhooks {lb.get('webhook_requests')}건, 대상 노드로 보낸 시도 "
        f"{lb.get('worker_tries')}건 중 실패 {lb.get('worker_failed')}건, 다른 노드로 다시 보낸 요청 {lb.get('retried_to_other_node')}건, "
        f"결제사가 받은 응답 코드 {lb.get('client_status')}"
        + (f", 대상 노드 실패가 보인 구간 약 {span:.0f}초 (lb 시계, 1초 단위)" if span is not None else ""),
        f"- lb 경유 상태 조회 실패 {o.get('status_query_failures')}회 (2초 조회 중)",
        f"- 재시도 지표(dispatcher → item-server) {o['pre']['retry_total']:g} → {o.get('retry_end', 0):g}"
        + (" — 누계가 줄어듦: 재시작한 Pod 의 계수기가 0 부터 다시 세어 비교 불가" if o.get("retry_end", 0) < o["pre"]["retry_total"] else ""),
        "- 범위: 재부팅이 Pod 허용 시간(300초) 안에 끝나면 Pod 는 다른 노드로 옮겨 가지 않는다. 재배치는 이 시험으로 확인하지 않음",
    ]


def judge_node(o):
    n, pre = o["n"], o["pre"]
    d0 = pre["queue"]["counts"]["delivered"]
    dead0 = pre["queue"]["counts"]["dead"]
    s = o.get("send", {})
    rec = o.get("reconcile", {})
    exp = rec.get("expectation", {})
    apps_restarted = restarted_apps(pre["on_node"], o.get("on_node_after", []))
    checks = [
        ("발송 N건 모두 최종 2xx 접수 (결제사 재시도 포함)",
         s.get("sent_events") == n and s.get("acked") == n, f"발송 {s.get('sent_events')} / 접수 {s.get('acked')} / 목표 {n}"),
        ("장애 전 이번 시험분 정상 지급 ≥ 1", o["q_fault"]["counts"]["delivered"] - d0 >= 1,
         f"재부팅 예약 때까지 지급 {o['q_fault']['counts']['delivered'] - d0}건"),
        ("재부팅이 실제로 일어남 (boot_id 바뀜)", bool(o.get("boot_after")) and o.get("boot_after") != pre["boot_id"],
         "바뀜" if o.get("boot_after") and o.get("boot_after") != pre["boot_id"] else "확인 안 됨"),
        ("대상 노드의 앱 Pod 4종이 다시 시작됨 (재시작 수 증가 또는 새 Pod)", len(apps_restarted) == len(NODE_APPS),
         ", ".join(apps_restarted) or "없음"),
        ("장애 중에도 남은 Pod 로 지급 계속 (나빠진 상태로 보인 구간 안에서 지급 완료 증가 ≥ 1)",
         (o.get("delivered_during_fault") or 0) >= 1,
         f"{o.get('delivered_during_fault')}건 (나빠진 상태 조회 {o.get('degraded_polls')}회)"),
        ("복귀: 대상 노드 Ready, 앱 각 2/2", o.get("t_full") is not None and all(v == 2 for v in o.get("ready_end", {}).values()),
         ", ".join(f"{k} {v}" for k, v in o.get("ready_end", {}).items())),
        ("전부 지급, 대기 0, 확인 필요(dead) 그대로",
         o["drained"] and o["q_end"]["counts"]["delivered"] - d0 == n and waiting(o["q_end"]) == 0
         and o["q_end"]["counts"]["dead"] == dead0,
         f"지급 완료 증가 {o['q_end']['counts']['delivered'] - d0} / {n}, 대기 {waiting(o['q_end'])}, "
         f"dead {dead0}→{o['q_end']['counts']['dead']}"),
        ("대조: 단계별 건수 = N", exp.get("ok") is True, json.dumps(exp.get("counts"), ensure_ascii=False)),
        ("대조: 결제 ID별 누락·중복·불일치 0", rec.get("ok") is True and o["reconcile_rc"] == 0,
         f"미지급 {len(rec.get('acked_but_not_granted', []))}, 필드 불일치 "
         f"{len(rec.get('event_field_mismatch', []))}/{len(rec.get('grant_field_mismatch', []))}, "
         f"인벤토리 불일치 {len(rec.get('inventory_mismatch', []))} (종료 코드 {o['reconcile_rc']})"),
    ]
    return all(c[1] for c in checks), checks


# ---------------------------------------------------------------- db: DB primary 장애 → 수동 전환

T_RE = re.compile(r"^(T_[A-Z_]+) ([0-9.]+)$", re.M)


def t_marks(text):
    """failover.sh 출력의 T_* 줄(이 PC 시계 epoch) → {이름: 값}. 같은 이름이 여러 번이면 마지막 값"""
    return {k: float(v) for k, v in T_RE.findall(text)}


class Prober(threading.Thread):
    """이 PC 에서 2초마다 서명한 시험 주문(probe)을 보낸다. 2xx 를 못 받은 주문은 같은 ID 로 다시 보내고(결제사처럼),
    받은 주문은 상태 조회로 지급 완료를 본 시각을 적는다. 접수 재개·지급 재개를 한 시계(이 PC)로 재기 위한 것"""

    def __init__(self, ops, secret, prefix, every=2.0):
        super().__init__(daemon=True)
        self.ops, self.secret, self.prefix, self.every = ops, secret, prefix, every
        self.probes = []
        self.lock = threading.Lock()
        self._stop_sending = threading.Event()
        self._stop_all = threading.Event()

    def _new(self):
        i = len(self.probes)
        evt = {"event_id": f"pay_{self.prefix}p_{i:04d}", "game_id": "game-a", "user_id": f"user_{self.prefix}_probe",
               "item_id": "gem_pack_100", "qty": 1}
        p = {"event": evt, "first_sent": None, "attempts": 0, "acked_at": None, "last_status": None, "codes": [],
             "delivered_at": None}
        self.probes.append(p)
        return p

    def tick(self):
        with self.lock:
            if not self._stop_sending.is_set():
                cur = self.probes[-1] if self.probes and self.probes[-1]["acked_at"] is None else self._new()
                t = time.time()
                code = self.ops.post_webhook(self.secret, cur["event"])
                cur["first_sent"] = cur["first_sent"] or t
                cur["attempts"] += 1
                cur["last_status"] = code
                cur["codes"].append(code)
                if code is not None and 200 <= code < 300:
                    cur["acked_at"] = time.time()
            for p in [x for x in self.probes if x["acked_at"] and not x["delivered_at"]][-6:]:
                try:
                    st = self.ops.order_status(p["event"]["event_id"])
                except Exception:  # noqa: BLE001 - 장애 중 조회 실패는 다음 차례에 다시
                    st = None
                if st and st.get("status") == "delivered":
                    p["delivered_at"] = time.time()

    def run(self):
        while not self._stop_all.is_set():
            self.tick()
            self._stop_all.wait(self.every)

    def finish(self, limit):
        """보내기를 멈추고, 이미 보낸 주문이 모두 2xx·지급될 때까지(최대 limit 초) 마지막 주문을 계속 보낸다"""
        t0 = time.time()
        while time.time() - t0 < limit:
            with self.lock:
                pending_ack = [p for p in self.probes if p["acked_at"] is None]
                if not pending_ack:
                    self._stop_sending.set()
                left = [p for p in self.probes if p["acked_at"] is None or p["delivered_at"] is None]
            if not left:
                break
            time.sleep(self.every)
        self._stop_all.set()

    def ledger_rows(self):
        return [{**p["event"], "acked": p["acked_at"] is not None, "last_status": p["last_status"],
                 "attempts": p["attempts"], "acked_at": round(p["acked_at"], 3) if p["acked_at"] else None}
                for p in self.probes]


def db_precheck(ops):
    problems = []
    q0 = ops.queue()
    view = ops.cluster_view()
    rc = ready_counts(view)
    if waiting(q0) != 0:
        problems.append(f"대기 중 이벤트가 {waiting(q0)}건 있음")
    if ops.sender_running():
        problems.append("이전 시험의 모의 결제사 발송이 아직 실행 중")
    for app, _ in NODE_APPS:
        if rc[app] != 2:
            problems.append(f"{app} Ready {rc[app]}/2")
    r1 = ops.db_query("db-1", "SELECT pg_is_in_recovery()")
    r2 = ops.db_query("db-2", "SELECT pg_is_in_recovery()")
    rep = ops.db_query("db-1", "SELECT r.state||'|'||r.sync_state||'|'||s.ssl FROM pg_stat_replication r "
                               "JOIN pg_stat_ssl s USING (pid) WHERE r.application_name='db2'")
    sn1 = ops.db_query("db-1", "SHOW synchronous_standby_names")
    sn2 = ops.db_query("db-2", "SHOW synchronous_standby_names")
    sc = ops.db_query("db-1", "SHOW synchronous_commit")
    over = ops.db_query("db-1", "SELECT count(*) FROM pg_db_role_setting WHERE array_to_string(setconfig, ',') LIKE '%synchronous_commit%'")
    pgpass1 = ops.db1_has_pgpass()
    app_tls = ops.app_tls_to_db2()
    if not (r1 == "f" and r2 == "t"):
        problems.append(f"역할이 예상과 다름 (db-1 recovery={r1}, db-2 recovery={r2})")
    if rep != "streaming|sync|true":
        problems.append(f"db-1 → db2 복제가 TLS sync 가 아님 ({rep or '없음'})")
    if sn1 != "db2" or sn2 != "":
        problems.append(f"동기 상대가 예상과 다름 (db-1 '{sn1}', db-2 '{sn2}' — db-2 는 비어 있어야 승격 직후 쓰기가 멈추지 않음)")
    if sc != "on" or over != "0":
        problems.append(f"synchronous_commit 이 on 이 아니거나 역할·DB 별 덮어쓰기가 있음 (값 {sc}, 덮어쓰기 {over}건)")
    if pgpass1 != "yes":
        problems.append("db-1 에 .pgpass 없음 → 먼저 bash config/db/failover.sh prepare <DB1> <DB2> --apply")
    if app_tls != "t|True":
        problems.append(f"앱 계정(lk_status)의 db-2 TLS 접속 확인 실패 ({app_tls})")
    return {"queue": q0, "retry_total": ops.retry_total(), "item_ready": rc["item-server"], "ready": rc,
            "roles": {"db-1": r1, "db-2": r2}, "replication": rep, "sync_names": {"db-1": sn1, "db-2": sn2},
            "synchronous_commit": sc, "sync_commit_overrides": over, "app_tls_db2": app_tls}, problems


def run_db(ops, rec, n, rate, fault_after, drain_limit, run_id, interval=2.0, send_timeout=None, first_delivery_limit=60.0,
           probe_every=2.0, probe_limit=300.0):
    pre, problems = db_precheck(ops)
    if problems:
        raise Abort("; ".join(problems))
    rec.save("status_before.json", pre["queue"])
    rec.mark(f"사전 확인: db-1 primary·db2 TLS sync·synchronous_commit {pre['synchronous_commit']}, db-2 앱 TLS 접속, 앱 각 2/2, 대기 0")
    ops.prepare_sender()
    secret = ops.webhook_secret()
    lb_mark = ops.lb_log_mark()
    rec.mark("발송 준비 끝 (시험 시각은 여기부터)")
    d0 = pre["queue"]["counts"]["delivered"]
    send_timeout = send_timeout or (n / rate + 240)
    prefix = "d" + run_id.replace("-", "")
    obs = {"mode": "db", "n": n, "rate": rate, "fault_after": fault_after, "pre": pre, "status_query_failures": 0}
    prober = Prober(ops, secret, prefix, probe_every)
    handle = None
    phase = "before"
    try:
        prober.start()
        t_send0 = rec.mark(f"발송 시작: {n}건, 초당 {rate:g}건 + 이 PC 시험 주문 {probe_every:g}초마다")
        obs["t_send_start"] = t_send0
        handle = ops.send_start(run_id, n, rate, prefix, progress=True)
        while True:
            q = ops.queue()
            rec.poll(q)
            got = q["counts"]["delivered"] - d0
            if handle.poll() is not None:
                raise Abort("장애를 넣기 전에 발송이 끝남")
            if got >= 1 and time.time() - t_send0 >= fault_after:
                break
            if time.time() - t_send0 > fault_after + first_delivery_limit:
                raise Abort("발송 시작 뒤 이번 시험분 지급이 보이지 않음")
            time.sleep(interval)
        pre_k6 = ops.k6_acked(run_id)
        with prober.lock:
            pre_probe = [p["event"]["event_id"] for p in prober.probes if p["acked_at"]]
        pre_set = sorted(set(pre_k6) | set(pre_probe))
        rec.save("pre_acked.txt", "".join(x + "\n" for x in pre_set))
        obs["pre_acked_count"] = len(pre_set)
        rec.mark(f"장애 전 2xx 목록 저장: 결제사 {len(pre_k6)}건 + 시험 주문 {len(pre_probe)}건 (이 목록을 받은 뒤에 장애)")
        phase = "fence"
        rec.mark("장애 주입: failover.sh fence-db1 (db-1 immediate 정지·자동 시작 차단)")
        rc_f, out_f = ops.failover("fence-db1")
        rec.save("failover_fence.txt", out_f)
        tm = t_marks(out_f)
        if rc_f != 0:
            raise Abort("db-1 차단 실패 (failover_fence.txt)")
        obs.update({"t_fault": tm.get("T_FENCE_START"), "t_fenced": tm.get("T_FENCED")})
        rec.mark("db-1 차단 확인")
        phase = "promote"
        rec.mark("승격: failover.sh promote-db2 (차단 확인 → 승격 → 동기 상대 비움 → 쓰기 확인)")
        rc_p, out_p = ops.failover("promote-db2")
        rec.save("failover_promote.txt", out_p)
        tm = t_marks(out_p)
        if rc_p != 0:
            raise Abort("db-2 승격 단계 실패 (failover_promote.txt) — 승격 여부는 status 로 확인")
        obs.update({"t_promote_start": tm.get("T_PROMOTE_START"), "t_promoted": tm.get("T_PROMOTED"),
                    "t_write_ok": tm.get("T_WRITE_OK")})
        phase = "after"
        rec.mark("db-2 승격·쓰기 확인 (단독 운영 모드 시작)")
        present = set(ops.db_query("db-2", f"SELECT event_id FROM events WHERE event_id LIKE 'pay_{prefix}%'",
                                   db="lootkeeper").split())
        missing = [x for x in pre_set if x not in present]
        obs["pre_acked_missing_on_db2"] = missing
        rec.save("pre_acked_missing.txt", "".join(x + "\n" for x in missing))
        rec.mark(f"승격한 db-2 에 장애 전 2xx 목록 {len(pre_set) - len(missing)}/{len(pre_set)}건 있음")
        send_done = None
        while send_done is None:
            if handle.poll() is not None:
                if handle.returncode != 0:
                    raise Abort(f"발송 연결이 종료 코드 {handle.returncode} 로 끝남")
                send_done = rec.mark("발송 끝 (모의 결제사 종료)")
                break
            if time.time() - t_send0 > send_timeout:
                raise Abort(f"발송이 {send_timeout:g}초 안에 끝나지 않음")
            try:
                rec.poll(ops.queue())
            except Exception:  # noqa: BLE001 - 전환 직후 조회 실패는 세고 계속
                obs["status_query_failures"] += 1
            time.sleep(interval)
        obs["send"] = ops.send_wait(handle, run_id, rec.out)
        rec.save("send_summary.json", obs["send"])
        prober.finish(probe_limit)
        obs["probes"] = prober.probes
        n_probe = len(prober.probes)
        drained, q_end = wait_drained(ops, rec, d0 + n + n_probe, drain_limit, interval)
        obs["t_drained"] = rec.mark("전부 지급 확인 (대기 0)") if drained else rec.mark(f"제한 {drain_limit}초 안에 전부 지급되지 않음")
        obs["drained"], obs["q_end"] = drained, q_end
        rec.save("status_after.json", q_end)
        obs["ledger_stats"] = ledger_stats(rec.out / "ledger.jsonl")
        with open(rec.out / "ledger.jsonl", "a", encoding="utf-8") as f:
            for r in prober.ledger_rows():
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        obs["lb"] = parse_lb(ops.lb_log_since(lb_mark), "0.0.0.0")
    except BaseException:
        prober._stop_sending.set()
        prober._stop_all.set()
        if handle is not None:
            safe_stop_sender(ops, rec, handle, prefix)
        rec.mark(f"중단 (단계: {phase}). 진행기는 db-1 을 다시 켜지 않음")
        guide = {
            "before": "장애를 넣기 전에 멈춤 → DB 는 그대로",
            "fence": "db-1 이 멈췄을 수 있음, db-2 는 승격 전. 상태 확인: bash config/db/failover.sh status <DB1> <DB2>\n"
                     "    이럴 때만(db-2 가 recovery=t 로 승격 안 됨): db-1 되살리기 failover.sh unfence-db1 또는 승격 failover.sh promote-db2",
            "promote": "승격 여부 불명. 먼저 failover.sh status. db-2 recovery=f 면 단독 운영 중 → 재합류 failover.sh rejoin-db1\n"
                       "    db-2 recovery=t 면 이럴 때만: failover.sh promote-db2 다시 (db-1 은 차단 상태 유지)",
            "after": "db-2 단독 운영 중 (db-1 차단). 다음: failover.sh rejoin-db1 --apply (plan 먼저)",
        }[phase]
        print(f"\n!!! {guide}\n", flush=True)
        raise
    rec.mark("대조 Job 실행 (결제사 발송 + 시험 주문)")
    rc_, rep = ops.reconcile(run_id, rec.out / "ledger.jsonl", n + n_probe)
    rec.save("reconcile.json", rep)
    obs["reconcile_rc"], obs["reconcile"], obs["n_probe"] = rc_, rep, n_probe
    rec.mark("끝: db-2 단독 운영 상태 (db-1 차단). 재합류는 failover.sh rejoin-db1 로 따로")
    return obs


def db_metrics(o):
    t0 = o.get("t_fault")
    probes = o.get("probes", [])
    after_fence = [p for p in probes if p["acked_at"] and o.get("t_fenced") and p["acked_at"] > o["t_fenced"]]
    after_promote = [p for p in probes if p["acked_at"] and o.get("t_promoted") and p["acked_at"] > o["t_promoted"]]
    first_ack = min((p["acked_at"] for p in after_fence), default=None)
    first_deliv = min((p["delivered_at"] for p in after_promote if p["delivered_at"]), default=None)
    fail_codes = {}
    for p in probes:
        for c in p["codes"]:
            if c is None or not (200 <= c < 300):
                fail_codes[str(c)] = fail_codes.get(str(c), 0) + 1
    rel = lambda t: round(t - t0, 1) if (t and t0) else None  # noqa: E731
    return {"accept_resumed_s": rel(first_ack), "delivery_resumed_s": rel(first_deliv),
            "fence_s": rel(o.get("t_fenced")), "promoted_s": rel(o.get("t_promoted")), "write_ok_s": rel(o.get("t_write_ok")),
            "drained_s": rel(o.get("t_drained")), "probe_fail_codes": fail_codes, "probes": len(probes),
            "probes_after_promote": len(after_promote)}


def db_report_lines(o):
    m = db_metrics(o)
    ls, lb = o.get("ledger_stats", {}), o.get("lb", {})
    return ["", "## DB 전환 관찰 (모두 이 PC 시계, 장애 주입 = failover.sh fence-db1 시작 기준. 사람의 장애 인지·판단 시간은 빠진 절차 실행 시간)", "",
            f"- db-1 정지·자동 시작 차단 명령 완료 +{m['fence_s']}초 (응답 없음 확인은 그 뒤), db-2 승격 완료(recovery=f) +{m['promoted_s']}초, "
            f"스크립트의 관리용 표 쓰기 확인 +{m['write_ok_s']}초",
            f"- 접수 재개 관찰 (차단 뒤 처음 2xx 를 받은 시험 주문): +{m['accept_resumed_s']}초 — 실제 재개는 이보다 빠를 수 있음(시험 주문 간격)",
            f"- 지급 재개 (승격 뒤 접수된 시험 주문이 처음 지급 완료로 보인 시각): +{m['delivery_resumed_s']}초 (상태 조회 약 2초 간격)",
            f"- 대기열 전체 처리 완료 확인: +{m['drained_s']}초",
            f"- 장애 전 2xx 목록 {o.get('pre_acked_count')}건 중 승격한 db-2 에 없는 것 {len(o.get('pre_acked_missing_on_db2', []))}건",
            f"- 시험 주문 {m['probes']}건 (승격 뒤 접수 {m['probes_after_promote']}건), 2xx 가 아닌 응답 {m['probe_fail_codes']} (None = 연결 실패)",
            f"- 결제사: 첫 시도에 2xx 를 못 받아 재시도한 이벤트 {ls.get('retried_events')}건, 최대 시도 {ls.get('max_attempts')}회",
            f"- lb 접근 기록(lb 시계): POST /webhooks {lb.get('webhook_requests')}건, 결제사·시험 주문이 받은 응답 코드 {lb.get('client_status')}",
            f"- lb 경유 상태 조회 실패 {o.get('status_query_failures')}회",
            "- 끝 상태: db-2 단독 운영 (복제본 없음). 재합류·원래 역할 복귀는 failover.sh 로 따로 실행하고 시각을 기록"]


def judge_db(o):
    n, pre = o["n"], o["pre"]
    d0, dead0 = pre["queue"]["counts"]["delivered"], pre["queue"]["counts"]["dead"]
    s = o.get("send", {})
    m = db_metrics(o)
    probes = o.get("probes", [])
    rec = o.get("reconcile", {})
    exp = rec.get("expectation", {})
    np_ = o.get("n_probe", 0)
    missing = o.get("pre_acked_missing_on_db2", [])
    checks = [
        ("결제사 N건 모두 최종 2xx (재시도 포함)", s.get("sent_events") == n and s.get("acked") == n,
         f"발송 {s.get('sent_events')} / 접수 {s.get('acked')} / 목표 {n}"),
        ("시험 주문 모두 최종 2xx·지급", np_ >= 1 and all(p["acked_at"] and p["delivered_at"] for p in probes),
         f"{sum(1 for p in probes if p['acked_at'] and p['delivered_at'])} / {np_}"),
        ("장애 전 2xx 목록이 승격한 db-2 에 모두 있음 (RPO)", o.get("pre_acked_count", 0) >= 1 and not missing,
         f"{o.get('pre_acked_count', 0) - len(missing)} / {o.get('pre_acked_count')}"),
        ("db-1 차단·db-2 승격·쓰기 확인 (failover.sh)", all(o.get(k) for k in ("t_fenced", "t_promoted", "t_write_ok")),
         f"정지·차단 명령 +{m['fence_s']}초, 승격 +{m['promoted_s']}초, 쓰기 +{m['write_ok_s']}초"),
        ("접수 재개 확인 (차단 뒤 2xx 받은 시험 주문 ≥ 1)", m["accept_resumed_s"] is not None, f"+{m['accept_resumed_s']}초"),
        ("지급 재개 확인 (승격 뒤 접수된 시험 주문의 지급 ≥ 1)", m["delivery_resumed_s"] is not None, f"+{m['delivery_resumed_s']}초"),
        ("전부 지급, 대기 0, 확인 필요(dead) 그대로",
         o["drained"] and o["q_end"]["counts"]["delivered"] - d0 == n + np_ and waiting(o["q_end"]) == 0
         and o["q_end"]["counts"]["dead"] == dead0,
         f"지급 완료 증가 {o['q_end']['counts']['delivered'] - d0} / {n + np_}, 대기 {waiting(o['q_end'])}, "
         f"dead {dead0}→{o['q_end']['counts']['dead']}"),
        ("대조: 단계별 건수 = 결제사 N + 시험 주문", exp.get("ok") is True, json.dumps(exp.get("counts"), ensure_ascii=False)),
        ("대조: 결제 ID별 누락·중복·불일치 0", rec.get("ok") is True and o["reconcile_rc"] == 0,
         f"미지급 {len(rec.get('acked_but_not_granted', []))}, 필드 불일치 "
         f"{len(rec.get('event_field_mismatch', []))}/{len(rec.get('grant_field_mismatch', []))}, "
         f"인벤토리 불일치 {len(rec.get('inventory_mismatch', []))} (종료 코드 {o['reconcile_rc']})"),
    ]
    return all(c[1] for c in checks), checks


# ---------------------------------------------------------------- s1: 시연 (사람이 구매)

def s1_precheck(ops, user):
    problems = []
    if not USER_RE.match(user):
        raise Abort("사용자 ID 는 영문·숫자·_- 3~32자")
    q0 = ops.queue()
    inv = ops.inventory(user)
    led = ops.shop_ledger(user)
    ready = ops.item_ready()
    retry0 = ops.retry_total()
    if inv:
        problems.append(f"이 사용자 가방이 비어 있지 않음 {inv} → 처음 쓰는 사용자 ID 로 (인벤토리 대조를 위해)")
    if led:
        problems.append(f"이 사용자 주문이 상점에 이미 {len(led)}건 있음 → 처음 쓰는 사용자 ID 로")
    if waiting(q0) != 0:
        problems.append(f"대기 중 이벤트가 {waiting(q0)}건 있음 (0 이어야 함)")
    if ready < 1:
        problems.append("item-server Ready 0 (item-start 먼저)")
    return {"queue": q0, "inventory": inv, "ledger": led, "item_ready": ready, "retry_total": retry0}, problems


def run_s1(ops, rec, user, expect, hold, drain_limit, run_id, interval=2.0):
    pre, problems = s1_precheck(ops, user)
    if problems:
        raise Abort("; ".join(problems))
    rec.save("status_before.json", pre["queue"])
    obs = {"mode": "s1", "user": user, "expect": expect, "hold": hold, "pre": pre}
    ops.pause(f"상점(사용자 ID {user})과 Grafana(LootKeeper 운영, 최근 15분)를 나란히 띄우세요. "
              "Enter 를 누르면 지급 서버를 멈춥니다", "ready")
    obs["t_start"] = rec.mark("시연 시작")
    active = False
    try:
        rec.mark("장애 명령: item-stop")
        active = True
        obs["fault_output"] = ops.fault("item-stop")
        obs["t_fault"] = rec.mark("item-server 중단 확인 (Pod 0개)")
        obs["q_fault"] = ops.queue()
        rec.poll(obs["q_fault"])
        while True:
            ops.pause(f"상점에서 사용자 {user} 로 {expect}건 구매하세요. 화면에 '접수 완료 · 지급 대기'가 보이면", "buy")
            led = ops.shop_ledger(user)
            if len(led) > expect:
                raise Abort(f"주문이 {len(led)}건으로 목표 {expect}건보다 많음 (목표를 바꾸지 않고 실패로 끝냄)")
            if len(led) == expect:
                break
            print(f"    아직 {len(led)}건입니다. {expect - len(led)}건 더 구매한 뒤 Enter", flush=True)
        obs["ledger"] = led
        rec.save("ledger.jsonl", "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in led))
        obs["status_during"] = {r["event_id"]: ops.order_status(r["event_id"]) for r in led}
        rec.mark(f"구매 {len(led)}건 확인: 접수(2xx) {sum(1 for r in led if r['acked'])}건, 상태 "
                 + ", ".join(sorted({(v or {}).get('status', '없음') for v in obs['status_during'].values()})))
        t_next = time.time()
        while time.time() - obs["t_fault"] < hold:
            q = ops.queue()
            rec.poll(q)
            if time.time() >= t_next:
                print(f"    대기 {waiting(q)}건, 지급 완료 {q['counts']['delivered']} "
                      f"(장애 {int(time.time() - obs['t_fault'])}초 / 최소 {hold}초)", flush=True)
                t_next = time.time() + 10
            time.sleep(interval)
        ops.pause("Grafana 에서 '지급 대기' 가 올라간 화면과 상점의 '지급 대기' 화면을 캡처하세요. Enter 를 누르면 복구합니다",
                  "capture-down")
        obs["q_pre"] = ops.queue()
        rec.poll(obs["q_pre"])
        obs["retry_pre"] = ops.retry_total()
        obs["ready_pre"] = ops.item_ready()
        rec.mark(f"복구 직전: 대기 {waiting(obs['q_pre'])}건, 재시도 누계 {pre['retry_total']:g} → {obs['retry_pre']:g}")
        rec.mark("복구 명령: item-start")
        obs["recover_output"] = ops.fault("item-start")
        active = False
        obs["t_recover"] = rec.mark("item-server Ready 확인")
        seen, t0 = {}, time.time()
        while len(seen) < len(led) and time.time() - t0 < drain_limit:
            for r in led:
                if r["event_id"] in seen:
                    continue
                st = ops.order_status(r["event_id"])
                if st and st.get("status") == "delivered":
                    seen[r["event_id"]] = st
                    rec.mark(f"지급 완료 확인: {r['event_id']} ({r['item_id']} x{r['qty']})")
            rec.poll(ops.queue())
            if len(seen) < len(led):
                time.sleep(interval)
        obs["status_final"] = {r["event_id"]: ops.order_status(r["event_id"]) for r in led}
        obs["drained"] = len(seen) == len(led)
        obs["t_drained"] = rec.mark("전부 지급 확인") if obs["drained"] else rec.mark(
            f"제한 {drain_limit}초 안에 전부 지급되지 않음 ({len(seen)}/{len(led)})")
        obs["q_end"] = ops.queue()
        rec.poll(obs["q_end"])
    except BaseException:
        if active:
            safe_recover(ops, rec, "item-start")
        raise
    ops.pause("상점의 '지급 완료'·가방 화면과 Grafana(대기 0 으로 복귀)를 캡처하세요. Enter 를 누르면 대조합니다", "capture-up")
    rec.mark("대조 Job 실행")
    rc, rep = ops.reconcile(run_id, rec.out / "ledger.jsonl", expect)
    rec.save("reconcile.json", rep)
    obs["reconcile_rc"], obs["reconcile"] = rc, rep
    obs["t_end"] = rec.mark("시연 끝")
    return obs


def judge_s1(o):
    pre, led, expect = o["pre"], o["ledger"], o["expect"]
    during = o["status_during"]
    final = o["status_final"]
    rec = o.get("reconcile", {})
    exp = rec.get("expectation", {})
    checks = [
        ("사전: 처음 쓰는 사용자, 대기열 0", not pre["inventory"] and not pre["ledger"] and waiting(pre["queue"]) == 0,
         f"가방 {pre['inventory'] or '비어 있음'}, 기존 주문 {len(pre['ledger'])}건, 대기 {waiting(pre['queue'])}"),
        (f"구매 {expect}건 모두 2xx 접수", len(led) == expect and all(r["acked"] for r in led),
         f"주문 {len(led)}건, 접수 {sum(1 for r in led if r['acked'])}건"),
        ("구매 확인 때 모두 미지급 (장애 중 구매)",
         len(during) == expect and all(v and v.get("status") in ("pending", "in_flight") for v in during.values()),
         ", ".join(sorted((v or {}).get("status", "없음") for v in during.values()))),
        ("장애 동안 지급 완료 수가 멈춤", o["q_pre"]["counts"]["delivered"] == o["q_fault"]["counts"]["delivered"],
         f"{o['q_fault']['counts']['delivered']} → {o['q_pre']['counts']['delivered']}"),
        ("대기열 = 이번 구매 건수", waiting(o["q_pre"]) == expect, f"복구 직전 대기 {waiting(o['q_pre'])} / {expect}"),
        ("실제 전달 실패: 재시도 지표 증가", o["retry_pre"] - pre["retry_total"] >= 1,
         f"{pre['retry_total']:g} → {o['retry_pre']:g}"),
        ("중단 중 item-server Ready 0", o["ready_pre"] == 0, f"Ready {o['ready_pre']}"),
        ("복구 후 전부 지급", o["drained"] and all(v and v.get("status") == "delivered" for v in final.values()),
         ", ".join(sorted((v or {}).get("status", "없음") for v in final.values()))),
        ("대조: 단계별 건수 = 구매 건수", exp.get("ok") is True, json.dumps(exp.get("counts"), ensure_ascii=False)),
        ("대조: 주문 ID별 누락·중복·불일치 0 (가방 수량 포함)", rec.get("ok") is True and o["reconcile_rc"] == 0,
         f"미지급 {len(rec.get('acked_but_not_granted', []))}, 인벤토리 불일치 {len(rec.get('inventory_mismatch', []))}"
         f" (종료 코드 {o['reconcile_rc']})"),
    ]
    return all(c[1] for c in checks), checks


# ---------------------------------------------------------------- shop-reconcile

def run_shop_reconcile(ops, rec, user, expect, run_id):
    if not USER_RE.match(user):
        raise Abort("사용자 ID 는 영문·숫자·_- 3~32자")
    led = ops.shop_ledger(user)
    rec.save("ledger.jsonl", "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in led))
    rec.mark(f"상점 발송 기록: 사용자 {user} 주문 {len(led)}건")
    rc, rep = ops.reconcile(run_id, rec.out / "ledger.jsonl", expect)
    rec.save("reconcile.json", rep)
    return {"mode": "shop-reconcile", "user": user, "expect": expect, "ledger": led, "reconcile_rc": rc,
            "reconcile": rep}


def judge_shop_reconcile(o):
    rec = o.get("reconcile", {})
    exp = rec.get("expectation", {})
    checks = [
        ("주문 건수 = 목표", len(o["ledger"]) == o["expect"] and o["expect"] > 0, f"{len(o['ledger'])} / {o['expect']}"),
        ("대조: 단계별 건수 = 목표", exp.get("ok") is True, json.dumps(exp.get("counts"), ensure_ascii=False)),
        ("대조: 주문 ID별 누락·중복·불일치 0", rec.get("ok") is True and o["reconcile_rc"] == 0,
         f"인벤토리 불일치 {len(rec.get('inventory_mismatch', []))} (종료 코드 {o['reconcile_rc']})"),
    ]
    return all(c[1] for c in checks), checks


# ---------------------------------------------------------------- 보고서

def write_report(rec, obs, ok, checks, title, scope):
    rows = rec.rows
    t0 = rows[0]["t"] if rows else time.time()
    lines = [f"# {title}", "", f"> 자동 생성. {scope}",
             "> 시각은 실행한 PC 시계(KST). 주문의 접수·지급 시각은 DB 시계. 이 파일에는 IP·비밀 값이 없다.", "",
             "| 확인 | 결과 | 값 |", "|---|---|---|"]
    lines += [f"| {c[0]} | {'통과' if c[1] else '실패'} | {c[2]} |" for c in checks]
    lines += ["", f"**판정: {'통과' if ok else '실패'}**", "", "## 타임라인", "", "| KST | 경과 | 단계 |", "|---|---|---|"]
    for r in rows:
        el = int(r["t"] - t0)
        lines.append(f"| {r['kst']} | +{el // 60:02d}:{el % 60:02d} | {r['what']} |")
    if obs.get("t_fault") and obs.get("t_recover"):
        lines += ["", f"- 장애 지속(장애 확인 → 복구 확인): 약 {obs['t_recover'] - obs['t_fault']:.1f}초"]
    if obs.get("t_recover") and obs.get("t_drained") and obs.get("drained"):
        lines.append(f"- 복구 확인 → 전부 지급 확인: 약 {obs['t_drained'] - obs['t_recover']:.1f}초 "
                     "(조회 간격 2초라 실제 완료는 확인 시각 이전일 수 있음. 장애 전체 복구 시간과는 다른 값)")
    if obs.get("mode") == "bulk" and obs.get("q_fault") and obs.get("q_pre"):
        lines.append(f"- 시험 전체 접수 {obs['send'].get('acked')}건 중 장애 확인 뒤 저장 {total(obs['q_pre']) - total(obs['q_fault'])}건")
    if rec.polls:
        lines.append(f"- 관찰한 최대 대기: {max(p['waiting'] for p in rec.polls)}건")
    if obs.get("mode") == "node":
        lines += node_report_lines(obs)
    if obs.get("mode") == "db":
        lines += db_report_lines(obs)
    if obs.get("mode") == "s1":
        lines += ["", "## 주문별 (DB 시각을 KST 로 표시, 접수 → 지급)", "", "| 주문 | 상품 | 수량 | 접수 | 지급 | 지급까지 | 시도 |",
                  "|---|---|---|---|---|---|---|"]
        for r in obs["ledger"]:
            st = obs["status_final"].get(r["event_id"]) or {}
            ra, da = db_epoch(st.get("received_at")), db_epoch(st.get("delivered_at"))
            gap = f"{da - ra:.1f}초" if ra and da else ""
            lines.append(f"| {r['event_id']} | {r['item_id']} | {r['qty']} | {kst(ra) if ra else ''} | {kst(da) if da else ''} "
                         f"| {gap} | {st.get('attempts')} |")
    lines += ["", "파일: timeline.tsv(단계 시각), polls.tsv(대기열 조회), ledger.jsonl(결제사·상점 발송 기록), "
                  "reconcile.json(대조 Job 출력), obs.json(판정 입력)"
              + (", nodes.tsv(노드·앱 Ready·대기열 2초 조회)" if obs.get("mode") == "node" else "")
              + (", pre_acked.txt(장애 전 2xx 목록), pre_acked_missing.txt, failover_*.txt(전환 단계 출력, IP 가림)" if obs.get("mode") == "db" else "")]
    rec.save("report.md", "\n".join(lines) + "\n")
    print("\n".join(lines[lines.index("| 확인 | 결과 | 값 |"):lines.index("## 타임라인")]), flush=True)


# ---------------------------------------------------------------- 명령줄

PLAN = {
    "bulk": """할 일 (--apply 일 때)
  1. 사전 확인: 대기 0, item-server Ready, 남은 발송 없음, 재시도 누계 (읽기만) → k6 VM 발송 준비
  2. 모의 결제사(k6 VM)가 lb https 로 {n}건을 초당 {rate:g}건 발송 (서로 다른 이벤트, 실행별 사용자 ID)
  3. {when} → fault.sh {stop}
  4. 장애 확인 뒤 최소 {hold}초 유지하며 2초마다 대기열 기록. 발송이 끝날 때까지는 계속 유지
  5. 복구 직전: 대기열·재시도 지표(Prometheus)·item-server Ready 기록 → fault.sh {start}
  6. 전부 지급(대기 0)까지 최대 {drain}초 기다림 → 대조 Job(lk-audit, 목표 {n}건)
  7. 판정: 접수 {n}/{n}, (발송 도중) 장애 전 정상 지급 ≥1·장애 뒤 추가 접수 ≥1 / (장애 먼저) 장애 전 지급 0·저장 = N,
     장애 동안 지급 완료 수 멈춤, 대기열 = 미지급분, 재시도 증가, 복구 후 전부 지급, 대조 불일치 0
  클러스터 변경: {stop}·{start} (오류·중단·발송 시간 초과 시 이번 발송을 끄고 {start} 자동 실행), lk-audit 에 ConfigMap·Job (Job 은 1시간 뒤 삭제)
  예상 시간: 약 {mins}분""",
    "s1": """할 일 (--apply 일 때, 단계마다 Enter)
  1. 사전 확인: 사용자 {user} 가 처음 쓰는 ID(가방·주문 없음), 대기 0, item-server Ready (읽기만)
  2. Enter → fault.sh item-stop (Pod 0개 확인)
  3. 사람이 상점에서 {user} 로 {expect}건 구매 → Enter → 상점 발송 기록에서 {expect}건·접수·미지급 확인
  4. 장애 최소 {hold}초 유지(10초마다 대기열 표시) → Grafana·상점 캡처 → Enter
  5. 복구 직전 기록 → fault.sh item-start → 주문별 지급 완료 시각 기록
  6. 캡처 → Enter → 대조 Job(주문 ID별, 목표 {expect}건) → report.md
  클러스터 변경: item-stop·item-start (오류·중단 시 item-start 자동 실행), lk-audit 에 ConfigMap·Job""",
    "node": """할 일 (--apply 일 때)
  1. 사전 확인(읽기만): 노드 모두 Ready, 앱 4종 각 2/2, 대상 노드 {node} 에 앱 4종이 1개씩, 컨트롤 노드 아님,
     대상 워커 boot_id 읽기(기록해 둔 호스트 키로만 접속), 대기 0, 남은 발송 없음 → k6 VM 발송 준비, lb 접근 기록 위치 표시
  2. 모의 결제사(k6 VM)가 lb https 로 {n}건을 초당 {rate:g}건 발송 (2xx 까지 재시도)
  3. 발송 시작 {after:g}초 뒤 + 이번 시험분 지급 1건 이상 확인 뒤 → 대상 워커에서 hostname 이 {node} 인지 확인하고
     2초 뒤 재부팅 예약 (sudo systemd-run ... systemctl reboot)
  4. 2초마다 노드 Ready·앱별 Ready Pod 수·대기열 기록 (nodes.tsv). 장애 중 상태 조회 실패는 세고 계속
  5. boot_id 가 바뀌고 노드 Ready·앱 각 2/2 가 되고 발송이 끝날 때까지 (최대 {limit}초) → 전부 지급(최대 {drain}초) → 대조 Job
  6. lb 접근 기록에서 POST /webhooks 의 대상 노드 실패·다른 노드 재전송 수를 셈 (결과에는 IP 를 쓰지 않음)
  7. 판정: 접수 {n}/{n}, 장애 전 정상 지급 ≥1, boot_id 바뀜, 대상 노드 앱 4종 재시작, 장애 중 지급 계속,
     복귀(Ready·2/2), 전부 지급·dead 그대로, 대조 불일치 0
  클러스터 변경: 대상 워커 재부팅 1회 (복구 명령 없음. 돌아오지 않으면 멈추고 할 일을 알려 줌), lk-audit 에 ConfigMap·Job
  예상 시간: 약 {mins}분""",
    "db": """할 일 (--apply 일 때)
  1. 사전 확인(읽기만): db-1 primary·db-2 standby, db-1 → db2 TLS sync, 동기 상대(db-1 'db2', db-2 빈 값), synchronous_commit on·덮어쓰기 없음,
     db-1 .pgpass(prepare 완료), 앱 계정(lk_status)의 db-2 TLS 접속, 앱 각 2/2, 대기 0, 남은 발송 없음
  2. 모의 결제사가 {n}건을 초당 {rate:g}건 + 이 PC 가 서명한 시험 주문을 2초마다 1건 (둘 다 lb https, 2xx 까지 재시도)
  3. 발송 시작 {after:g}초 뒤 + 이번 시험분 지급 확인 뒤 → 결제사·시험 주문의 '이미 2xx 받은 목록'을 받아 저장
  4. 장애: failover.sh fence-db1 (db-1 immediate 정지, start.conf disabled, systemd mask, 멈춤·응답 없음 확인)
  5. 전환: failover.sh promote-db2 (db-1 차단 확인 → 승격 → 동기 상대 비움 → 5초 쓰기 확인) → db-2 에 3번 목록이 모두 있는지
  6. 발송 끝 → 시험 주문 모두 2xx·지급 → 전부 지급(최대 {drain}초) → 대조 Job(결제사 + 시험 주문)
  7. 판정: 접수 {n}/{n}, 시험 주문 전부, 장애 전 2xx 목록 db-2 에 전부, 차단·승격·쓰기 확인, 접수·지급 재개 관찰, 전부 지급·dead 그대로, 대조 불일치 0
  끝 상태: db-2 단독 운영(복제본 없음), db-1 차단. 오류가 나도 db-1 을 자동으로 켜지 않음 (단계별 안내 출력)
  다음(따로): failover.sh rejoin-db1 → (발송 멈춤·대기 0) switchover-to-db1 → rejoin-db2
  예상 시간: 약 {mins}분""",
    "shop-reconcile": """할 일 (--apply 일 때)
  1. 상점 발송 기록(shop Pod 안 /admin/ledger)에서 사용자 {user} 주문을 꺼냄
  2. 대조 Job(lk-audit, 읽기 전용 감사 계정, 목표 {expect}건)으로 주문 ID별 사용자·상품·수량·지급·가방 수량 대조
  클러스터 변경: lk-audit 에 ConfigMap·Job (Job 은 1시간 뒤 삭제). 장애 없음""",
}


def main(argv=None, ops=None):
    ap = argparse.ArgumentParser(description="장애 시험 진행기 (plan 기본, --apply 로 실행)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("bulk")
    b.add_argument("--fault", choices=sorted(FAULTS), required=True)
    b.add_argument("--count", type=int, default=300)
    b.add_argument("--rate", type=float, default=10.0)
    b.add_argument("--fault-after", type=float, default=None,
                   help="발송 시작 몇 초 뒤 장애를 넣을지. 0 = 장애 먼저 넣고 발송 (기본: item 8, net 0)")
    b.add_argument("--hold", type=float, default=60.0, help="장애 확인 뒤 최소 유지 시간(초)")
    b.add_argument("--drain-limit", type=float, default=600.0)
    b.add_argument("--send-timeout", type=float, default=None, help=argparse.SUPPRESS)  # 기본: N/속도 + 240초
    s = sub.add_parser("s1")
    s.add_argument("--user", required=True)
    s.add_argument("--expect", type=int, required=True)
    s.add_argument("--hold", type=float, default=60.0)
    s.add_argument("--drain-limit", type=float, default=300.0)
    w = sub.add_parser("node")
    w.add_argument("--node", required=True, help="대상 워커 노드 이름 (kubectl get nodes)")
    w.add_argument("--count", type=int, default=1200, help="노드 이상 표시(수십 초)보다 발송이 길도록 기본 1200건(초당 10건, 약 2분)")
    w.add_argument("--rate", type=float, default=10.0)
    w.add_argument("--fault-after", type=float, default=8.0)
    w.add_argument("--ready-limit", type=float, default=600.0)
    w.add_argument("--drain-limit", type=float, default=600.0)
    dbp = sub.add_parser("db")
    dbp.add_argument("--count", type=int, default=1200)
    dbp.add_argument("--rate", type=float, default=10.0)
    dbp.add_argument("--fault-after", type=float, default=20.0)
    dbp.add_argument("--drain-limit", type=float, default=600.0)
    r = sub.add_parser("shop-reconcile")
    r.add_argument("--user", required=True)
    r.add_argument("--expect", type=int, required=True)
    for p in (b, s, w, dbp, r):
        p.add_argument("--apply", action="store_true", help="실제로 실행 (없으면 plan 만)")
        p.add_argument("--out", help=argparse.SUPPRESS)
    a = ap.parse_args(argv)

    if a.cmd == "bulk":
        if a.fault_after is None:
            a.fault_after = 8.0 if a.fault == "item" else 0.0
        if not (1 <= a.count <= 2000 and 0 < a.rate <= 50):
            raise SystemExit("중단: --count 1~2000, --rate 0~50")
    if a.cmd in ("node", "db") and not (1 <= a.count <= 2000 and 0 < a.rate <= 50 and a.fault_after >= 0):
        raise SystemExit("중단: --count 1~2000, --rate 0~50, --fault-after 0 이상")
    if a.cmd in ("s1", "shop-reconcile") and not (1 <= a.expect <= 20):
        raise SystemExit("중단: --expect 1~20")
    tag = {"bulk": "b" + ("i" if getattr(a, "fault", "") == "item" else "n"), "s1": "s1", "node": "wn", "db": "df",
           "shop-reconcile": "shop"}[a.cmd]
    run_id = f"{tag}-{time.strftime('%m%d-%H%M%S')}"
    try:
        ops = ops or CloudOps(need_image=True)
        if a.cmd == "bulk":
            stop, start = FAULTS[a.fault]
            when = ("장애를 먼저 넣고 발송 시작" if a.fault_after <= 0
                    else f"발송 시작 {a.fault_after:g}초 뒤 + 이번 시험분 지급 1건 이상 확인 뒤")
            plan = PLAN["bulk"].format(n=a.count, rate=a.rate, when=when, stop=stop, start=start, hold=int(a.hold),
                                       drain=int(a.drain_limit),
                                       mins=int((max(a.hold, a.count / a.rate) + 120) // 60) + 1)
            pre, problems = bulk_precheck(ops, a.fault)
        elif a.cmd == "node":
            plan = PLAN["node"].format(node=a.node, n=a.count, rate=a.rate, after=a.fault_after, limit=int(a.ready_limit),
                                       drain=int(a.drain_limit), mins=int((a.count / a.rate + 300) // 60) + 1)
            pre, problems = node_precheck(ops, a.node)
        elif a.cmd == "db":
            plan = PLAN["db"].format(n=a.count, rate=a.rate, after=a.fault_after, drain=int(a.drain_limit),
                                     mins=int((a.count / a.rate + 300) // 60) + 1)
            pre, problems = db_precheck(ops)
        elif a.cmd == "s1":
            plan = PLAN["s1"].format(user=a.user, expect=a.expect, hold=int(a.hold))
            pre, problems = s1_precheck(ops, a.user)
        else:
            plan = PLAN["shop-reconcile"].format(user=a.user, expect=a.expect)
            pre, problems = {}, []
        print(plan)
        if pre:
            print(f"\n사전 확인 (읽기만): 대기 {waiting(pre['queue'])}건, 지급 완료 {pre['queue']['counts']['delivered']}, "
                  f"확인 필요 {pre['queue']['counts']['dead']}, item-server Ready {pre['item_ready']}, "
                  f"재시도 누계 {pre['retry_total']:g}")
        if a.cmd == "node" and pre:
            print(f"대상 노드 앱 Pod: {', '.join(p['app'] + '(재시작 ' + str(p['restarts']) + ')' for p in pre['on_node'])}, "
                  f"앱 Ready {pre['ready']}, boot_id {'읽음' if pre['boot_id'] else '못 읽음'}")
        if a.cmd == "db" and pre:
            print(f"DB: 역할 {pre['roles']}, 복제 {pre['replication']}, 동기 상대 {pre['sync_names']}, "
                  f"synchronous_commit {pre['synchronous_commit']}(덮어쓰기 {pre['sync_commit_overrides']}), 앱 db-2 TLS {pre['app_tls_db2']}")
        for p in problems:
            print(f"  문제: {p}")
        if not a.apply:
            print("\nplan 만 보여 줬습니다. 실행하려면 같은 명령 끝에 --apply 를 붙이세요."
                  + (" (지금 상태로는 실행해도 사전 확인에서 멈춥니다)" if problems else ""))
            return 1 if problems else 0
        rec = Recorder(a.out or ROOT / "tests" / "cloud" / "results" / run_id)
        print(f"\nRUN_ID={run_id} → {rec.out}")
        if a.cmd == "bulk":
            obs = run_bulk(ops, rec, a.fault, a.count, a.rate, a.fault_after, a.hold, a.drain_limit, run_id,
                           send_timeout=a.send_timeout)
            ok, checks = judge_bulk(obs)
            scope = (f"장애 중 대량 발송 ({ops.via}), 장애 = "
                     + ("item-server 중단" if a.fault == "item" else "dispatcher → item-server 통신 차단(NetworkPolicy)")
                     + f", {a.count}건·초당 {a.rate:g}건. 부하 시험이 아님.")
            title = f"장애 중 대량 발송 시험 ({a.fault}) RUN_ID={run_id}"
        elif a.cmd == "node":
            obs = run_node(ops, rec, a.node, a.count, a.rate, a.fault_after, a.ready_limit, a.drain_limit, run_id)
            ok, checks = judge_node(obs)
            scope = (f"워커 1대 장애 ({ops.via}): 발송 도중 대상 워커 재부팅, {a.count}건·초당 {a.rate:g}건. "
                     "RTO·부하 시험이 아님. Pod 재배치는 범위 밖.")
            title = f"워커 1대 장애 시험 (재부팅) RUN_ID={run_id}"
        elif a.cmd == "db":
            obs = run_db(ops, rec, a.count, a.rate, a.fault_after, a.drain_limit, run_id)
            ok, checks = judge_db(obs)
            scope = (f"DB primary 장애 → 수동 전환 ({ops.via}): 발송 도중 db-1 immediate 정지·차단 → db-2 승격. "
                     f"{a.count}건·초당 {a.rate:g}건 + 시험 주문. 시간은 사람의 인지·판단을 뺀 절차 실행 시간. 끝 상태 db-2 단독 운영.")
            title = f"DB 전환 시험 RUN_ID={run_id}"
        elif a.cmd == "s1":
            obs = run_s1(ops, rec, a.user, a.expect, a.hold, a.drain_limit, run_id)
            ok, checks = judge_s1(obs)
            scope = (f"S1 시연 ({ops.via}): 지급 서버 중단 중 상점 구매 {a.expect}건 → 복구 후 지급. "
                     "사람이 브라우저로 구매·캡처.")
            title = f"S1 지급 서버 장애 시연 RUN_ID={run_id}"
        else:
            obs = run_shop_reconcile(ops, rec, a.user, a.expect, run_id)
            ok, checks = judge_shop_reconcile(obs)
            scope = f"상점 주문 대조 ({ops.via}), 사용자 {a.user}. 장애 없음."
            title = f"상점 주문 대조 RUN_ID={run_id}"
        rec.save("obs.json", obs)
        write_report(rec, obs, ok, checks, title, scope)
        print(f"\n판정: {'통과' if ok else '실패'}  ({rec.out / 'report.md'})")
        return 0 if ok else 1
    except Abort as exc:
        print(f"중단: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
