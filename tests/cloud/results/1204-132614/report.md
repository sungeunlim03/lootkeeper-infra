# 정상 흐름 한 바퀴 시험 (클라우드) RUN_ID=1204-132614

> 자동 생성. 범위: lb(Nginx, https, 시험용 CA 로 인증서 검증) 경유로 접수·조회, 장애 없음, 소량. 부하·장애 시험이 아님.

- 목표 100건, 이벤트 접두어 `r1204132614`, 발송 0.41초

| 확인 | 결과 | 값 |
|---|---|---|
| 발송 이벤트 = 목표 | 통과 | 100 / 100 |
| 2xx 접수 = 목표 | 통과 | 100 / 100 (요청 100회, p95 101.1 ms) |
| status-api 처리 완료 확인 | 통과 | 발송 시작부터 10초 |
| 표본 상태 조회 = delivered | 통과 | delivered (지급 완료) |
| 대조: 단계별 건수 = 목표 | 통과 | {"ledger_events": 100, "acked_by_receiver": 100, "stored_events": 100, "delivered": 100, "granted": 100} |
| 대조: 결제 ID별 불일치 0 | 통과 | 필드 불일치 0/0, 미지급 0, 인벤토리 불일치 0 |

**판정: 통과**

파일: send_summary.json(발송 결과), ledger.jsonl(결제사 발송 기록), status_poll.txt(처리 진행), status_sample.json(표본 조회), reconcile.json(대조 Job 출력), run.log
