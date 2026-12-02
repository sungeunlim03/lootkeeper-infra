# LootKeeper (가칭) — 장애에 견디는 게임 아이템 지급 중계 서비스

> 인프라 설계 및 구축 2026-2 최종과제 · 개인 과제

결제는 됐는데 아이템 지급 서버가 멈췄을 때, 결제 이벤트를 안전하게 보관하고 복구 후 중복 없이 지급한다.

- 구성도: TODO
- 주요 수치: TODO (부하·페일오버·SLO·RPO/RTO)
- 실행 방법: TODO
- 공개 저장소: TODO (GitHub 주소)
- 시연 영상: TODO

## 폴더 구조
| 폴더 | 내용 |
|---|---|
| docs/ | REPORT.md, REPORT.pdf, 요구사항·설계 문서 |
| terraform/ | 인프라 코드, policy/ 정책 파일 |
| app/ | 수신 API, 전달 작업자, 아이템 지급 서버(모의), 상태 화면 |
| config/ | Helm values, 서버 설정 |
| tests/load/ | k6 부하 테스트, 모의 결제사 |
| scenarios/ | 시나리오별 기록 (S1, S2) |
| evidence/ | 캡처 (IP·키·계정 마스킹) |
| ai-log.md | AI 활용 기록 |
| THIRD_PARTY.md | 오픈소스 이름·버전·라이선스·출처 |
