# 장애 시험 진행기·발송 기록 로컬 시험 (2026-12-07T13:58:42)

> 범위: 로컬 단일 호스트, PostgreSQL 16 단일 서버, 실제 앱 프로세스(dispatcher 1개). net-cut 은 중계기로 흉내(기존 연결도 끊음). 클라우드 검증 아님.
> 참고: 중계기를 거치면 장애가 없어도 재시도가 몇 건 생길 수 있다(중계기 부작용, 중계기 없이 유휴 간격 0.5~6초로 128건 보낸 확인에서는 재시도 0). 그래서 '재시도 증가'는 단독 증거로 쓰지 않고 지급 멈춤·대기열과 함께 판정한다.

실행: `python3 tests/local/test_faultrun.py`

| 시험 | 확인할 결과 | 결과 |
|---|---|---|
| R1 발송 기록 운영자 기능 | 127.0.0.1 만, 사용자별 주문·접수 여부 정확, 바깥 404, 잘못된 ID 400 | 통과 |
| R2 상점 주문 대조 | 발송 기록으로 대조 통과, 수량 바꾼 기록·건수 틀린 목표는 실패 | 통과 |
| R3 plan | --apply 없으면 장애를 넣지 않고 결과 폴더도 만들지 않음 | 통과 |
| R4 bulk item (발송 중 item-stop) | 대기 증가·재시도 증가·지급 멈춤 → 복구 후 전부 지급·대조 통과 | 통과 |
| R5 bulk net (기본: 조용한 시간 → net-cut → 발송) | item-server 살아 있고 지급만 멈춤 → 복구 후 전부 지급·대조 통과 | 통과 |
| R6 s1 (장애 중 구매 3건) | 장애 중 접수·대기 → 복구 후 지급 → 주문 ID별 대조 통과, DB 시각(UTC)도 KST 로 표시 | 통과 |
| R7 고장 난 장애 명령 → 판정 실패 | 장애가 실제로 안 일어나면 bulk(item·net)·s1 모두 실패 | 통과 |
| R8 판정 고장 주입 | 관찰값을 하나씩 나쁘게 바꾸면 해당 확인이 실패 (원본 3개는 통과) | 통과 |
| R9 사전 확인·자동 복구 | 장애가 남아 있거나 쓰던 사용자면 중단, 장애 뒤 오류 시 자동 복구 | 통과 |
| R10 발송 시간 초과 | 끝나지 않는 발송 → 제한 시간에 발송 중지·확인 → 복구 → 실패(종료 코드 2) | 통과 |
| R11 발송 도중 Ctrl-C | 이번 발송 중지(그 뒤 3초간 새 저장 0, 300건 중 일부만 저장) + 지급 서버 복구 | 통과 |
| R12 준비가 오래 걸려도 장애는 정상 지급 뒤 | 준비 → 발송 시작 → 장애 전 지급 확인 → 장애 순서, 판정 통과 | 통과 |

## R1 발송 기록 운영자 기능

```json
{
  "rows": [
    {
      "event_id": "shop_aab3c6dfa3194ae89539",
      "game_id": "game-a",
      "user_id": "ledger_r1",
      "item_id": "gem_box",
      "qty": 2,
      "acked": true,
      "fatal": false,
      "attempts": 1,
      "last_error": null,
      "created_at": 1796619431.078,
      "acked_at": 1796619431.083
    },
    {
      "event_id": "shop_f92ce71ebaf94dc6bf9e",
      "game_id": "game-a",
      "user_id": "ledger_r1",
      "item_id": "apple_juice",
      "qty": 3,
      "acked": true,
      "fatal": false,
      "attempts": 1,
      "last_error": null,
      "created_at": 1796619431.095,
      "acked_at": 1796619431.098
    }
  ],
  "all_rows": 3,
  "bad_user_status": 400,
  "external_addr_status": 404
}
```

## R2 상점 주문 대조

```json
{
  "rc": 0,
  "expectation": {
    "target": 2,
    "counts": {
      "ledger_events": 2,
      "acked_by_receiver": 2,
      "stored_events": 2,
      "delivered": 2,
      "granted": 2
    },
    "mismatch": {},
    "ok": true
  },
  "tampered_rc": 1,
  "tampered_event_field_mismatch": [
    "shop_aab3c6dfa3194ae89539"
  ],
  "wrong_expect_rc": 1
}
```

## R3 plan

```json
{
  "bulk_rc": 0,
  "s1_rc": 0,
  "item_ready_after": 2,
  "out_exists": false,
  "plan_head": [
    "할 일 (--apply 일 때)",
    "  1. 사전 확인: 대기 0, item-server Ready, 남은 발송 없음, 재시도 누계 (읽기만) → k6 VM 발송 준비",
    "  2. 모의 결제사(k6 VM)가 lb https 로 300건을 초당 10건 발송 (서로 다른 이벤트, 실행별 사용자 ID)"
  ]
}
```

## R4 bulk item (발송 중 item-stop)

```json
{
  "rc": 0,
  "checks": [
    [
      "발송 N건 모두 2xx 접수 (장애 중에도 접수는 됨)",
      true,
      "발송 80 / 접수 80 / 목표 80"
    ],
    [
      "발송 도중 장애: 장애 전 이번 시험분 정상 지급 ≥ 1",
      true,
      "장애 확인 때까지 지급 36건"
    ],
    [
      "발송 도중 장애: 장애 확인 뒤 추가 접수 ≥ 1 (DB 저장 건수 증가)",
      true,
      "장애 확인 직후 → 복구 직전 저장 38건 증가"
    ],
    [
      "장애 동안 지급 완료 수가 멈춤",
      true,
      "장애 확인 때 39 → 복구 직전 39"
    ],
    [
      "대기열 증가 = 아직 지급 안 된 이번 시험분 전부",
      true,
      "복구 직전 대기 44건, 미지급 계산 44건, 확인 필요(dead) 0→0"
    ],
    [
      "실제 전달 실패: 재시도 지표 증가",
      true,
      "재시도 누계 0 → 267"
    ],
    [
      "중단 중 item-server Ready 0",
      true,
      "Ready 0"
    ],
    [
      "복구 후 전부 지급, 대기 0",
      true,
      "지급 완료 증가 80 / 80, 대기 0"
    ],
    [
      "대조: 단계별 건수 = N",
      true,
      "{\"ledger_events\": 80, \"acked_by_receiver\": 80, \"stored_events\": 80, \"delivered\": 80, \"granted\": 80}"
    ],
    [
      "대조: 주문 ID별 누락·중복·불일치 0",
      true,
      "미지급 0, 필드 불일치 0/0, 인벤토리 불일치 0 (종료 코드 0)"
    ]
  ],
  "report": "# 장애 중 대량 발송 시험 (item) RUN_ID=bi-1207-135711\n\n> 자동 생성. 장애 중 대량 발송 (로컬 시험, 앱 프로세스에 직접), 장애 = item-server 중단, 80건·초당 20건. 부하 시험이 아님.\n> 시각은 실행한 PC 시계(KST). 주문의 접수·지급 시각은 DB 시계. 이 파일에는 IP·비밀 값이 없다.\n\n| 확인 | 결과 | 값 |\n|---|---|---|\n| 발송 N건 모두 2xx 접수 (장애 중에도 접수는 됨) | 통과 | 발송 80 / 접수 80 / 목표 80 |\n| 발송 도중 장애: 장애 전 이번 시험분 정상 지급 ≥ 1 | 통과 | 장애 확인 때까지 지급 36건 |\n| 발송 도중 장애: 장애 확인 뒤 추가 접수 ≥ 1 (DB 저장 건수 증가) | 통과 | 장애 확인 직후 → 복구 직전 저장 38건 증가 |\n| 장애 동안 지급 완료 수가 멈춤 | 통과 | 장애 확인 때 39 → 복구 직전 39 |\n| 대기열 증가 = 아직 지급 안 된 이번 시험분 전부 | 통과 | 복구 직전 대기 44건, 미지급 계산 44건, 확인 필요(dead) 0→0 |\n| 실제 전달 실패: 재시도 지표 증가 | 통과 | 재시도 누계 0 → 267 |\n| 중단 중 item-server Ready 0 | 통과 | Ready 0 |\n| 복구 후 전부 지급, 대기 0 | 통과 | 지급 완료 증가 80 / 80, 대기 0 |\n| 대조: 단계별 건수 = N | 통과 | {\"ledger_events\": 80, \"acked_by_receiver\": 80, \"stored_events\": 80, \"delivered\": 80, \"granted\": 80} |\n| 대조: 주문 ID별 누락·중복·불일치 0 | 통과 | 미지급 0, 필드 불일치 0/0, 인벤토리 불일치 0 (종료 코드 0) |\n\n**판정: 통과**\n\n## 타임라인\n\n| KST | 경과 | 단계 |\n|---|---|---|\n| 13:57:11 | +00:00 | 사전 확인: 대기 0, item-server Ready 2, 재시도 누계 0, 남은 발송 없음 |\n| 13:57:11 | +00:00 | 발송 준비 끝 (시험 시각은 여기부터) |\n| 13:57:11 | +00:00 | 발송 시작: 80건, 초당 20건 |\n| 13:57:14 | +00:02 | 장애 전 정상 지급 확인: 이번 시험분 36건 |\n| 13:57:14 | +00:02 | 장애 명령: item-stop |\n| 13:57:14 | +00:02 | 장애 확인: item-stop |\n| 13:57:16 | +00:04 | 발송 끝 (모의 결제사 종료) |\n| 13:57:20 | +00:08 | 복구 직전: 대기 44건, 재시도 누계 267, item-server Ready 0 |\n| 13:57:20 | +00:08 | 복구 명령: item-start |\n| 13:57:20 | +00:08 | 복구 확인: item-start |\n| 13:57:22 | +00:10 | 전부 지급 확인 (대기 0) |\n| 13:57:22 | +00:10 | 대조 Job 실행 |\n\n- 장애 지속(장애 확인 → 복구 확인): 7초\n- 복구 확인 → 전부 지급 확인: 2초 (조회 간격 2초)\n- 관찰한 최대 대기: 44건\n\n파일: timeline.tsv(단계 시각), polls.tsv(대기열 조회), ledger.jsonl(결제사·상점 발송 기록), reconcile.json(대조 Job 출력), obs.json(판정 입력)\n"
}
```

## R5 bulk net (기본: 조용한 시간 → net-cut → 발송)

```json
{
  "rc": 0,
  "checks": [
    [
      "발송 N건 모두 2xx 접수 (장애 중에도 접수는 됨)",
      true,
      "발송 80 / 접수 80 / 목표 80"
    ],
    [
      "장애 먼저: 장애 전 이번 시험분 지급 0",
      true,
      "장애 확인 때까지 지급 0건"
    ],
    [
      "장애 먼저: 장애 확인 뒤 저장 = N",
      true,
      "장애 확인 직후 → 복구 직전 저장 80 / 80"
    ],
    [
      "장애 동안 지급 완료 수가 멈춤",
      true,
      "장애 확인 때 83 → 복구 직전 83"
    ],
    [
      "대기열 증가 = 아직 지급 안 된 이번 시험분 전부",
      true,
      "복구 직전 대기 80건, 미지급 계산 80건, 확인 필요(dead) 0→0"
    ],
    [
      "실제 전달 실패: 재시도 지표 증가",
      true,
      "재시도 누계 278 → 310"
    ],
    [
      "차단 중에도 item-server 는 살아 있음",
      true,
      "Ready 2"
    ],
    [
      "복구 후 전부 지급, 대기 0",
      true,
      "지급 완료 증가 80 / 80, 대기 0"
    ],
    [
      "대조: 단계별 건수 = N",
      true,
      "{\"ledger_events\": 80, \"acked_by_receiver\": 80, \"stored_events\": 80, \"delivered\": 80, \"granted\": 80}"
    ],
    [
      "대조: 주문 ID별 누락·중복·불일치 0",
      true,
      "미지급 0, 필드 불일치 0/0, 인벤토리 불일치 0 (종료 코드 0)"
    ]
  ]
}
```

## R6 s1 (장애 중 구매 3건)

```json
{
  "rc": 0,
  "checks": [
    [
      "사전: 처음 쓰는 사용자, 대기열 0",
      true,
      "가방 비어 있음, 기존 주문 0건, 대기 0"
    ],
    [
      "구매 3건 모두 2xx 접수",
      true,
      "주문 3건, 접수 3건"
    ],
    [
      "구매 확인 때 모두 미지급 (장애 중 구매)",
      true,
      "pending, pending, pending"
    ],
    [
      "장애 동안 지급 완료 수가 멈춤",
      true,
      "163 → 163"
    ],
    [
      "대기열 = 이번 구매 건수",
      true,
      "복구 직전 대기 3 / 3"
    ],
    [
      "실제 전달 실패: 재시도 지표 증가",
      true,
      "318 → 338"
    ],
    [
      "중단 중 item-server Ready 0",
      true,
      "Ready 0"
    ],
    [
      "복구 후 전부 지급",
      true,
      "delivered, delivered, delivered"
    ],
    [
      "대조: 단계별 건수 = 구매 건수",
      true,
      "{\"ledger_events\": 3, \"acked_by_receiver\": 3, \"stored_events\": 3, \"delivered\": 3, \"granted\": 3}"
    ],
    [
      "대조: 주문 ID별 누락·중복·불일치 0 (가방 수량 포함)",
      true,
      "미지급 0, 인벤토리 불일치 0 (종료 코드 0)"
    ]
  ],
  "report": "# S1 지급 서버 장애 시연 RUN_ID=s1-1207-135743\n\n> 자동 생성. S1 시연 (로컬 시험, 앱 프로세스에 직접): 지급 서버 중단 중 상점 구매 3건 → 복구 후 지급. 사람이 브라우저로 구매·캡처.\n> 시각은 실행한 PC 시계(KST). 주문의 접수·지급 시각은 DB 시계. 이 파일에는 IP·비밀 값이 없다.\n\n| 확인 | 결과 | 값 |\n|---|---|---|\n| 사전: 처음 쓰는 사용자, 대기열 0 | 통과 | 가방 비어 있음, 기존 주문 0건, 대기 0 |\n| 구매 3건 모두 2xx 접수 | 통과 | 주문 3건, 접수 3건 |\n| 구매 확인 때 모두 미지급 (장애 중 구매) | 통과 | pending, pending, pending |\n| 장애 동안 지급 완료 수가 멈춤 | 통과 | 163 → 163 |\n| 대기열 = 이번 구매 건수 | 통과 | 복구 직전 대기 3 / 3 |\n| 실제 전달 실패: 재시도 지표 증가 | 통과 | 318 → 338 |\n| 중단 중 item-server Ready 0 | 통과 | Ready 0 |\n| 복구 후 전부 지급 | 통과 | delivered, delivered, delivered |\n| 대조: 단계별 건수 = 구매 건수 | 통과 | {\"ledger_events\": 3, \"acked_by_receiver\": 3, \"stored_events\": 3, \"delivered\": 3, \"granted\": 3} |\n| 대조: 주문 ID별 누락·중복·불일치 0 (가방 수량 포함) | 통과 | 미지급 0, 인벤토리 불일치 0 (종료 코드 0) |\n\n**판정: 통과**\n\n## 타임라인\n\n| KST | 경과 | 단계 |\n|---|---|---|\n| 13:57:43 | +00:00 | 시연 시작 |\n| 13:57:43 | +00:00 | 장애 명령: item-stop |\n| 13:57:43 | +00:00 | item-server 중단 확인 (Pod 0개) |\n| 13:57:43 | +00:00 | 구매 3건 확인: 접수(2xx) 3건, 상태 pending |\n| 13:57:49 | +00:06 | 복구 직전: 대기 3건, 재시도 누계 318 → 338 |\n| 13:57:49 | +00:06 | 복구 명령: item-start |\n| 13:57:50 | +00:06 | item-server Ready 확인 |\n| 13:57:52 | +00:08 | 지급 완료 확인: shop_e55ca7bf9af442efb181 (gem_box x1) |\n| 13:57:52 | +00:08 | 지급 완료 확인: shop_e98c9646831b405bbfc9 (potion_hp x2) |\n| 13:57:52 | +00:09 | 지급 완료 확인: shop_c8b66daefad14a05b2b3 (green_cloak x1) |\n| 13:57:52 | +00:09 | 전부 지급 확인 |\n| 13:57:52 | +00:09 | 대조 Job 실행 |\n| 13:57:52 | +00:09 | 시연 끝 |\n\n- 장애 지속(장애 확인 → 복구 확인): 7초\n- 복구 확인 → 전부 지급 확인: 2초 (조회 간격 2초)\n- 관찰한 최대 대기: 3건\n\n## 주문별 (DB 시각을 KST 로 표시, 접수 → 지급)\n\n| 주문 | 상품 | 수량 | 접수 | 지급 | 지급까지 | 시도 |\n|---|---|---|---|---|---|---|\n| shop_e55ca7bf9af442efb181 | gem_box | 1 | 13:57:43 | 13:57:51 | 7.3초 | 8 |\n| shop_e98c9646831b405bbfc9 | potion_hp | 2 | 13:57:43 | 13:57:51 | 7.9초 | 8 |\n| shop_c8b66daefad14a05b2b3 | green_cloak | 1 | 13:57:43 | 13:57:51 | 7.6초 | 8 |\n\n파일: timeline.tsv(단계 시각), polls.tsv(대기열 조회), ledger.jsonl(결제사·상점 발송 기록), reconcile.json(대조 Job 출력), obs.json(판정 입력)\n"
}
```

## R7 고장 난 장애 명령 → 판정 실패

```json
{
  "bulk_item_failed": [
    "장애 동안 지급 완료 수가 멈춤",
    "대기열 증가 = 아직 지급 안 된 이번 시험분 전부",
    "실제 전달 실패: 재시도 지표 증가",
    "중단 중 item-server Ready 0"
  ],
  "bulk_net_failed": [
    "장애 동안 지급 완료 수가 멈춤",
    "대기열 증가 = 아직 지급 안 된 이번 시험분 전부"
  ],
  "s1_failed": [
    "장애 동안 지급 완료 수가 멈춤",
    "대기열 = 이번 구매 건수",
    "중단 중 item-server Ready 0"
  ]
}
```

## R8 판정 고장 주입

```json
{
  "original_pass": true,
  "cases": {
    "bulk 발송 도중: 접수 1건 모자람": {
      "overall_fail": true,
      "failed": [
        "발송 N건 모두 2xx 접수 (장애 중에도 접수는 됨)"
      ],
      "target_failed": true
    },
    "bulk 발송 도중: 장애 뒤 저장 0": {
      "overall_fail": true,
      "failed": [
        "발송 도중 장애: 장애 확인 뒤 추가 접수 ≥ 1 (DB 저장 건수 증가)",
        "대기열 증가 = 아직 지급 안 된 이번 시험분 전부"
      ],
      "target_failed": true
    },
    "bulk 발송 도중: 장애 전 지급 0 (발송 직후 장애)": {
      "overall_fail": true,
      "failed": [
        "발송 도중 장애: 장애 전 이번 시험분 정상 지급 ≥ 1",
        "장애 동안 지급 완료 수가 멈춤"
      ],
      "target_failed": true
    },
    "bulk 발송 도중: 장애 중 지급 1건": {
      "overall_fail": true,
      "failed": [
        "장애 동안 지급 완료 수가 멈춤",
        "대기열 증가 = 아직 지급 안 된 이번 시험분 전부"
      ],
      "target_failed": true
    },
    "bulk 발송 도중: 대기 1건 사라짐": {
      "overall_fail": true,
      "failed": [
        "대기열 증가 = 아직 지급 안 된 이번 시험분 전부"
      ],
      "target_failed": true
    },
    "bulk 발송 도중: 재시도 그대로": {
      "overall_fail": true,
      "failed": [
        "실제 전달 실패: 재시도 지표 증가"
      ],
      "target_failed": true
    },
    "bulk 발송 도중: 중단 중 Ready 2": {
      "overall_fail": true,
      "failed": [
        "중단 중 item-server Ready 0"
      ],
      "target_failed": true
    },
    "bulk 발송 도중: 소진 못함": {
      "overall_fail": true,
      "failed": [
        "복구 후 전부 지급, 대기 0"
      ],
      "target_failed": true
    },
    "bulk 발송 도중: 지급 1건 모자람": {
      "overall_fail": true,
      "failed": [
        "복구 후 전부 지급, 대기 0"
      ],
      "target_failed": true
    },
    "bulk 발송 도중: 대조 건수 불일치": {
      "overall_fail": true,
      "failed": [
        "대조: 단계별 건수 = N"
      ],
      "target_failed": true
    },
    "bulk 발송 도중: 대조 Job 실패": {
      "overall_fail": true,
      "failed": [
        "대조: 주문 ID별 누락·중복·불일치 0"
      ],
      "target_failed": true
    },
    "bulk 발송 도중: 대조 불일치": {
      "overall_fail": true,
      "failed": [
        "대조: 주문 ID별 누락·중복·불일치 0"
      ],
      "target_failed": true
    },
    "s1: 쓰던 사용자": {
      "overall_fail": true,
      "failed": [
        "사전: 처음 쓰는 사용자, 대기열 0"
      ],
      "target_failed": true
    },
    "s1: 접수 안 된 주문": {
      "overall_fail": true,
      "failed": [
        "구매 3건 모두 2xx 접수"
      ],
      "target_failed": true
    },
    "s1: 장애 전 지급된 주문": {
      "overall_fail": true,
      "failed": [
        "구매 확인 때 모두 미지급 (장애 중 구매)"
      ],
      "target_failed": true
    },
    "s1: 장애 중 지급": {
      "overall_fail": true,
      "failed": [
        "장애 동안 지급 완료 수가 멈춤"
      ],
      "target_failed": true
    },
    "s1: 대기 수 불일치": {
      "overall_fail": true,
      "failed": [
        "대기열 = 이번 구매 건수"
      ],
      "target_failed": true
    },
    "s1: 재시도 그대로": {
      "overall_fail": true,
      "failed": [
        "실제 전달 실패: 재시도 지표 증가"
      ],
      "target_failed": true
    },
    "s1: 복구 후 미지급": {
      "overall_fail": true,
      "failed": [
        "복구 후 전부 지급"
      ],
      "target_failed": true
    },
    "s1: 대조 Job 실패": {
      "overall_fail": true,
      "failed": [
        "대조: 주문 ID별 누락·중복·불일치 0 (가방 수량 포함)"
      ],
      "target_failed": true
    },
    "s1: 가방 불일치": {
      "overall_fail": true,
      "failed": [
        "대조: 주문 ID별 누락·중복·불일치 0 (가방 수량 포함)"
      ],
      "target_failed": true
    },
    "bulk 장애 먼저: 장애 먼저인데 장애 전 지급": {
      "overall_fail": true,
      "failed": [
        "장애 먼저: 장애 전 이번 시험분 지급 0",
        "대기열 증가 = 아직 지급 안 된 이번 시험분 전부",
        "복구 후 전부 지급, 대기 0"
      ],
      "target_failed": true
    },
    "bulk 장애 먼저: 장애 먼저인데 저장 N-1": {
      "overall_fail": true,
      "failed": [
        "장애 먼저: 장애 확인 뒤 저장 = N",
        "대기열 증가 = 아직 지급 안 된 이번 시험분 전부"
      ],
      "target_failed": true
    },
    "bulk 장애 먼저: 차단 중 item-server 죽음": {
      "overall_fail": true,
      "failed": [
        "차단 중에도 item-server 는 살아 있음"
      ],
      "target_failed": true
    }
  }
}
```

## R9 사전 확인·자동 복구

```json
{
  "bulk_precheck_problems": [
    "item-server Ready 0 (이전 장애가 남아 있음 → item-start / net-restore 먼저)"
  ],
  "s1_precheck_problems": [
    "이 사용자 가방이 비어 있지 않음 {'gem_box': 1, 'green_cloak': 1, 'potion_hp': 2} → 처음 쓰는 사용자 ID 로 (인벤토리 대조를 위해)",
    "이 사용자 주문이 상점에 이미 3건 있음 → 처음 쓰는 사용자 ID 로"
  ],
  "left_sender_problems": [
    "이전 시험의 모의 결제사 발송이 아직 실행 중 (끝나거나 멈춘 뒤 시작)"
  ],
  "failing_rc": "예외 일부러 낸 발송 오류",
  "timeline": [
    "epoch\tKST\t단계",
    "1796619490.905\t13:58:10\t사전 확인: 대기 0, item-server Ready 2, 재시도 누계 345, 남은 발송 없음",
    "1796619490.906\t13:58:10\t발송 준비 끝 (시험 시각은 여기부터)",
    "1796619490.906\t13:58:10\t장애 명령: item-stop",
    "1796619491.070\t13:58:11\t장애 확인: item-stop",
    "1796619491.081\t13:58:11\t발송 시작 (장애 뒤): 10건, 초당 10건",
    "1796619491.081\t13:58:11\t오류·중단으로 자동 복구 시도: item-start",
    "1796619491.533\t13:58:11\t자동 복구 명령 성공: item-start (지급 여부는 따로 확인할 것)"
  ],
  "item_ready_after": 2
}
```

## R10 발송 시간 초과

```json
{
  "rc": 2,
  "seconds": 6.8,
  "sender_running_after": false,
  "item_ready_after": 2,
  "timeline": [
    "epoch\tKST\t단계",
    "1796619491.644\t13:58:11\t사전 확인: 대기 0, item-server Ready 2, 재시도 누계 345, 남은 발송 없음",
    "1796619491.644\t13:58:11\t발송 준비 끝 (시험 시각은 여기부터)",
    "1796619491.644\t13:58:11\t장애 명령: item-stop",
    "1796619491.810\t13:58:11\t장애 확인: item-stop",
    "1796619491.823\t13:58:11\t발송 시작 (장애 뒤): 10건, 초당 10건",
    "1796619497.869\t13:58:17\t오류·중단으로 이번 실행의 발송 중지 시도",
    "1796619497.870\t13:58:17\t발송 중지 확인 (이번 실행의 발송 프로세스 없음)",
    "1796619497.870\t13:58:17\t오류·중단으로 자동 복구 시도: item-start",
    "1796619498.316\t13:58:18\t자동 복구 명령 성공: item-start (지급 여부는 따로 확인할 것)"
  ]
}
```

## R11 발송 도중 Ctrl-C

```json
{
  "exception": "KeyboardInterrupt",
  "stored_after_stop_3s": 0,
  "sender_running_after": false,
  "item_ready_after": 2,
  "timeline": [
    "epoch\tKST\t단계",
    "1796619498.417\t13:58:18\t사전 확인: 대기 0, item-server Ready 2, 재시도 누계 345, 남은 발송 없음",
    "1796619498.417\t13:58:18\t발송 준비 끝 (시험 시각은 여기부터)",
    "1796619498.417\t13:58:18\t발송 시작: 300건, 초당 20건",
    "1796619500.452\t13:58:20\t장애 전 정상 지급 확인: 이번 시험분 36건",
    "1796619500.452\t13:58:20\t장애 명령: item-stop",
    "1796619500.616\t13:58:20\t장애 확인: item-stop",
    "1796619502.646\t13:58:22\t오류·중단으로 이번 실행의 발송 중지 시도",
    "1796619502.654\t13:58:22\t발송 중지 확인 (이번 실행의 발송 프로세스 없음)",
    "1796619502.654\t13:58:22\t오류·중단으로 자동 복구 시도: item-start",
    "1796619503.102\t13:58:23\t자동 복구 명령 성공: item-start (지급 여부는 따로 확인할 것)"
  ]
}
```

## R12 준비가 오래 걸려도 장애는 정상 지급 뒤

```json
{
  "rc": 0,
  "timeline": [
    "사전 확인: 대기 0, item-server Ready 2, 재시도 누계 492, 남은 발송 없음",
    "발송 준비 끝 (시험 시각은 여기부터)",
    "발송 시작: 80건, 초당 20건",
    "장애 전 정상 지급 확인: 이번 시험분 36건",
    "장애 명령: item-stop",
    "장애 확인: item-stop",
    "발송 끝 (모의 결제사 종료)",
    "복구 직전: 대기 43건, 재시도 누계 752, item-server Ready 0",
    "복구 명령: item-start",
    "복구 확인: item-start",
    "전부 지급 확인 (대기 0)",
    "대조 Job 실행"
  ],
  "delivered_before_fault": 37,
  "checks": [
    [
      "발송 N건 모두 2xx 접수 (장애 중에도 접수는 됨)",
      true,
      "발송 80 / 접수 80 / 목표 80"
    ],
    [
      "발송 도중 장애: 장애 전 이번 시험분 정상 지급 ≥ 1",
      true,
      "장애 확인 때까지 지급 37건"
    ],
    [
      "발송 도중 장애: 장애 확인 뒤 추가 접수 ≥ 1 (DB 저장 건수 증가)",
      true,
      "장애 확인 직후 → 복구 직전 저장 40건 증가"
    ],
    [
      "장애 동안 지급 완료 수가 멈춤",
      true,
      "장애 확인 때 367 → 복구 직전 367"
    ],
    [
      "대기열 증가 = 아직 지급 안 된 이번 시험분 전부",
      true,
      "복구 직전 대기 43건, 미지급 계산 43건, 확인 필요(dead) 0→0"
    ],
    [
      "실제 전달 실패: 재시도 지표 증가",
      true,
      "재시도 누계 492 → 752"
    ],
    [
      "중단 중 item-server Ready 0",
      true,
      "Ready 0"
    ],
    [
      "복구 후 전부 지급, 대기 0",
      true,
      "지급 완료 증가 80 / 80, 대기 0"
    ],
    [
      "대조: 단계별 건수 = N",
      true,
      "{\"ledger_events\": 80, \"acked_by_receiver\": 80, \"stored_events\": 80, \"delivered\": 80, \"granted\": 80}"
    ],
    [
      "대조: 주문 ID별 누락·중복·불일치 0",
      true,
      "미지급 0, 필드 불일치 0/0, 인벤토리 불일치 0 (종료 코드 0)"
    ]
  ]
}
```
