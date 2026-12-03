-- lk_audit: 대조(reconcile) 전용 읽기 계정
-- - 두 DB 의 events, grants, inventory 조회만. 쓰기·테이블 생성·관리 권한 없음
-- - 기본 트랜잭션을 읽기 전용으로 둔다 (권한 실수가 있어도 쓰기를 한 번 더 막음)
-- - 비밀번호는 실행 스크립트가 표준 입력으로 \set audit_pw 를 먼저 넘긴다 (파일·명령 인자에 남기지 않음)
-- - 기존 데이터·앱 계정·복제 설정은 건드리지 않는다. 여러 번 실행해도 결과가 같다
\set ON_ERROR_STOP 1
SELECT 'CREATE ROLE lk_audit LOGIN' WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'lk_audit')\gexec
ALTER ROLE lk_audit WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD :'audit_pw';
ALTER ROLE lk_audit SET default_transaction_read_only = on;
GRANT CONNECT ON DATABASE lootkeeper TO lk_audit;
GRANT CONNECT ON DATABASE gamedb TO lk_audit;
\connect lootkeeper
GRANT SELECT ON events TO lk_audit;
\connect gamedb
GRANT SELECT ON grants, inventory TO lk_audit;
