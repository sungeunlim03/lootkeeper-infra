"""조회 캐시(status-api + Redis) 로컬 시험 — 실제 Redis(TLS·ACL)·PostgreSQL·status-api 를 이 컴퓨터에 띄워서 본다

필요: Linux 의 redis-server(TLS 지원)·PostgreSQL 16(initdb)·openssl, 앱 의존성(fastapi, uvicorn, psycopg, redis)이 있는 python.
없으면 건너뛴다 (Mac 은 대부분 건너뜀. Claude 작업 공간에서 실행해 결과를 남김).
APP_PYTHON=<앱 의존성이 있는 python> 으로 앱을 띄울 python 을 고를 수 있다.

| 시험 | 확인할 결과 |
|---|---|
| C1 캐시 끔 | 헤더 off, Redis 를 쓰지 않음 |
| C2 미스 → 적중 | 첫 조회 miss, 두 번째 hit, 본문 같음 |
| C3 404 | 저장하지 않음 (키 없음) |
| C4 보관 시간 | 지급 완료 60초, 대기 CACHE_TTL_OPEN |
| C5 Redis 중단 | error → (쉬는 동안) skipped, 응답은 DB 값으로 200, 느려지지 않음 / 다시 켜면 돌아옴 |
| C6 우회 | 127.0.0.1 + 헤더면 bypass. Pod 밖 주소에서 온 요청은 헤더가 있어도 우회 안 됨 |
| C7 불일치 표본 | 캐시가 '대기'를 들고 있는 동안 DB 가 지급 완료로 바뀌면 mismatch 와 경과 시간(DB 시계)이 지표에 남음 |
| C8 Redis 권한 | default 끔, 평문 접속 거부, 틀린 비밀번호 거부, lk_status 는 lk:st:* GET·SET 만 (FLUSHALL·CONFIG·다른 키 NOPERM) |
| C9 인증서 불일치 | 다른 CA 로 검증하면 연결 실패 → error, 응답은 DB 값으로 200 |
| C10 Redis 없이 시작 | CACHE_MODE=on 이어도 앱이 뜨고 DB 로 응답 |
| C11 반영 지연 측정기 | tests/load/reflect_probe.py: 캐시가 '대기'를 들고 있을 때 지연이 0 보다 크고 TTL+한 바퀴 이하, 캐시를 끄면 한 바퀴 이하 |

실행: python3 tests/local/test_cache.py
"""
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
APP_PY = os.environ.get("APP_PYTHON", sys.executable)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def find_pg_bin():
    for c in sorted(Path("/usr/lib/postgresql").glob("*/bin"), reverse=True) if Path("/usr/lib/postgresql").exists() else []:
        if (c / "initdb").exists():
            return c
    p = shutil.which("initdb")
    return Path(p).parent if p else None


def have_deps():
    if not shutil.which("redis-server") or not shutil.which("openssl") or not find_pg_bin():
        return "redis-server·openssl·PostgreSQL 중 없음"
    r = subprocess.run([APP_PY, "-c", "import fastapi, uvicorn, psycopg, psycopg_pool, redis, prometheus_client"],
                       capture_output=True)
    if r.returncode != 0:
        return "앱 의존성 없음 (APP_PYTHON 지정)"
    r = subprocess.run(["sh", "-c", "ldd $(command -v redis-server) | grep -q libssl"])
    if r.returncode != 0:
        return "redis-server 에 TLS 없음"
    return None


SKIP = have_deps()


def get(url, headers=None, timeout=5):
    req = urllib.request.Request(url, headers=headers or {})
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.headers.get("X-LK-Cache"), json.loads(r.read()), time.perf_counter() - t0
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("X-LK-Cache"), json.loads(e.read() or b"{}"), time.perf_counter() - t0


def metric(base, name, labels=""):
    with urllib.request.urlopen(base + "/metrics", timeout=5) as r:
        txt = r.read().decode()
    key = name + ("{" + labels + "}" if labels else "")
    for line in txt.splitlines():
        if line.startswith(key + " "):
            return float(line.split()[-1])
    return 0.0


@unittest.skipIf(SKIP, SKIP or "")
class CacheTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        t = cls.tmp
        os.chmod(t, 0o755)
        cls.procs = []
        # 1) 시험용 CA 와 cache 인증서 — config/tls/make-certs.sh 와 같은 방법 (Python 3.13 의 엄격한 인증서 검증을 통과해야 함)
        #    다른 CA(C9)도 같은 방법으로 하나 더
        for name in ("ca", "other"):
            (t / f"{name}.cnf").write_text("[req]\ndistinguished_name = dn\nprompt = no\n[dn]\nCN = Test " + name +
                                         "\n[v3_ca]\nbasicConstraints = critical,CA:TRUE\n"
                                         "keyUsage = critical,keyCertSign,cRLSign\nsubjectKeyIdentifier = hash\n")
            subprocess.run(["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(t / f"{name}.key")],
                           check=True, capture_output=True)
            subprocess.run(["openssl", "req", "-x509", "-new", "-key", str(t / f"{name}.key"), "-sha256", "-days", "2",
                            "-config", str(t / f"{name}.cnf"), "-extensions", "v3_ca", "-out", str(t / f"{name}.crt")],
                           check=True, capture_output=True)
        subprocess.run(["bash", str(ROOT / "config/cache/issue-cert.sh"), str(t), "127.0.0.1"], check=True, capture_output=True)
        # 2) Redis: 저장소의 설정 생성기로 만든 설정 그대로
        cls.status_pw, cls.ops_pw = secrets.token_hex(16), secrets.token_hex(16)
        cls.rport = free_port()
        subprocess.run([sys.executable, str(ROOT / "config/cache/redis_conf.py"), "--bind", "127.0.0.1", "--tls-dir", str(t),
                        "--out", str(t / "redis"), "--port", str(cls.rport), "--acl-path", str(t / "redis/users.acl")],
                       input=f"{cls.status_pw}\n{cls.ops_pw}\n", text=True, check=True, capture_output=True)
        acl = (t / "redis/users.acl").read_text()
        assert cls.status_pw not in acl and cls.ops_pw not in acl, "ACL 파일에 비밀번호 원문이 있음"
        cls.redis_conf = t / "redis/lootkeeper.conf"
        cls.start_redis()
        # 3) PostgreSQL
        cls.pgbin = find_pg_bin()
        cls.runas = []
        if os.geteuid() == 0:
            subprocess.run(["chown", "-R", "nobody", str(t)], check=True)
            cls.runas = ["runuser", "-u", "nobody", "--"]
        cls.pgdata = t / "pg"
        subprocess.run(cls.runas + [str(cls.pgbin / "initdb"), "-D", str(cls.pgdata), "-A", "trust", "-U", "postgres"],
                       check=True, capture_output=True)
        subprocess.run(cls.runas + [str(cls.pgbin / "pg_ctl"), "-D", str(cls.pgdata), "-o",
                                    f"-k {t} -c listen_addresses=''", "-l", str(t / "pg.log"), "-w", "start"],
                       check=True, capture_output=True)
        cls.psql(None, "CREATE DATABASE lootkeeper")
        cls.psql("lootkeeper", (ROOT / "app/schema/lootkeeper.sql").read_text())
        cls.psql("lootkeeper", "INSERT INTO events(event_id, game_id, user_id, item_id, qty, payload_hash, status, delivered_at) "
                               "VALUES ('pay_done','g','u','i',1,'h','delivered',now()),"
                               "('pay_wait','g','u','i',1,'h','pending',NULL),"
                               "('pay_wait2','g','u','i',1,'h','pending',NULL),"
                               "('pay_flip','g','u','i',1,'h','pending',NULL),"
                               "('pay_byp','g','u','i',1,'h','pending',NULL)")
        (t / "redis.pw").write_text(cls.status_pw + "\n")
        os.chmod(t / "redis.pw", 0o644)
        cls.dsn = f"host={t} dbname=lootkeeper user=postgres"

    @classmethod
    def start_redis(cls):
        cls.redis = subprocess.Popen(["redis-server", str(cls.redis_conf)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", cls.rport), 0.2).close()
                return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("redis-server 가 뜨지 않음")

    @classmethod
    def stop_redis(cls):
        cls.redis.send_signal(signal.SIGTERM)
        cls.redis.wait(10)

    @classmethod
    def psql(cls, db, sql):
        args = cls.runas + [str(cls.pgbin / "psql"), "-X", "-q", "-v", "ON_ERROR_STOP=1", "-h", str(cls.tmp), "-U", "postgres"]
        if db:
            args += ["-d", db]
        subprocess.run(args + ["-c", sql], check=True, capture_output=True)

    @classmethod
    def app(cls, mode="on", ca=None, port=None, host="127.0.0.1", **extra):
        port = port or free_port()
        env = {**os.environ, "LK_DB_DSN": cls.dsn, "CACHE_MODE": mode, "CACHE_HOST": "127.0.0.1",
               "CACHE_PORT": str(cls.rport), "CACHE_PASSWORD_FILE": str(cls.tmp / "redis.pw"),
               "CACHE_CA_FILE": str(ca or cls.tmp / "ca.crt"), "CACHE_TTL_OPEN": "3", "CACHE_COOLDOWN": "2",
               "CACHE_VERIFY_SAMPLE": "0", "PYTHONPATH": str(ROOT / "app")}
        env.update({k: str(v) for k, v in extra.items()})
        p = subprocess.Popen([APP_PY, "-m", "uvicorn", "lootkeeper.status_api:app", "--host", host, "--port", str(port)],
                             env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        cls.procs.append(p)
        base = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                urllib.request.urlopen(base + "/healthz", timeout=0.5)
                return base, port
            except OSError:
                if p.poll() is not None:
                    raise RuntimeError("status-api 가 뜨지 않음: " + p.stderr.read()[-800:])
                time.sleep(0.1)
        raise RuntimeError("status-api 가 뜨지 않음 (시간 초과)")

    @classmethod
    def tearDownClass(cls):
        for p in cls.procs:
            p.terminate()
        for p in cls.procs:
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()
        try:
            cls.stop_redis()
        except Exception:
            pass
        subprocess.run(cls.runas + [str(cls.pgbin / "pg_ctl"), "-D", str(cls.pgdata), "-m", "immediate", "stop"],
                       capture_output=True)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def ops(self, *cmd, user="lk_ops", pw=None, tls=True, ca=None):
        args = ["redis-cli", "-h", "127.0.0.1", "-p", str(self.rport), "--no-auth-warning"]
        if tls:
            args += ["--tls", "--cacert", str(ca or self.tmp / "ca.crt")]
        if user:
            args += ["--user", user]
        env = {**os.environ}
        if pw is not False:
            env["REDISCLI_AUTH"] = pw or (self.ops_pw if user == "lk_ops" else self.status_pw)
        r = subprocess.run(args + list(cmd), capture_output=True, text=True, env=env, timeout=10)
        return (r.stdout + r.stderr).strip()

    def test_C1_off(self):
        base, _ = self.app(mode="off")
        st, hdr, body, _ = get(base + "/status/pay_done")
        self.assertEqual((st, hdr, body["status"]), (200, "off", "delivered"))
        self.assertEqual(self.ops("EXISTS", "lk:st:pay_done"), "0")

    def test_C2_C3_C4_miss_hit_ttl(self):
        base, _ = self.app()
        self.ops("DEL", "lk:st:pay_done", "lk:st:pay_wait")
        a = get(base + "/status/pay_done")
        b = get(base + "/status/pay_done")
        self.assertEqual((a[0], a[1]), (200, "miss"))
        self.assertEqual((b[0], b[1]), (200, "hit"))
        self.assertEqual(a[2], b[2])
        self.assertGreater(int(self.ops("TTL", "lk:st:pay_done")), 50)        # 지급 완료 60초
        get(base + "/status/pay_wait")
        self.assertLessEqual(int(self.ops("TTL", "lk:st:pay_wait")), 3)       # 대기 CACHE_TTL_OPEN=3
        st, hdr, _, _ = get(base + "/status/nope_404")
        self.assertEqual((st, hdr), (404, "miss"))
        self.assertEqual(self.ops("EXISTS", "lk:st:nope_404"), "0")           # 404 는 저장 안 함
        self.assertEqual(metric(base, "lk_cache_requests_total", 'result="hit"'), 1.0)

    def test_C5_redis_down(self):
        base, _ = self.app()
        self.stop_redis()
        try:
            r1 = get(base + "/status/pay_wait2")
            r2 = get(base + "/status/pay_wait2")
            self.assertEqual((r1[0], r1[1]), (200, "error"))
            self.assertEqual((r2[0], r2[1]), (200, "skipped"))
            self.assertLess(r1[3], 1.0)                      # 50ms 제한 시간 + DB. 1초를 넘지 않음
            self.assertEqual(r1[2]["status"], "pending")
        finally:
            self.start_redis()
        time.sleep(2.2)                                      # 쉬는 시간(CACHE_COOLDOWN=2) 지난 뒤 다시 씀
        r3 = get(base + "/status/pay_wait2")
        self.assertIn(r3[1], ("miss", "hit"))

    def test_C6_bypass(self):
        base, port = self.app(host="0.0.0.0")
        get(base + "/status/pay_byp")
        st, hdr, _, _ = get(base + "/status/pay_byp", {"X-LK-Cache-Bypass": "1"})
        self.assertEqual(hdr, "bypass")
        # 다른 주소(이 컴퓨터의 바깥 쪽 IP)로 들어오면 출발지가 127.0.0.1 이 아님 → 우회 안 됨
        ip = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
            s.close()
        except OSError:
            pass
        if not ip or ip.startswith("127."):
            self.skipTest("바깥 쪽 IP 가 없음")
        st, hdr, _, _ = get(f"http://{ip}:{port}/status/pay_byp", {"X-LK-Cache-Bypass": "1"})
        self.assertIn(hdr, ("hit", "miss"))

    def test_C7_stale_sample(self):
        base, _ = self.app(CACHE_VERIFY_SAMPLE="1.0", CACHE_TTL_OPEN="30")
        self.ops("DEL", "lk:st:pay_flip")
        self.assertEqual(get(base + "/status/pay_flip")[1], "miss")              # '대기'가 캐시에 들어감
        self.psql("lootkeeper", "UPDATE events SET status='delivered', delivered_at=now() - interval '1.5 seconds' "
                                "WHERE event_id='pay_flip'")
        st, hdr, body, _ = get(base + "/status/pay_flip")
        self.assertEqual((hdr, body["status"]), ("hit", "pending"))              # 낡은 응답 (TTL 동안)
        self.assertEqual(metric(base, "lk_cache_stale_checks_total", 'result="mismatch"'), 1.0)
        self.assertEqual(metric(base, "lk_cache_stale_age_seconds_count"), 1.0)
        self.assertGreaterEqual(metric(base, "lk_cache_stale_age_seconds_sum"), 1.4)

    def test_C8_acl(self):
        self.assertIn("OK", self.ops("SET", "lk:st:selfcheck", "1", "EX", "10", user="lk_status"))
        self.assertIn("NOPERM", self.ops("GET", "other:key", user="lk_status"))
        self.assertIn("NOPERM", self.ops("FLUSHALL", user="lk_status"))
        self.assertIn("NOPERM", self.ops("CONFIG", "GET", "maxmemory", user="lk_status"))
        self.assertIn("WRONGPASS", self.ops("PING", user="lk_status", pw="x" * 32))
        self.assertIn("NOAUTH", self.ops("PING", user=None, pw=False))            # default 사용자 끔
        plain = self.ops("PING", tls=False)
        self.assertNotIn("PONG", plain)                                           # 평문 거부
        self.assertEqual(self.ops("CONFIG", "GET", "save"), "save")               # 디스크 저장 끔 (값 빈 문자열)
        self.assertIn("allkeys-lru", self.ops("CONFIG", "GET", "maxmemory-policy"))

    def test_C9_wrong_ca(self):
        base, _ = self.app(ca=self.tmp / "other.crt")
        st, hdr, body, _ = get(base + "/status/pay_done")
        self.assertEqual((st, hdr, body["status"]), (200, "error", "delivered"))

    def test_C10_start_without_redis(self):
        self.stop_redis()
        try:
            base, _ = self.app()
            st, hdr, body, _ = get(base + "/status/pay_done")
            self.assertEqual((st, body["status"]), (200, "delivered"))
            self.assertEqual(hdr, "error")
        finally:
            self.start_redis()

    def probe(self, base, ids, flip_after=1.0):
        code = "IDS = " + json.dumps(ids) + "\n" + (ROOT / "tests/load/reflect_probe.py").read_text()
        p = subprocess.Popen([sys.executable, "-", "0.2", "30", base + "/status/"], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        p.stdin.write(code)
        p.stdin.close()
        time.sleep(flip_after)
        self.psql("lootkeeper", "UPDATE events SET status='delivered', delivered_at=now() WHERE event_id IN ("
                  + ",".join("'" + i + "'" for i in ids) + ")")
        out = p.stdout.read()
        p.wait(40)
        return json.loads(out.strip().splitlines()[-1])

    def test_C11_reflect_probe(self):
        base, _ = self.app(CACHE_TTL_OPEN="3")
        self.psql("lootkeeper", "INSERT INTO events(event_id, game_id, user_id, item_id, qty, payload_hash) VALUES "
                                "('pr1','g','u','i',1,'h'),('pr2','g','u','i',1,'h'),('pr3','g','u','i',1,'h')")
        r = self.probe(base, ["pr1", "pr2", "pr3"])
        self.assertEqual(r["done"], 3)
        d = [x["delay"] for x in r["rows"]]
        self.assertTrue(all(x is not None and x > 0.2 and x <= 3 + 2 * r["longest_round_s"] + 0.3 for x in d), d)
        base_off, _ = self.app(mode="off")
        self.psql("lootkeeper", "INSERT INTO events(event_id, game_id, user_id, item_id, qty, payload_hash) VALUES "
                                "('po1','g','u','i',1,'h'),('po2','g','u','i',1,'h')")
        r = self.probe(base_off, ["po1", "po2"])
        d = [x["delay"] for x in r["rows"]]
        self.assertTrue(all(x is not None and abs(x) <= r["longest_round_s"] + 0.25 for x in d), d)


if __name__ == "__main__":
    unittest.main(verbosity=2)
