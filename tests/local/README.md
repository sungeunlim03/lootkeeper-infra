# 로컬 실패 테스트

실제 PostgreSQL(primary + 동기 복제 standby)과 실제 앱 프로세스로 핵심 장애 상황을 재현한다.
로컬 단일 호스트 검증이며 클라우드 장애 대응 검증과는 별개다.

## 필요 조건
- Linux, PostgreSQL 16 바이너리(`/usr/lib/postgresql/16/bin`), `postgres` 사용자
- root로 실행 (PostgreSQL은 `runuser -u postgres`로 기동)
- `pip install -r app/requirements.txt`

## 실행
```bash
python3 -u tests/local/run_failure_tests.py
```
결과는 `tests/local/results/<시각>/report.md`에 남는다. 하나라도 실패하면 종료 코드 1로 끝난다.
웹훅 서명 키는 실행마다 새로 만드는 더미 값이며 결과 파일에 기록하지 않는다.

> 주의: 테스트 격리를 위해 postgres 관리자 계정과 인증 없는(trust) 로컬 접속을 쓴다. 이 설정을 클라우드에 재사용하지 않는다.

## 테스트
| 테스트 | 확인할 결과 |
|---|---|
| T1 지급 서버 중단 후 복구 | 접수된 이벤트가 남고, 복구 후 지급됨 |
| T2 같은 이벤트 반복 전송 | 실제 지급은 한 번만 됨 |
| T3 지급 완료 후 응답 유실 | 재시도해도 추가 지급되지 않음 |
| T4 작업자 강제 종료 | '처리 중'에 갇히지 않음, 늦은 작업자가 상태를 덮어쓰지 못함 |
| T6 지급 처리 중 DB 중단 | dispatcher가 죽지 않고, 복구 후 전부 지급됨 |
| T7 동기 복제 대기 재현 | statement_timeout은 대기를 끝내지 못하고, 취소 요청은 primary에만 커밋된 채 성공으로 돌아옴 |
| T5 DB primary 장애와 전환 (단순화) | 장애 전 2xx 받은 미지급 이벤트가 승격 후에도 보존·지급됨, 드라이버·연결 풀 재연결 |
