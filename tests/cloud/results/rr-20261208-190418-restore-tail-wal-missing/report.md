# restore-tail-wal-missing (20261208-190418)

대상 확인: GUARD_OK role=restore
고정 자료: 기준 백업 20261207-155304 (capture 기록 rr-20261208-184818-capture)
[OK] prepare: GUARD_OK role=restore
PREPARE_OK
[OK] P2a 전송 65.2초 (이 PC 시계)
[주입] INJECT tail-wal-missing 기준 백업 이후의 보관 WAL 2개 삭제
[NG] P2b 검증 0.6초: SET_NG 해시가 다르거나 파일이 없음 (1587개 중)
[OK] P3 복원 4.8초 (이 PC 시계 ssh 전체), 복원 VM 안 시계: 준비 0.06초·복사 0.48초·복구 3.64초
[OK] P4 확인 3.9초: IN_RECOVERY=f, WRITE_OK=yes, STANDBY_SIGNAL=absent, PRIMARY_CONNINFO=empty, LISTEN=loopback-only, REACH_DB1=blocked
[OK] 표 내용 비교: 일치
      lootkeeper.events: db-1 1522 / db-1(뒤) 1522 / 복원본 1522
      gamedb.grants: db-1 1522 / db-1(뒤) 1522 / 복원본 1522
      gamedb.inventory: db-1 1069 / db-1(뒤) 1069 / 복원본 1069
[참고] 표식: db-1 마지막 번호 31, 복원본 없음 → 잃은 표식 None건, db-1 시계 값 차이 None초 (복원본에 표식 표가 없음)
[참고] RTO-A(P2a+P2b+P3+P4, DB 복원 완료까지, 이 PC 시계 경과) = 74.4초, RTO-B(+P1 99초) = 173.4초
[OK] 고장 주입 시험(tail-wal-missing): verify-set 이 NG 를 냄 → 도구가 고장을 잡음
      (고장 주입 결과이므로 위 복원 수치는 정상 결과가 아님)
