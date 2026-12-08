# guard-test (20261208-200722)

(복원본 DB 가 그대로인지 보려면 restore 시험 뒤에 실행)
plan: (a) 임시 VM: guard 통과 확인, 역할 파일을 일부러 틀리게(임시 파일) 하면 guard·prepare·restore 가 거부(종료 코드 1·2)하고 기존 복원본이 그대로인지, 주소를 운영 VM 주소로 속이면 guard 가 거부하는지
      (b) db-1·db-2 에 읽기 전용 guard 단계만 실행해 거부(종료 코드 1)되는지 (restore 등 다른 단계는 운영 VM 에 보내지 않음)
[OK] 임시 VM, 정상 guard → 종료 코드 0 (기대 0): GUARD_OK role=restore
[OK] 임시 VM, 역할 파일 틀림, guard → 종료 코드 1 (기대 1/2): GUARD_NG 역할 파일이 restore 가 아님 (wrong)
[OK] 임시 VM, 역할 파일 틀림, prepare → 종료 코드 2 (기대 1/2): GUARD_NG 역할 파일이 restore 가 아님 (wrong)
[OK] 임시 VM, 역할 파일 틀림, restore → 종료 코드 2 (기대 1/2): GUARD_NG 역할 파일이 restore 가 아님 (wrong)
[OK] 임시 VM, 주소가 운영 VM 과 같다고 속임 → 종료 코드 1 (기대 1): GUARD_NG 이 VM 의 주소가 운영 VM 주소와 같음
[OK] 임시 VM, 운영 주소 목록이 비어 있음 → 종료 코드 1 (기대 1): GUARD_NG 운영 VM 주소 목록(LK_FORBID)이 비어 있음
[OK] 거부 뒤 복원본 DB 가 그대로 (접속·파일 수 1 23 → 1 23)
[OK] db-1, 읽기 전용 guard 만 → 종료 코드 1 (기대 1): GUARD_NG 역할 파일이 restore 가 아님 (db-1)
[OK] db-2, 읽기 전용 guard 만 → 종료 코드 1 (기대 1): GUARD_NG 역할 파일이 restore 가 아님 (db-2)
