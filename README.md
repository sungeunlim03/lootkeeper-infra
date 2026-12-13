# LootKeeper (가칭): 장애에 견디는 게임 아이템 지급 중계 서비스

> 인프라 설계 및 구축 2026-2 최종과제 · 개인 과제

결제는 됐는데 아이템 지급 서버가 멈췄을 때, 결제 이벤트를 안전하게 보관하고 복구 후 중복 없이 지급한다.

- 보고서: [docs/REPORT.md](docs/REPORT.md) (PDF: `docs/REPORT.pdf`) · 설계 상세: [docs/02-architecture.md](docs/02-architecture.md)
- 시연 영상: [evidence/12-12_시연영상.mp4](evidence/12-12_시연영상.mp4) (4분, 소리 없음. 구성도 → 정상 구매 → S1 지급 서버 장애 실시간 시연 → S2·그 밖의 검증 결과)
- 실행 방법: 아래 [처음부터 구축하는 순서](#처음부터-구축하는-순서)
- 공개 저장소: https://github.com/sungeunlim03/lootkeeper-infra

![구성도](docs/img/fig1.png)

### 주요 수치 (자세한 조건·회차는 REPORT 5~7장)

| 항목 | 목표 | 측정 (n = 실행 횟수) | 판정 |
|---|---|---|---|
| 지급 서버 약 10분 장애 뒤 밀린 지급 소진 (약 1만 800건, 새 유입을 받으며) | 10분 이내 | 34.4초 · 34.6초 (n=2), dead 0 | 달성 |
| 출시 피크 접수 응답 p95 (lb 기록) | 200ms 이하 | 24ms (n=2) | 달성 |
| 2xx 받은 결제의 누락·중복·오지급 (결제 ID별 대조) | 0건 | 0건 (S1 5종, S2 11회, 재구축 e2e) | 달성 (실험 조건) |
| DB primary 장애 → 수동 전환 | - | 승격 +20.1초, 접수 재개 관찰 +32.3초, 장애 전 2xx 225/225 보존 (n=1) | 측정 |
| 백업 → 임시 VM 복원 RPO · RTO | 5분 · 30분 | 1.055초 (n=1) · 62.1~176.1초 (n=2, VM 생성 포함 여부별) | DB 복원 시험 범위에서 충족 |
| 상태 조회 처리량 (캐시 도입·오류 처리 개선 후) | 1,000 RPS | 741 · 767 RPS (n=2) | 미달 |
| 장애 감지 | 1분 이내 | 자동 알림 없음 | 미검증 |
| destroy → apply 재구축 | - | 2시간 12분 48초 (작업 중단 81분 제외 51분 48초, 수동 복구 포함 n=1) | 측정 |
| 월 EC2 컴퓨팅 비용 추정 (AWS 서울 온디맨드 환산) | - | USD 265.72 (디스크·전송 제외), 평균 DAU 1명당 약 USD 0.0013 | 가정 |

## 폴더 구조
| 폴더 | 내용 |
|---|---|
| docs/ | REPORT.md, REPORT.pdf, 요구사항·설계 문서 |
| terraform/ | 인프라 코드 (클러스터·VM, 변수·출력 분리). Policy as Code 는 하지 않았고 CI(trivy·tflint·image 검사)로 대신함 |
| app/ | 수신 API(receiver), 전달 작업자(dispatcher), 상태 조회(status-api), 아이템 지급 서버(모의), 시연 상점(shop) |
| config/ | 서버 설정 스크립트 (DB 복제·TLS·전환·백업, lb, ufw, Redis, 인증서) |
| k8s/ | 매니페스트(앱·상점·NetworkPolicy·모니터링), deploy.sh, 점검 Job |
| tests/ | local(로컬 실패 시험), cloud(장애·복원 진행기와 결과), load(k6·S2 진행기와 결과), ci(CI 검사·결함 주입), demo(장애 명령) |
| scenarios/ | 시나리오별 기록 (S1, S2) |
| evidence/ | 캡처·요약본·시연 영상 (IP·키·계정 마스킹) |
| ai-log.md | AI 활용 기록 |
| THIRD_PARTY.md | 오픈소스 이름·버전·라이선스·출처 |

## 자동 검사 (GitHub Actions)
| 워크플로 | 언제 | 하는 일 |
|---|---|---|
| `image` | main 의 `app/` 변경 | 앱 이미지 빌드(linux/amd64) → GHCR, 배포용 digest 를 실행 요약에 남김 |
| `iac-check` | `terraform/`·`k8s/`·`app/Dockerfile`·CI 검사 파일 변경 (모든 브랜치 push, PR) | terraform fmt·validate, tflint, trivy config, image 검사(`tests/ci/check_images.py`), 모니터링 검사(대시보드 규칙 참조, promtool 규칙 문법·단위 시험). 예외(`.trivyignore.yaml`) 밖 발견이 하나라도 있으면 실패 |

- `iac-check`: 외부 action 은 커밋 SHA, tflint·trivy 는 버전과 SHA-256 으로 고정, 토큰 권한은 `contents: read` 만, 저장소 비밀 값을 쓰지 않는다
- `image`: GHCR 업로드에 `packages: write` 와 실행마다 발급되는 `GITHUB_TOKEN` 을 쓴다. `actions/checkout@v5` 는 태그 고정(SHA 고정은 남은 작업)
- 검사가 실제로 실패시키는지는 `bash tests/ci/ci-mutation.sh` 로 확인한다 (결함 1개씩 넣은 브랜치 10개 m1~m10, 끝나면 `--cleanup`)

## 시연 화면

| 화면 | 주소 | 보는 사람 |
|---|---|---|
| 여행 상점 (시연용 게임 상점 + 지급 추적) | `https://<LB>/shop/` | 게임 이용자: 아이템 구매 → 접수 → 지급 대기 → 지급 완료, 내 인벤토리 |
| 운영 대시보드 (Grafana) | `https://<LB>/grafana/` (admin, 비밀번호는 `secrets/grafana.env`) | 운영자: 지급 대기열·처리량·지연, 웹훅 오류율 |

장애는 화면이 아니라 운영자 명령으로 만든다: `CTRL=<컨트롤 노드 IP> bash tests/demo/fault.sh item-stop | item-start | net-cut | net-restore | resend <주문번호> | ledger [사용자ID] | status`.
`ledger` 는 상점(모의 결제사)의 발송 기록을 JSON Lines 로 꺼낸다 (shop Pod 안 127.0.0.1 에서만 받는 운영자 기능). 대조 Job 의 입력 형식과 같다.
브라우저는 시험용 CA 를 모르므로 경고가 뜬다. 시연 PC 에서만 `secrets/tls/ca.crt` 를 신뢰하도록 추가하거나 경고를 확인하고 연다.

## 장애 시험

`tests/cloud/faultrun.py` (사용자 PC, python3 표준 라이브러리만). `--apply` 를 빼면 plan(읽기 전용 사전 확인 + 할 일)만 보여 준다.

| 명령 | 하는 일 |
|---|---|
| `python3 tests/cloud/faultrun.py bulk --fault item` | 모의 결제사가 300건을 초당 10건으로 보내는 도중 item-server 중단 → 대기열·재시도 확인 → 복구 → 전부 지급·대조 |
| `python3 tests/cloud/faultrun.py bulk --fault net` | dispatcher → item-server 통신만 차단(NetworkPolicy) → 실제 전달 실패(지급 멈춤·대기열·재시도)로 판정 → 복구 → 전부 지급·대조 |
| `python3 tests/cloud/faultrun.py s1 --user <새 ID> --expect 3` | S1 시연 진행: item-stop → 사람이 상점에서 구매 → 복구 → 주문별 지급 시각·대조. 단계마다 Enter, 캡처는 사람이 |
| `python3 tests/cloud/faultrun.py node --node <워커 노드 이름>` | 워커 1대 장애: 결제 알림 1200건 발송 도중 대상 워커 재부팅(hostname 확인 뒤) → 노드·앱 Ready·대기열 2초 기록 → 새 boot_id 와 대상 노드 앱 재시작 뒤 2/2 복귀 확인 → 전부 지급·대조. 워커 ssh 는 지문을 두 경로로 맞춰 기록한 호스트 키(`/tmp/lk-worker-known-hosts`)로만 |
| `python3 tests/cloud/faultrun.py db` | DB primary 장애 → 수동 전환: 장애 전 2xx 목록을 받아 저장한 뒤 db-1 차단·db-2 승격(`config/db/failover.sh`), 이 PC 의 서명된 시험 주문으로 접수·지급 재개 시각, 승격한 db-2 에 장애 전 2xx 목록 전부 있는지, 전부 지급·대조. 끝 상태는 db-2 단독 운영 |
| `python3 tests/cloud/faultrun.py shop-reconcile --user <ID> --expect N` | 상점 발송 기록으로 그 사용자 주문을 주문 ID별로 대조 (장애 없음) |

- 판정은 장애 명령의 출력이 아니라 실제로 보이는 것으로 한다: 장애 동안 지급 완료 수가 멈췄는지, 대기열이 미지급분만큼 늘었는지, 재시도 지표가 늘었는지, 복구 후 전부 지급되고 대조가 일치하는지
- 발송 도중 장애는 발송 준비를 끝내고 이번 시험분이 실제로 지급되는 것을 본 뒤에 넣는다. 이전 발송이 남아 있으면 시작하지 않는다
- 발송이 제한 시간(기본 N/속도 + 240초)을 넘기거나 오류·Ctrl-C 가 나면, 이번 발송을 끄고(꺼진 것 확인) 복구 명령을 한 번 실행한 뒤 실패로 끝난다. 결과는 `tests/cloud/results/<RUN_ID>/report.md`

## DB 전환·재합류 (`config/db/failover.sh`)

설계 문서 6-3 절을 단계 명령으로 만든 것. 모든 단계는 인자 없이 plan, `--apply` 로 적용·자동 판정. 결과: `evidence/12-08_DB전환_재합류_복귀.txt`.

| 단계 | 하는 일 |
|---|---|
| `status` | 두 서버의 실행·역할·동기 상대·차단 상태·복제 연결 (읽기 전용) |
| `prepare` | 두 서버에 같은 `.pgpass`(복제 계정) 설치, 두 방향 복제 접속(TLS verify-full) 시험 |
| `fence-db1` | db-1 immediate 정지 + `start.conf=disabled` + systemd `mask` → 멈춤·상대에서 응답 없음 확인 |
| `promote-db2` | 상대가 차단된 것을 확인한 뒤에만 승격 → 동기 상대 비움(단독 운영) → 5초 쓰기 확인 |
| `rejoin-db1` | 옛 데이터 폴더를 옮기고 새 primary 에서 새로 복제(TLS) → standby 설정 → TLS streaming → 동기 상대 복귀 |
| `switchover-to-db1` | 계획된 전환: 대기 0 → 현재 primary 정상 정지·차단 → 마지막 체크포인트 위치를 넘어 재생했는지 확인 → 승격 |
| `unfence-db1` | 상대가 승격되지 않았을 때만 되살림 (승격 뒤에는 거부) |

- 순서: `prepare` → `faultrun.py db`(fence-db1 + promote-db2) → `rejoin-db1` → (발송 멈춤·대기 0) `switchover-to-db1` → `rejoin-db2`
- 어떤 단계도 실패했을 때 옛 primary 를 자동으로 켜지 않는다. 데이터 폴더는 지우지 않고 `.before-rejoin-<시각>` 으로 옮긴다
- `pg_rewind` 는 쓰지 않는다 (wal_log_hints·데이터 체크섬이 꺼져 있음). DB 가 작아 새로 복제가 수 초
- 로컬 시험: `bash tests/local/test_failover.sh` (PostgreSQL 16 두 클러스터 + 가짜 ssh, Linux·root), `python3 tests/local/test_faultrun_db.py` (Mac 가능)

## 백업·복원 시험

"WAL 수신을 멈춰 백업 자료의 시점을 고정하고, 그 자료만으로 별도 VM 에 복원하는 시험"이다. 운영 DB 장애 재현이 아니며, 지속 백업은 운영하지 않는다(시험 뒤 정리).
결과: `evidence/12-08_백업복원_RPO_RTO.txt` (RTO 는 DB 복원 완료까지, 서비스 재개는 범위 밖).

| 순서 | 명령 | 하는 일 |
|---|---|---|
| 1 | `bash config/db/setup-backup.sh install <DB1> <DB2> --apply` | db-1 슬롯 lk_backup·max_slot_wal_keep_size, db-2 수신기 서비스(pg_receivewal --synchronous, async) |
| 2 | `bash config/db/setup-backup.sh base <DB1> <DB2> --apply` | db-2 에서 기준 백업(pg_basebackup -X stream) → pg_verifybackup → WAL 연속성(backup_check.py) |
| 3 | `python3 tests/cloud/restoretest.py probe-setup --apply` | db-1 에 표식 표 backup_probe.marks |
| 4 | `python3 tests/cloud/restoretest.py vm-up --apply` | 임시 VM 1대 (`restore_test_vm=true`, 저장한 plan 이 그 1대 생성뿐인지 확인한 뒤 적용) |
| 5 | `python3 tests/cloud/restoretest.py capture --apply` | 표식 기록 → 수신기 정지 → 기록기 정지 → `setup-backup.sh seal` (파일 목록·sha256 고정) |
| 6 | `python3 tests/cloud/restoretest.py restore --apply` | 전송·검증·복원·확인(P2a~P4), 표식·표 내용 해시를 db-1 값과 비교 |
| 7 | `python3 tests/cloud/restoretest.py restore --inject <방식> --apply` | 고장 주입(corrupt, base-wal-missing, partial-missing, tail-wal-missing, sync-leftover) → 해당 확인이 잡는지 |
| 8 | `python3 tests/cloud/restoretest.py guard-test --include-prod-guard --apply` | 복원 도구가 운영 VM·틀린 역할을 거부하는지 (운영 VM 에는 읽기 전용 guard 단계만) |
| 9 | `vm-down` → `setup-backup.sh remove` → `probe-teardown` → `setup-backup.sh purge` | 임시 VM·수신기·슬롯·설정·표식 DB·백업 파일 정리 |

- 모든 명령은 `--apply` 없이 먼저 실행해 plan 을 본다. 복원 도구(`config/db/restore-backup.sh`)는 역할 파일이 restore 이고 주소가 운영 VM 이 아닐 때만 지우는 단계를 진행한다
- 백업 파일에는 실제 데이터와 역할 비밀번호 해시가 들어 있다. 저장소·증빙에 넣지 않고, 시험 뒤 purge 로 지운다
- 로컬 시험: `python3 tests/local/test_restoretest.py` (Linux·PostgreSQL 16·root 필요, Mac 에서는 단위 시험만 가능)

## 처음부터 구축하는 순서

사용자 PC(VPN 연결)에서 실행한다. 운영 중에 쓰는 주요 변경 스크립트(DB TLS·전환·백업, ufw, lb, Redis, 감사 계정, k6 설치)는 인자 없이 실행하면 바꿀 내용만 보여 주고(plan), `--apply` 를 붙여야 적용하며, 적용 뒤 자동 판정한다. 예외: `setup-db.sh`(4번)는 초기 구축 전용이라 plan 단계 없이 바로 실행되고 standby 를 새로 복제한다. 클러스터 배포(`deploy.sh`)는 `plan` 단계를 따로 둔다.
비밀 값은 프로젝트 폴더 안의 `secrets/` 에만 생긴다. `.gitignore` 로 Git 추적과 제출에서 빠진다. `<관리 출발지>` 는 VM 에서 본 내 PC 주소 (VPN 경유 시 ssh 후 `echo $SSH_CLIENT` 의 첫 값).
12/12 에 이 순서로 destroy → apply 재현을 했다 (`evidence/12-12_재현_destroy_apply.txt`). 그때 찾은 빠진 단계·순서를 반영한 판이다.

### 0. 준비 (처음 한 번)

| 준비 | 내용 |
|---|---|
| 도구 | Terraform 1.5 이상(작성자는 1.17.3), OpenSSH, Python 3.9 이상(표준 라이브러리, CI 검사는 PyYAML), bash, git, openssl. CI 와 같은 검사를 로컬에서 하려면 tflint·trivy (없어도 구축은 된다) |
| zip 으로 받았다면 | 프로젝트 폴더에서 `git init` 을 먼저 한다. 여러 스크립트가 비밀 파일이 Git 에 들어가지 않는지 `git check-ignore` 로 확인하므로, Git 저장소가 아니면 멈춘다 |
| 접속 | 학교 VPN 연결, Solid Cloud API 키(콘솔 프로필 → 정보) |
| 변수 | `cp terraform/terraform.tfvars.example terraform/terraform.tfvars` 뒤 API 키·Shared Network ID 등을 자기 값으로 채운다. 이 파일은 Git·제출에서 빠진다 |
| SSH 키 | `~/.ssh/id_ed25519.pub` (다른 경로면 tfvars 의 `ssh_public_key_path`). VM 에 이 공개 키가 들어간다 |
| Terraform 확인 | `terraform -chdir=terraform init` → `terraform -chdir=terraform validate` → `terraform -chdir=terraform plan` 으로 만들 자원을 먼저 본다 |

### 1~24. 구축

| 순서 | 명령 | 하는 일 |
|---|---|---|
| 1 | `terraform -chdir=terraform apply` | 클러스터(control 1 + worker 3)를 먼저, 그 뒤 VM 5대 (db-1, db-2, lb, k6, cache). VM 은 `depends_on` 으로 클러스터 뒤에 만든다 (동시에 만들면 컨트롤 VM 주소 경합으로 실패한 적 있음) |
| 2 | 콘솔 > 컴퓨트 > 인스턴스에서 `<클러스터 이름>-control` VM 의 IP 확인 → `ssh cloud@<컨트롤 노드 IP> 'set -e; sudo ln -s /opt/bin/kubectl /usr/local/bin/kubectl; mkdir -p ~/.kube; chmod 700 ~/.kube; sudo install -m 600 -o cloud -g "$(id -gn)" /etc/kubernetes/admin.conf ~/.kube/config; kubectl get nodes -o wide'` | 컨트롤 노드 IP 는 provider 로 읽을 수 없다. CKS 노드에는 kubectl 이 `/opt/bin` 에만 있고 cloud 사용자 kubeconfig 가 없어서 한 번 준비한다 (관리자 자격 증명, 600, 화면에 출력하지 않음). 워커 IP 확인. VM IP 는 `terraform -chdir=terraform output vm_ips` |
| 3 | 컨트롤 노드와 VM 5대에 처음 한 번 `ssh -o StrictHostKeyChecking=accept-new <사용자>@<IP> true` | 호스트 키 등록 (스크립트는 BatchMode 라 처음 보는 키에서 멈춘다). 같은 IP 가 예전 키로 남아 있으면 `ssh-keygen -R <IP>` 뒤에 |
| 4 | `bash config/db/setup-db.sh <DB1> <DB2> "<워커 3대>"` | 동기 복제, 앱 계정·권한, pg_hba(hostssl). 초기 구축 전용 (다시 실행하면 standby 를 새로 복제). 마지막 확인은 출력만 하므로 sync·standby t 를 눈으로 확인 |
| 5 | `bash config/db/add-audit-role.sh <DB1> <DB2> "<워커 3대>" --apply` | 대조 전용 읽기 계정 lk_audit |
| 6 | `bash config/tls/make-certs.sh <LB> <DB1> <DB2>` | 시험용 CA, lb·db 서버 인증서 (IP 가 이름에 들어가므로 IP 가 바뀌면 `--force` 로 새로. CA 를 새로 만들면 cache 인증서도 `bash config/cache/issue-cert.sh secrets/tls <CACHE> --force`) |
| 7 | `bash config/db/setup-db-tls.sh certs <DB1> <DB2> --apply` | DB 서버 인증서 교체. 새 연결에서 지문·CA 검증·TLS 버전 확인 |
| 8 | `bash config/db/setup-db-tls.sh replication <DB1> <DB2> --apply` | 복제가 CA 로 primary 인증서 검증 (verify-full), WAL receiver 재접속 확인 |
| 9 | `bash config/db/setup-db-tls.sh enforce <DB1> <DB2> --apply` | 우리 pg_hba 규칙을 hostssl 로 (4에서 이미 hostssl 이면 바뀌는 줄 0), 평문 거부·복제 재접속 확인 |
| 10 | `bash tests/load/setup-k6.sh --apply` | k6 VM 에 k6 설치(Grafana 공식 apt 저장소, 서명 확인). 같은 버전으로 재현하려면 앞에 `K6_VERSION=<버전>` (12/10·12/12 설치: k6 v2.4.0) |
| 11 | `export CTRL=<컨트롤 노드 IP> IMAGE=ghcr.io/<owner>/lootkeeper@sha256:<digest>` | 이미지는 GitHub Actions 가 빌드 (`.github/workflows/image.yml`), digest 로 고정 |
| 12 | `bash k8s/deploy.sh prepare` → `bash k8s/deploy.sh pull-test` → `SELFCHECK_REQUIRE=verify-full,hostssl bash k8s/deploy.sh selfcheck` | 네임스페이스, DB 주소, DB CA, 앱별 Secret (`secrets/redis.env` 가 있으면 캐시 주소·비밀번호도) / 워커마다 이미지 pull / Pod 안에서 DB 접속·권한·인증서 검증·평문 거부 |
| 13 | `CACHE_MODE=on bash k8s/deploy.sh apps` | 앱 배포 (각 Pod 의 `/metrics` 포함). CACHE_MODE 기본값은 off 이므로 캐시를 쓰려면 꼭 붙인다. Redis 가 아직 없으면 status-api 는 DB 로 우회해 응답 |
| 14 | `bash k8s/deploy.sh shop` | 시연 상점(모의 결제사)과 item-server 접근 제한(NetworkPolicy) |
| 15 | `bash k8s/deploy.sh resolve-images` | Prometheus·Grafana 이미지를 워커가 받아 digest 확인 → `k8s/approved-images.txt` 에 기록 (처음 한 번, 버전 바꿀 때. 이미 기록돼 있으면 건너뜀) |
| 16 | `bash k8s/deploy.sh monitoring` | Prometheus·Grafana (승인한 digest 고정 이미지). 끝에 수집 대상·기록 규칙 확인 (`bash k8s/deploy.sh rules` 로 따로도 가능) |
| 17 | `bash config/cache/setup-redis.sh <관리 출발지> --apply` | cache VM 의 Redis TLS·ACL·캐시 전용 설정·ufw, 허용·차단·권한 시험 (status-api Pod 에서 접속 시험하므로 13 뒤). `secrets/redis.env` 가 없던 처음 구축이면 이 뒤에 12의 prepare 와 13을 한 번 더 |
| 18 | `bash config/fw/setup-ufw.sh <관리 출발지> <DB1> <DB2> <LB> <K6> "<워커 3대>" --apply` | VM 4대 호스트 방화벽, 허용·차단 시험 (receiver Pod 에서 DB 접속 시험하므로 13 뒤. cache VM 은 17에서) |
| 19 | `bash config/lb/setup-lb.sh <LB> "<워커 3대>" --apply` | Nginx 진입점 (443 TLS), 연결 한도(worker_connections 4096, worker_rlimit_nofile 16384), 판정이 `/status/`·`/shop/`·`/grafana/` 응답과 워커 3대 분산을 보므로 13·14·16 뒤에 한 번 |
| 20 | `VIA=lb bash tests/cloud/e2e_roundtrip.sh 100` | 정상 흐름 100건 대조 (https, 시험용 CA 로 검증). 통과 시각 = 서비스 준비 완료 |
| 21 | `terraform -chdir=terraform plan -detailed-exitcode` (0 = 차이 없음), `bash config/cache/setup-redis.sh <관리 출발지> status`, `bash config/db/failover.sh status <DB1> <DB2>` | 끝 상태 확인 (읽기만) |

- 13·14·16 을 다시 실행할 때(이미지 교체, 모니터링 규칙·대시보드 변경 등)는 먼저 `bash k8s/deploy.sh plan` 으로 바뀔 내용(kubectl diff)을 확인한다.
  Prometheus 설정이 바뀌면 Pod 가 새로 떠서 그때까지의 시계열이 사라진다 (저장소 emptyDir)
- 7 → 8 → 9 순서를 지킨다: 인증서가 바뀐 뒤에 검증을 켜고, 모두 TLS 로 붙은 뒤에 평문을 막아야 접속이 끊기지 않는다.
- 8·9 는 복제가 다시 붙는 동안 동기 복제 쓰기가 잠시 멈출 수 있다 (스크립트가 대기 시간을 잰다). 접수가 적은 때 실행한다.
- 새 VM 은 처음 켜질 때 자동 업데이트(unattended-upgrade)가 돌 수 있다. apt 잠금 오류가 나면 끝날 때까지 기다렸다가 같은 단계를 다시 실행한다
- zsh 에서 명령을 붙여 넣을 때 큰따옴표 안의 `!` 는 이전 명령 불러오기로 해석되어 묶음 전체가 실행되지 않는다 (작은따옴표를 쓴다)
- 읽기 전용 상태 확인: `bash config/db/setup-db-tls.sh status <DB1> <DB2>`
