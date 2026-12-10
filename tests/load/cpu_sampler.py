"""CPU 사용률 샘플러 (부하 시험 중 VM 에서 실행, python3 표준 라이브러리만).

  python3 cpu_sampler.py --run <RUN_ID> --seconds <최대 실행 초> --out <파일> [--pg]

1초마다 /proc/stat 의 cpu 합계 줄 차이로 사용률을 계산해 한 줄씩 쓴다 (vmstat 대신: steal 까지 같은 형식으로 남기려고).
  epoch(이 VM 시계)  busy%  user%  system%  iowait%  steal%  [pg 열]
--pg : DB VM 에서만. 5초마다 lootkeeper DB 의 누적 트랜잭션 수·읽은 행 수·접속 수를 함께 기록 (sudo -u postgres psql, 읽기만)
--run 은 끝낼 때 이 실행의 샘플러만 골라 끄기 위한 표시다 (pkill -f 'cpu_sampler[.]py --run <RUN_ID>').
--seconds 가 지나면 스스로 끝난다 (진행기가 비정상 종료해도 VM 에 계속 남지 않게).
시각은 이 VM 시계다. 다른 기기 시각과 직접 비교하지 않는다.
"""
import argparse
import subprocess
import time

PG_SQL = ("SELECT xact_commit + xact_rollback, tup_fetched, numbackends "
          "FROM pg_stat_database WHERE datname = 'lootkeeper'")


def read_cpu():
    with open("/proc/stat", encoding="ascii") as f:
        parts = f.readline().split()
    # cpu user nice system idle iowait irq softirq steal guest guest_nice
    v = [int(x) for x in parts[1:9]]
    return v


def usage(a, b):
    d = [y - x for x, y in zip(a, b)]
    total = sum(d)
    if total <= 0:
        return None
    user, nice, system, idle, iowait, irq, softirq, steal = d
    pct = lambda x: round(100.0 * x / total, 1)  # noqa: E731
    busy = total - idle - iowait
    return pct(busy), pct(user + nice), pct(system + irq + softirq), pct(iowait), pct(steal)


def pg_sample():
    r = subprocess.run(["sudo", "-n", "-u", "postgres", "psql", "-X", "-Atq", "-F", " ", "-d", "lootkeeper", "-c", PG_SQL],
                       capture_output=True, text=True, timeout=4)
    if r.returncode != 0:
        return "pg_error"
    return r.stdout.strip() or "pg_empty"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", required=True)
    ap.add_argument("--seconds", type=float, required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--pg", action="store_true")
    a = ap.parse_args()
    end = time.time() + a.seconds
    prev = read_cpu()
    next_pg = 0.0
    with open(a.out, "w", encoding="utf-8", buffering=1) as f:
        f.write("epoch\tbusy\tuser\tsystem\tiowait\tsteal\tpg\n")
        while time.time() < end:
            time.sleep(1.0)
            cur = read_cpu()
            now = time.time()
            u = usage(prev, cur)
            prev = cur
            if u is None:
                continue
            pg = ""
            if a.pg and now >= next_pg:
                pg = pg_sample()
                next_pg = now + 5.0
            f.write(f"{now:.3f}\t" + "\t".join(str(x) for x in u) + f"\t{pg}\n")


if __name__ == "__main__":
    main()
