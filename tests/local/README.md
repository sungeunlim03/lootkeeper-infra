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
- 12/7 추가 F12~F15: `fault.sh ledger [사용자ID]` 가 표준 출력에 JSON 줄만 내고 원격 주소에 사용자 조건을 넣는지, 잘못된 ID·Pod 안 호출 실패는 종료 코드 1 인지.
  사용자 조건을 빼거나 `|| true` 를 붙인 판은 F13·F15 가 실패로 잡는다.
- 가짜 명령은 macOS(BSD)에서도 같게 동작해야 한다: Pod 목록을 `seq 1 $n` 으로 만들던 판은 Pod 0개일 때 BSD `seq 1 0` 이 "1 0" 을 내서 Mac 에서만 F1 이 실패했다(12/7, while 반복으로 수정)

## 장애 시험 진행기·상점 발송 기록 시험 (12/7 추가)

실행: `python3 -u tests/local/test_faultrun.py` (root, PostgreSQL 16 단일 서버). 결과: `tests/local/results/<시각>-faultrun/`

클라우드용 `tests/cloud/faultrun.py` 의 진행·판정 코드를 그대로 쓰고, 연결부(클라우드는 ssh·lb·Prometheus)만 로컬 실제 프로세스로 바꿔 끼운다.
net-cut 은 dispatcher → item-server 사이 중계기가 "연결은 받되 전달하지 않음"(기존 연결은 끊음)으로 흉내 낸다.

| 시험 | 확인할 결과 |
|---|---|
| R1 발송 기록 운영자 기능 | `/admin/ledger` 는 127.0.0.1 만(바깥 주소 404), 잘못된 사용자 ID 400, 사용자별 주문·접수 여부·시각 정확 |
| R2 상점 주문 대조 | 발송 기록을 대조 입력으로 → 통과. 수량을 바꾼 기록·건수가 틀린 목표는 실패 |
| R3 plan | `--apply` 가 없으면 사전 확인만 하고 장애를 넣지 않음 |
| R4 bulk item | 발송 중 item-stop → 지급 멈춤·대기 증가·재시도 증가 → item-start → 전부 지급·대조 통과 |
| R5 bulk net | 기본 순서(조용한 시간 → net-cut → 발송): 장애 전 지급 0, item-server 는 살아 있고 지급만 멈춤 → net-restore → 전부 지급·대조 통과 |
| R6 s1 | 콜백이 사람 대신 구매 3건 → 장애 중 대기 → 복구 후 지급 → 주문 ID별 대조 통과 |
| R7 고장 난 장애 명령 | 장애 명령이 아무것도 하지 않으면 bulk(item·net)·s1 판정이 모두 실패 |
| R8 판정 고장 주입 | 실제 관찰값을 하나씩 나쁘게 바꾼 24가지(발송 도중 12, s1 9, 장애 먼저 3)가 모두 해당 확인에서 실패 (원본 3개는 통과) |
| R9 사전 확인·자동 복구 | 이전 장애·남은 발송이 있거나 쓰던 사용자면 시작 전 중단, 장애 뒤 오류가 나면 복구 명령을 자동 실행 |
| R10 발송 시간 초과 | 끝나지 않는 발송 → 제한 시간에 발송 중지·확인 → 복구 → 실패(종료 코드 2) |
| R11 발송 도중 Ctrl-C | 이번 발송 중지(그 뒤 3초간 새 저장 0) + 지급 서버 복구 |
| R12 준비가 오래 걸림 | 준비 → 발송 시작 → 장애 전 이번 시험분 지급 확인 → 장애 순서, 판정 통과 |
| R13 ssh 만 끊김 | 로컬 ssh 는 255 로 끝났지만 원격 발송은 계속 → 바로 오류, 이번 접두어 원격 발송 정리(그 뒤 3초간 새 저장 0), 복구 |

되돌린 판으로 확인: 오류 때 발송 끄기를 빼면 R10 실패, 준비를 발송 시각 뒤로 옮기고 지급 확인을 빼면(12/7 첫 판) R12 실패,
로컬 ssh 가 살아 있을 때만 정리하던 조건으로 되돌리면 R13 실패(정리 뒤 3초간 30건 더 저장). 최신 결과: `tests/local/results/20261207-155935-faultrun`.
원격 발송 끄기(k6 VM 의 pkill·pgrep)는 클라우드 연결부라 이 시험 범위 밖이다.

- 참고: `run_failure_tests.py` 가 끝난 뒤 standby(포트 55433)가 남는 경우가 있다. 같은 포트를 쓰는 `test_password_file.py` 를 이어서 돌리기 전에 확인한다
- 범위: 로컬 단일 호스트, dispatcher 1개, 지급 서버 중단은 프로세스 종료로, 통신 차단은 중계기로 흉내. 클라우드의 Calico 정책 동작(특히 이미 맺은 연결)은 확인하지 못한다
- 중계기를 거치면 장애가 없어도 재시도가 몇 건 생길 수 있다(중계기 없이 유휴 간격 0.5~6초로 128건 보낸 확인에서는 재시도 0).
  그래서 "재시도 증가"는 단독 증거로 쓰지 않고 지급 멈춤·대기열과 함께 판정한다

## deploy.sh plan 시험 (12/7 추가)
`test_k8s_scripts.py` 에 K5~K7: `bash k8s/deploy.sh plan` 이 kubectl diff 만 부르고(apply 없음) 자리표시자를 실제 digest 로 바꾼 파일로 비교하는지,
diff 오류(종료 코드 2 이상)를 실패로 끝내는지, IMAGE 형식이 틀리면 원격 호출 전에 멈추는지. 오류를 "차이 없음"으로 처리한 판은 K6 이 실패로 잡는다.
- 12/7 저녁 추가: plan 이 모니터링 매니페스트 2개와 대시보드 ConfigMap 도 비교(K5 는 6개, Prometheus 이미지·설정 해시 자리표시자가 바뀐 파일), 대시보드 diff 오류(K8).
  `deploy.sh rules` 의 기록 규칙 확인: 모두 ok(K9), err 하나면 다시 보지 않고 실패(K10), 계속 평가 전이면 정해진 횟수 뒤 실패(K11),
  평가 전 → ok(K12), 저장소 규칙이 Prometheus 에 없음(K13), 빈 응답(K14)
- 고장 낸 판(각각 잡힘): err 무시 → K10, 평가 전을 ok 로 → K11·K12, 이름 비교 제거 → K13, `|| true` → K10~K14, plan 에서 대시보드 빠짐 → K5·K8, 해시 치환 빠짐 → K5
- 12/7 밤 추가: 수집 대상 확인(배포 직후 대상 0개인데 성공으로 끝난 것 때문에). 대상 0개가 계속(K15), 0개 → 모두 up(K16), item-server 없음(K17),
  dispatcher down(K18), 빈 응답(K19). 고장 낸 판: 빈 대상 허용 → K15~K17, down 허용 → K18, `|| true` → K15~K19, rules 단계에서 대상 확인 빠짐 → K15~K19

## 모니터링 검사 (CI, 12/7 저녁 추가)
- `python3 tests/ci/check_monitoring.py .`: 대시보드가 쓰는 기록 규칙 이름이 모두 있는지, 패널 id·배치 겹침. 로컬 실행 가능 (PyYAML 필요)
  고장 낸 판: 없는 규칙 이름 → 실패, 패널 겹침 → 실패
- `bash tests/ci/check_prom_rules.sh`: 위 검사 + promtool 규칙 문법 검사·단위 시험(`tests/ci/prom_rules_test.yml`). promtool 은 승인 목록의
  Prometheus 이미지를 docker 로 실행 (이미 설치한 promtool 은 `PROMTOOL=promtool`). 가짜 promtool 로 실패 전달(시험 실패·규칙 0개)만 로컬 확인
- CI 가 예전 규칙을 실제로 잡는지는 `bash tests/ci/ci-mutation.sh m7-prom-queue m8-prom-p95 m9-prom-itemup m10-dash-ref` 로 확인

## 백업·복원 도구 시험 (12/8 추가)
복원 진행기(`tests/cloud/restoretest.py`)의 판정 코드와 복원 도구(`config/db/restore-backup.sh`)를 실제 PostgreSQL 16 으로 시험한다.
ssh·terraform 대신 이 호스트에서 도구를 직접 실행하고, 전송만 로컬 복사로 바꾼다. `ss` 가 없는 환경이라 "5432 가 loopback 에만 열림" 확인은 시험용 대역으로 대체한다(클라우드에서는 실제 ss).

```bash
python3 tests/local/test_restoretest.py
```

| 묶음 | 확인할 결과 |
|---|---|
| U1~U8 | 출력 해석, 표 내용 비교(일치/불일치/비교 불가), 표식 비교·통과 조건, plan 대상 검사, IP 가리기, 고장 주입 판정 |
| V1~V3 | 임시 VM 확인 단계: 하나라도 실패하면 P1 을 기록하지 않음, --p1-split 형식 검사 |
| E1~E7 | 정상 복원 통과, plan 은 아무것도 바꾸지 않음, 고장 주입 5종을 잡음, 항상 통과하는 고장 난 검증 도구는 "잘못 통과함"으로 실패, 내용 불일치·비교 불가는 통과 아님, 틀린 역할은 거부하고 복원본 그대로, 표식이 이상하면 통과 아님 |

## 워커 장애 진행기 시험 (12/8 추가)
`tests/cloud/faultrun.py node` 의 진행 순서·정리 동작·판정을 가짜 연결부로 시험한다. 클러스터·DB 가 필요 없어 Mac 에서도 실행된다.
실제 재부팅·노드 이상 감지·lb 우회는 클라우드 실행에서만 확인된다.

```bash
python3 tests/local/test_faultrun_node.py
```

N1~N13: 정상 통과, 재부팅이 실제로 안 일어나거나 노드가 돌아오지 않으면 중단·발송 정리, 사전 확인 거부(컨트롤 노드·앱 없음·NotReady 등),
장애 중 지급 멈춤·Pod 재시작 없음·대조 불일치는 통과 아님, lb 접근 기록 해석, hostname 불일치 거부, plan 은 아무것도 안 바꿈,
낡은 노드 상태를 복귀로 보지 않음(N12), boot_id 확인이 조회를 막지 않음(N13). 복귀 조건에서 재시작 확인을 빼면 N6·N12 가 실패한다.

## DB 전환·재합류 시험 (12/8 추가)
`config/db/failover.sh` 를 실제 PostgreSQL 16 두 클러스터(127.0.0.2:5432 = db-1, 127.0.0.3:5433 = db-2)로 시험한다.
클라우드와 같은 TLS 조건은 `setup-db-tls.sh` 세 단계를 실제로 실행해 만들고, `tests/local/failover_fake/` 의 가짜 ssh·sudo·systemctl(mask 흉내)이 IP 를 클러스터로 보낸다.

```bash
bash tests/local/test_failover.sh        # Linux, root
python3 tests/local/test_faultrun_db.py  # 진행기(faultrun.py db) 판정·정리 동작, 가짜 연결부, Mac 가능
```

- test_failover.sh 20개: prepare, 차단 전 승격 거부, 차단(pg_ctlcluster·systemctl 로도 시작 안 됨), 승격 전 되살림 허용, 승격, 승격 뒤 되살림 거부,
  재합류(새로 복제·TLS streaming·sync·primary_conninfo), 대기 남으면 계획 전환 거부, 계획 전환(체크포인트 위치), 원래 역할 복귀, 단계마다 쓴 표식 6행이 끝에 두 서버 모두에
- 고장 판: 승격 전 차단 확인을 빼면 A1 실패(primary 가 둘이 됨), 되살림 전 상대 확인을 빼면 B3 실패
- test_faultrun_db.py 8개: 장애 전 2xx 목록을 장애 명령보다 먼저 저장, db-2 에 없는 것이 있으면 실패, 차단·승격 실패 때 중단·발송 정리·되살림 안 함,
  사전 확인 거부, 접수·지급 재개가 안 보이면 실패, plan 은 아무것도 안 바꿈. RPO 조건을 빼면 D2 실패
