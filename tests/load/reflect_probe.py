"""사용자 관점 상태 반영 지연 측정 (status-api Pod 안에서 실행, python 표준 라이브러리만)

  kubectl -n lootkeeper exec -i deploy/status-api -- python - <간격초> <최대초>   (표준 입력: IDS = [...] 줄 + 이 파일)

같은 프로세스가 결제 ID 마다 두 경로를 번갈아 조회한다.
  - 캐시 경로: GET http://127.0.0.1:8080/status/<id>              (사용자가 보는 것과 같은 Redis 캐시를 거침)
  - 우회 경로: 같은 요청 + X-LK-Cache-Bypass: 1 (이 Pod 안에서만 허용, DB 를 바로 읽음)
각 경로에서 '지급 완료'를 처음 본 시각을 이 Pod 의 시계로 기록하고, 차이(캐시 − 우회)를 낸다.
  → 같은 시계·같은 프로세스라 기기 간 시계 차이가 섞이지 않는다. 해상도는 한 바퀴 시간(간격 + 조회 시간)
  → 순서에 따른 치우침을 줄이려고 바퀴마다 어느 경로를 먼저 볼지 바꾼다
결과: 마지막 줄에 JSON 한 줄 (n, done, rows[id, t_bypass, t_cache, delay], 바퀴 수, 가장 긴 바퀴 시간)
"""
import json
import sys
import time
import urllib.request

BASE = "http://127.0.0.1:8080/status/"


def delivered(event_id, bypass, base=BASE):
    req = urllib.request.Request(base + event_id, headers={"X-LK-Cache-Bypass": "1"} if bypass else {})
    try:
        with urllib.request.urlopen(req, timeout=3) as r:
            return json.loads(r.read()).get("status") == "delivered"
    except Exception:
        return False


def main(ids):
    interval = float(sys.argv[1]) if len(sys.argv) > 1 else 0.5
    limit = float(sys.argv[2]) if len(sys.argv) > 2 else 900.0
    base = sys.argv[3] if len(sys.argv) > 3 else BASE      # 로컬 시험용 (Pod 안에서는 기본값)
    first = {i: {"bypass": None, "cache": None} for i in ids}
    t_end = time.time() + limit
    rounds, longest = 0, 0.0
    while time.time() < t_end and any(v["bypass"] is None or v["cache"] is None for v in first.values()):
        t0 = time.time()
        order = ("bypass", "cache") if rounds % 2 == 0 else ("cache", "bypass")
        for i, v in first.items():
            for path in order:
                if v[path] is None and delivered(i, path == "bypass", base):
                    v[path] = time.time()
        rounds += 1
        took = time.time() - t0
        longest = max(longest, took)
        if took < interval:
            time.sleep(interval - took)
    rows = []
    for i, v in first.items():
        d = v["cache"] - v["bypass"] if v["cache"] and v["bypass"] else None
        rows.append({"id": i, "t_bypass": v["bypass"], "t_cache": v["cache"], "delay": d})
    done = sum(1 for r in rows if r["delay"] is not None)
    print(json.dumps({"n": len(ids), "done": done, "rows": rows, "rounds": rounds, "interval": interval,
                      "longest_round_s": round(longest, 3)}))


if __name__ == "__main__":
    main(globals().get("IDS") or [])
