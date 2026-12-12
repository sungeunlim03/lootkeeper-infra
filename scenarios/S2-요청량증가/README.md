# S2: 장애 중 상태 조회 폭주

보고서: `docs/REPORT.md` 7장 (상황·목표, 분 단위 타임라인, 전후 수치, lb 연결 한도, 포스트모템)

조회 폭주 → 병목 확인(status-api CPU) → **Terraform 으로 `cache` VM 추가**(`terraform/vms.tf`, 커밋 e7a9119) → status-api 캐시 → 전후 비교.
중간에 찾은 lb 연결 한도(768 → 4096, 커밋 04c5b3b)도 포함한다. 1,000 RPS 목표는 미달(최대 767 RPS).

| 시험 | 결과 폴더 (`tests/load/results/`) |
|---|---|
| 캐시 전 계단 | `s2s-before-1210-103714` |
| 캐시 끔 / 켬(고치기 전) / 켬(고친 뒤 2회) | `s2s-after-off-1210-111954`, `s2s-after-on-1210-173445`, `s2s-after-on2-1210-234808`, `s2s-after-on2-1211-000703` |
| Redis 60초 정지 3회 | `s2s-redis-fault-1210-235543`, `s2s-redis-fault-1211-001434`, `s2s-redis-fault-lbfix-1211-010954` |
| 장애 중 조회 (캐시 끔 / 켬) | `s2o-after-off-1210-164018`, `s2o-after-on-1210-174203` |

요약본: `evidence/12-10_S2_부하_캐시_전후.txt`, Grafana 캡처 `evidence/12-1x_S2_c01~c18`
실행 도구: `tests/load/s2run.py steps|outage`, `tests/load/status_load.js`, `config/cache/setup-redis.sh`
