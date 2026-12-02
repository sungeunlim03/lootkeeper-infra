-- 게임사(고객사) 역할의 모의 지급 DB
CREATE TABLE IF NOT EXISTS grants (
    event_id     text PRIMARY KEY,          -- 같은 결제 이벤트는 한 번만 지급 (중복 판정 기록)
    user_id      text        NOT NULL,
    item_id      text        NOT NULL,
    qty          integer     NOT NULL CHECK (qty > 0),
    payload_hash text        NOT NULL,
    granted_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS inventory (
    user_id text   NOT NULL,
    item_id text   NOT NULL,
    qty     bigint NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, item_id)
);
