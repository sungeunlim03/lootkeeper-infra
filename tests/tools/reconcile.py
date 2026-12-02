"""대조: 결제사 발송 기록 ↔ 중계 DB(events) ↔ 지급 DB(grants, inventory).

건수만 비교하지 않고 결제 ID별 사용자·상품·수량이 일치하는지 본다.
사용 예:
  python reconcile.py --ledger ledger.jsonl --lk-dsn "..." --game-dsn "..."
"""
import argparse
import json
from collections import defaultdict

import psycopg


def load_ledger(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def reconcile(ledger, lk_dsn, game_dsn, inventory_baseline=None, check_inventory=True):
    """inventory_baseline: 실험 시작 전 인벤토리 {(user,item): qty}. 주면 증가분만 비교한다.
    check_inventory=False: 같은 사용자를 쓰는 다른 묶음과 섞여 있어 인벤토리 비교가 의미 없을 때 끈다."""
    ids = [r["event_id"] for r in ledger]
    with psycopg.connect(lk_dsn) as c:
        ev = {r[0]: r[1:] for r in c.execute(
            "SELECT event_id, user_id, item_id, qty, status, attempts FROM events WHERE event_id = ANY(%s)", (ids,))}
    with psycopg.connect(game_dsn) as c:
        gr = {r[0]: r[1:] for r in c.execute(
            "SELECT event_id, user_id, item_id, qty FROM grants WHERE event_id = ANY(%s)", (ids,))}
        inv = {(u, i): q for u, i, q in c.execute("SELECT user_id, item_id, qty FROM inventory")}

    acked = [r for r in ledger if r["acked"]]
    report = {
        "ledger_events": len(ledger),
        "acked_by_receiver": len(acked),
        "not_acked": len(ledger) - len(acked),
        "stored_events": len(ev),
        "acked_but_missing_in_events": [],
        "event_field_mismatch": [],
        "delivered": 0,
        "not_delivered": [],
        "granted": len(gr),
        "acked_but_not_granted": [],
        "grant_field_mismatch": [],
        "status_counts": defaultdict(int),
        "max_attempts": 0,
        "events_with_retries": 0,
    }
    expected_inv = defaultdict(int)
    for r in acked:
        eid = r["event_id"]
        want = (r["user_id"], r["item_id"], r["qty"])
        e = ev.get(eid)
        if e is None:
            report["acked_but_missing_in_events"].append(eid)
            continue
        if tuple(e[:3]) != want:
            report["event_field_mismatch"].append(eid)
        report["status_counts"][e[3]] += 1
        report["max_attempts"] = max(report["max_attempts"], e[4])
        report["events_with_retries"] += 1 if e[4] > 1 else 0
        if e[3] == "delivered":
            report["delivered"] += 1
        else:
            report["not_delivered"].append(eid)
        g = gr.get(eid)
        if g is None:
            report["acked_but_not_granted"].append(eid)
        else:
            if tuple(g) != want:
                report["grant_field_mismatch"].append(eid)
            expected_inv[(want[0], want[1])] += want[2]

    # 인벤토리 증가분 = 지급 기록 합계 (같은 이벤트가 두 번 반영됐다면 여기서 어긋난다)
    base = inventory_baseline or {}
    inv_mismatch = []
    for key, qty in (expected_inv.items() if check_inventory else []):
        if inv.get(key, 0) - base.get(key, 0) != qty:
            inv_mismatch.append({"key": list(key), "expected_increase": qty,
                                 "actual_increase": inv.get(key, 0) - base.get(key, 0)})
    report["inventory_mismatch"] = inv_mismatch
    report["status_counts"] = dict(report["status_counts"])
    report["ok"] = not (report["acked_but_missing_in_events"] or report["event_field_mismatch"]
                        or report["not_delivered"] or report["acked_but_not_granted"]
                        or report["grant_field_mismatch"] or inv_mismatch)
    return report


def snapshot_inventory(game_dsn):
    with psycopg.connect(game_dsn) as c:
        return {(u, i): q for u, i, q in c.execute("SELECT user_id, item_id, qty FROM inventory")}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ledger", required=True)
    ap.add_argument("--lk-dsn", required=True)
    ap.add_argument("--game-dsn", required=True)
    a = ap.parse_args()
    rep = reconcile(load_ledger(a.ledger), a.lk_dsn, a.game_dsn)
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    raise SystemExit(0 if rep["ok"] else 1)


if __name__ == "__main__":
    main()
