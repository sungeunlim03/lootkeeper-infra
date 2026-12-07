# 감사 계정·정상 흐름 대조 판정 시험 (로컬, scram-sha-256)

비밀번호·서명 키는 실행마다 새로 만들었고 기록하지 않았다.

| 경우 | 결과 | 내용 |
|---|---|---|
| A1 감사 계정 권한 9항목 | 통과 | t 9개, f 0개 |
| A2 두 번 적용 | 통과 | 종료 코드 0, t 9개 |
| A3 lk_audit 쓰기 시도 | 통과 | ReadOnlySqlTransaction cannot execute INSERT in a read-only transaction |
| A4 권한을 넓히면 잡아냄 | 통과 | f 2개 |
| R1 정상 N건 + --expect-count N | 통과 | 종료 코드 0, 건수 {'ledger_events': 20, 'acked_by_receiver': 20, 'stored_events': 20, 'delivered': 20, 'granted': 20} |
| R2 발송 기록 0건 | 통과 | 종료 코드 1, 불일치 {'ledger_events': 0, 'acked_by_receiver': 0, 'stored_events': 0, 'delivered': 0, 'granted': 0} |
| R3 접수 0건 | 통과 | 기존 판정만: 종료 코드 0(ok=True) → --expect-count: 종료 코드 1 |
| R4 지급 1건 누락 | 통과 | 종료 코드 1 |
| R5 접수 N-1건 | 통과 | 종료 코드 1, 불일치 {'acked_by_receiver': 19, 'delivered': 19, 'granted': 19} |
| M1 발송 도구 CLI | 통과 | 서명 검증 True, 실행별 사용자 ID True, 키 노출 False, 요약 {'prefix': 'rtest', 'sent_events': 10, 'acked': 10, 'not_acked': 0, 'requests': 10, 'send_seconds': 1.1, 'rate': 0.0, 'started_at': 1796613462.053, 'ended_at': 1796613463.158, 'latency_p95_ms': 25.1} |
| 서버 로그에 감사 비밀번호 원문 없음 | 통과 | 확인 |
