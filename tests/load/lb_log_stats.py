"""lb 접근 기록 집계 (부하 시험 뒤 lb VM 에서 실행, python3 표준 라이브러리만, 읽기만).

  sudo python3 lb_log_stats.py --windows '<JSON>' [--log 파일 ...]

windows: [{"name": "st0_100", "start": <lb 시계 epoch>, "end": <lb 시계 epoch>}, ...]
구간마다 GET /status/<id>(조회)와 POST /webhooks(접수)를 나눠
  건수, 응답 코드별 건수, rt(lb 가 요청을 받은 뒤 응답을 다 보낼 때까지) p50·p95·p99·최대,
  urt(lb → 워커 NodePort 응답 시간, 재시도면 마지막 값) p95, 다른 노드로 다시 보낸 건수, 노드별 비율
을 JSON 으로 표준 출력에 쓴다. 출력에는 IP 를 넣지 않는다 (노드는 n1, n2, n3 같은 순번으로만).
/status/summary 는 진행기 자신의 조회라 셈에서 뺀다. 기록 시각은 lb 시계, 해상도 1초(time_iso8601).
"""
import argparse
import json
import math
import re
from datetime import datetime

DEFAULT_LOGS = ["/var/log/nginx/lootkeeper.access.log.1", "/var/log/nginx/lootkeeper.access.log"]
LINE = re.compile(r'^\S+ \[(?P<t>[^\]]+)\] "(?P<m>[A-Z]+) (?P<p>\S+)[^"]*" (?P<s>\d{3}) rt=(?P<rt>[\d.]+) '
                  r'up=(?P<up>.*?) ust=(?P<ust>.*?) urt=(?P<urt>.*?) rid=')


def pct(vals, q):
    if not vals:
        return None
    s = sorted(vals)
    k = max(0, min(len(s) - 1, math.ceil(q * len(s)) - 1))  # 최근접 순위법 (올림)
    return s[k]


def last_num(field):
    """'0.003, 0.002' 처럼 재시도면 여러 값 → 마지막 값. '-' 는 없음"""
    parts = [p.strip() for p in re.split(r"[,:]", field) if p.strip()]
    for p in reversed(parts):
        try:
            return float(p)
        except ValueError:
            continue
    return None


def kind_of(m, p):
    if m == "GET" and p.startswith("/status/") and not p.startswith("/status/summary"):
        return "status"
    if m == "POST" and p == "/webhooks":
        return "webhook"
    return None


def collect(lines, windows):
    acc = {w["name"]: {"status": [], "webhook": []} for w in windows}
    nodes = {}
    for line in lines:
        mt = LINE.match(line)
        if not mt:
            continue
        k = kind_of(mt["m"], mt["p"])
        if k is None:
            continue
        try:
            t = datetime.fromisoformat(mt["t"]).timestamp()
        except ValueError:
            continue
        for w in windows:
            if w["start"] <= t < w["end"]:
                ups = [u.strip() for u in mt["up"].split(",") if u.strip() and u.strip() != "-"]
                last_up = ups[-1].split(" : ")[-1] if ups else None
                if last_up is not None and last_up not in nodes:
                    nodes[last_up] = f"n{len(nodes) + 1}"
                acc[w["name"]][k].append({
                    "s": int(mt["s"]), "rt": float(mt["rt"]), "urt": last_num(mt["urt"]),
                    "retried": len(ups) > 1 or " : " in mt["up"], "node": nodes.get(last_up)})
    out = {}
    for name, kinds in acc.items():
        out[name] = {}
        for k, rows in kinds.items():
            codes = {}
            share = {}
            for r in rows:
                codes[str(r["s"])] = codes.get(str(r["s"]), 0) + 1
                if r["node"]:
                    share[r["node"]] = share.get(r["node"], 0) + 1
            rts = [r["rt"] for r in rows]
            urts = [r["urt"] for r in rows if r["urt"] is not None]
            out[name][k] = {
                "count": len(rows), "codes": codes,
                "rt_p50": pct(rts, 0.50), "rt_p95": pct(rts, 0.95), "rt_p99": pct(rts, 0.99),
                "rt_max": max(rts) if rts else None, "urt_p95": pct(urts, 0.95),
                "retried": sum(1 for r in rows if r["retried"]), "nodes": share,
            }
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--windows", required=True)
    ap.add_argument("--log", nargs="*", default=DEFAULT_LOGS)
    a = ap.parse_args()
    windows = json.loads(a.windows)
    lines = []
    read = 0
    for path in a.log:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                lines.extend(f)
                read += 1
        except FileNotFoundError:
            continue
    if read == 0:
        raise SystemExit("접근 기록 파일을 하나도 읽지 못함")
    print(json.dumps({"windows": collect(lines, windows)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
