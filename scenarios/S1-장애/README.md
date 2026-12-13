# S1: 구성 요소 장애

보고서: `docs/REPORT.md` 6장 (상황·목표, 시험별 결과, 분 단위 타임라인, 개선 전후, 포스트모템)

서로 다른 날 따로 실행한 시험 5종이다. 상점 시연은 12/12 재구축 뒤 영상을 찍으며 한 번 더 실행했다(마지막 줄). 이 시험들에서 Terraform 변경은 없었다(대응은 쿠버네티스 조작과 DB 운영 절차).

| 시험 | 날짜 | 결과 폴더 | 요약본 |
|---|---|---|---|
| 장애 중 대량 발송 (item-server 중단) | 12/7 | `tests/cloud/results/bi-1207-143336/` | `evidence/12-07_S1준비_배포_장애중대량발송.txt` |
| 상점 시연 (item-server 중단 중 구매 3건) | 12/7 | `tests/cloud/results/s1-1207-161726/` | `evidence/12-07_S1_지급서버장애_시연.txt`, 캡처 `12-07_S1_*.png` |
| 통신 차단 (dispatcher → item-server) | 12/7 | `tests/cloud/results/bn-1207-234332/` | `evidence/12-07_통신차단_net-cut.txt` |
| 워커 1대 재부팅 | 12/8 | `tests/cloud/results/wn-1208-203630/` | `evidence/12-08_워커1대장애_재부팅.txt` |
| DB primary 장애 → 수동 전환 → 재합류 → 복귀 | 12/8 | `tests/cloud/results/df-1208-231306/`, `1208-233205/` | `evidence/12-08_DB전환_재합류_복귀.txt` |
| 상점 시연 다시 (재구축 뒤, 구매 3건, 판정 통과) | 12/12 | `tests/cloud/results/s1-1212-220847/` | 영상 `evidence/12-12_시연영상.mp4` |

실행 도구: `tests/cloud/faultrun.py bulk|s1|node|db`, `config/db/failover.sh`, `tests/demo/fault.sh`
백업 → 임시 VM 복원(RPO·RTO)은 S1 이 아닌 별도 검증이다: REPORT 5.4절, `evidence/12-08_백업복원_RPO_RTO.txt`
