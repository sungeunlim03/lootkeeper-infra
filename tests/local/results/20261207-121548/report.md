# 로컬 실패 테스트 결과 (2026-12-07T03:15:49+00:00)

> 범위: 로컬 단일 호스트에서 실제 PostgreSQL과 앱 프로세스로 실행. **클라우드 장애 대응 검증은 아님.**

## 실행 환경

| 항목 | 값 |
|---|---|
| os | Linux 6.18.44-fc-v1252 (x86_64) |
| python | 3.13.18 |
| postgresql | 16.15 (Ubuntu 16.15-0ubuntu0.24.04.1) |
| psycopg | 3.3.9 |
| libpq | 180006 |
| topology | primary :55432 + sync standby :55433 (same host) |
| app_dsn_order | standby, primary + target_session_attrs=read-write |
| code_md5 | f5d80a4ea446e9beb95aafb7eddb5c97 |
| note | 로컬 단일 호스트 검증. 클라우드 장애 대응 검증과는 별개. postgres 관리자·trust 인증은 테스트 전용. |
| dispatcher 설정 | {"DISPATCH_TIMEOUT": "1.5", "LEASE_SECONDS": "5", "BATCH_SIZE": "20", "CONCURRENCY": "8", "BACKOFF_BASE": "0.2", "BACKOFF_MAX": "2"} |

실행 명령: `python3 tests/local/run_failure_tests.py`

## 요약

| 테스트 | 확인할 결과 | 결과 |
|---|---|---|
| T1 지급 서버 중단 후 복구 | 접수된 이벤트가 남고, 복구 후 지급됨 | 통과 |
| T2 같은 이벤트 반복 전송 | 실제 지급은 한 번만 됨 | 통과 |
| T3 지급 완료 후 응답 유실 | 재시도해도 추가 지급되지 않음 | 통과 |
| T4 작업자 강제 종료 | 작업이 영구적으로 '처리 중'에 갇히지 않음 + 늦은 작업자가 상태를 덮어쓰지 못함 | 통과 |
| T6 지급 처리 중 DB 중단 | dispatcher가 종료되지 않고, DB 복구 후 임대 만료를 거쳐 전부 지급됨 | 통과 |
| T7 동기 복제 대기 재현 (statement_timeout·취소) | statement_timeout은 대기를 끝내지 못하고, 취소 요청은 대기를 끝내지만 primary에만 커밋된 상태가 됨 | 통과 |
| T5 DB primary 장애와 전환 (로컬 단순화) | 장애 전에 2xx를 받은 미지급 이벤트가 승격 후에도 보존·지급됨 + 드라이버·연결 풀 재연결 | 통과 |

## T1 지급 서버 중단 후 복구

절차: item-server 프로세스 SIGTERM → 모의 결제사로 300건 발송 (동시 20) → status-api 조회 → item-server 재기동 → 전부 delivered까지 대기 → reconcile

```json
{
  "events": 300,
  "acked_while_item_server_down": 300,
  "status_during_outage": {
    "in_flight": 5,
    "pending": 295
  },
  "status_api_during_outage": {
    "status": "pending",
    "message": "결제 확인 · 지급 대기 중"
  },
  "item_server_down_seconds": 6.1,
  "drain_seconds_after_recovery": 2.1,
  "reconcile": {
    "ledger_events": 300,
    "acked_by_receiver": 300,
    "not_acked": 0,
    "stored_events": 300,
    "delivered": 300,
    "granted": 300,
    "events_with_retries": 300,
    "max_attempts": 9,
    "acked_but_missing_in_events": 0,
    "event_field_mismatch": 0,
    "not_delivered": 0,
    "acked_but_not_granted": 0,
    "grant_field_mismatch": 0,
    "inventory_mismatch": 0
  }
}
```

## T2 같은 이벤트 반복 전송

절차: 이벤트 50개를 각 5번씩 섞어서 동시 발송 → 같은 event_id에 qty만 바꿔 발송 → item-server에 같은 지급 직접 재요청 → reconcile

```json
{
  "unique_events": 50,
  "requests_sent": 250,
  "stored_events": 50,
  "granted": 50,
  "inventory_mismatch": 0,
  "same_id_different_payload_status": 409,
  "stored_qty_unchanged": true,
  "direct_regrant_result": "already_granted",
  "inventory_mismatch_after_direct_regrant": 0
}
```

## T3 지급 완료 후 응답 유실

절차: item-server 장애 주입: 지급 커밋 후 3초 지연 20회 (dispatcher 시간 제한 1.5초) → 40건 발송 → 전부 delivered까지 대기 → reconcile

```json
{
  "events": 40,
  "responses_dropped_after_commit": 20,
  "redelivered_and_detected_as_duplicate": 20,
  "events_with_retries": 20,
  "granted": 40,
  "inventory_mismatch": 0,
  "reconcile": {
    "ledger_events": 40,
    "acked_by_receiver": 40,
    "not_acked": 0,
    "stored_events": 40,
    "delivered": 40,
    "granted": 40,
    "events_with_retries": 20,
    "max_attempts": 2,
    "acked_but_missing_in_events": 0,
    "event_field_mismatch": 0,
    "not_delivered": 0,
    "acked_but_not_granted": 0,
    "grant_field_mismatch": 0,
    "inventory_mismatch": 0
  }
}
```

## T4 작업자 강제 종료

절차: dispatcher 정지 후 30건 발송 → item-server 지급을 1초 지연 → dispatcher 기동 → in_flight 확인 → SIGKILL → 새 dispatcher 기동 → 임대(5초) 만료 후 재처리 → reconcile → T4b: 토큰 A로 임대 1초 확보 → 만료 → 토큰 B 확보 → A로 완료 기록 시도 → B로 완료 기록

```json
{
  "events": 30,
  "in_flight_at_kill": 20,
  "granted_but_not_recorded_at_kill": 8,
  "lease_seconds": 5.0,
  "all_delivered_seconds_after_kill": 4.8,
  "in_flight_left": 0,
  "reconcile": {
    "ledger_events": 30,
    "acked_by_receiver": 30,
    "not_acked": 0,
    "stored_events": 30,
    "delivered": 30,
    "granted": 30,
    "events_with_retries": 20,
    "max_attempts": 2,
    "acked_but_missing_in_events": 0,
    "event_field_mismatch": 0,
    "not_delivered": 0,
    "acked_but_not_granted": 0,
    "grant_field_mismatch": 0,
    "inventory_mismatch": 0
  },
  "stale_owner": {
    "old_worker_rows_updated": 0,
    "state_after_old_write": [
      "in_flight",
      "1711f6cd-8561-4840-b2be-7cd2ec3e3328"
    ],
    "new_worker_rows_updated": 1,
    "final_state": "delivered"
  }
}
```

## T6 지급 처리 중 DB 중단

절차: dispatcher 정지 후 30건 접수 → item-server 지급 1초 지연 → dispatcher 기동 → in_flight 확인 → primary 즉시 정지(처리 중 DB 중단) 4초 → dispatcher 프로세스 생존 확인 → primary 재기동 → 임대 만료 후 재처리 → 전부 delivered → reconcile

```json
{
  "events": 30,
  "db_down_seconds": 4.3,
  "dispatcher_alive_during_outage": true,
  "dispatcher_alive_after": true,
  "results_not_recorded_logged": 8,
  "drain_seconds_after_db_back": 2.1,
  "reconcile": {
    "ledger_events": 30,
    "acked_by_receiver": 30,
    "not_acked": 0,
    "stored_events": 30,
    "delivered": 30,
    "granted": 30,
    "events_with_retries": 16,
    "max_attempts": 2,
    "acked_but_missing_in_events": 0,
    "event_field_mismatch": 0,
    "not_delivered": 0,
    "acked_but_not_granted": 0,
    "grant_field_mismatch": 0,
    "inventory_mismatch": 0
  }
}
```

## T7 동기 복제 대기 재현 (statement_timeout·취소)

절차: standby 정지(동기 상대 없음) → A: statement_timeout=2s로 INSERT 후 커밋 → B: 시간 제한 없이 INSERT 후 커밋 → 6초 뒤 대기 세션 확인 → B에만 드라이버 취소 요청(cancel_safe) → B 커밋 결과·경고·행 존재 확인 → standby 재기동 → A 커밋 완료 확인

```json
{
  "A_statement_timeout_2s_still_waiting_after_6s": true,
  "sessions_in_SyncRep_wait_at_6s": [
    "probe_a",
    "probe_b"
  ],
  "A_after_standby_back": {
    "event_id": "probe_probe_a_f19ac9",
    "commit_returned_after_s": 6.1,
    "error": null,
    "notices": []
  },
  "B_after_cancel": {
    "event_id": "probe_probe_b_e27d08",
    "commit_returned_after_s": 6.0,
    "error": null,
    "notices": [
      "canceling wait for synchronous replication due to user request"
    ]
  },
  "B_row_committed_on_primary": true
}
```

## T5 DB primary 장애와 전환 (로컬 단순화)

절차: item-server 중단 → 100건 접수(2xx) 및 standby 반영 확인 → primary 즉시 정지(차단) → 장애 중에도 40건 발송 시작(결제사 재시도) → standby 승격 → SyncRep 대기 세션 확인 → synchronous_standby_names='' + reload → item-server 복구 → 전부 delivered까지 대기 → 장애 전 접수분·장애 중 발송분 각각 reconcile

```json
{
  "driver_choice_before": {
    "port": "55432",
    "in_recovery": false
  },
  "accepted_before_failure": 100,
  "delivered_before_failure": 0,
  "same_events_visible_on_standby_before_failure": 100,
  "promote_done_seconds": 2.2,
  "sessions_waiting_syncrep_after_promote": 11,
  "async_mode_set_seconds": 5.2,
  "all_delivered_seconds": 7.3,
  "port_after_failover": "55433",
  "reconcile_accepted_before_failure": {
    "ledger_events": 100,
    "acked_by_receiver": 100,
    "not_acked": 0,
    "stored_events": 100,
    "delivered": 100,
    "granted": 100,
    "events_with_retries": 100,
    "max_attempts": 5,
    "acked_but_missing_in_events": 0,
    "event_field_mismatch": 0,
    "not_delivered": 0,
    "acked_but_not_granted": 0,
    "grant_field_mismatch": 0,
    "inventory_mismatch": 0
  },
  "reconcile_sent_during_after_failure": {
    "ledger_events": 40,
    "acked_by_receiver": 40,
    "not_acked": 0,
    "stored_events": 40,
    "delivered": 40,
    "granted": 40,
    "events_with_retries": 40,
    "max_attempts": 3,
    "acked_but_missing_in_events": 0,
    "event_field_mismatch": 0,
    "not_delivered": 0,
    "acked_but_not_granted": 0,
    "grant_field_mismatch": 0,
    "inventory_mismatch": 0
  },
  "inventory_mismatch_all": 0
}
```
