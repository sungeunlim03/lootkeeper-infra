# fault.sh 판정 시험 (2026-12-07T12:13:24+09:00)

| 경우 | 기대 종료 코드 | 결과 | 마지막 출력 |
|---|---|---|---|
| F1 item-stop 정상 | 0 | 통과 (rc=0) | [03:13:24Z / 12:13:24 KST] item-server 중단 확인 (replicas 0, Pod 0개) |
| F2 item-stop Pod 가 안 사라짐 | 1 | 통과 (rc=1) | item-server-x1 1/1 Terminating |
| F3 item-stop scale 실패 | 1 | 통과 (rc=1) | error: scale |
| F4 item-start 정상 | 0 | 통과 (rc=0) | [03:13:24Z / 12:13:24 KST] item-server Ready 확인 |
| F5 item-start rollout 실패 | 1 | 통과 (rc=1) | timed out |
| F6 net-cut 정상 | 0 | 통과 (rc=0) | [03:13:24Z / 12:13:24 KST] dispatcher 를 뺀 NetworkPolicy 적용 확인 (실제 차단 여부는 대기열 증가·지급 재시도로 확인할 것) |
| F7 net-cut 적용이 반영 안 됨 | 1 | 통과 (rc=1) | 실패: 정책에 dispatcher 가 남아 있음 |
| F8 net-cut apply 실패 | 1 | 통과 (rc=1) | error: apply |
| F9 net-restore 정상 | 0 | 통과 (rc=0) | [03:13:24Z / 12:13:24 KST] dispatcher 를 포함한 NetworkPolicy 적용 확인 (실제 복구 여부는 대기 건 지급으로 확인할 것) |
| F10 net-restore apply 실패 | 1 | 통과 (rc=1) | error: apply |
| F11 net-restore 반영 안 됨 | 1 | 통과 (rc=1) | 실패: 정책에 dispatcher 가 없음 |
| F12 ledger 전체 | 0 | 통과 (rc=0) | {"event_id":"shop_aaaaaaaaaaaaaaaaaaaa","user_id":"s1_test", |
| F13 ledger 사용자 지정 | 0 | 통과 (rc=0) | {"event_id":"shop_aaaaaaaaaaaaaaaaaaaa","user_id":"s1_test", |
| F14 ledger 잘못된 사용자 ID | 1 | 통과 (rc=1) |  |
| F15 ledger Pod 안 호출 실패 | 1 | 통과 (rc=1) |  |

결과: 15/15 통과
