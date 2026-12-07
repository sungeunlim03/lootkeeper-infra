# 비밀번호 파일 방식 시험 (로컬, scram-sha-256)

비밀번호는 실행마다 새로 만들었고 이 파일에 기록하지 않았다.

| 경우 | 결과 | 내용 |
|---|---|---|
| P0 서버 비밀번호 저장 방식 | 통과 | rolpassword 접두어 = SCRAM-SHA-256$ |
| P1 올바른 비밀번호 파일 (root) | 통과 | result=connected |
| P2 틀린 비밀번호 | 통과 | result=error type=PoolTimeout (4.19s) |
| P3 파일 없음 | 통과 | 비밀 값 파일이 없습니다: /tmp/lk-pwfile-4vr5xgo7/secret/missing |
| P4 빈 파일 | 통과 | 비밀 값 파일이 비어 있습니다: /tmp/lk-pwfile-4vr5xgo7/secret/empty |
| P5 읽기 권한 없음 (root:root 0400, UID 10001) | 통과 | 비밀 값 파일을 읽을 권한이 없습니다: /tmp/lk-pwfile-4vr5xgo7/secret/root_only |
| P6 K8s 방식 권한 (root:10001 0440, UID 10001) | 통과 | result=connected |
| P7 DSN에 password 포함 | 통과 | DSN에 password를 넣지 말고 DB_PASSWORD_FILE을 쓰세요 |
| 서버 로그: SCRAM 인증 성공 기록 | 통과 | connection authenticated ... method=scram-sha-256 있음 |
| 서버 로그: 틀린 비밀번호 거부 기록 | 통과 | password authentication failed 있음 |
| 서버 로그에 비밀번호 원문 없음 | 통과 | 확인 |
