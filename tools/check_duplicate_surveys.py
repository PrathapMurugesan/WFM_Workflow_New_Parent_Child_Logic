"""Read-only: are two surveys (different UPCs) the same data pushed twice? S3 silver and prod DB.

Per table it compares survey A with survey B after masking the UPC text (both UPCs in every form -> "{UPC}") and
leaving out load-time columns (created/updated/ingest/push timestamps, uuid columns, project_id):
  same_rows_pct   rows of A that have an identical row in B (multiset match, every remaining column equal)
  diff_cols       columns whose values differ between A and B (empty when the tables are copies)
plus row counts and chainage / lat-long ranges, and the master_upc_project rows of both UPCs, so you can see which
UPC's stretch the data really belongs to. Nothing is changed or deleted.

  python tools/check_duplicate_surveys.py --a B 2 1 N/09011/01001/RJ --b B 2 1 N/09011/01002/RJ
Needs .env (prod DB) and S3 read access. Output: <out>.csv (one row per table and source).
"""

import argparse
import io
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import boto3
import pandas as pd
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "push_silver"))
sys.path.insert(0, str(ROOT / "tools"))
from dhms_push import config  # noqa: E402
from check_upc_rekey import BUCKET, key, s3_folder, und  # noqa: E402

SKIP_COL = re.compile(r"^(created|updated|modified|ingest|ingested|inserted|pushed|loaded|load|run)(_|$)|_(at|ts)$|^project_id$", re.I)
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
RANGE_COLS = ["start_chainage", "end_chainage", "start_lat", "start_long", "start_latitude", "start_longitude"]


def forms(upc):
    u = str(upc)
    return sorted({u, und(u), u.replace("_", "/"), u.replace("/", "-")}, key=len, reverse=True)


def normalize(d, upcs):
    """Text frame with both UPCs masked and load-time / uuid columns dropped."""
    d = d.astype("string").fillna("<NA>")
    keep = []
    for c in d.columns:
        if SKIP_COL.search(c):
            continue
        s = d[c]
        if len(s) and s.head(50).str.match(UUID.pattern).all():
            continue
        for u in upcs:
            for f in forms(u):
                s = s.str.replace(f, "{UPC}", regex=False)
        d[c] = s
        keep.append(c)
    return d[sorted(keep)]


def compare(a, b, upcs):
    """same_rows_pct (rows of a found in b, as a multiset) and the columns whose value sets differ."""
    na, nb = normalize(a, upcs), normalize(b, upcs)
    cols = sorted(set(na.columns) & set(nb.columns))
    if not cols or not len(na) or not len(nb):
        return 0.0, ",".join(cols) or "-"
    ha = pd.util.hash_pandas_object(na[cols], index=False).value_counts()
    hb = pd.util.hash_pandas_object(nb[cols], index=False).value_counts()
    common = int(pd.concat([ha, hb], axis=1, join="inner").min(axis=1).sum())
    diff = [c for c in cols if not na[c].value_counts().sort_index().equals(nb[c].value_counts().sort_index())]
    only = sorted(set(na.columns) ^ set(nb.columns))
    return round(100 * common / max(len(na), len(nb)), 2), ",".join(diff + [f"(only one side: {x})" for x in only]) or "-"


def ranges(d):
    out = {}
    for c in RANGE_COLS:
        if c in d.columns:
            v = pd.to_numeric(d[c], errors="coerce").dropna()
            if len(v):
                out[c] = f"{v.min():.6g}..{v.max():.6g}"
    return "; ".join(f"{k}={v}" for k, v in out.items())


def keep_survey(d, ph, cy):
    """Rows of phase/cycle: phase/cycle columns if there, else the _P1C1_ / _P1_C1_ id part, else all rows."""
    if {"phase", "cycle"} <= set(d.columns):
        return d[(pd.to_numeric(d["phase"], errors="coerce") == ph) & (pd.to_numeric(d["cycle"], errors="coerce") == cy)]
    if "id" in d.columns and d["id"].astype(str).str.contains(r"_P\d_?C\d", regex=True).any():
        return d[d["id"].astype(str).str.contains(fr"_P{ph}_?C{cy}(?:_|$)", regex=True)]
    return d


def s3_tables(s3, folder):
    out = {}
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=folder):
        for o in page.get("Contents", []):
            if o["Key"].endswith(".parquet"):
                out[Path(o["Key"]).stem] = o["Key"]
    return out


def db_read(engine, sch, t, cols, upcs):
    """All rows of both UPCs from one table (by upc_code if the table has it, else by id prefix), as text."""
    t0 = time.time()
    sel = ", ".join(f'"{c}"::text AS "{c}"' for c in sorted(cols))
    vals = [f for u in upcs for f in forms(u)]
    if "upc_code" in cols:
        where, p = "upc_code::text = ANY(CAST(:p AS text[]))", vals
    else:
        where = "id::text LIKE ANY(CAST(:p AS text[]))"
        p = [und(u).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "\\_%" for u in upcs]
    with engine.connect() as c:
        c.execute(text("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY"))
        c.execute(text("SET statement_timeout = '1800s'"))
        d = pd.read_sql(text(f'SELECT {sel} FROM {sch}."{t}" WHERE {where}'), c, params={"p": p})
    return t, d, time.time() - t0


def split(d, upc):
    """Rows of one UPC: upc_code if there, else id prefix."""
    if "upc_code" in d.columns:
        return d[d["upc_code"].map(key) == key(upc)]
    return d[d["id"].astype(str).str.startswith(und(upc) + "_")]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--a", nargs=4, required=True, metavar=("ZONE", "PHASE", "CYCLE", "UPC"))
    ap.add_argument("--b", nargs=4, required=True, metavar=("ZONE", "PHASE", "CYCLE", "UPC"))
    ap.add_argument("--out", default="duplicate_survey_check")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--no-db", action="store_true", help="S3 only")
    ap.add_argument("--db-name", default="dhms_production", help="stop unless .env points to this DB")
    a = ap.parse_args()
    A = (a.a[0], int(a.a[1]), int(a.a[2]), a.a[3]); B = (a.b[0], int(a.b[1]), int(a.b[2]), a.b[3])
    upcs = [A[3], B[3]]
    pd.set_option("display.width", 250); pd.set_option("display.max_columns", 30); pd.set_option("display.max_colwidth", 70)
    rows = []

    # ---------------- S3 silver
    s3 = boto3.client("s3")
    fa, fb = s3_folder(s3, *A), s3_folder(s3, *B)
    print(f"A {A[3]} P{A[1]}C{A[2]}: s3://{BUCKET}/{fa}\nB {B[3]} P{B[1]}C{B[2]}: s3://{BUCKET}/{fb}", flush=True)
    if fa and fb:
        ta, tb = s3_tables(s3, fa), s3_tables(s3, fb)
        for t in sorted(set(ta) | set(tb)):
            r = {"source": "s3", "table": t}
            da = pd.read_parquet(io.BytesIO(s3.get_object(Bucket=BUCKET, Key=ta[t])["Body"].read())) if t in ta else None
            db_ = pd.read_parquet(io.BytesIO(s3.get_object(Bucket=BUCKET, Key=tb[t])["Body"].read())) if t in tb else None
            r["rows_a"] = len(da) if da is not None else None
            r["rows_b"] = len(db_) if db_ is not None else None
            if da is not None and db_ is not None:
                r["same_rows_pct"], r["diff_cols"] = compare(da, db_, upcs)
                if "display_defect_id" in da.columns and "display_defect_id" in db_.columns:
                    r["display_id_eg"] = f"A {da['display_defect_id'].iloc[0]} / B {db_['display_defect_id'].iloc[0]}" if len(da) and len(db_) else ""
            r["range_a"] = ranges(da) if da is not None else ""
            r["range_b"] = ranges(db_) if db_ is not None else ""
            rows.append(r)
            print(f"   s3 {t:<32} A {r['rows_a']}  B {r['rows_b']}  same {r.get('same_rows_pct')}%", flush=True)
    else:
        print("   S3: a silver folder was not found, S3 part skipped")

    # ---------------- prod DB
    if not a.no_db:
        dbs = config.load_db_settings(); sch = dbs.schema
        print(f"\nDB {dbs.name} schema {sch}", flush=True)
        if dbs.name != a.db_name:
            sys.exit(f"STOP: .env points to {dbs.name}, expected {a.db_name} (run with the prod .env or pass --db-name)")
        engine = config.get_engine(dbs)
        with engine.connect() as c:
            c.execute(text("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY"))
            cols = pd.read_sql(text("SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = :s"),
                               c, params={"s": sch})
            tcols = cols.groupby("table_name")["column_name"].apply(set).to_dict()
            mup = pd.read_sql(text(f"SELECT * FROM {sch}.master_upc_project"), c)
        ucol = next((c for c in ["upc", "upc_code"] if c in mup.columns), None)
        if ucol:
            m = mup[mup[ucol].map(key).isin({key(u) for u in upcs})]
            print("\nmaster_upc_project rows of both UPCs:\n" + (m.T.to_string() if len(m) else "   none"))
        # NSV tables only: silver tables + geometry, and they must carry upc_code (or be geometry_*, id-prefixed)
        nsv = (set(ta) | set(tb)) if fa and fb else {t for t in tcols if t.startswith(("master_", "geometry_"))}
        tabs = sorted(t for t in nsv | {"geometry_parent", "geometry_child"} if t in tcols and "id" in tcols[t]
                      and ("upc_code" in tcols[t] or t.startswith("geometry_")))
        print(f"\nreading {len(tabs)} tables ...", flush=True)
        with ThreadPoolExecutor(max_workers=a.workers) as ex:
            futs = [ex.submit(db_read, engine, sch, t, tcols[t], upcs) for t in tabs]
            for f in as_completed(futs):
                t, d, sec = f.result()
                r = {"source": "db", "table": t}
                da, db_ = keep_survey(split(d, A[3]), A[1], A[2]), keep_survey(split(d, B[3]), B[1], B[2])
                r["rows_a"], r["rows_b"] = len(da), len(db_)
                if len(da) or len(db_):
                    r["same_rows_pct"], r["diff_cols"] = compare(da, db_, upcs)
                    r["range_a"], r["range_b"] = ranges(da), ranges(db_)
                    rows.append(r)
                print(f"   db {t:<32} A {len(da):>9,}  B {len(db_):>9,}  same {r.get('same_rows_pct', '-')}%  ({sec:.0f}s)", flush=True)

    res = pd.DataFrame(rows).sort_values(["source", "table"])
    res.to_csv(f"{a.out}.csv", index=False)
    print("\n" + res.drop(columns=["range_a", "range_b"], errors="ignore").to_string(index=False))
    both = res.dropna(subset=["same_rows_pct"])
    both = both[(both["rows_a"] > 0) & (both["rows_b"] > 0)]
    # display_defect_id is a generated running number (D/<date>/N/<serial>) -> differs for a copy, not a data difference
    dup = len(both) and both["diff_cols"].isin(["-", "display_defect_id"]).all()
    print(f"\nVERDICT: {'DUPLICATE - same data under both UPCs (only display_defect_id differs)' if dup else 'NOT a full duplicate - see same_rows_pct / diff_cols'}"
          f"  ({int((both['same_rows_pct'] >= 99).sum())}/{len(both)} tables >= 99% same)   file: {a.out}.csv")
    print("Nothing was changed. Which UPC to keep: compare range_a / range_b with the master_upc_project chainage above.")


if __name__ == "__main__":
    main()
