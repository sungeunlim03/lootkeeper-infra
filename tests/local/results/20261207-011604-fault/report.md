# fault.sh 판정 시험 (2026-12-07T01:16:04+09:00)

| 경우 | 기대 종료 코드 | 결과 | 마지막 출력 |
|---|---|---|---|
| F1 item-stop 정상 | 0 | 통과 (rc=0) | [16:16:04Z / 01:16:04 KST] item-server 중단 확인 (replicas 0, Pod 0개) |
| F2 item-stop Pod 가 안 사라짐 | 1 | 통과 (rc=1) | item-server-x1 1/1 Terminating |
| F3 item-stop scale 실패 | 1 | 통과 (rc=1) | error: scale |
| F4 item-start 정상 | 0 | 통과 (rc=0) | [16:16:04Z / 01:16:04 KST] item-server Ready 확인 |
| F5 item-start rollout 실패 | 1 | 통과 (rc=1) | timed out |
| F6 net-cut 정상 | 0 | 통과 (rc=0) | [16:16:04Z / 01:16:04 KST] dispatcher → item-server 통신 차단 확인 (NetworkPolicy 에서 dispatcher 제외) |
| F7 net-cut 적용이 반영 안 됨 | 1 | 통과 (rc=1) | 실패: 정책에 dispatcher 가 남아 있음 |
| F8 net-cut apply 실패 | 1 | 통과 (rc=1) | error: apply |
| F9 net-restore 정상 | 0 | 통과 (rc=0) | [16:16:05Z / 01:16:05 KST] 통신 복구 확인 (NetworkPolicy 에 dispatcher 포함) |
| F10 net-restore apply 실패 | 1 | 통과 (rc=1) | error: apply |
| F11 net-restore 반영 안 됨 | 1 | 통과 (rc=1) | 실패: 정책에 dispatcher 가 없음 |

결과: 11/11 통과
