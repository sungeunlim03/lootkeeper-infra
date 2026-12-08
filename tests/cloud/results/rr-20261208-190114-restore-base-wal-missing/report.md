# restore-base-wal-missing (20261208-190114)

대상 확인: GUARD_OK role=restore
고정 자료: 기준 백업 20261207-155304 (capture 기록 rr-20261208-184818-capture)
[OK] prepare: GUARD_OK role=restore
PREPARE_OK
[OK] P2a 전송 75.8초 (이 PC 시계)
[주입] INJECT base-wal-missing 기준 백업 안의 WAL 1개 삭제
[NG] P2b 검증 0.7초: SET_NG 해시가 다르거나 파일이 없음 (1587개 중)
[OK] P3 복원 4.9초 (이 PC 시계 ssh 전체), 복원 VM 안 시계: 준비 0.09초·복사 0.38초·복구 3.77초
[OK] P4 확인 3.9초: IN_RECOVERY=f, WRITE_OK=yes, STANDBY_SIGNAL=absent, PRIMARY_CONNINFO=empty, LISTEN=loopback-only, REACH_DB1=blocked
[OK] 표 내용 비교: 일치
      lootkeeper.events: db-1 1522 / db-1(뒤) 1522 / 복원본 1522
      gamedb.grants: db-1 1522 / db-1(뒤) 1522 / 복원본 1522
      gamedb.inventory: db-1 1069 / db-1(뒤) 1069 / 복원본 1069
[참고] 표식: db-1 마지막 번호 31, 복원본 30 → 잃은 표식 1건, db-1 시계 값 차이 1.055초 (표식 번호 차이와 db-1 시계 값 차이. 번호 차이는 '잃은 초'가 아니라 잃은 표식 수)
[참고] RTO-A(P2a+P2b+P3+P4, DB 복원 완료까지, 이 PC 시계 경과) = 85.2초, RTO-B(+P1 99초) = 184.2초
[OK] 고장 주입 시험(base-wal-missing): verify-set 이 NG 를 냄 → 도구가 고장을 잡음
      (고장 주입 결과이므로 위 복원 수치는 정상 결과가 아님)
