# selfcheck 판정 시험 (로컬, scram-sha-256, UID 10001)

권한은 config/db/setup-db.sh 의 GRANT·REVOKE 문을 그대로 읽어 적용했다. 비밀번호는 실행마다 새로 만들었고 기록하지 않았다.

| 경우 | 결과 | 내용 |
|---|---|---|
| S0 setup-db.sh 에서 읽은 권한 문 | 통과 | postgres 4개, lootkeeper 3개, gamedb 2개 |
| S1 lk_receiver 기대 권한 | 통과 | 종료 코드 0, NG 0줄 |
| S1 lk_dispatcher 기대 권한 | 통과 | 종료 코드 0, NG 0줄 |
| S1 lk_status 기대 권한 | 통과 | 종료 코드 0, NG 0줄 |
| S1 game_item 기대 권한 | 통과 | 종료 코드 0, NG 0줄 |
| S2 시험 후 남은 데이터 | 통과 | events/grants/inventory = 0/0/0 |
| S3 권한을 넓히면 잡아냄 | 통과 | 종료 코드 1 |
| S4 권한을 좁히면 잡아냄 | 통과 | 종료 코드 1 |
| S5 출발지가 노드 IP 와 다르면 잡아냄 | 통과 | 종료 코드 1 |
| S6 접속 오류 판정 | 통과 | pg_hba 거부=denied, 닫힌 포트=unknown, 응답 없는 주소=unknown |
| S8 hostssl + verify-full | 통과 | 종료 코드 0 |
| S8b game_item hostssl + verify-full | 통과 | 종료 코드 0 |
| S9 아직 host 인데 hostssl 요구 → 실패 | 통과 | 종료 코드 1 |
| S10 verify-full 요구인데 sslmode 기본값 → 실패 | 통과 | 종료 코드 1 |
| S11 엉뚱한 CA 로 verify-full → 실패 | 통과 | 종료 코드 1 |
| S7 DB 중단을 거부로 오판하지 않음 | 통과 | 종료 코드 1 |
| 출력·서버 로그에 비밀번호 원문 없음 | 통과 | 확인 |

## selfcheck 출력

### S1 lk_receiver (종료 코드 0)
```
== selfcheck role=lk_receiver node=local pod_ip=127.0.0.1 require=기본(TLS 사용)
     password file: mode=-r--r----- owner=0:10001 process=10001:10001 groups=[]
[OK] 비밀번호 파일 읽기
[OK] root 가 아닌 사용자로 실행 (uid=10001)
[OK] DSN 사용자 = lk_receiver
     connected: user=lk_receiver db=lootkeeper server=127.0.0.1 client_addr(DB가 본 출발지)=127.0.0.1 ssl=True TLSv1.3
[OK] DB 가 본 출발지 = 이 Pod 가 뜬 노드 IP (같음, Pod IP 와 같음)
[OK] 쓰기 가능한 primary 에 접속 (target_session_attrs=read-write)
[OK] TLS 사용 (TLSv1.3)
     [참고] sslmode=prefer(기본값)
[OK] 허용 SELECT events: 성공 (되돌림)
[OK] 허용 INSERT events: 성공 (되돌림)
[OK] 금지 UPDATE events: 거부 (permission denied for table events)
[OK] 금지 DELETE events: 거부 (permission denied for table events)
[OK] 금지 CREATE TABLE: 거부 (permission denied for schema public)
     [참고] 암호화 없는 접속(sslmode=disable): 허용됨 (아직 hostssl 아님)
[OK] 다른 DB(gamedb) 접속: 서버가 거부 (no pg_hba.conf entry for host "127.0.0.1", user "lk_receiver", database "gamedb", SSL encryption)
== 판정 role=lk_receiver: 통과
```
### S1 lk_dispatcher (종료 코드 0)
```
== selfcheck role=lk_dispatcher node=local pod_ip=127.0.0.1 require=기본(TLS 사용)
     password file: mode=-r--r----- owner=0:10001 process=10001:10001 groups=[]
[OK] 비밀번호 파일 읽기
[OK] root 가 아닌 사용자로 실행 (uid=10001)
[OK] DSN 사용자 = lk_dispatcher
     connected: user=lk_dispatcher db=lootkeeper server=127.0.0.1 client_addr(DB가 본 출발지)=127.0.0.1 ssl=True TLSv1.3
[OK] DB 가 본 출발지 = 이 Pod 가 뜬 노드 IP (같음, Pod IP 와 같음)
[OK] 쓰기 가능한 primary 에 접속 (target_session_attrs=read-write)
[OK] TLS 사용 (TLSv1.3)
     [참고] sslmode=prefer(기본값)
[OK] 허용 SELECT events: 성공 (되돌림)
[OK] 허용 UPDATE events: 성공 (되돌림)
[OK] 금지 INSERT events: 거부 (permission denied for table events)
[OK] 금지 DELETE events: 거부 (permission denied for table events)
[OK] 금지 CREATE TABLE: 거부 (permission denied for schema public)
     [참고] 암호화 없는 접속(sslmode=disable): 허용됨 (아직 hostssl 아님)
[OK] 다른 DB(gamedb) 접속: 서버가 거부 (no pg_hba.conf entry for host "127.0.0.1", user "lk_dispatcher", database "gamedb", SSL encryption)
== 판정 role=lk_dispatcher: 통과
```
### S1 lk_status (종료 코드 0)
```
== selfcheck role=lk_status node=local pod_ip=127.0.0.1 require=기본(TLS 사용)
     password file: mode=-r--r----- owner=0:10001 process=10001:10001 groups=[]
[OK] 비밀번호 파일 읽기
[OK] root 가 아닌 사용자로 실행 (uid=10001)
[OK] DSN 사용자 = lk_status
     connected: user=lk_status db=lootkeeper server=127.0.0.1 client_addr(DB가 본 출발지)=127.0.0.1 ssl=True TLSv1.3
[OK] DB 가 본 출발지 = 이 Pod 가 뜬 노드 IP (같음, Pod IP 와 같음)
[OK] 쓰기 가능한 primary 에 접속 (target_session_attrs=read-write)
[OK] TLS 사용 (TLSv1.3)
     [참고] sslmode=prefer(기본값)
[OK] 허용 SELECT events: 성공 (되돌림)
[OK] 금지 INSERT events: 거부 (permission denied for table events)
[OK] 금지 UPDATE events: 거부 (permission denied for table events)
[OK] 금지 DELETE events: 거부 (permission denied for table events)
[OK] 금지 CREATE TABLE: 거부 (permission denied for schema public)
     [참고] 암호화 없는 접속(sslmode=disable): 허용됨 (아직 hostssl 아님)
[OK] 다른 DB(gamedb) 접속: 서버가 거부 (no pg_hba.conf entry for host "127.0.0.1", user "lk_status", database "gamedb", SSL encryption)
== 판정 role=lk_status: 통과
```
### S1 game_item (종료 코드 0)
```
== selfcheck role=game_item node=local pod_ip=127.0.0.1 require=기본(TLS 사용)
     password file: mode=-r--r----- owner=0:10001 process=10001:10001 groups=[]
[OK] 비밀번호 파일 읽기
[OK] root 가 아닌 사용자로 실행 (uid=10001)
[OK] DSN 사용자 = game_item
     connected: user=game_item db=gamedb server=127.0.0.1 client_addr(DB가 본 출발지)=127.0.0.1 ssl=True TLSv1.3
[OK] DB 가 본 출발지 = 이 Pod 가 뜬 노드 IP (같음, Pod IP 와 같음)
[OK] 쓰기 가능한 primary 에 접속 (target_session_attrs=read-write)
[OK] TLS 사용 (TLSv1.3)
     [참고] sslmode=prefer(기본값)
[OK] 허용 SELECT grants: 성공 (되돌림)
[OK] 허용 INSERT grants: 성공 (되돌림)
[OK] 허용 SELECT inventory: 성공 (되돌림)
[OK] 허용 INSERT inventory: 성공 (되돌림)
[OK] 허용 UPDATE inventory: 성공 (되돌림)
[OK] 금지 UPDATE grants: 거부 (permission denied for table grants)
[OK] 금지 DELETE grants: 거부 (permission denied for table grants)
[OK] 금지 DELETE inventory: 거부 (permission denied for table inventory)
[OK] 금지 CREATE TABLE: 거부 (permission denied for schema public)
     [참고] 암호화 없는 접속(sslmode=disable): 허용됨 (아직 hostssl 아님)
[OK] 다른 DB(lootkeeper) 접속: 서버가 거부 (no pg_hba.conf entry for host "127.0.0.1", user "game_item", database "lootkeeper", SSL encryption)
== 판정 role=game_item: 통과
```
### S3 lk_status + DELETE (종료 코드 1)
```
== selfcheck role=lk_status node=local pod_ip=127.0.0.1 require=기본(TLS 사용)
     password file: mode=-r--r----- owner=0:10001 process=10001:10001 groups=[]
[OK] 비밀번호 파일 읽기
[OK] root 가 아닌 사용자로 실행 (uid=10001)
[OK] DSN 사용자 = lk_status
     connected: user=lk_status db=lootkeeper server=127.0.0.1 client_addr(DB가 본 출발지)=127.0.0.1 ssl=True TLSv1.3
[OK] DB 가 본 출발지 = 이 Pod 가 뜬 노드 IP (같음, Pod IP 와 같음)
[OK] 쓰기 가능한 primary 에 접속 (target_session_attrs=read-write)
[OK] TLS 사용 (TLSv1.3)
     [참고] sslmode=prefer(기본값)
[OK] 허용 SELECT events: 성공 (되돌림)
[OK] 금지 INSERT events: 거부 (permission denied for table events)
[OK] 금지 UPDATE events: 거부 (permission denied for table events)
[NG] 금지 DELETE events: 실행됨 (권한이 너무 넓음)
[OK] 금지 CREATE TABLE: 거부 (permission denied for schema public)
     [참고] 암호화 없는 접속(sslmode=disable): 허용됨 (아직 hostssl 아님)
[OK] 다른 DB(gamedb) 접속: 서버가 거부 (no pg_hba.conf entry for host "127.0.0.1", user "lk_status", database "gamedb", SSL encryption)
== 판정 role=lk_status: 실패 1건
```
### S4 lk_receiver - INSERT (종료 코드 1)
```
== selfcheck role=lk_receiver node=local pod_ip=127.0.0.1 require=기본(TLS 사용)
     password file: mode=-r--r----- owner=0:10001 process=10001:10001 groups=[]
[OK] 비밀번호 파일 읽기
[OK] root 가 아닌 사용자로 실행 (uid=10001)
[OK] DSN 사용자 = lk_receiver
     connected: user=lk_receiver db=lootkeeper server=127.0.0.1 client_addr(DB가 본 출발지)=127.0.0.1 ssl=True TLSv1.3
[OK] DB 가 본 출발지 = 이 Pod 가 뜬 노드 IP (같음, Pod IP 와 같음)
[OK] 쓰기 가능한 primary 에 접속 (target_session_attrs=read-write)
[OK] TLS 사용 (TLSv1.3)
     [참고] sslmode=prefer(기본값)
[OK] 허용 SELECT events: 성공 (되돌림)
[NG] 허용 INSERT events: 실패 InsufficientPrivilege: permission denied for table events
[OK] 금지 UPDATE events: 거부 (permission denied for table events)
[OK] 금지 DELETE events: 거부 (permission denied for table events)
[OK] 금지 CREATE TABLE: 거부 (permission denied for schema public)
     [참고] 암호화 없는 접속(sslmode=disable): 허용됨 (아직 hostssl 아님)
[OK] 다른 DB(gamedb) 접속: 서버가 거부 (no pg_hba.conf entry for host "127.0.0.1", user "lk_receiver", database "gamedb", SSL encryption)
== 판정 role=lk_receiver: 실패 1건
```
### S8 hostssl + verify-full (종료 코드 0)
```
== selfcheck role=lk_receiver node=local pod_ip=127.0.0.1 require=hostssl,verify-full
     password file: mode=-r--r----- owner=0:10001 process=10001:10001 groups=[]
[OK] 비밀번호 파일 읽기
[OK] root 가 아닌 사용자로 실행 (uid=10001)
[OK] DSN 사용자 = lk_receiver
     connected: user=lk_receiver db=lootkeeper server=127.0.0.1 client_addr(DB가 본 출발지)=127.0.0.1 ssl=True TLSv1.3
[OK] DB 가 본 출발지 = 이 Pod 가 뜬 노드 IP (같음, Pod IP 와 같음)
[OK] 쓰기 가능한 primary 에 접속 (target_session_attrs=read-write)
[OK] TLS 사용 (TLSv1.3)
[OK] 서버 인증서 검증으로 접속 (sslmode=verify-full, sslrootcert=/tmp/lk-selfcheck-oar_svor/tls/ca.crt)
[OK] 허용 SELECT events: 성공 (되돌림)
[OK] 허용 INSERT events: 성공 (되돌림)
[OK] 금지 UPDATE events: 거부 (permission denied for table events)
[OK] 금지 DELETE events: 거부 (permission denied for table events)
[OK] 금지 CREATE TABLE: 거부 (permission denied for schema public)
[OK] 암호화 없는 접속(sslmode=disable): 서버가 거부 (no encryption)
[OK] 다른 DB(gamedb) 접속: 서버가 거부 (no pg_hba.conf entry for host "127.0.0.1", user "lk_receiver", database "gamedb", SSL encryption)
== 판정 role=lk_receiver: 통과
```
### S9 host 규칙인데 hostssl 요구 (종료 코드 1)
```
== selfcheck role=lk_receiver node=local pod_ip=127.0.0.1 require=hostssl,verify-full
     password file: mode=-r--r----- owner=0:10001 process=10001:10001 groups=[]
[OK] 비밀번호 파일 읽기
[OK] root 가 아닌 사용자로 실행 (uid=10001)
[OK] DSN 사용자 = lk_receiver
     connected: user=lk_receiver db=lootkeeper server=127.0.0.1 client_addr(DB가 본 출발지)=127.0.0.1 ssl=True TLSv1.3
[OK] DB 가 본 출발지 = 이 Pod 가 뜬 노드 IP (같음, Pod IP 와 같음)
[OK] 쓰기 가능한 primary 에 접속 (target_session_attrs=read-write)
[OK] TLS 사용 (TLSv1.3)
[OK] 서버 인증서 검증으로 접속 (sslmode=verify-full, sslrootcert=/tmp/lk-selfcheck-oar_svor/tls/ca.crt)
[OK] 허용 SELECT events: 성공 (되돌림)
[OK] 허용 INSERT events: 성공 (되돌림)
[OK] 금지 UPDATE events: 거부 (permission denied for table events)
[OK] 금지 DELETE events: 거부 (permission denied for table events)
[OK] 금지 CREATE TABLE: 거부 (permission denied for schema public)
[NG] 암호화 없는 접속(sslmode=disable): 허용됨 (막혀야 함)
[OK] 다른 DB(gamedb) 접속: 서버가 거부 (no pg_hba.conf entry for host "127.0.0.1", user "lk_receiver", database "gamedb", SSL encryption)
== 판정 role=lk_receiver: 실패 1건
```
### S11 엉뚱한 CA (종료 코드 1)
```
== selfcheck role=lk_receiver node=local pod_ip=127.0.0.1 require=verify-full
     password file: mode=-r--r----- owner=0:10001 process=10001:10001 groups=[]
[OK] 비밀번호 파일 읽기
[OK] root 가 아닌 사용자로 실행 (uid=10001)
[OK] DSN 사용자 = lk_receiver
[NG] DB 접속 실패: connection failed: connection to server at "127.0.0.1", port 55434 failed: SSL error: certificate verify failed
     [참고] 암호화 없는 접속(sslmode=disable): rejected_no_encryption
[NG] 다른 DB(gamedb) 접속: 판정 불가 - 거부가 아닌 통신 실패 (connection failed: connection to server at "127.0.0.1", port 55434 failed: SSL error: certificate verify failed)
== 판정 role=lk_receiver: 실패 2건
```
### S7 DB 중단 상태 (종료 코드 1)
```
== selfcheck role=lk_receiver node=local pod_ip=127.0.0.1 require=기본(TLS 사용)
     password file: mode=-r--r----- owner=0:10001 process=10001:10001 groups=[]
[OK] 비밀번호 파일 읽기
[OK] root 가 아닌 사용자로 실행 (uid=10001)
[OK] DSN 사용자 = lk_receiver
[NG] DB 접속 실패: 	Is the server running on that host and accepting TCP/IP connections?
     [참고] 암호화 없는 접속(sslmode=disable): other: Is the server running on that host and accepting TCP/IP connections?
[NG] 다른 DB(gamedb) 접속: 판정 불가 - 거부가 아닌 통신 실패 (Is the server running on that host and accepting TCP/IP connections?)
== 판정 role=lk_receiver: 실패 2건
```
