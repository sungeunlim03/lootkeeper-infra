# 시연 상점 흐름·지표 로컬 시험 (2026-12-07T12:15:47)

> 범위: 로컬 단일 호스트, PostgreSQL 16 단일 서버(복제 없음), 실제 앱 프로세스. 클라우드 검증 아님.

실행: `python3 tests/local/test_shop_demo.py`

| 시험 | 확인할 결과 | 결과 |
|---|---|---|
| D1 정상 구매 | 구매 → 접수 → 지급 완료, 인벤토리 보석 +2 | 통과 |
| D2 지급 서버 중단 → 복구 후 자동 지급 | 중단 중 지급 대기·인벤토리 조회 불가, 복구 후 재구매 없이 전부 지급 | 통과 |
| D3 같은 알림 재전송 → 중복 지급 없음 | receiver duplicate, 인벤토리·지급 기록 그대로, 바깥 주소는 404 | 통과 |
| D4 입력 검증·초당 상한 | 잘못된 입력 400, 초당 5건 넘으면 429 | 통과 |
| D5 수신 API 중단 → 결제사 재시도 | receiver 중단 중 '전달 중', 다시 뜨면 접수·지급 | 통과 |
| D6 지표 값 = 실제 결과 | 대기열 지표 = DB 건수, 지급 완료 지표 = DB delivered, DB 중단 시 scrape_ok 0 | 통과 |

## D1 정상 구매

```json
{
  "page": 200,
  "csp": "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'",
  "catalog": 6,
  "purchase": {
    "order_id": "shop_32020d38df3e47959517",
    "payment": "paid",
    "relay": "acked",
    "send_attempts": 1,
    "last_error": null
  },
  "seconds_to_delivered": 0.23,
  "order": {
    "order_id": "shop_32020d38df3e47959517",
    "user_id": "player_d1",
    "item_id": "gem_box",
    "qty": 2,
    "created_at": 1796613322.3843353,
    "relay": "acked",
    "send_attempts": 1,
    "last_error": null,
    "stage": "delivered",
    "message": "지급 완료",
    "attempts": 1,
    "received_at": "2026-12-07T12:15:22.387745+09:00",
    "delivered_at": "2026-12-07T12:15:22.487634+09:00"
  },
  "inventory": {
    "gem_box": 2
  }
}
```

## D2 지급 서버 중단 → 복구 후 자동 지급

```json
{
  "down_seconds": 6.6,
  "stages_during": [
    "waiting",
    "waiting",
    "waiting"
  ],
  "messages_during": [
    "접수 완료 · 지급 대기 중",
    "접수 완료 · 지급 대기 중",
    "접수 완료 · 지급 대기 중"
  ],
  "inventory_during": [
    503,
    {
      "error": "게임 서버 응답 없음 (인벤토리 조회 불가)"
    }
  ],
  "undelivered_in_db_during": 3,
  "max_attempts_during": 7,
  "seconds_to_all_delivered_after_recovery": 0.9,
  "inventory_after": {
    "gem_box": 7,
    "green_cloak": 1,
    "potion_hp": 1
  },
  "attempts_after": [
    8,
    8,
    8
  ]
}
```

## D3 같은 알림 재전송 → 중복 지급 없음

```json
{
  "resend": {
    "order_id": "shop_25eb9f2af02f48e4b71d",
    "receiver_status": 200,
    "receiver_body": {
      "status": "duplicate",
      "event_id": "shop_25eb9f2af02f48e4b71d"
    }
  },
  "inventory_before": {
    "gem_box": 7,
    "green_cloak": 1,
    "potion_hp": 1
  },
  "inventory_after": {
    "gem_box": 7,
    "green_cloak": 1,
    "potion_hp": 1
  },
  "grants_rows": 1,
  "external_addr": "192.0.2.2",
  "external_resend_status": 404
}
```

## D4 입력 검증·초당 상한

```json
{
  "bad_inputs": {
    "user_short": 400,
    "user_chars": 400,
    "unknown_item": 400,
    "qty_0": 400,
    "qty_11": 400,
    "qty_bool": 400,
    "qty_str": 400,
    "not_json": 400
  },
  "burst_8": [
    200,
    200,
    200,
    200,
    429,
    200,
    429,
    429
  ]
}
```

## D5 수신 API 중단 → 결제사 재시도

```json
{
  "first_response": {
    "order_id": "shop_cbb8431b1984433abecb",
    "payment": "paid",
    "relay": "retrying",
    "send_attempts": 1,
    "last_error": "ConnectError"
  },
  "during": {
    "stage": "relaying",
    "message": "결제 완료 · 지급 요청 전달 중",
    "send_attempts": 2,
    "last_error": "ConnectError"
  },
  "seconds_to_delivered_after_receiver_up": 3.84,
  "after_send_attempts": 4
}
```

## D6 지표 값 = 실제 결과

```json
{
  "db_counts": {
    "delivered": 11
  },
  "metrics": {
    "receiver_accepted": 1.0,
    "receiver_duplicate": 0.0,
    "receiver_duration_count": 1.0,
    "dispatch_delivered": 11.0,
    "dispatch_retry": 21.0,
    "delivery_latency_count": 11.0,
    "delivery_latency_sum": 22.759812000000004,
    "queue_delivered": 11.0,
    "queue_pending": 0.0,
    "queue_scrape_ok": 1.0,
    "item_granted": 9.0,
    "shop_accepted": 11.0,
    "shop_rejected": 8.0
  },
  "queue_scrape_ok_when_db_down": 0.0,
  "note": "receiver·item-server 는 D2·D5 에서 다시 시작해 그 뒤 값만 센다. dispatcher·shop·status-api 는 처음부터"
}
```
