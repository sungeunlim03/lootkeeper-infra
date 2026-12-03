-- lk_audit 권한 확인 (읽기 전용, primary 에서 postgres 로 실행). 각 줄 "항목|t" 이어야 한다
\set ON_ERROR_STOP 1
\pset tuples_only on
\pset format unaligned
SELECT 'role_attrs_minimal', rolcanlogin AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
  FROM pg_roles WHERE rolname = 'lk_audit';
SELECT 'default_read_only', EXISTS (SELECT 1 FROM pg_db_role_setting s, unnest(s.setconfig) c
  WHERE s.setrole = 'lk_audit'::regrole AND s.setdatabase = 0 AND c = 'default_transaction_read_only=on');
SELECT 'no_member_of_other_roles', NOT EXISTS (SELECT 1 FROM pg_auth_members WHERE member = 'lk_audit'::regrole);
\connect lootkeeper
SELECT 'lootkeeper_events_select_only', has_table_privilege('lk_audit', 'events', 'SELECT')
  AND NOT (has_table_privilege('lk_audit', 'events', 'INSERT') OR has_table_privilege('lk_audit', 'events', 'UPDATE')
        OR has_table_privilege('lk_audit', 'events', 'DELETE') OR has_table_privilege('lk_audit', 'events', 'TRUNCATE'));
SELECT 'lootkeeper_no_other_table_grants', NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants
  WHERE grantee = 'lk_audit' AND NOT (table_name = 'events' AND privilege_type = 'SELECT'));
SELECT 'lootkeeper_no_create', NOT has_schema_privilege('lk_audit', 'public', 'CREATE');
\connect gamedb
SELECT 'gamedb_grants_inventory_select_only',
  has_table_privilege('lk_audit', 'grants', 'SELECT') AND has_table_privilege('lk_audit', 'inventory', 'SELECT')
  AND NOT (has_table_privilege('lk_audit', 'grants', 'INSERT,UPDATE,DELETE,TRUNCATE')
        OR has_table_privilege('lk_audit', 'inventory', 'INSERT,UPDATE,DELETE,TRUNCATE'));
SELECT 'gamedb_no_other_table_grants', NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants
  WHERE grantee = 'lk_audit' AND NOT (table_name IN ('grants', 'inventory') AND privilege_type = 'SELECT'));
SELECT 'gamedb_no_create', NOT has_schema_privilege('lk_audit', 'public', 'CREATE');
