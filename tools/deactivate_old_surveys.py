"""Deactivate the OLD surveys (Status_List Is_Latest = No) in prod: is_deleted = true in every NSV DLM table
(geometry_* NOT touched - one GPS set is shared by all cycles), + their DHMS references / cases.

List: tools/old_surveys_list.csv (s_no, ro, upc_pushed, upc_final, phase, cycle, rows_pushed). A survey's rows =
id starting with <UPC>_P<p>[_]C<c> (any stretch) for upc_pushed AND upc_final (moved / re-keyed surveys sit under
the final UPC; the other prefix simply finds nothing).

Speed: one scan per table into a temp id list, tables in parallel (--workers), then UPDATE by primary key in
committed batches (--batch). Rows already is_deleted are skipped, so a re-run continues where it stopped.
No id backup: every row gets deleted_at = the run stamp (one value), undo is one UPDATE per table (printed at the end).

  python tools/deactivate_old_surveys.py                         # dry run: rows per table / survey, table sizes
  python tools/deactivate_old_surveys.py --apply --workers 4
  python tools/deactivate_old_surveys.py --apply --only-table master_pothole
"""

import argparse
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import boto3
import pandas as pd
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "push_silver"))
from dhms_push import config  # noqa: E402

BUCKET = "dhms-new-stgae"
OUT = "DHMS/NSV/push_reports/deactivate_old"
DLM_TABLE = re.compile(r"^master_(roughness|rutting|cracking|ravelling|pothole)\w*$")
TEXT = {"text", "character varying", "character"}
PRE = "regexp_replace(substring({c}::text from '^(.+?_P[0-9]_?C[0-9])(_|$)'), '_P([0-9])_?C([0-9])$', '_P\\1C\\2')"
LOCK = threading.Lock()


def us(u):
    return re.sub(r"[-/\s]+", "_", str(u).strip()).upper()


def log(msg):
    with LOCK:
        print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def scan(c, sch, t, likes, pres, tmp):
    c.execute(text(f"CREATE TEMP TABLE {tmp} AS SELECT t.id::text AS rid, {PRE.format(c='t.id')} AS pre "
                   f"FROM {sch}.\"{t}\" t WHERE t.id::text LIKE ANY({likes}) AND NOT coalesce(t.is_deleted, false)"))
    c.execute(text(f"DELETE FROM {tmp} WHERE NOT (pre = ANY(CAST(:p AS text[])))"), {"p": pres})
    c.execute(text(f"ALTER TABLE {tmp} ADD COLUMN seq bigserial"))
    c.execute(text(f"CREATE INDEX ON {tmp} (seq)")); c.execute(text(f"ANALYZE {tmp}"))


def work_table(engine, sch, t, cols, likes, pres, stamp, apply, batch):
    t0 = time.time()
    with engine.connect() as c:
        c.execute(text("SET statement_timeout = '7200s'"))
        scan(c, sch, t, likes, pres, "ox")
        per = pd.read_sql(text("SELECT pre, count(*) AS n FROM ox GROUP BY 1"), c)
        n_all = int(per.n.sum()) if len(per) else 0
        log(f"scan {t:<30} {n_all:>12,} rows of old surveys ({time.time() - t0:.0f}s)")
        done = 0
        if apply and n_all:
            c.execute(text("SET enable_seqscan = off")); c.execute(text("SET enable_hashjoin = off"))
            c.execute(text("SET enable_mergejoin = off"))
            c.commit()
            sets = "is_deleted = true" + (", deleted_at = CAST(:st AS timestamptz)" if "deleted_at" in cols else "")
            mx = c.execute(text("SELECT max(seq) FROM ox")).scalar()
            lo = 1
            while lo <= mx:
                hi = lo + batch - 1
                n = c.execute(text(f"UPDATE {sch}.\"{t}\" t SET {sets} FROM ox x WHERE x.seq BETWEEN :lo AND :hi "
                                   f"AND t.id::text = x.rid AND NOT coalesce(t.is_deleted, false)"),
                              {"lo": lo, "hi": hi, "st": stamp}).rowcount
                c.commit()
                done += n
                log(f"   {t:<30} {done:>12,} / {n_all:,} ({time.time() - t0:.0f}s)")
                lo = hi + 1
        c.rollback(); c.execute(text("DROP TABLE IF EXISTS ox")); c.execute(text("RESET ALL")); c.commit()
    per["table"] = t
    return t, n_all, done, per, time.time() - t0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", default=str(ROOT / "tools" / "old_surveys_list.csv"))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--batch", type=int, default=200000)
    ap.add_argument("--only-table", action="append", default=[])
    ap.add_argument("--skip-refs", action="store_true", help="do not touch udm_defect_reference / dlm_defect_case")
    ap.add_argument("--db-name", default="dhms_production")
    a = ap.parse_args()
    pd.set_option("display.width", 250); pd.set_option("display.max_rows", 500); pd.set_option("display.max_columns", 30)

    L = pd.read_csv(a.list, dtype=str).fillna("")
    pres = sorted({f"{us(u)}_P{r.phase}C{r.cycle}" for r in L.itertuples() for u in (r.upc_pushed, r.upc_final) if u})
    likes = "ARRAY[" + ", ".join(sorted({"'" + us(u).replace("_", "\\_") + "\\_P%'"
                                         for u in pd.concat([L.upc_pushed, L.upc_final]) if u})) + "]"
    dbs = config.load_db_settings(); sch = dbs.schema
    if dbs.name != a.db_name:
        sys.exit(f"STOP: .env points to {dbs.name}, expected {a.db_name}")
    stamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    tag = time.strftime("%Y%m%d_%H%M%S")
    engine = config.get_engine(dbs)
    with engine.connect() as c:
        cols = pd.read_sql(text("SELECT table_name, column_name, data_type FROM information_schema.columns WHERE table_schema = :s"),
                           c, params={"s": sch})
        T = {t: dict(zip(g.column_name, g.data_type)) for t, g in cols.groupby("table_name")}
        tables = sorted(t for t in T if DLM_TABLE.match(t) and T[t].get("id") in TEXT and "is_deleted" in T[t])
        if a.only_table:
            tables = [t for t in tables if t in a.only_table]
        size = pd.read_sql(text("SELECT relname AS table, pg_total_relation_size(c.oid) AS bytes, reltuples::bigint AS est_rows "
                                "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                                "WHERE n.nspname = :s AND relname = ANY(:t)"), c, params={"s": sch, "t": tables})
    print(f"{'APPLY' if a.apply else 'DRY RUN'} | DB {dbs.name} | old surveys {len(L)} ({len(pres)} id prefixes) | "
          f"tables {len(tables)} | workers {a.workers} | batch {a.batch:,} | deleted_at = {stamp}", flush=True)
    res, pers = [], []
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        fut = [ex.submit(work_table, engine, sch, t, T[t], likes, pres, stamp, a.apply, a.batch) for t in tables]
        for f in as_completed(fut):
            t, n_all, done, per, sec = f.result()
            res.append({"table": t, "old_rows": n_all, "deactivated": done, "seconds": round(sec)})
            pers.append(per)
    R = pd.DataFrame(res).merge(size, on="table", how="left")
    R["est_share"] = (R.old_rows / R.est_rows.clip(lower=1)).round(3)
    R["gb_rewritten"] = (R.bytes * R.est_share / 1e9).round(1)
    print("\n" + R.drop(columns=["bytes"]).sort_values("table").to_string(index=False))
    print(f"TOTAL old rows {int(R.old_rows.sum()):,} | deactivated {int(R.deactivated.sum()):,} | "
          f"~{R.gb_rewritten.sum():.1f} GB of rows rewritten (needs that much FREE storage until autovacuum reclaims it)")
    P = pd.concat(pers) if pers else pd.DataFrame(columns=["pre", "n", "table"])
    piv = P.pivot_table(index="pre", columns="table", values="n", aggfunc="sum", fill_value=0)
    s3 = boto3.client("s3")
    s3.put_object(Bucket=BUCKET, Key=f"{OUT}/{tag}_tables.csv", Body=R.to_csv(index=False).encode())
    s3.put_object(Bucket=BUCKET, Key=f"{OUT}/{tag}_surveys.csv", Body=piv.to_csv().encode())
    found = set(piv.index)
    miss = [r for r in L.itertuples() if not ({f"{us(r.upc_pushed)}_P{r.phase}C{r.cycle}",
                                                f"{us(r.upc_final)}_P{r.phase}C{r.cycle}"} & found)]
    print(f"surveys with active rows: {len(piv)} | list surveys with no active rows (already deleted / moved): {len(miss)}")
    print(f"files: s3://{BUCKET}/{OUT}/{tag}_tables.csv , {tag}_surveys.csv")

    if not a.skip_refs and not a.only_table:
        with engine.connect() as c:
            c.execute(text("SET statement_timeout = '7200s'"))
            c.execute(text(f"CREATE TEMP TABLE orf AS SELECT r.id AS ref_id, {PRE.format(c='r.defect_id')} AS pre "
                           f"FROM {sch}.udm_defect_reference r WHERE r.defect_id LIKE ANY({likes}) AND NOT r.is_deleted"))
            c.execute(text("DELETE FROM orf WHERE NOT (pre = ANY(CAST(:p AS text[])))"), {"p": pres})
            c.execute(text("CREATE INDEX ON orf (ref_id)")); c.execute(text("ANALYZE orf"))
            n_ref = c.execute(text("SELECT count(*) FROM orf")).scalar()
            n_case = c.execute(text(f"SELECT count(*) FROM orf JOIN {sch}.dlm_defect_case cs ON cs.defect_reference_id = orf.ref_id "
                                    f"WHERE NOT cs.is_deleted")).scalar()
            log(f"DHMS of old surveys: references {n_ref:,} | cases {n_case:,}")
            if a.apply:
                nc = c.execute(text(f"UPDATE {sch}.dlm_defect_case cs SET is_deleted = true, deleted_at = CAST(:st AS timestamptz) "
                                    f"FROM orf WHERE cs.defect_reference_id = orf.ref_id AND NOT cs.is_deleted"), {"st": stamp}).rowcount
                nr = c.execute(text(f"UPDATE {sch}.udm_defect_reference r SET is_deleted = true, deleted_at = CAST(:st AS timestamptz) "
                                    f"FROM orf WHERE r.id = orf.ref_id"), {"st": stamp}).rowcount
                if nr != n_ref:
                    c.rollback()
                    sys.exit(f"STOP: references {nr} != {n_ref} -> rolled back (DLM tables already done)")
                c.commit()
                log(f"DHMS deactivated: references {nr:,} | cases {nc:,}")
            else:
                c.rollback()
            c.execute(text("RESET ALL"))
    if a.apply:
        print(f"\nDONE. Undo (per table): UPDATE {sch}.<table> SET is_deleted = false, deleted_at = NULL "
              f"WHERE deleted_at = '{stamp}';  (same for udm_defect_reference / dlm_defect_case)")
    else:
        print("\nDRY RUN - nothing changed. Re-run with --apply.")


if __name__ == "__main__":
    main()
