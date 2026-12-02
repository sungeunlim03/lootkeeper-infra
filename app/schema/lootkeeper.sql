-- 중계 서비스 DB: 결제 이벤트 저장 겸 전달 대기열
CREATE TABLE IF NOT EXISTS events (
    event_id        text PRIMARY KEY,                 -- 결제사가 준 결제 ID (중복 판정 기준)
    game_id         text        NOT NULL,
    user_id         text        NOT NULL,
    item_id         text        NOT NULL,
    qty             integer     NOT NULL CHECK (qty > 0),
    payload_hash    text        NOT NULL,             -- 같은 ID로 다른 내용이 오면 409로 거부하기 위한 값
    status          text        NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'in_flight', 'delivered', 'dead')),
    attempts        integer     NOT NULL DEFAULT 0,
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    lease_owner     uuid,                             -- 임대 소유 토큰: 결과 기록 시 일치해야만 갱신
    lease_until     timestamptz,                      -- 이 시각이 지나면 다른 작업자가 다시 가져감
    last_error      text,
    received_at     timestamptz NOT NULL DEFAULT now(),
    delivered_at    timestamptz
);

-- 전달 대상만 빠르게 찾기 위한 부분 인덱스
CREATE INDEX IF NOT EXISTS events_due   ON events (next_attempt_at) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS events_lease ON events (lease_until)     WHERE status = 'in_flight';
