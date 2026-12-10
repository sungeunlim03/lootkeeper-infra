"""사용자 관점 상태 반영 지연 측정 (status-api Pod 안에서 실행)

  kubectl -n lootkeeper exec -i deploy/status-api -- python - <간격초> <최대초>   (표준 입력: IDS = [...] 줄 + 이 파일)

같은 프로세스·같은 시계(이 Pod)로, 결제 ID 마다 두 가지를 번갈아 읽는다. 읽는 코드는 앱(status_api)의 것을 그대로 쓴다.
  - DB 경로: 앱의 DB 조회(_db_row) → 원본 상태
  - 사용자에게 보일 값: 앱의 캐시 조회(cache.get)가 적중하면 그 값, 아니면 DB 값 (앱의 /status/<id> 와 같은 규칙)
각각에서 '지급 완료'를 처음 본 시각의 차이(보일 값 − DB)가 '캐시 때문에 늦게 보인 시간'이다.

12/10 바꿈: 처음 판은 이 Pod 의 HTTP(127.0.0.1:8080)로 두 경로를 조회했는데, 부하 중에는 그 요청들이 앱 앞 대기열에서
  1초 가까이 기다려 한 바퀴가 15.9초까지 늘었다 (outage after-off: 해상도 15.9초 → 5초 TTL 을 잴 수 없음).
  그래서 HTTP 를 거치지 않고 앱 코드로 캐시·DB 를 직접 읽는다. 대신 lb·앱 대기열에서 기다리는 시간은 이 값에 들어가지 않는다
  (그 시간은 캐시와 상관없이 k6 응답 시간에 따로 나옴).
결과: 마지막 줄에 JSON 한 줄 (n, done, rows[id, t_db, t_visible, delay], 바퀴 수, 가장 긴 바퀴 시간, 캐시 결과별 건수)
"""
import json
import sys
import time


def main(ids):
    interval = float(sys.argv[1]) if len(sys.argv) > 1 else 0.5
    limit = float(sys.argv[2]) if len(sys.argv) > 2 else 900.0
    from lootkeeper import status_api as sa  # 앱과 같은 설정(환경 변수)·같은 코드

    first = {i: {"db": None, "visible": None} for i in ids}
    seen = {}
    t_end = time.time() + limit
    rounds, longest = 0, 0.0
    while time.time() < t_end and any(v["db"] is None or v["visible"] is None for v in first.values()):
        t0 = time.time()
        for i, v in first.items():
            if v["db"] is not None and v["visible"] is not None:
                continue
            try:
                row = sa._db_row(i)
                db_st = row[0] if row else None
            except Exception:
                db_st = None
            cached, res = sa.cache.get(i)
            seen[res] = seen.get(res, 0) + 1
            vis = cached["status"] if cached is not None else db_st
            now = time.time()
            if v["db"] is None and db_st == "delivered":
                v["db"] = now
            if v["visible"] is None and vis == "delivered":
                v["visible"] = now
        rounds += 1
        took = time.time() - t0
        longest = max(longest, took)
        if took < interval:
            time.sleep(interval - took)
    rows = []
    for i, v in first.items():
        d = v["visible"] - v["db"] if v["visible"] and v["db"] else None
        rows.append({"id": i, "t_db": v["db"], "t_visible": v["visible"], "delay": d})
    done = sum(1 for r in rows if r["delay"] is not None)
    print(json.dumps({"n": len(ids), "done": done, "rows": rows, "rounds": rounds, "interval": interval,
                      "longest_round_s": round(longest, 3), "cache_results": seen, "method": "in-process"}))


if __name__ == "__main__":
    main(globals().get("IDS") or [])
