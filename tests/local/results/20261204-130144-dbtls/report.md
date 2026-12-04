# DB TLS 스크립트 로컬 시험 (PostgreSQL 16 primary + 동기 standby, 실제 스크립트 + 가짜 ssh)

| 경우 | 결과 | 내용 |
|---|---|---|
| N certs | 통과 | 종료 0, 판정: 통과 - 두 서버 모두 새 연결에서 새 인증서·CA 검증·TLS 1.2 이상 확인 |
| N replication | 통과 | 종료 0, 판정: 통과 - 복제가 새 연결에서 CA 로 primary 인증서를 검증하며 TLS·sync |
| N enforce | 통과 | 종료 0, 판정: 통과 - 우리 계정은 TLS 로만 접속 가능, 복제 새 연결도 TLS·sync |
| N 결과: 복제 verify-full·TLS·sync | 통과 | true/TLSv1.3/sync |
| N 결과: 평문 거부(대조군은 비밀번호 단계) | 통과 | no encryption |
| I certs | 통과 | 종료 0, 판정: 통과 - 두 서버 모두 새 연결에서 새 인증서·CA 검증·TLS 1.2 이상 확인 |
| I replication | 통과 | 종료 0, 판정: 통과 - 복제가 새 연결에서 CA 로 primary 인증서를 검증하며 TLS·sync |
| I enforce | 통과 | 종료 0, 판정: 통과 - 우리 계정은 TLS 로만 접속 가능, 복제 새 연결도 TLS·sync |
| I enforce 바꾼 줄 0 | 통과 | 바꾼 줄 0 개 |
| F-a 실패로 판정, db-1 옛 인증서 유지 | 통과 | 종료 1, db-1 지문 전 34:D2:12:28:02:D0 / 후 34:D2:12:28:02:D0 |
| F-b 실패로 판정, 이전 접속 설정으로 복구 | 통과 | 종료 1, 2초 넘게 멈춘 커밋 7회, 복구 후 sync |
| F-c 실패로 판정, db-2 pg_hba 그대로, db-1 은 손대지 않음 | 통과 | 종료 1 |

각 단계 출력: 같은 폴더의 *.txt
