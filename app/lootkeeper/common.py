"""공통: 설정, DB 연결 풀, 서명, 결제 내용 해시."""
import hashlib
import hmac
import json
import os
import time

from psycopg_pool import ConnectionPool

REQUIRED_FIELDS = ("event_id", "game_id", "user_id", "item_id", "qty")


def env(name, default=None, cast=str):
    value = os.environ.get(name, default)
    if value is None:
        raise RuntimeError(f"환경 변수 {name}가 필요합니다")
    return cast(value)


def make_pool(dsn, min_size=1, max_size=10, name="db"):
    """DSN에 여러 주소와 target_session_attrs=read-write를 넣으면
    새 연결을 만들 때 쓰기 가능한 서버를 고른다.
    check=check_connection: 풀에서 꺼내기 전에 연결이 살아 있는지 확인하고,
    끊긴 연결은 버리고 새로 만든다(DB 전환 후 재연결)."""
    return ConnectionPool(
        dsn,
        min_size=min_size,
        max_size=max_size,
        name=name,
        check=ConnectionPool.check_connection,
        timeout=float(os.environ.get("DB_POOL_TIMEOUT", "5")),
        open=True,
    )


def payload_hash(evt):
    """같은 event_id로 내용이 다른 요청을 구분하기 위한 해시."""
    canonical = json.dumps({k: evt[k] for k in REQUIRED_FIELDS}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def sign(secret, timestamp, body):
    """웹훅 서명: HMAC-SHA256(secret, "{timestamp}.{body}")."""
    msg = f"{timestamp}.".encode() + body
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def verify(secrets, timestamp, signature, body, tolerance=300):
    """키 교체 기간을 위해 현재 키와 이전 키를 모두 허용한다.
    오래된 타임스탬프는 재전송 공격 방지를 위해 거부한다."""
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        return False
    if abs(time.time() - ts) > tolerance:
        return False
    return any(hmac.compare_digest(sign(s, ts, body), signature or "") for s in secrets)


def validate_event(evt):
    if not isinstance(evt, dict):
        return "본문이 JSON 객체가 아닙니다"
    for k in REQUIRED_FIELDS:
        if k not in evt:
            return f"{k} 필드가 없습니다"
    if not isinstance(evt["qty"], int) or evt["qty"] <= 0:
        return "qty는 양의 정수여야 합니다"
    for k in ("event_id", "game_id", "user_id", "item_id"):
        if not isinstance(evt[k], str) or not evt[k] or len(evt[k]) > 128:
            return f"{k} 형식이 잘못됐습니다"
    return None
