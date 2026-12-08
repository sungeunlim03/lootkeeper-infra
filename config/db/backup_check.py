#!/usr/bin/env python3
"""기준 백업과 WAL 보관 폴더가 끊김 없이 이어지는지 확인한다 (읽기 전용, 표준 라이브러리만).

사용: python3 backup_check.py <기준 백업 폴더> <WAL 보관 폴더>

판정 (하나라도 아니면 종료 코드 1)
  1. 기준 백업의 backup_manifest 를 읽고 WAL-Ranges 를 얻을 수 있음
  2. 보관 폴더에 같은 타임라인의 WAL 세그먼트가 있음
  3. 보관 WAL 의 첫 세그먼트 <= 기준 백업이 끝난 세그먼트 (백업이 끝나기 전부터 받고 있었음)
  4. 첫~마지막 세그먼트 번호가 빠짐없이 이어짐
  5. 마지막 세그먼트 >= 기준 백업이 끝난 세그먼트
  6. .partial 파일은 마지막 세그먼트 하나뿐
참고 출력: 기준 백업이 끝난 세그먼트가 완성(.partial 아님)인지.
.partial 을 복구에 쓸 수 있는지(이름만 바꾸면 되는지)는 이 도구가 판정하지 않는다 (복원 시험에서 확인).
"""
import json
import os
import re
import sys

SEG = 16 * 1024 * 1024
PER_ID = 0x100000000 // SEG
NAME = re.compile(r"^([0-9A-F]{8})([0-9A-F]{8})([0-9A-F]{8})(\.partial)?$")


def lsn(text):
    hi, lo = text.split("/")
    return (int(hi, 16) << 32) | int(lo, 16)


def seg_name(tli, no):
    return "%08X%08X%08X" % (tli, no // PER_ID, no % PER_ID)


def main(argv):
    if len(argv) != 3:
        print("사용: backup_check.py <기준 백업 폴더> <WAL 보관 폴더>")
        return 2
    base, wal = argv[1], argv[2]
    ok = True

    try:
        with open(os.path.join(base, "backup_manifest")) as fh:
            manifest = json.load(fh)
        rng = manifest["WAL-Ranges"][-1]
        tli = int(rng["Timeline"])
        start_no = lsn(rng["Start-LSN"]) // SEG
        end_no = lsn(rng["End-LSN"]) // SEG
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        print("[NG] 기준 백업 manifest 를 읽지 못함: %s" % exc.__class__.__name__)
        return 1
    print("기준 백업: 타임라인 %d, 필요한 WAL %s ~ %s" % (tli, seg_name(tli, start_no), seg_name(tli, end_no)))

    try:
        names = sorted(os.listdir(wal))
    except OSError as exc:
        print("[NG] WAL 보관 폴더를 읽지 못함: %s" % exc.__class__.__name__)
        return 1

    segs = {}
    partial = []
    other = 0
    for fn in names:
        m = NAME.match(fn)
        if not m or int(m.group(1), 16) != tli:
            other += 1
            continue
        no = int(m.group(2), 16) * PER_ID + int(m.group(3), 16)
        segs[no] = fn
        if m.group(4):
            partial.append(no)
    print("보관 WAL: 세그먼트 %d개 (.partial %d개), 무시한 다른 파일 %d개" % (len(segs), len(partial), other))

    if not segs:
        print("[NG] 같은 타임라인의 WAL 세그먼트가 없음")
        return 1

    first, last = min(segs), max(segs)
    print("보관 범위: %s ~ %s" % (segs[first], segs[last]))

    if first <= end_no:
        print("[OK] 보관 WAL 이 기준 백업이 끝나기 전부터 시작함")
    else:
        print("[NG] 보관 WAL 이 기준 백업 끝보다 늦게 시작함 (사이가 비어 있음)")
        ok = False

    missing = [n for n in range(first, last + 1) if n not in segs]
    if not missing:
        print("[OK] 첫~마지막 세그먼트가 빠짐없이 이어짐")
    else:
        print("[NG] 빠진 세그먼트 %d개: %s" % (len(missing), ", ".join(seg_name(tli, n) for n in missing[:5])))
        ok = False

    if last >= end_no:
        print("[OK] 마지막 세그먼트가 기준 백업이 끝난 세그먼트 이후까지 있음")
    else:
        print("[NG] 마지막 세그먼트가 기준 백업 끝보다 앞섬")
        ok = False

    if all(n == last for n in partial):
        print("[OK] .partial 은 마지막 세그먼트뿐" if partial else "[OK] .partial 없음")
    else:
        print("[NG] 마지막이 아닌 세그먼트에 .partial 이 있음")
        ok = False

    end_name = segs.get(end_no)
    if end_name is None:
        print("참고: 기준 백업이 끝난 세그먼트 파일이 보관 폴더에 없음")
    elif end_name.endswith(".partial"):
        print("참고: 기준 백업이 끝난 세그먼트는 아직 .partial (WAL 전환 전)")
    else:
        print("참고: 기준 백업이 끝난 세그먼트는 완성 파일")

    print("결과: %s" % ("통과" if ok else "실패"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
