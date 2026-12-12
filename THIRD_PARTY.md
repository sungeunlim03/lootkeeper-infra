# 사용한 오픈소스와 출처

이 저장소의 코드·문서는 이 과제를 위해 작성했다. AI 활용 내용은 `ai-log.md` 에, 함께 사용한 외부 소프트웨어와 참고 자료는 아래에 적었다.
라이선스는 각 프로젝트 저장소·패키지 저장소(PyPI 등)의 표기를 기준으로 적었다(2026-12-12 정리).
"배포"는 이 프로젝트가 그 소프트웨어를 다른 사람에게 전달하는지(공개 이미지에 포함 등)를 뜻한다.

## 1. 앱 이미지에 들어가는 것 (`app/Dockerfile`, `app/requirements.txt`): 공개 GHCR 이미지로 배포됨

| 이름 | 버전 | 라이선스 | 출처 | 용도 |
|---|---|---|---|---|
| Python (공식 이미지 `python:3.13-slim`, Debian 기반) | 3.13 | PSF-2.0 (이미지 안 Debian 패키지는 각자 라이선스) | https://hub.docker.com/_/python | 앱 실행 환경 |
| FastAPI | 0.165.0 | MIT | https://github.com/fastapi/fastapi | 웹 API |
| Uvicorn | 0.54.0 | BSD-3-Clause | https://github.com/encode/uvicorn | ASGI 서버 |
| psycopg (binary) | 3.3.9 | LGPL-3.0 | https://github.com/psycopg/psycopg | PostgreSQL 접속 |
| psycopg-pool | 3.3.3 | LGPL-3.0 | https://github.com/psycopg/psycopg | DB 연결 풀 |
| HTTPX | 0.29.0 | BSD-3-Clause | https://github.com/encode/httpx | 지급 요청·웹훅 발송 |
| prometheus-client | 0.26.0 | Apache-2.0 | https://github.com/prometheus/client_python | 앱 지표 |
| redis-py | 8.2.0 | MIT | https://github.com/redis/redis-py | 조회 캐시 접속 |

psycopg·psycopg-pool(LGPL-3.0)은 수정하지 않고 PyPI 패키지를 그대로 설치해 별도 라이브러리로 쓴다. 이미지 안에서 교체할 수 있고 원본 소스는 위 출처에 있다.

## 2. 서버·클러스터에서 실행만 하는 것 (수정·재배포하지 않음)

| 이름 | 버전 | 라이선스 | 출처 | 용도 |
|---|---|---|---|---|
| PostgreSQL (Ubuntu 패키지) | 16.15 (12/3 확인) | PostgreSQL License | https://www.postgresql.org | 이벤트·지급 저장, 동기 복제 |
| Redis (Ubuntu 패키지) | 7.0.15 | BSD-3-Clause | https://github.com/redis/redis | 상태 조회 캐시 (cache VM) |
| Nginx (Ubuntu 패키지) | 1.24.0 | BSD-2-Clause | https://nginx.org | lb (TLS·분산) |
| ufw (Ubuntu 패키지) | Ubuntu 24.04 기본 | GPL-3.0 | https://launchpad.net/ufw | 호스트 방화벽 |
| Prometheus (`prom/prometheus`, digest 고정) | v3.15.1 | Apache-2.0 | https://github.com/prometheus/prometheus | 지표 수집·기록 규칙 |
| Grafana (`grafana/grafana`, digest 고정) | 13.3.2 | AGPL-3.0 | https://github.com/grafana/grafana | 운영 대시보드 |
| Kubernetes·Calico·containerd | Solid Cloud CKS 제공 (kubectl v1.32.5, containerd 1.7.18) | Apache-2.0 | https://kubernetes.io , https://github.com/projectcalico/calico | 클러스터 (학교 클라우드가 제공) |

Grafana(AGPL-3.0)는 공식 이미지를 수정 없이 실행하고 대시보드 설정(JSON)만 넣었다.

## 3. 구축·시험·검사 도구 (배포물에 포함하지 않음)

| 이름 | 버전 | 라이선스 | 출처 | 용도 |
|---|---|---|---|---|
| Terraform | 1.17.3 | BUSL-1.1 | https://github.com/hashicorp/terraform | 인프라 생성 |
| Terraform CloudStack provider | 0.5.0 (`~> 0.5.0`) | MPL-2.0 | https://github.com/cloudstack/terraform-provider-cloudstack | Solid Cloud 자원 |
| k6 (Grafana 공식 apt 저장소) | v2.4.0 | AGPL-3.0 | https://github.com/grafana/k6 | 부하 시험·모의 결제사 (k6 VM 에서만 실행, 수정·재배포 안 함) |
| TFLint | v0.66.0 | MPL-2.0 + BUSL-1.1 (내장 Terraform 코드) | https://github.com/terraform-linters/tflint | CI 정적 분석 |
| Trivy | 0.77.0 | Apache-2.0 | https://github.com/aquasecurity/trivy | CI 정적 분석 (config) |
| PyYAML | 6.0.3 (CI 에서 없으면 설치) | MIT | https://github.com/yaml/pyyaml | CI 의 image 고정·모니터링 검사 스크립트 |
| promtool (Prometheus 이미지 안) | v3.15.1 (승인 목록의 digest 고정 이미지로 실행) | Apache-2.0 | https://github.com/prometheus/prometheus | 기록 규칙 단위 시험 |
| actions/checkout | v7.0.1 (iac-check, SHA 고정) · v5 (image) | MIT | https://github.com/actions/checkout | CI |
| hashicorp/setup-terraform | v4.0.1 (SHA 고정) | MPL-2.0 | https://github.com/hashicorp/setup-terraform | CI |
| gitleaks | 검사에 쓴 판을 `evidence/` 기록에 적음 | MIT | https://github.com/gitleaks/gitleaks | 시크릿 검사 (제출 전) |
| mermaid-cli | 11.17.1 | MIT | https://github.com/mermaid-js/mermaid-cli | 보고서 그림 (`docs/img/*.mmd` → PNG) |
| pandoc | 3.1.3 | GPL-2.0-or-later | https://github.com/jgm/pandoc | REPORT.md → HTML (PDF 변환용) |
| Chrome for Testing (헤드리스) | 158 | BSD-3-Clause 등 (Chromium) | https://googlechromelabs.github.io/chrome-for-testing/ | HTML → REPORT.pdf, mermaid 그림 렌더링 |
| Noto Sans CJK KR | - | OFL-1.1 | https://github.com/notofonts/noto-cjk | REPORT.pdf 글꼴 (PDF 에 포함) |

## 4. 참고·일부 바탕으로 쓴 자료

| 자료 | 라이선스 | 쓴 곳 |
|---|---|---|
| 수업 저장소 `github.com/dku-infra-course/lab1` (terraform/w11-k8s) | 표기 없음 → 출처만 밝힘 | `terraform/provider.tf` 의 provider 설정을 바탕으로 과제 구성에 맞게 수정 |
| k6 설치 문서 https://grafana.com/docs/k6/latest/set-up/install-k6/ | 문서 | `tests/load/setup-k6.sh` 설치 절차 |

시연 상점의 그림(아이콘)은 직접 그렸고, 외부 이미지·상표나 웹 글꼴 파일을 넣지 않았다.
