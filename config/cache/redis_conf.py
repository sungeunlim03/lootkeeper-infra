"""Redis(조회 캐시) 설정 파일 두 개를 만든다: lootkeeper.conf(서버 설정)와 users.acl(사용자·권한).
setup-redis.sh 가 이 PC 에서 만든 뒤 cache VM 에 올린다. 로컬 시험(tests/local/test_cache.py)도 같은 파일로 Redis 를 띄운다.

  python3 config/cache/redis_conf.py --bind <IP> [<IP> ...] --tls-dir <폴더> --out <폴더>   (비밀번호는 표준 입력 2줄)

표준 입력: 1줄 = lk_status 비밀번호, 2줄 = lk_ops 비밀번호. 파일에는 SHA-256 해시만 쓴다 (VM 디스크에 비밀번호 원문을 남기지 않음)
설계
  - TLS 만 받는다 (port 0, tls-port 6379). 서버 인증서는 시험용 CA 가 발급, 클라이언트 인증서는 요구하지 않음(비밀번호로 인증)
  - default 사용자 끔. lk_status = 앱(status-api)용: 키 lk:st:* 의 GET·SET·DEL·PING 만
    lk_ops = 운영 확인용(setup-redis.sh status·시험): 모든 명령. 비밀번호는 저장소 밖 secrets/redis.env 에만
  - 캐시 전용: 디스크 저장 끔(save "", appendonly no), 메모리 상한 256MB 넘으면 오래 안 쓴 키부터 지움(allkeys-lru)
"""
import argparse
import hashlib
import os
import re
import sys
from pathlib import Path

IP_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")


def render(binds, tls_dir, maxmemory="256mb", port=6379, acl_path="/etc/redis/users.acl"):
    conf = [
        "# LootKeeper 조회 캐시 설정 (config/cache/redis_conf.py 가 만듦, 손으로 고치지 않음)",
        f"bind {' '.join(binds)}",
        "protected-mode yes",
        "port 0",
        f"tls-port {port}",
        f"tls-cert-file {tls_dir}/cache.crt",
        f"tls-key-file {tls_dir}/cache.key",
        f"tls-ca-cert-file {tls_dir}/ca.crt",
        "tls-auth-clients no",
        'tls-protocols "TLSv1.2 TLSv1.3"',
        f"maxmemory {maxmemory}",
        "maxmemory-policy allkeys-lru",
        'save ""',
        "appendonly no",
        f"aclfile {acl_path}",
    ]
    return "\n".join(conf) + "\n"


def render_acl(status_pw, ops_pw):
    if len(status_pw) < 16 or len(ops_pw) < 16 or status_pw == ops_pw:
        raise SystemExit("비밀번호는 16자 이상이고 서로 달라야 함")
    h = lambda p: hashlib.sha256(p.encode()).hexdigest()  # noqa: E731
    return ("user default off resetkeys resetchannels -@all\n"
            f"user lk_status on #{h(status_pw)} resetkeys ~lk:st:* resetchannels -@all +get +set +del +ping\n"
            f"user lk_ops on #{h(ops_pw)} ~* &* +@all\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bind", nargs="+", required=True)
    ap.add_argument("--tls-dir", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--port", type=int, default=6379)
    ap.add_argument("--acl-path", default="/etc/redis/users.acl")
    ap.add_argument("--maxmemory", default="256mb")
    a = ap.parse_args()
    for ip in a.bind:
        if not IP_RE.match(ip):
            raise SystemExit(f"bind 주소 형식이 이상함: {ip}")
    lines = sys.stdin.read().splitlines()
    if len(lines) < 2:
        raise SystemExit("표준 입력으로 비밀번호 2줄이 필요함")
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "lootkeeper.conf").write_text(render(a.bind, a.tls_dir, a.maxmemory, a.port, a.acl_path), encoding="utf-8")
    old = os.umask(0o077)
    try:
        (out / "users.acl").write_text(render_acl(lines[0].strip(), lines[1].strip()), encoding="utf-8")
    finally:
        os.umask(old)
    print(f"만듦: {out}/lootkeeper.conf, {out}/users.acl (비밀번호는 해시만)")


if __name__ == "__main__":
    main()
