# 02. 인프라 설계 (v0.3)

> 상태 표시: [작성] 문서·코드만 있음 · [실행] 실제로 돌려 동작 확인 · [검증] 장애를 주입해 대응까지 확인.
> 로컬 검증과 클라우드 검증은 따로 표시한다. 구성도와 실제 Terraform·매니페스트가 다르면 이 문서를 먼저 고친다.

## 변경 이력
| 버전 | 내용 |
|---|---|
| v0.1 | 최초 구성도, SPOF, 대안 비교 |
| v0.2 | 설계 검토 반영: DB 전환 절차, 임대 방식 작업 확보, 재시도 책임 구분, 상태 조회 경로를 primary로 단순화, 부하 시나리오 재계산, 단정 표현 수정 |
| v0.2.1 | 로컬 실패 테스트 결과 반영 (13장), 동기 복제 대기 감지 항목 추가 |
| v0.2.2 | 검토 반영: dispatcher 처리 중 DB 오류 처리, T5를 '장애 전 접수분 보존' 검증으로 변경, T6·T7 추가, 동기 복제 대기 결론의 범위를 좁힘 |
| v0.2.4 | 12/4 lb(Nginx)·호스트 방화벽(ufw) 적용과 9장 확인 상태 |
| v0.2.5 | 12/4 DB TLS 클라우드 적용(서버 인증서·복제 verify-full·앱 verify-full·hostssl) |
| v0.2.6 | 12/4 인프라 코드 정적 분석 CI(iac-check)와 잘못 통과 방지 시험 |
| v0.2.7 | 12/7 시연 상점(여행 상점), 앱 지표·Prometheus·Grafana, item-server NetworkPolicy 클라우드 적용 |
| v0.2.8 | 12/7 상점 발송 기록 운영자 기능(주문 ID별 대조), 장애 시험 진행기(장애 중 대량 발송·S1·net-cut 실제 전달 실패 판정): 14장 |
| v0.2.9 | 12/7 모니터링 집계·표시 보완(대기 건수 규칙, p95 표본 조건, item-server 응답 Pod 칸), 규칙 단위 시험(CI), plan 에 모니터링 포함: 14장 끝 |
| v0.3 | 12/10~12/12 반영: 조회 캐시 Redis 를 Terraform `cache` VM 으로(클러스터 밖), status-api cache-aside, lb 연결 한도 4096, VM `depends_on`(클러스터 뒤 생성), 구성도·자원 표 갱신, 실제로 없는 HPA 표기 삭제: 15장. 시험 결과 종합은 `docs/REPORT.md` |
| v0.2.3 | 12/4 클라우드 앱 배포 준비: 이미지(GHCR, digest 고정), 비밀 값은 Secret 파일로 전달(DB_PASSWORD_FILE), Pod 안 DB 점검 결과 (12장) |

## 1. 환경 제약 (Solid Cloud)

| 제약 | 설계에 주는 영향 |
|---|---|
| 쿠버네티스(CKS)는 기본 Shared Network(10.0.x.x)에만 생성 (격리망은 MTU 문제로 생성이 멈춤) | 클러스터와 DB는 Shared Network에 둔다 |
| Shared Network에서는 임의 VIP(Keepalived)를 쓸 수 없음 (스푸핑 방지) | VIP 방식의 진입점 이중화는 불가. 다른 방식은 8-1의 확인 후보 |
| `type: LoadBalancer` 미지원 | 외부 노출은 NodePort + 앞단 Nginx |
| Shared Network는 VM 사이 방화벽 격리가 없음 | 호스트 방화벽(ufw)과 NetworkPolicy로 직접 분리하고, 허용·차단을 시험으로 확인 |
| 계정 한도 16 vCPU / 32GiB / 인스턴스 16 / 주 스토리지 240GiB | 10장 자원 계산 |

## 2. 전체 구성도

```mermaid
flowchart TB
    subgraph EXT["외부 · 학교 VPN"]
        PAY["모의 결제사<br/>(k6 VM, Small)<br/>발송 기록·2xx까지 재시도"]
        USER["게이머 브라우저"]
        OPS["운영자 브라우저"]
    end
    LB["lb VM · Nginx (Small)<br/>443 TLS 1.2·1.3<br/>워커 3대 NodePort 분산<br/>연결 실패 시 다음 노드"]
    subgraph K8S["CKS 클러스터 · control 1 + worker 3 (Medium)"]
        subgraph NS1["ns lootkeeper"]
            RCV["receiver ×2<br/>서명 검증 → 커밋 후 2xx"]
            DSP["dispatcher ×2<br/>임대 + 소유 토큰"]
            STA["status-api ×2<br/>상태 조회"]
        end
        subgraph NS2["ns game"]
            ITM["item-server ×2<br/>중복 확인 + 지급 한 트랜잭션<br/>NetworkPolicy"]
        end
        SHOP["shop ×1<br/>시연 상점"]
        subgraph MONNS["ns monitoring"]
            GRA["Grafana<br/>(로그인)"]
            PROM["Prometheus<br/>앱 지표 5초 수집<br/>(밖에 열지 않음)"]
        end
    end
    CACHE[("cache VM (Small)<br/>Redis 7 · TLS · ACL<br/>디스크 영속화 안 함")]
    DB1[("db-1 VM (Medium)<br/>PostgreSQL 16 primary")]
    DB2[("db-2 VM (Medium)<br/>standby")]
    PAY -->|"POST /webhooks"| LB
    USER -->|"GET /status, /shop"| LB
    OPS -->|"/grafana/"| LB
    LB -->|"NodePort (평문)"| RCV
    LB --> STA
    LB --> SHOP
    LB --> GRA
    GRA --> PROM
    SHOP -.->|"구매 웹훅 (lb https 경유)"| LB
    SHOP -->|"지급 상태"| STA
    SHOP -->|"인벤토리 조회"| ITM
    RCV -->|"INSERT·COMMIT (TLS)"| DB1
    DSP -->|"짧은 트랜잭션"| DB1
    DSP -->|"POST /grants"| ITM
    ITM -->|"gamedb (TLS)"| DB1
    STA -->|"cache-aside"| CACHE
    STA -->|"미스·Redis 장애 시"| DB1
    DB1 -.->|"동기 스트리밍 복제 (TLS)"| DB2
```

- 앱은 DB 주소를 `host=db-1,db-2 target_session_attrs=read-write`로 받는다. 지금은 db-1이 primary라 모든 앱이 db-1에 붙는다(6장).
- v0.1에서는 status-api가 standby를 읽었지만, standby 장애와 캐시 만료가 겹치면 조회할 곳이 없어 primary 조회로 단순화했다. standby 읽기는 성능상 필요할 때 다시 검토한다(동기 복제여도 standby에서 바로 조회되는 시점은 `remote_apply`가 아니면 보장되지 않음).

## 3. 구성 요소

| 구성 요소 | 위치 | 하는 일 | 상태 |
|---|---|---|---|
| receiver | K8s Deployment ×2, PDB | HMAC 서명 검증 → `events` INSERT → 커밋 후 2xx. 같은 결제 ID 재전송은 저장 없이 2xx, 같은 ID에 다른 내용은 409 | [검증·로컬] T1~T5. [검증·클라우드] 정상 흐름 100건 (12/4) |
| dispatcher | K8s Deployment | 5장 임대 방식으로 이벤트 확보 → 지급 요청 → 결과 기록. 이벤트별 오류는 기록만 하고 임대 만료 후 재처리 | [검증·로컬] T1, T3, T4, T6 |
| item-server | K8s Deployment (ns: game) | 게임사 지급 서버(모의). 중복 확인 기록과 인벤토리 지급을 한 트랜잭션으로 처리 | [검증·로컬] T2~T4 |
| status-api | K8s Deployment | 결제별 상태, 전체 현황(JSON). item-server에 의존하지 않음. 게이머용 화면은 시연 상점(shop) | [실행·로컬] T1 (지급 서버 중단 중 "지급 대기" 응답). [실행·클라우드] 정상 흐름 중 현황·개별 조회 (12/4) |
| Redis | VM `cache` (Small, Terraform, 12/10) | status-api 조회 캐시(cache-aside). 완료 상태 60초·진행 중 5초 보관, 연속 3회 오류면 5초 동안 DB 로 바로 우회. Redis 7 TLS 전용·ACL(lk_status 는 `lk:st:*` 만)·ufw(워커 3대만)·디스크 저장 안 함 (`config/cache/setup-redis.sh`) | [검증·클라우드] S2 계단·Redis 60초 정지 3회·장애 중 조회 (`evidence/12-10_S2_부하_캐시_전후.txt`, REPORT 7장) |
| PostgreSQL | VM 2대 | `lootkeeper` DB(이벤트·대기열), `gamedb`(지급 기록). 동기 스트리밍 복제. 앱별 계정·최소 권한, pg_hba 출발지 IP 제한 (`config/db/setup-db.sh`, 초기 구축 전용) | [실행·클라우드] 동기 복제 sync, 허용 밖 접속 거부. [검증·클라우드] Pod 에서 앱 계정 4개 접속·허용/금지 작업·다른 DB 거부, DB 가 본 출발지 = 노드 IP (12/4, 워커 2대에서 확인). [검증·클라우드] 12/4 TLS: 시험용 CA 서버 인증서, 앱·복제 verify-full, 우리 규칙 hostssl, 평문 접속 거부 (`evidence/12-04_DB_TLS_적용.txt`) |
| 모의 결제사 | k6 VM / 스크립트 | 서명된 웹훅 발송. 2xx를 받을 때까지 자기 발송 기록을 보관하고 재시도. 초당 발송 속도 지정(`--rate`, 장애를 발송 도중에 넣기 위해) | [실행·로컬] |
| 대조 스크립트 | 스크립트 / K8s Job | 결제사 발송 기록 ↔ events ↔ grants를 결제 ID별 사용자·상품·수량으로 대조. 정상 흐름 시험은 모든 단계 건수가 목표와 같아야 통과(--expect-count). 클라우드에서는 읽기 전용 감사 계정 lk_audit 로 Job 실행 | [실행·로컬], [실행·클라우드] (12/4) |
| lb | VM (Nginx) | 경로 분리, 워커 3대 NodePort 로 라운드로빈, 연결 실패 2회면 10초 제외(수동 헬스체크), 연결 단계 실패는 다음 노드로, worker_connections 4096·worker_rlimit_nofile 16384(12/11, Ubuntu 기본 768 에서 실패 발견) (`config/lb/`) | [검증·클라우드] 경로·분산 10/10/10, lb 경유 정상 흐름 100건 (12/4). [검증·로컬] 워커 1대 중단 우회 |
| 모니터링 | K8s (monitoring) | Prometheus 1 + Grafana 1, 저장소 없음(emptyDir) | [검증·클라우드] 12/7 앱 Pod 9개 + 자신 수집 정상, Grafana 는 lb `/grafana/` 로그인 접속 (`evidence/12-07_시연상점_모니터링_배포.txt`) |
| 시연 상점 | K8s (shop) | 1개 (주문 대기는 메모리). 운영자 기능 `/admin/resend`·`/admin/ledger`(발송 기록, 대조 입력)는 Pod 안 127.0.0.1 만 | [검증·클라우드] 12/7 lb https `/shop/` → 구매 → 접수 → 지급 → 인벤토리 조회 1건. [검증·클라우드] 12/7 새 이미지(2f4811e1…)에서 발송 기록 꺼내기 → 대조 Job 으로 주문 1건 주문 ID별 일치 (`tests/cloud/results/shop-1207-143202`) |
| k6 VM | VM | v0.1과 동일 | 모의 결제사 발송·정상 흐름 시험에 사용 중 |

## 4. 요청 처리 흐름

```mermaid
sequenceDiagram
    participant P as 모의 결제사
    participant R as receiver
    participant D as PostgreSQL
    participant W as dispatcher
    participant I as item-server

    P->>R: POST /webhooks (서명)
    R->>D: INSERT (event_id 충돌 시 내용 비교)
    D-->>R: COMMIT
    R-->>P: 200
    Note over P,R: 2xx를 못 받으면 결제사가 자기 기록으로 재시도

    W->>D: [짧은 트랜잭션] 대기·임대 만료 이벤트 확보,<br/>lease_owner=새 토큰, lease_until=now+30s
    D-->>W: 확보한 이벤트 목록
    W->>I: POST /grants (event_id, 사용자, 상품, 수량)
    alt 200 (지급 또는 이미 지급)
        W->>D: delivered 기록 (WHERE lease_owner = 내 토큰)
    else 실패·시간 초과
        W->>D: pending + 다음 시도 시각 (WHERE lease_owner = 내 토큰)
    end
    Note over W,D: 토큰이 바뀌었으면 0건 갱신 → 늦게 돌아온 작업자는 아무것도 덮어쓰지 못함
```

## 5. 처리 규칙

### 5-1. 접수 (receiver)
1. 서명 검증 실패 → 401, 저장하지 않음.
2. `INSERT ... ON CONFLICT (event_id) DO NOTHING` 후 커밋이 끝나야 200.
3. 충돌(이미 있음)이면 저장된 내용과 비교: 같으면 200(재전송), 다르면 409.
4. DB 오류·연결 끊김 → 503. 커밋 결과를 모르는 경우도 503으로 응답하고, 결제사가 재시도하면 3번 규칙 때문에 중복 저장되지 않는다.

### 5-2. 작업 확보 (dispatcher, 임대 방식)
- 확보 대상: `status='pending' AND next_attempt_at <= now()` 또는 `status='in_flight' AND lease_until < now()` (임대 만료).
- 확보는 `FOR UPDATE SKIP LOCKED`로 고른 뒤 같은 짧은 트랜잭션에서 `in_flight`, 새 `lease_owner` 토큰, `lease_until`, `attempts+1`을 기록하고 바로 커밋한다. 지급 요청 중에는 DB 트랜잭션을 열어 두지 않는다.
- 결과 기록은 항상 `WHERE event_id=? AND lease_owner=?`로 한다. 임대가 만료돼 다른 작업자가 가져갔다면 갱신 0건 → 이전 작업자는 상태를 덮어쓰지 못한다.
- 지급 요청 시간 제한(5초) < 임대 시간(30초). 임대 시간이 짧으면 정상 요청 중에도 다른 작업자가 가져가 중복 요청이 늘고, 길면 작업자 장애 후 재처리가 늦어진다(측정 대상).

| 대안 | 장점 | 단점 | 판단 |
|---|---|---|---|
| 잠금 유지 (트랜잭션을 연 채 지급 요청) | 코드 단순, 작업자 프로세스가 죽으면 트랜잭션 종료로 잠금 해제 | 지급 서버가 느리면 DB 트랜잭션·연결이 오래 묶임. 네트워크 단절은 DB가 즉시 알아차린다는 보장이 없음 | 기각 |
| 임대 + 소유 토큰 | DB 트랜잭션이 짧음, 만료 시간으로 재처리 시점이 명확, 늦은 작업자 덮어쓰기 방지 | 상태·토큰 컬럼과 만료 처리 필요 | 채택 |

### 5-3. 지급 (item-server)
한 트랜잭션 안에서:
1. `INSERT INTO grants(event_id, ...) ON CONFLICT DO NOTHING`
2. 새로 들어간 경우에만 인벤토리 수량 증가
3. 커밋 후 200 (`granted` 또는 `already_granted`)

같은 event_id로 내용이 다르면 409. 지급 후 응답이 사라져 dispatcher가 재전송해도 1번에서 걸러진다.

### 5-4. 재시도와 실패 보관함
- 재시도 간격: 지수 백오프 (1, 2, 4 … 최대 60초) + 무작위 지연.
- 시도 한도(기본 20회) 초과 → `status='dead'`. 상태 화면에 "확인 필요"로 표시.
- 재처리: 원인 해결 후 운영자가 `status='pending', attempts=0`으로 되돌린다(스크립트 제공 예정). 재처리해도 5-3 때문에 중복 지급되지 않는다.

### 5-5. 재시도 책임 구분
| 구간 | 책임 | 검증 |
|---|---|---|
| 2xx를 받기 전 | 모의 결제사가 발송 기록을 보관하고 재시도 | lb·receiver·DB 장애 중 보낸 이벤트가 최종 접수되는지 |
| 2xx를 받은 뒤 | 중계 서비스가 보관·전달·재시도 | 이후 어떤 장애가 나도 지급까지 가는지 |

lb가 죽으면 신규 접수는 중단된다. 유실 여부는 결제사의 재시도에 달려 있으므로 위 두 구간을 따로 대조한다.

## 6. DB 이중화와 전환

### 6-1. 평상시
- db-1 primary, db-2 standby. `synchronous_standby_names='db2'`, `synchronous_commit=on` → 커밋은 standby가 WAL을 디스크에 기록한 뒤 완료된다.
- 앱 접속: `host=db-1,db-2 target_session_attrs=read-write` (psycopg 3 → libpq). 새 연결을 만들 때 쓰기 가능한 서버를 고른다.

### 6-2. 접속 옵션이 해결하는 것과 못 하는 것
| 항목 | 설계 | 상태 |
|---|---|---|
| 드라이버 지원 | psycopg 3.3(libpq 18 내장)이 다중 주소·`target_session_attrs` 지원 | [검증·로컬] T5: standby를 앞에 적어도 primary 선택, 전환 중 standby는 "read-only"로 건너뜀 |
| 끊긴 연결 처리 | 연결 풀(psycopg_pool)이 연결을 꺼내기 전에 상태를 확인(check)하고, 끊긴 연결은 버리고 새로 만든다 | [검증·로컬] T5: 승격 후 앱이 새 primary로 재연결 |
| 기존 연결·진행 중 트랜잭션 | 옮겨지지 않는다. 실패한 요청은 오류로 끝난다 | - |
| 결과를 모르는 요청 | receiver는 503 → 결제사 재시도 → event_id 중복 무시. dispatcher는 결과 기록 실패 시 임대 만료 후 재처리 → item-server 중복 차단 | [검증·로컬] T3, T4, T6 |

### 6-3. primary 장애 절차 (수동, 시간 측정)
1. 감지: primary 응답 없음 알림, receiver 503 증가.
2. 옛 primary 차단: db-1 VM을 정지하거나 db-1 ufw에서 5432를 막는다. 두 서버가 동시에 쓰기를 받는 상황을 막는 단계.
3. db-2 승격: `pg_ctl promote` (또는 `SELECT pg_promote()`).
4. 동기 복제 상대가 없으므로 db-2에서 `synchronous_standby_names=''`로 바꾼다. 이 상태는 복제본이 없는 단독 운영 모드이며, 이 동안 접수한 데이터는 db-2 디스크에만 있다(위험 허용 구간).
5. 앱 재연결 확인: 새 연결이 db-2로 붙는지, receiver 2xx가 회복되는지.
6. 옛 primary 재합류: db-1을 `pg_rewind`로 db-2에 맞춘 뒤 standby로 기동.
7. 동기 복제 복귀: db-1이 따라잡으면 db-2의 `synchronous_standby_names`를 다시 설정. 복귀 조건 = 복제 지연 0 확인.

측정: 감지 시각, 2~5단계 소요 시간(RTO), 단독 운영 모드 지속 시간, 접수 실패 건수와 최종 접수 여부.

### 6-4. standby 장애 절차
- 동기 복제라 primary 커밋이 멈춘다 → receiver 응답 지연·실패.
- 로컬 테스트로 확인한 사실 (T7 재현)
  - `statement_timeout=2s`를 건 세션의 커밋이 6초 뒤에도 SyncRep 대기 상태였다. 이 설정으로는 대기가 끝나지 않았다.
  - 드라이버의 취소 요청(`cancel_safe`)은 대기를 끝냈지만, 커밋은 오류 없이 성공으로 돌아왔고 경고("canceling wait for synchronous replication")만 남았다. 행은 primary에만 있었다.
- 해석: 취소 기능으로 앱이 대기를 끊을 수는 있다. 다만 그 결과를 성공으로 보고 2xx를 보내면 "standby까지 기록된 뒤 접수"라는 설계 약속이 깨진다. 이 경우는 성공을 단정하지 말고 503으로 응답해 결제사 재시도와 중복 무시로 처리해야 한다.
- 현재 구현은 이 대기를 제한하지 않는다. 운영 절차(아래 감지·전환)로 해소한다. 그동안 대기 중 요청과 DB 연결이 쌓여 연결 풀이 바닥나면 receiver는 503을 늘려 보낸다(위험으로 기록, T5에서 대기 세션 11개 관측).
- 감지: `pg_stat_replication`에 동기 standby가 없음, `pg_stat_activity`의 `wait_event='SyncRep'` 세션 수 증가 → 알림.
- 대응: primary에서 `synchronous_standby_names=''` 후 reload → 비동기 단독 운영 모드. 대기 중이던 커밋은 이때 완료된다(T5에서 확인). 가용성은 회복되지만 이 동안의 데이터는 한 곳에만 있다.
- 복귀: standby 복구·따라잡기 확인 후 동기 복제 재설정.

## 7. 단일 장애점(SPOF) 분석

| 구성 요소 | 죽으면 | 대응 | 남는 위험 (검증 전 가설) |
|---|---|---|---|
| item-server | 지급 중단 | 이벤트 보관 후 복구 시 재전달 | 지연. 복구 후 소진 시간은 측정 |
| receiver Pod | 일부 요청 실패 | 2개, 노드 분산, PDB | 실패한 요청은 결제사 재시도에 의존 |
| dispatcher | 전달 지연 | 2개 운영, 임대 만료 후 재처리 | 임대 시간만큼 재처리 지연 |
| worker 노드 1대 | 그 노드 Pod 중단 | worker 3대, lb 헬스체크, 재스케줄 | 남은 4 vCPU / 8GiB로 버틸 수 있는지 측정 필요 |
| DB primary | 접수·전달 중단 | 6-3 수동 전환 | 전환 동안 접수 중단, 단독 운영 모드 위험 |
| DB standby | 커밋 멈춤 | 6-4 비동기 전환 | 전환 판단까지 접수 지연, 단독 운영 모드 위험 |
| Redis (VM 1대) | 캐시 없음 | DB 직접 조회 (S2 에서 3회 확인) | 조회가 DB 로 몰림(정지 중 DB TPS 약 1,200, 처리량 캐시 끔 수준) |
| lb VM | 신규 접수 중단 | 결제사 재시도 + Terraform 재생성 | 잔존 SPOF. 재생성은 복구 대책이지 이중화가 아님 |
| control plane | 실행 중 Pod 유지, 재스케줄·배포 불가 | 장애 중 배포 금지 | 잔존 SPOF (자원 한도) |
| 공용 DB 서버 | 중계·지급 모두 중단 | - | item-server 앱 장애와는 독립이지만 DB 장애는 함께 영향을 받는 단순화 |

## 8. 대안 비교

### 8-1. 외부 진입점
| 대안 | 판단 |
|---|---|
| Nginx LB VM 1대 | 기본안. 노드 장애는 헬스체크로 우회, LB 자체는 잔존 SPOF |
| Keepalived VIP + Nginx 2대 (Shared Network) | 불가 (VIP 스푸핑 방지) |
| 격리망 + 가상 라우터 LB + Nginx 2대 | 확인 후보. Nginx는 이중화되지만 SPOF가 가상 라우터로 옮겨갈 수 있음. 확인 항목: ① 격리망 VM → Shared Network NodePort 통신 ② VPN → 가상 라우터 공인 IP 접근 ③ LB 규칙 제공 여부 ④ 가상 라우터 이중화(redundant router) 제공 여부 ⑤ VM·IP·스토리지 한도. 확인 시간 4시간 제한, 불명확하면 기본안 유지 |
| 특정 노드 NodePort 직접 | 그 노드가 SPOF. 기각 |
| Service `LoadBalancer` | 환경 미지원 |

### 8-2. 이벤트 저장과 대기열
| 대안 | 판단 |
|---|---|
| PostgreSQL 테이블 큐 | 채택. 커밋 = 접수가 명확하고 구성 요소가 적음. 처리량 한계는 측정으로 확인 |
| Redis Streams | 영구 저장 보장이 설정에 좌우, 저장소가 둘로 나뉨 |
| RabbitMQ / Kafka | 현재 규모에 과함. 확장 계획에서 검토 |

### 8-3. DB 복제
| 대안 | 판단 |
|---|---|
| 동기 복제 | 채택. primary를 잃어도 커밋된 이벤트가 standby에 있음. 대가: 커밋 지연 증가(측정), standby 장애 시 커밋 멈춤(6-4) |
| 비동기 복제 | 장애 시 임시 운영 모드로만 사용 |
| 단일 DB + 주기 백업 | 백업 주기만큼 손실. 백업은 별도로 운영 |
| 클러스터 내부 StatefulSet | StorageClass 미확인, 노드 장애가 DB 장애로 번짐 |

### 8-4. 작업 확보 방식
5-2 표 참고. 임대 + 소유 토큰 채택.

## 9. 네트워크와 접근 경로 분리 (확인 상태는 아래 표)

| 경로 | 의도 | 구현 수단 | 확인 방법 |
|---|---|---|---|
| 외부 → lb | 443만 허용 | lb ufw | 다른 포트 접속 실패 |
| 외부 → NodePort 직접 | lb 경유만 허용하고 싶음 | 노드 호스트 방화벽 또는 Calico 호스트 정책 (NetworkPolicy는 Pod 트래픽 중심이고 NodePort의 출발지 주소 변환에 영향을 받으므로 그대로 쓰지 않음) | lb가 아닌 곳에서 NodePort 접속이 막히는지 |
| item-server 외부 노출 | 차단 | ClusterIP만 사용 | 외부에서 접근 불가 |
| 다른 Pod → item-server | dispatcher만 허용 | NetworkPolicy (ns 간) | 다른 Pod에서 호출 실패 |
| 앱 → DB 5432 | worker 노드 IP만 허용 | DB VM ufw | 다른 VM에서 접속 실패 |
| DB 계정 | 앱별 최소 권한 | DB 역할 분리 (receiver INSERT·SELECT, status-api SELECT) | 권한 밖 쿼리 실패 |
| 관리 SSH | 키 인증만 | ufw, PasswordAuthentication no | 비밀번호 로그인 실패 |

12/4 확인 상태 (`evidence/12-04_ufw_방화벽_적용.txt`, `evidence/12-04_lb_Nginx_적용.txt`)

| 경로 | 상태 |
|---|---|
| 외부 → lb | [검증·클라우드] 80·443 만 허용, 그 밖은 기본 차단. 서비스는 443(TLS 1.2·1.3, 시험용 CA 인증서)에서만, TLS 1.1 거부·CA 없는 클라이언트 검증 실패 확인. 80 은 상태 확인만(평문 웹훅 403, 상태 조회 308). lb → NodePort 구간은 평문 |
| 외부 → NodePort 직접 | 미적용 (남는 위험). 워커 노드(CKS) 방화벽은 클러스터 통신을 깨뜨릴 위험이 있어 이번 범위 밖 |
| item-server 외부 노출 | [실행·클라우드] ClusterIP 만 (NodePort 없음). [검증·클라우드] 12/7 NetworkPolicy `item-server-ingress`: dispatcher·shop·prometheus 만 허용. dispatcher 허용·status-api 차단(시간 초과)을 각 1회 확인, 노드 상태 확인(probe)은 막히지 않음 |
| 앱 → DB 5432 | [검증·클라우드] ufw: 워커 3대·상대 DB 만. k6·lb·관리 PC → 5432 는 응답 없음. TLS 만 허용(hostssl), 앱은 CA 로 서버 인증서 검증(verify-full), 평문 접속은 서버가 거부 |
| DB 계정 | [검증·클라우드] 앱 계정 4개 허용·금지 작업, 대조 전용 lk_audit 읽기만 |
| 관리 SSH | [검증·클라우드] 키 인증만(12/3), ufw 로 관리 출발지만 허용. 단 관리 출발지는 VPN 사용자 공용 주소로 보여 키 인증에 의존 |

## 10. 자원

| 자원 | 오퍼링 | 대수 | vCPU / 메모리 |
|---|---|---|---|
| CKS control | Medium | 1 | 2 / 4GiB |
| CKS worker | Medium | 3 | 6 / 12GiB |
| PostgreSQL | Medium | 2 | 4 / 8GiB |
| lb | Small | 1 | 1 / 2GiB |
| k6 | Small | 1 | 1 / 2GiB |
| cache (Redis) | Small | 1 | 1 / 2GiB (12/10 S2 에서 추가) |
| 합계 | | 9 | 15 / 30GiB (한도 16 / 32GiB) |

- 할당 한도에는 들어간다. 장애 시 실행 여유는 측정이 필요하다: 앱·모니터링이 쓰는 worker 합계는 6 vCPU / 12GiB이고, 1대가 꺼지면 4 vCPU / 8GiB로 버텨야 한다. 각 Pod에 requests를 정하고 N-1 상황을 S1에서 시험한다.
- 디스크: VM 기본 디스크 크기는 12/4에 확인 후 기입. DB 데이터는 이벤트 1건 약 1KB 기준 10만 건/일이면 약 100MB/일, 30일 약 3GB + WAL·백업. 주 스토리지 240GiB 안에 드는지 확정 후 기록.

## 11. 부하 시나리오 (01-requirements 6장과 동일 기준)

| 구간 | 유입 | 비고 |
|---|---|---|
| 평상시 | 5 RPS | |
| 출시 피크 | 2분간 평균 50 RPS (6,000건), 초 단위 최대 150 RPS | 수신 p95 목표 적용 구간 |
| 피크 이후 | 10 RPS | |
| 장애 중 유입 (지급 서버 10분 중단, 피크 시작과 동시) | 2분×50 + 8분×10 = 10,800건 누적 | |
| 복구 후 | 신규 10 RPS 계속 유입 | 10분 안에 소진하려면 dispatcher가 10 + 10,800/600 = 28건/초 이상 처리해야 함 |

v0.1의 "30,000건을 100건/초로 5분" 계산은 (1) 1분 피크를 10분 내내 지속된다고 가정했고 (2) 복구 후 신규 유입을 빼먹은 오류였다.

## 12. 클라우드 환경 확인 (12/3)
증거(실행 로그 요약본): `evidence/12-03_terraform_apply_1단계_클러스터.txt`, `evidence/12-03_클러스터_확인.txt`

> 확인 범위: 클러스터 생성·접속·노드 준비 상태(12/3), 이미지 pull·Pod 의 DB 접속·권한, 장애 없는 정상 흐름 100건, lb·ufw·TLS, 정적 분석 CI(12/4)까지. 장애 대응, 부하, destroy → apply 재현성은 아직 검증하지 않았다.

- [x] CKS control 1 + worker 3 생성: [실행·클라우드] Terraform apply 4분 3.6초, 4노드 Ready (Kubernetes v1.32.5, Debian 11, containerd 1.7.18)
- [x] StorageClass: 없음 → 클러스터 안 DB(StatefulSet)는 영구 볼륨을 자동으로 받을 수 없음. DB는 VM 배치 유지 (8-3)
- [ ] 노드 IP를 Terraform으로 얻는 방법: 이번 `cloudstack_kubernetes_cluster` 리소스의 `ip_address` 값은 null이었다. 현재는 `kubectl get nodes -o wide`로 확인해 lb 업스트림·DB 방화벽 변수에 입력한다. 가상머신 data source(`cloudstack_instance`) 조회는 2단계에서 시험
- [x] 노드 루트 디스크: 설정값 20GB, 컨트롤 노드 1대의 루트 파일시스템 실측 20GB 중 4.1GB 사용. 설정상 노드 4대 합계는 80GB로 예상하며, 계정 전체 스토리지 사용량은 콘솔에서 따로 확인한다
- [x] 2단계 VM 4대(db-1, db-2, lb, k6) 생성: [실행·클라우드] 1분 8초, 기존 클러스터 변경 없음. VM IP는 `cloudstack_instance`의 output으로 얻을 수 있음 (`evidence/12-03_terraform_apply_2단계_VM.txt`)
- [x] SSH 비밀번호 로그인 차단: [검증·클라우드] db-1에서 비밀번호 방식 접속이 `Permission denied (publickey)`로 거부됨 (나머지 VM은 별도 확인)
- [x] DB 동기 복제·계정 구성: [실행·클라우드] `db2 | streaming | sync`, standby에 스키마 복제, 허용 목록 밖 앱 계정 접속 거부 (`evidence/12-03_DB_동기복제_구성.txt`)
- [ ] DB 설정 스크립트 보완 (다음 단계): 역할 확인 후 명시적 옵션이 있을 때만 standby 재구축, 상태 확인용 읽기 전용 스크립트 분리, 확인 항목 자동 판정(다르면 실패 종료). `hostssl`·TLS 는 `setup-db-tls.sh` 로 완료(12/4)
- [x] VM 생성 완료와 서비스 준비 사이 시간차: db-2는 Terraform 완료 후 몇 분간 SSH가 거부됨 → 재현성 측정은 "서비스 준비 완료"까지 잰다
- [ ] VM 고정 IP 지정: 시험하지 않음. 현재는 output으로 받은 IP를 다음 설정 단계에 넘긴다. destroy → apply 후 IP가 바뀌는지 재현성 측정 때 확인
- [ ] (4시간 제한) 격리망 + 가상 라우터 LB 후보 5개 항목
- [x] 앱 이미지: [검증·클라우드] GitHub Actions 에서 linux/amd64 빌드 → GHCR(공개 패키지, 저장소는 비공개), 배포는 digest 고정. 이미지 안 파일·실행 사용자(UID 10001)·비밀 파일 없음을 빌드 단계에서 확인, 워커 3대 모두 pull·실행 성공 (`evidence/12-04_이미지pull_DB점검_selfcheck.txt`)
- [x] 비밀 값 전달: DB 비밀번호·웹훅 서명 키를 앱별 Secret 으로 만들고 파일(0440, 그룹 10001)로 붙임. Git·이미지·명령 인자·출력 로그에 남기지 않음. 클러스터 Secret(etcd)에는 저장되며 저장 시 암호화 여부는 미확인
- [x] Pod → DB: [검증·클라우드] 앱 계정 4개 SCRAM 접속, 허용 작업 성공·금지 작업 권한 오류·다른 DB 는 pg_hba 거부. DB 가 본 출발지는 Pod IP(192.168.x)가 아니라 노드 IP → Calico 주소 변환이 노드 IP 허용 규칙과 맞음. 이번 시험 Pod 는 워커 2대에만 떠서 나머지 1대는 미확인
- [x] DB TLS: [검증·클라우드] 12/4 `config/db/setup-db-tls.sh` certs → replication → (앱 verify-full 배포) → enforce 모두 자동 판정 통과. 새 연결 지문 일치·CA 검증, 복제 verify-full·TLS·sync(재접속 쓰기 대기 측정 70·92 ms, 각 커밋 1회), 앱 계정 4개·복제의 평문 접속 거부, 평문 차단 뒤 lb 경유 정상 흐름 100건 통과 (`evidence/12-04_DB_TLS_적용.txt`, `tests/cloud/results/1204-132614`, `1204-134004`). 되돌림 동작은 [검증·로컬]만(12/12). 이전에도 TLS 1.3 이었던 것은 기본값 prefer 때문이며 상대 검증은 없었음
- [x] 앱 배포: [실행·클라우드] 4종 × 2개 Pod Running, DB 접속 세션의 출발지로 워커 3대 모두에서 Pod → DB 접속 확인 (`evidence/12-04_앱배포_DB접속세션.txt`)
- [x] 대조 전용 계정 `lk_audit`: [검증·클라우드] 세 테이블 SELECT 만, 기본 읽기 전용, 워커 IP 에서만 허용. setup-db.sh 를 다시 돌리지 않는 별도 추가 스크립트(plan → --apply, 자동 판정) (`evidence/12-04_감사계정_적용.txt`)
- [x] 정상 흐름 한 바퀴: [검증·클라우드] 모의 결제사(k6 VM) → receiver(NodePort) → DB → dispatcher → item-server → status-api → 대조 Job. 서로 다른 이벤트 100건: 발송·접수·저장·처리 완료·지급 모두 100, 결제 ID별 사용자·상품·수량·인벤토리 불일치 0, 재시도 0 (`tests/cloud/results/1204-020426/report.md`)
  - 범위: lb 를 거치지 않고 워커 1대의 NodePort 로 직접 접수, 장애 없음, 소량. 부하·장애 대응 검증이 아님. 응답 시간(p95 약 0.18초)은 동시 20건 소량 발송 값으로 성능 수치로 쓰지 않음
- [x] lb(Nginx): [검증·클라우드] 경로 분리·워커 3대 분산, lb 경유 정상 흐름 100건 통과 (`tests/cloud/results/1204-120603`)
- [x] 호스트 방화벽(ufw): [검증·클라우드] 적용 전 열려 있던 7개 경로 차단, 허용 5개 유지, 적용 후 selfcheck·정상 흐름 100건 통과 (`tests/cloud/results/1204-121202`). NodePort 직접 접근은 남는 위험
- [x] lb TLS: [검증·클라우드] 443 TLS 1.2·1.3, https 경유 정상 흐름 100건 통과 (`evidence/12-04_lb_TLS_적용.txt`, `tests/cloud/results/1204-122943`). 적용 실패 시 전체 복원은 [검증·로컬]
- [x] 정적 분석 CI: [검증·CI] `.github/workflows/iac.yml`(iac-check): terraform fmt·validate, tflint(규칙 전체), trivy config(예외 밖 발견은 심각도 무관 실패). 1차 37건(+ 잠금 파일이 macOS 해시만 있어 Linux 에서 validate 실패) → 수정 26·예외 11(`.trivyignore.yaml`, 사유·만료일) → 2차 0건. 결함 5종을 하나씩 넣은 브랜치가 모두 기대한 작업에서 실패(3종은 단계까지 확인) (`evidence/12-04_정적분석_1차.txt`, `evidence/12-04_정적분석_2차_CI검증.txt`). CloudStack 규칙이 없어 Terraform 자원 보안 설정은 자동 검사 범위 밖
- [x] 시연 상점·지표·모니터링: [검증·클라우드] 12/7 여행 상점(lb https `/shop/`)에서 구매 1건이 접수·지급·인벤토리 조회까지 동작, Prometheus 수집 대상 전부 up, Grafana "LootKeeper 운영" 대시보드, 새 이미지·정책 적용 상태에서 정상 흐름 100건 통과 (`evidence/12-07_시연상점_모니터링_배포.txt`, `tests/cloud/results/1207-013001`). 장애 시연(S1)은 아직
- [x] item-server 접근 제한(NetworkPolicy): [검증·클라우드] dispatcher 허용, 같은 네임스페이스의 status-api 차단. 다른 허용 대상(shop·prometheus)은 동작으로 간접 확인
- [x] 장애 시험 도구 배포·첫 실행: [검증·클라우드] 12/7 새 이미지 plan(이미지 줄만 변경) → pull 3/3 → 배포, 정상 흐름 100건 회귀(`1207-142400`), 상점 주문 대조 1건(`shop-1207-143202`), 장애 중 대량 발송 item(`bi-1207-143336`) 통과: 14장

## 13. 로컬 검증 결과 (12/2)

실제 PostgreSQL 16(primary + 동기 복제 standby)과 실제 앱 프로세스로 실행. 같은 코드(해시 `645044cc…`)로 두 번 연속 실행해 7개 모두 통과, 실패 시 실행 명령 종료 코드 1 확인.
상세: `tests/local/results/20261202-222925/report.md`, `tests/local/results/20261202-223055/report.md`

| 테스트 | 결과 | 핵심 수치 (첫 번째 실행) |
|---|---|---|
| T1 지급 서버 중단 후 복구 | 통과 | 중단 중 300건 전부 2xx 접수·보관, 복구 후 전부 지급, 대조 불일치 0 |
| T2 같은 이벤트 반복 전송 | 통과 | 50건 × 5회 = 250요청 → 저장 50, 지급 50, 같은 ID 다른 내용 409 |
| T3 지급 완료 후 응답 유실 | 통과 | 응답 유실 20회 → 재전송이 모두 "이미 지급"으로 차단, 지급 40/40 |
| T4 작업자 강제 종료 | 통과 | SIGKILL 시점 처리 중 20건 → 임대 만료 후 전부 완료, 늦은 작업자 기록 0건 반영 |
| T6 지급 처리 중 DB 중단 | 통과 | DB 4.3초 중단 동안 dispatcher 생존, 결과 기록 실패 8건 → 복구 후 3.6초에 30건 전부 지급 |
| T7 동기 복제 대기 재현 | 통과 | 6-4 참고 |
| T5 DB 전환 | 통과 | 장애 전에 2xx 받은 미지급 100건이 standby에도 있었고, 승격 후 100건 전부 지급. 장애 중 발송 40건도 재시도로 접수·지급 |

검토·테스트로 발견해 고친 것
- dispatcher가 SIGTERM을 받고도 종료되지 않음 → 종료 시 연결 풀을 직접 닫도록 수정 (T4 실행 중 발견)
- 지급 후 결과 기록 단계의 DB 오류가 실행 루프 전체를 끝낼 수 있음 → 이벤트별 오류 처리 (코드 검토로 발견, T6으로 확인)
- T5가 장애 이후 새 이벤트만 검증하던 문제 → 장애 전 접수분 보존 검증으로 변경
- 실패해도 실행 명령이 성공으로 끝나던 문제 → 종료 코드 1

아직 검증하지 않은 것
- 네트워크 단절(프로세스 정지와 별개), 옛 primary `pg_rewind` 재합류, 부하 상황 처리량, Redis 캐시, 게이머용 웹 화면, 클라우드 환경 전체
- T5·T6·T7은 같은 호스트 프로세스로 단순화했고, 옛 primary 차단은 프로세스 정지로 대신했다.
- 로컬 실행기는 postgres 관리자 계정과 인증 없는(trust) 접속을 쓴다. 클라우드에 재사용하지 않고 앱별 DB 계정·비밀번호 인증·접속 제한을 따로 적용한다.

## 14. 장애 시험 도구 (12/7)

S1(지급 서버 장애)과 통신 차단을 "명령이 성공했다"가 아니라 실제로 보이는 것으로 판정하기 위한 도구.

| 구성 | 하는 일 |
|---|---|
| shop `/admin/ledger` | 상점(모의 결제사) 발송 기록을 주문별 사용자·상품·수량·접수 여부로 꺼냄. Pod 안 127.0.0.1 만 (`fault.sh ledger`) → 대조 Job 입력 |
| `tests/cloud/faultrun.py bulk` | 모의 결제사가 초당 R건으로 N건 보내는 도중 장애(item-stop 또는 net-cut) → 유지 → 복구 → 전부 지급 → 대조 |
| `tests/cloud/faultrun.py s1` | 시연 진행: item-stop → 사람이 상점에서 구매 → 복구. 단계별 시각·대기열·재시도 지표 기록, 주문 ID별 대조 |

진행 순서 (bulk): 사전 확인(대기 0, item-server Ready, 남은 발송 없음) → k6 VM 발송 준비 → (발송 도중 모드) 발송 시작 → `--fault-after` 초가 지나고 이번 시험분이 1건 이상 지급된 것을 본 뒤 장애 /
(장애 먼저 모드, net 기본) 조용한 시간 → 장애 → 발송 → 최소 유지 → 복구 → 전부 지급 → 대조.
발송은 제한 시간(기본 N/속도 + 240초)을 넘기면 실패로 본다. 오류·시간 초과·Ctrl-C 때는 이번 실행의 발송을 끄고 꺼진 것을 확인한 뒤 복구한다.

판정 (모두 만족해야 통과)
- 장애 중에도 접수(2xx)는 됨: 발송 N건 = 접수 N건
- 발송 도중 모드: 장애 전 이번 시험분 정상 지급 ≥ 1, 장애 확인 뒤 추가 접수 ≥ 1 (DB 저장 건수 차이: 두 컴퓨터 시계를 비교하지 않음).
  장애 먼저 모드: 장애 전 이번 시험분 지급 0, 장애 확인 뒤 저장 = N
- 장애가 실제로 일어남: 장애 확인 ~ 복구 직전 사이 지급 완료 수가 그대로, 대기열 = 아직 지급 안 된 이번 시험분 전부, 재시도 지표(Prometheus) 증가
  - net-cut 은 item-server 가 살아 있어야 함(Ready ≥ 1), item-stop 은 Ready 0
  - 재시도 증가만으로는 판정하지 않는다 (장애가 없어도 재시도가 생길 수 있음)
- 복구 후 전부 지급(대기 0), 대조 Job: 단계별 건수 = N, 주문 ID별 누락·중복·필드·인벤토리 불일치 0

확인 상태: [검증·로컬] `tests/local/test_faultrun.py` R1~R13 (`tests/local/results/20261207-155935-faultrun`, R13 = ssh 연결만 끊겨도 원격 발송 정리): 발송 도중 item-stop, 장애 먼저 net-cut(중계기로 흉내) 통과,
장애 명령이 아무것도 하지 않는 판은 bulk·s1 판정이 실패, 관찰값을 하나씩 나쁘게 바꾼 24가지가 모두 해당 확인에서 실패,
발송 시간 초과·Ctrl-C 때 발송 중지 확인 후 복구, 준비가 늦어도 장애 전 정상 지급을 본 뒤에만 장애. 원격 발송 끄기(pkill)는 [작성]만.

[검증·클라우드] 12/7 bulk item (`tests/cloud/results/bi-1207-143336`, `evidence/12-07_S1준비_배포_장애중대량발송.txt`): 300건·초당 10건 발송 도중 item-stop →
시험 전체 접수 300 중 장애 뒤 저장 194건, 장애 전 정상 지급 84건, 장애 약 72.7초 동안 지급 완료 986 그대로, 복구 직전 대기 216 = 미지급분, 재시도 0 → 255,
Ready 확인 후 약 4.2초에 전체 지급 완료 관찰(조회 간격 2초, 장애 전체 복구 시간과는 다른 값), 대조 300/300 불일치 0. 단일 실행·소량(전달 신뢰성 시험, 부하 시험 아님).

[검증·클라우드] 12/7 S1 시연 (`tests/cloud/results/s1-1207-161726`, `evidence/12-07_S1_지급서버장애_시연.txt`, 캡처 4장): item-stop 중 상점에서 처음 쓰는 사용자로 3건 구매 →
3건 모두 2xx 접수·pending, 상점은 가방 조회 실패에도 주문 상태를 계속 표시, 장애 동안 지급 0, 대기 3 = 구매 3, 재시도 362 → 384 → item-start →
3건 지급(주문별 접수→지급 82.2·108.2·155.6초, DB 시각), 대조 3/3·가방 수량 일치. Ready 확인 뒤 마지막 지급까지 약 29.8초는 PC·DB 시계 차가 섞인 값이고,
백오프 대기·먼저 Ready 된 Pod 는 로그로 확인하지 않은 가능한 원인. Grafana 는 대기 건수 규칙(상태별 최댓값을 더함)이 잠깐 4로 과대 표시,
p95 는 이전 값 유지·표본 3건 보간, 수집 대상 칸은 사라진 대상을 분모에서 빼서 장애를 못 보여 줌 → 아래 "모니터링 표시 보완"

[검증·클라우드] 12/7 원격 발송 중지 (`tests/cloud/results/bi-1207-160653`): 일부러 낸 발송 시간 초과 → k6 VM 의 이번 발송 중지 확인 → 자동 item-start, 이후 새 접수 0.
ssh 가 살아 있는 경우만 확인(ssh 만 끊긴 경우는 [검증·로컬] R13).

[검증·클라우드] 12/7 통신 차단 중 대량 발송 300건 (`tests/cloud/results/bn-1207-234332`, `evidence/12-07_통신차단_net-cut.txt`):
장애 먼저 순서(조용한 시간 10초 → net-cut → 초당 10건 발송). 차단 약 62.8초 동안 item-server Ready 2 인데 지급 완료 수 그대로, 대기 300 = 미지급분,
재시도 384 → 517. 복구 확인 뒤 첫 조회(약 2.1초)에서 300건 모두 지급, 대조 300/300·누락·중복 0. 이벤트별 최대 시도 3번: 재시도 간격이 아직 짧았을 가능성(원인은 로그로 미검증).
발송 도중 차단(keep-alive 가설)은 아직.

범위 경계: 지급 서버 중단과 통신 차단은 S1 안의 서로 다른 실험이다(시나리오 2개로 세지 않음). 300건 장애 시험은 전달 신뢰성 검증이고 성능 목표는 부하 시험(S2)에서 따로 잰다.
상점 발송 기록은 메모리에 있어 시연 직후 내보내 보관한다(진행기가 결과 폴더에 저장). 상점 재시작을 견딘다고 주장하지 않는다.

모니터링 표시 보완 (12/7 저녁) [작성] S1 시연에서 찾은 문제 3가지를 고친다 (`k8s/monitoring/`):
- 지급 대기 건수: status-api Pod 별로 먼저 더한 뒤 그중 큰 값 (`lk:queue_waiting_total`). 상태별 선은 쌓지 않고 전체 선과 따로 그린다
- 지급 지연 p95: 최근 5분 완료 20건 이상일 때만 값을 내고(표시 기준일 뿐 정확성 보장이 아님, S2 에서 DB 기준 분포와 비교), 칸은 지금 값만 보여 준다(마지막 값 유지 안 함). 표본이 적으면 "표본 부족"
- "수집 대상 정상" → "발견된 대상 수집 성공"으로 이름을 바꾸고, 장애 판단용으로 "item-server 응답 Pod (기대 2)" 칸 추가 (`lk:item_server_up_pods`, 대상이 없으면 0)
- Prometheus 는 규칙 파일을 다시 읽지 않으므로 설정 해시를 Pod 주석에 넣어, 바뀌면 Pod 가 새로 뜬다 (emptyDir 라 그때까지의 시계열은 사라짐)
- `deploy.sh plan` 이 모니터링 매니페스트·대시보드 ConfigMap 도 비교하고, `deploy.sh monitoring` 은 끝에 기록 규칙이 모두 평가되고 오류가 없는지,
  저장소의 규칙 이름과 같은지 확인한다(`deploy.sh rules` 로 따로도 실행)
- 확인: [검증·로컬] deploy.sh 가짜 ssh·kubectl 시험 K5~K14 와 고장 낸 판 6개, 대시보드 정적 검사 고장 낸 판 2개.
  규칙 단위 시험(`tests/ci/prom_rules_test.yml`, 예전 규칙이면 실패하도록 만든 값)은 CI 에서 promtool 로 실행
- [검증·CI] main cf03ff4 통과, 고장 시험 4개(예전 대기 규칙·p95 표본 조건 제거·0 채움 제거·없는 규칙 이름) 모두 실패(실패 단계는 로그 미확인)
- [검증·클라우드] 12/7 적용: 규칙 9개 ok, 23:29 확인에서 대기 0·item-server 응답 Pod 2·p95 "표본 부족" (`evidence/12-07_모니터링_표시보완.txt`).
  적용 직후에는 수집 대상이 아직 0개였는데 성공으로 끝나서, 수집 대상(앱 5종 + 자신)이 모두 up 일 때까지 확인하도록 고침 [검증·로컬]

미확인 가설 (클라우드에서 확인할 것): Calico 는 정책을 바꿔도 이미 맺은 연결을 끊지 않을 수 있다. dispatcher 는 item-server 와
keep-alive 연결을 재사용하므로, 발송 도중 net-cut 을 넣으면 기존 연결로 지급이 계속될 수 있다. 그래서 net 시험은 기본으로
"조용한 시간 10초 → 차단 → 발송" 순서로 하고, 발송 도중 차단(`--fault-after 8`)은 이 가설을 확인하는 별도 시험으로 돌린다.

## 15. 12/10~12/12 변경 (v0.3)

- 조회 캐시 (S2): 계단 부하에서 병목이 status-api CPU(Pod 2개 × 0.5 코어)임을 확인한 뒤, Terraform `vms.tf` 에 `cache` VM 을 추가하고(e7a9119) status-api 에 cache-aside 를 넣었다. 캐시는 원본이 아니라서 1대·저장 안 함으로 두고, Redis 가 응답하지 않으면 DB 로 우회한다. 처음 코드는 오류 1번에 5초 쉬어 부하 중 캐시를 대부분 건너뛰었고(적중 49%), "연속 3회 오류일 때만 쉬기, 대기 0.2초"로 고쳤다(ad849b1). 결과·한계는 REPORT 7장. 1,000 RPS 목표는 미달(최대 767 RPS).
- lb 연결 한도: Redis 정지 시험의 재시작 순간 lb 가 500 을 냈다(`worker_connections are not enough`). 요청 1건 = 연결 2개라 1,000 RPS × 약 1초면 약 2,000개가 필요한데 Ubuntu 기본은 768 이었다. `setup-lb.sh` 가 4096·nofile 16384 로 바꾸고 실행 중 worker 한도까지 확인한다(04c5b3b).
- 재구축 (12/12): destroy → apply 에서 클러스터와 VM 을 동시에 만들면 클러스터 생성이 실패해, `vms.tf` 에 `depends_on`(클러스터 뒤 VM)을 넣었다. 새 클러스터는 컨트롤 노드에서 kubectl 을 바로 쓸 수 없어 README 에 준비 단계를 추가했다(edf9d9d). 최종 코드로 처음부터 다시 apply 하지는 않았다.
- 배포 흐름: CI(iac-check·image) → Terraform(클러스터 → VM) → 서버 설정 스크립트 → `deploy.sh` → Redis·ufw·lb → e2e 대조. 그림은 REPORT 2.3절.
