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

## 비밀번호 파일 방식 시험 (12/4 추가)
T1~T7은 trust 접속이라 비밀번호 전달 방식을 증명하지 못한다. 그래서 `scram-sha-256` 인증만 허용하는 임시 PostgreSQL로 따로 확인한다.

```bash
python3 -u tests/local/test_password_file.py
```

| 경우 | 기대 결과 |
|---|---|
| P1 올바른 비밀번호 파일 | SCRAM 인증 성공 (서버 로그 `method=scram-sha-256`) |
| P2 틀린 비밀번호 | 접속 실패 (서버 로그 `password authentication failed`) |
| P3 파일 없음 / P4 빈 파일 / P5 읽기 권한 없음(root:root 0400, UID 10001) | 경로와 원인만 담은 오류 |
| P6 K8s 방식 권한 (root:10001 0440, UID 10001) | 읽기와 SCRAM 인증 성공 |
| P7 DSN에 password 포함 | 거부 |
| 공통 | 앱 출력·서버 로그에 비밀번호 원문 없음 |

- 시험이 실제로 실패를 잡는지 확인: 앱이 비밀번호 파일을 무시하도록 일부러 고친 코드로 돌리면 7개가 실패하고 종료 코드 1 (12/4 확인, 결과 파일은 남기지 않음).
- 범위: 로컬 단일 호스트. 실제 컨테이너(UID 10001)와 K8s Secret 볼륨 권한은 클라우드에서 따로 확인한다.

## selfcheck 판정 시험 (12/4 추가)
클라우드 Pod 에서 쓸 점검 도구(`python -m lootkeeper.selfcheck`)가 권한을 맞게 판정하는지 먼저 로컬에서 확인한다.
권한은 `config/db/setup-db.sh` 의 GRANT·REVOKE 문을 그대로 읽어 적용한다.

```bash
python3 -u tests/local/test_selfcheck.py
```
- S1 계정 4개가 setup-db.sh 권한으로 모두 통과, S2 시험 뒤 남은 데이터 0건
- S3 권한을 넓히면(lk_status 에 DELETE) 실패로 잡음, S4 좁히면(lk_receiver INSERT 회수) 실패로 잡음, S5 출발지가 노드 IP 와 다르면 실패
- S6 다른 DB 접속 시험은 서버가 거부했을 때(pg_hba 거부 28000·권한 거부 42501)만 통과. 닫힌 포트·응답 없는 주소는 "판정 불가", S7 DB 를 끈 상태에서도 통과로 오판하지 않음
- 판정 로직을 예전처럼(접속 오류면 무조건 거부로 인정) 되돌리면 S6·S7 이 실패로 잡힘 (12/4 확인)
- 범위: 로컬은 출발지가 127.0.0.1 이라 Calico 출발지 주소 변환은 확인하지 못한다 → 클라우드에서 확인

## K8s 점검 스크립트 판정 시험 (12/4 추가)
`k8s/checks/pull-test.sh` 를 가짜 kubectl 로 돌려 판정만 확인한다 (클러스터 불필요).

```bash
python3 -u tests/local/test_k8s_scripts.py
```
- K1 워커 0대 → 실패, K2 2대(기대 3대) → 실패, K3 3대 모두 성공 → 통과, K4 3대 중 1대 실패 → 실패
- 워커 수 검사를 뺀 예전 스크립트는 K1·K2 를 통과(종료 코드 0)로 끝냄을 확인

## 감사 계정·정상 흐름 대조 판정 시험 (12/4 추가)
```bash
python3 -u tests/local/test_audit_reconcile.py
```
- A1~A4: `config/db/audit-role.sql` 적용 후 `audit-verify.sql` 9항목 통과, 두 번 적용해도 같음, lk_audit 쓰기 거부, 권한을 넓히면 f 로 잡음
- R1~R5: `reconcile.py --expect-count N` 은 발송·접수·저장·처리 완료·지급 건수가 모두 N 일 때만 통과. 발송 0건·접수 0건·지급 1건 누락·접수 N-1건은 실패
  (R3: 기존 판정만 쓰면 접수 0건이 ok=true 로 통과함을 함께 기록)
- M1: 발송 도구가 서명 키 파일로 서명하고, 사용자 ID 에 실행 접두어를 붙임
- 건수 검사를 빼면 R2·R3 이 실패로 잡힘 (12/4 확인)

## DB TLS 스크립트 시험 (12/4 추가)
```bash
bash tests/local/test_db_tls.sh     # root, Ubuntu postgresql-16 + postgresql-common
```
- 한 기계에 클러스터 두 개(db-1 역할 primary, db-2 역할 동기 standby)를 만들고, `tests/local/dbtls_fake/` 의 가짜 ssh·sudo·systemctl 로 실제 `config/db/setup-db-tls.sh` 를 실행한다
- N 정상 순서(certs → replication → enforce), I 처음부터 hostssl 인 새 환경, F-a 키 불일치(reload 는 성공하지만 무시됨 → 되돌림), F-b 복제에 엉뚱한 CA(재접속 실패 → 되돌림, 그동안 커밋이 멈춘 횟수 기록), F-c pg_hba 오류 줄(되돌림)
- 범위: 같은 기계라 출발지 주소·포트가 클라우드와 다르다. 클라우드와 같은 조건을 위해 Ubuntu 기본 루프백 복제 규칙은 주석 처리한다

selfcheck 시험(`test_selfcheck.py`)에 S8~S11 추가: TLS 를 켠 시험 DB 에서 verify-full·hostssl 통과, 아직 host 인데 hostssl 요구·sslmode 기본값으로 verify-full 요구·엉뚱한 CA 는 실패로 잡음

## 시연 상점 흐름·지표 시험 (12/4 추가)

실행: `python3 -u tests/local/test_shop_demo.py` (root, PostgreSQL 16 단일 서버). 결과: `tests/local/results/<시각>-shop/`

| 시험 | 확인할 결과 |
|---|---|
| D1 정상 구매 | 구매 → 접수(2xx) → 지급 완료, 인벤토리 증가. 페이지·상품 목록·보안 헤더(CSP) |
| D2 지급 서버 중단 | 중단 중 구매는 "접수 완료 · 지급 대기"에 머물고, 인벤토리 조회는 503. 복구 후 재구매 없이 전부 지급, 수량 정확 |
| D3 같은 알림 재전송 | 운영자 재전송은 receiver 가 duplicate 로 받고 인벤토리·지급 기록 변화 없음. Pod 바깥 주소에서 부르면 404 |
| D4 입력 검증 | 잘못된 사용자·상품·수량 400, 초당 상한 넘으면 429 |
| D5 수신 API 중단 | 상점(결제사 역할)이 재시도: 중단 중 "전달 중", 다시 뜨면 접수·지급 |
| D6 지표 | /metrics 값이 DB·요청 결과와 같음, DB 를 못 읽으면 lk_queue_scrape_ok 0 |

일부러 고장 낸 판으로 확인: 운영자 기능의 127.0.0.1 제한을 빼면 D3 실패, DB 실패 때도 scrape_ok 1 을 내면 D6 실패.


## 장애 조작 명령 판정 시험 (12/7 추가)

실행: `bash tests/local/test_fault_sh.sh` (가짜 ssh·scp·kubectl, 클러스터 불필요). 결과: `tests/local/results/<시각>-fault/`

`tests/demo/fault.sh` 의 각 명령이 바뀐 결과(Pod 0개, rollout 완료, NetworkPolicy 의 허용 대상)를 확인한 뒤에만 완료를 찍는지,
명령이 실패하거나 적용이 반영되지 않으면 종료 코드 1 인지 본다 (F1~F11).
확인 단계를 "성공으로 끝나게" 고친 판으로 돌리면 F2·F11 이 실패로 잡힌다.
