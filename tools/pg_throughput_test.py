"""How fast can prod Postgres read / write for the big is_deleted runs? NOTHING is changed: every write is ROLLED BACK.

1. Server: version, memory / parallel / WAL settings, connections now active, what else is running.
2. Tables: size, rows, indexes of every NSV DLM table (an index on upc / id decides scan vs lookup).
3. Read:  a sample scan (TABLESAMPLE) with 0 and with N parallel workers -> rows/s and MB/s.
          keyset paging by primary key (WHERE id > last ORDER BY id LIMIT batch) -> rows/s, the way a full
          'every row of the table' run walks the table without any temp list.
4. Write: UPDATE <table> SET is_deleted = is_deleted on real rows (same WAL + row versions as the real update),
          for every --batches x --workers combination, each in its own transaction, then ROLLBACK -> rows/s.
          Leaves dead row versions (sample rows x combinations) for autovacuum; data unchanged.

  python tools/pg_throughput_test.py                                   # master_cracking_child_10m, defaults
  python tools/pg_throughput_test.py --table master_pothole --rows 100000 --workers 1,2,4 --batches 5000,20000
"""

import argparse
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import boto3
import pandas as pd
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "push_silver"))
from dhms_push import config  # noqa: E402

BUCKET = "dhms-new-stgae"
OUT = "DHMS/NSV/push_reports/pg_throughput"
SETTINGS = ["server_version", "max_connections", "shared_buffers", "work_mem", "maintenance_work_mem",
            "effective_cache_size", "max_parallel_workers", "max_parallel_workers_per_gather", "max_worker_processes",
            "effective_io_concurrency", "random_page_cost", "synchronous_commit", "wal_buffers", "max_wal_size",
            "checkpoint_timeout", "autovacuum", "autovacuum_max_workers", "autovacuum_vacuum_cost_limit"]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--table", default="master_cracking_child_10m")
    ap.add_argument("--rows", type=int, default=50000, help="real rows per worker for every write test (rolled back)")
    ap.add_argument("--workers", default="1,2,4,8")
    ap.add_argument("--batches", default="5000,20000,50000")
    ap.add_argument("--sample-pct", type=float, default=1.0, help="TABLESAMPLE SYSTEM % for the read test")
    ap.add_argument("--db-name", default="dhms_production")
    a = ap.parse_args()
    pd.set_option("display.width", 250); pd.set_option("display.max_rows", 300); pd.set_option("display.max_colwidth", 120)
    dbs = config.load_db_settings(); sch = dbs.schema; t = a.table
    if dbs.name != a.db_name:
        sys.exit(f"STOP: .env points to {dbs.name}, expected {a.db_name}")
    engine = config.get_engine(dbs)
    workers = [int(x) for x in a.workers.split(",")]; batches = [int(x) for x in a.batches.split(",")]
    report = {}
    with engine.connect() as c:
        c.execute(text("SET statement_timeout = '3600s'")); c.execute(text("SET lock_timeout = '5s'"))
        # 1. server
        S = pd.read_sql(text("SELECT name, setting, unit FROM pg_settings WHERE name = ANY(:n)"), c, params={"n": SETTINGS})
        print("== server settings\n" + S.to_string(index=False))
        A = pd.read_sql(text("SELECT state, count(*) AS n, max(now() - query_start) AS longest FROM pg_stat_activity "
                             "WHERE datname = current_database() GROUP BY 1"), c)
        print("\n== connections now\n" + A.to_string(index=False))
        Q = pd.read_sql(text("SELECT pid, now() - query_start AS running, left(query, 110) AS query FROM pg_stat_activity "
                             "WHERE datname = current_database() AND state = 'active' AND pid <> pg_backend_pid() ORDER BY 2 DESC"), c)
        print("\n== other active queries (they share the disk with this test)\n" + (Q.to_string(index=False) if len(Q) else "none"))
        # 2. tables
        T = pd.read_sql(text("SELECT c.relname AS table, pg_size_pretty(pg_total_relation_size(c.oid)) AS total_size, "
                             "pg_size_pretty(pg_relation_size(c.oid)) AS heap, c.reltuples::bigint AS est_rows, "
                             "s.n_dead_tup AS dead_rows, s.last_autovacuum::date AS last_autovac "
                             "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                             "LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid "
                             "WHERE n.nspname = :s AND c.relkind = 'r' AND c.relname ~ '^(master_(roughness|rutting|cracking|ravelling|pothole)|geometry_)' "
                             "ORDER BY pg_total_relation_size(c.oid) DESC"), c, params={"s": sch})
        print("\n== tables\n" + T.to_string(index=False))
        I = pd.read_sql(text("SELECT tablename AS table, indexname, indexdef FROM pg_indexes WHERE schemaname = :s AND tablename = :t"),
                        c, params={"s": sch, "t": t})
        print(f"\n== indexes of {t}\n" + I[["indexname", "indexdef"]].to_string(index=False))
        report["tables"] = T
        # 3. read
        rd = []
        for par in (0, max(workers)):
            c.execute(text(f"SET max_parallel_workers_per_gather = {par}"))
            t0 = time.time()
            n = c.execute(text(f"SELECT count(*) FROM {sch}.\"{t}\" TABLESAMPLE SYSTEM ({a.sample_pct}) "
                               f"WHERE id::text LIKE 'N%' AND NOT coalesce(is_deleted, false)")).scalar()
            sec = time.time() - t0
            heap = c.execute(text(f"SELECT pg_relation_size('{sch}.\"{t}\"')")).scalar() * a.sample_pct / 100
            rd.append({"test": f"sample scan {a.sample_pct}% parallel={par}", "rows": n, "seconds": round(sec, 2),
                       "rows_per_s": int(n / max(sec, 1e-3)), "MB_per_s": round(heap / 1e6 / max(sec, 1e-3), 1)})
        c.execute(text("RESET max_parallel_workers_per_gather"))
        for b in batches:                                   # keyset paging over the primary key
            t0 = time.time(); last = ""; n = 0
            for _ in range(3):
                ids = c.execute(text(f"SELECT id::text FROM {sch}.\"{t}\" WHERE id::text > :l ORDER BY id LIMIT :b"),
                                {"l": last, "b": b}).scalars().all()
                if not ids:
                    break
                n += len(ids); last = ids[-1]
            sec = time.time() - t0
            rd.append({"test": f"keyset page by id, batch {b:,} (3 pages)", "rows": n, "seconds": round(sec, 2),
                       "rows_per_s": int(n / max(sec, 1e-3)), "MB_per_s": None})
        R = pd.DataFrame(rd); print("\n== read\n" + R.to_string(index=False)); report["read"] = R
        # sample of real active rows, spread over the table, for the write test
        need = a.rows * max(workers)
        pct = min(100.0, max(0.05, 100.0 * need * 3 / max(int(T.loc[T.table == t, "est_rows"].iloc[0]), 1)))
        ids = c.execute(text(f"SELECT id::text FROM {sch}.\"{t}\" TABLESAMPLE SYSTEM ({pct}) "
                             f"WHERE NOT coalesce(is_deleted, false) LIMIT :n"), {"n": need}).scalars().all()
        c.rollback()
    if len(ids) < need:
        print(f"\nonly {len(ids):,} sample rows (wanted {need:,}) - write tests use what there is")
    # 4. write (rolled back)
    lock = threading.Lock()

    def one(part, batch):
        done = 0
        with engine.connect() as c:
            c.execute(text("SET lock_timeout = '5s'")); c.execute(text("SET statement_timeout = '3600s'"))
            for i in range(0, len(part), batch):
                chunk = part[i:i + batch]
                done += c.execute(text(f"UPDATE {sch}.\"{t}\" SET is_deleted = is_deleted WHERE id = ANY(CAST(:ids AS text[]))"),
                                  {"ids": chunk}).rowcount
            c.rollback()                                    # NOTHING kept
        return done

    wr = []
    for w in workers:
        per = min(a.rows, len(ids) // w)
        if per == 0:
            continue
        parts = [ids[i * per:(i + 1) * per] for i in range(w)]
        for b in batches:
            t0 = time.time()
            with ThreadPoolExecutor(max_workers=w) as ex:
                n = sum(ex.map(lambda p: one(p, b), parts))
            sec = time.time() - t0
            wr.append({"workers": w, "batch": b, "rows": n, "seconds": round(sec, 1), "rows_per_s": int(n / max(sec, 1e-3))})
            with lock:
                print(f"   write workers {w} batch {b:>7,}: {n:>9,} rows in {sec:6.1f}s = {int(n / max(sec, 1e-3)):>8,} rows/s (rolled back)", flush=True)
    W = pd.DataFrame(wr); report["write"] = W
    if len(W):
        best = W.sort_values("rows_per_s", ascending=False).iloc[0]
        print("\n== write (all rolled back)\n" + W.to_string(index=False))
        print(f"\nBEST: {int(best.workers)} workers x batch {int(best.batch):,} = {int(best.rows_per_s):,} rows/s "
              f"-> 10 M rows ~ {10_000_000 / max(best.rows_per_s, 1) / 60:.0f} min, 50 M ~ {50_000_000 / max(best.rows_per_s, 1) / 60:.0f} min")
    stamp = time.strftime("%Y%m%d_%H%M%S"); s3 = boto3.client("s3")
    for k, d in report.items():
        s3.put_object(Bucket=BUCKET, Key=f"{OUT}/{stamp}_{t}_{k}.csv", Body=d.to_csv(index=False).encode())
    print(f"files: s3://{BUCKET}/{OUT}/{stamp}_{t}_*.csv")


if __name__ == "__main__":
    main()
