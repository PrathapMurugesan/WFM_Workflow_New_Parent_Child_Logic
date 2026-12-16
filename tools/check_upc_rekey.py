"""Read-only check of a re-keyed survey (push.py --upc): S3 silver vs prod DB.

The 2026-12-15 re-key pushed old-UPC silver folders under the master upc (push.py --upc <master> --prefix-ids).
The UPC is rewritten only in the push (upc_code, upc, project_id, id, parent_id, record_id, source_defect_id,
defect_id), so:
  S3 silver   still carries the OLD upc (folder name and columns) - expected, not an error
  prod DB     must carry the NEW upc in every one of those columns, and no row may be left under the old upc

Per table it prints: S3 rows (and which upc the columns hold), DB rows under the old upc (must be 0), DB rows of
the survey under the new upc (must equal S3 rows), and for each rewritten column how many DB values still contain
the old upc (must be 0) / contain the new upc, plus a sample id before (S3) and after (DB).

  python tools/check_upc_rekey.py                          # all 12 re-keyed surveys
  python tools/check_upc_rekey.py --only "M/04014/07001/MH-RCW" --phase 1 --cycle 1
Needs .env (DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD or DB_SECRET_NAME, DB_SCHEMA) and S3 read access.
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
from dhms_push import config  # noqa: E402

BUCKET = "dhms-new-stgae"
SILVER = "DHMS/NSV/Silver"
COLUMNS = ["upc_code", "upc", "project_id", "id", "parent_id", "record_id", "source_defect_id", "defect_id"]
# (zone, phase, cycle, old upc as pushed before, master upc now in prod)
SURVEYS = [
    ("C", 1, 1, "M/04014/07001/MH-RCW", "N/04014/07001/MH"), ("C", 1, 2, "M/04014/07001/MH-RCW", "N/04014/07001/MH"),
    ("C", 1, 1, "N/04014/08001/MH-RCW", "N/04014/08001/MH"), ("C", 1, 2, "N/04014/08001/MH-RCW", "N/04014/08001/MH"),
    ("C", 1, 3, "N/04014/08001/MH-RCW", "N/04014/08001/MH"),
    ("C", 1, 1, "N/02009/09002/MH", "N/02009/11001/MH"), ("C", 1, 2, "N/02009/09002/MH", "N/02009/11001/MH"),
    ("C", 1, 3, "N/02009/09002/MH", "N/02009/11001/MH"), ("C", 2, 1, "N/02009/09002/MH", "N/02009/09001/MH"),
    ("D", 1, 1, "N/2004/21002/AP", "N/02004/21002/AP"), ("D", 1, 2, "N/2004/21002/AP", "N/02004/21002/AP"),
    # pushed 2026-12-11 with --upc under the Status_List FinalUPC (sheet UPC not in master)
    ("A", 2, 1, "N/03008/05001/HR", "N/02001/19005/DL"), ("A", 2, 2, "N/05012/01018/PB", "N/05012/01005/PB"),
]

key = lambda x: re.sub(r"[^A-Z0-9]", "", str(x).upper())
und = lambda x: str(x).replace("/", "_")


def forms(upc):
    return sorted({upc, und(upc), str(upc).replace("_", "/")})


def s3_folder(s3, zone, ph, cy, upc):
    """The silver folder of the survey: UPC=<folder> matched on letters/digits only (folders keep -RCW etc.)."""
    pre = f"{SILVER}/Zone={zone}/Phase={ph}/Cycle={cy}/"
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=pre + "UPC=", Delimiter="/"):
        for p in page.get("CommonPrefixes", []):
            if key(p["Prefix"][len(pre) + 4:].rstrip("/")) == key(upc):
                return p["Prefix"] + "dlm_kpi_new/"
    return None


def has(series, needles, exclude=()):
    s = series.dropna().astype(str)
    m = pd.Series(False, index=s.index)
    for n in needles:
        m |= s.str.contains(n, regex=False)
    for e in exclude:
        m &= ~s.str.contains(e, regex=False)
    return int(m.sum())


def like_prefixes(upc, ph, cy):
    """LIKE patterns for the survey ids: {UPC}_P1_C1_... and {UPC}_P1C1_... (_ and % escaped)."""
    u = und(upc).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return [f"{u}\\_P{ph}\\_C{cy}\\_%", f"{u}\\_P{ph}C{cy}\\_%"]


def db_table(engine, sch, t, sel, pats):
    """One query per table, by id prefix (old and new upc together), on its own connection."""
    t0 = time.time()
    with engine.connect() as c:
        c.execute(text("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY"))
        c.execute(text("SET statement_timeout = '1800s'"))
        cols = ", ".join(f'"{x}"::text AS "{x}"' for x in dict.fromkeys(["upc_code"] + sel))
        sql = f'SELECT {cols} FROM {sch}."{t}" WHERE id::text LIKE ANY(CAST(:p AS text[]))'
        plan = " ".join(r[0] for r in c.execute(text("EXPLAIN " + sql), {"p": pats}))
        d = pd.read_sql(text(sql), c, params={"p": pats})
    how = "index" if re.search(r"Index|Bitmap", plan) else "full scan"
    return t, d, f"{time.time() - t0:.0f}s {how}"


def check(s3, engine, sch, tcols, master_ids, zone, ph, cy, old, new, workers=4):
    print(f"\n{'=' * 100}\n{old} P{ph}C{cy} (zone {zone})  ->  {new}", flush=True)
    folder = s3_folder(s3, zone, ph, cy, old)
    print(f"S3 silver folder: s3://{BUCKET}/{folder}" if folder else "S3 silver folder: NOT FOUND")
    s3_tables = {}
    if folder:
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=folder):
            for o in page.get("Contents", []):
                if o["Key"].endswith(".parquet"):
                    s3_tables[Path(o["Key"]).stem] = o["Key"]
    tables = sorted(set(s3_tables) | {t for t, cs in tcols.items() if "upc_code" in cs and t.startswith(("master_", "geometry_"))})
    pats = like_prefixes(new, ph, cy) + like_prefixes(old, ph, cy)
    db_tabs = [t for t in tables if {"upc_code", "id"} <= tcols.get(t, set())]
    got = {}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(db_table, engine, sch, t, [x for x in COLUMNS if x in tcols[t]], pats) for t in db_tabs]
        for f in as_completed(futs):
            t, d, info = f.result()
            got[t] = (d, info)
            print(f"   db {t:<30} {len(d):>9,} rows  {info}", flush=True)
    rows, bad = [], 0
    for t in tables:
        r = {"table": t}
        cols_db = tcols.get(t, set())
        if t in s3_tables:
            d = pd.read_parquet(io.BytesIO(s3.get_object(Bucket=BUCKET, Key=s3_tables[t])["Body"].read()))
            r["s3_rows"] = len(d)
            present = [x for x in COLUMNS if x in d.columns]
            r["s3_old_upc_cells"] = sum(has(d[x], forms(old)) for x in present)
            r["s3_sample_id"] = str(d["id"].iloc[0]) if "id" in d.columns and len(d) else ""
        if t in got:
            sel = [x for x in COLUMNS if x in cols_db]
            dall, r["db_time"] = got[t]
            ucode = dall["upc_code"].map(key)
            r["db_rows_old_upc"] = int((ucode == key(old)).sum())
            d = dall[ucode == key(new)]
            r["db_rows_new_upc"] = len(d)
            old_cells = {x: has(d[x], forms(old)) for x in sel}
            # new upc text that is not just the start of the old one (N_04014_08001_MH inside N_04014_08001_MH-RCW)
            new_cells = {x: has(d[x], forms(new), exclude=forms(old)) for x in sel}
            r["db_cells_still_old"] = sum(old_cells.values())
            r["db_cols_with_new"] = ",".join(x for x in sel if new_cells[x]) or "-"
            if "project_id" in d.columns and len(d):
                pv = d["project_id"].dropna().unique()
                r["db_project_id"] = ("master id" if set(map(str, pv)) <= master_ids else
                                      "upc text" if all(key(v) == key(new) for v in pv) else ";".join(map(str, pv[:2])))
            r["db_sample_id"] = str(d["id"].iloc[0]) if len(d) else ""
            ok = (r["db_rows_old_upc"] == 0 and r["db_cells_still_old"] == 0
                  and r.get("s3_rows", r["db_rows_new_upc"]) == r["db_rows_new_upc"])
            r["result"] = "OK" if ok else "CHECK"
            bad += not ok
        elif t in s3_tables:
            r["result"] = "no upc_code/id col in DB" if t in tcols else "not a DB table"
        if len(r) > 1:
            rows.append(r)
    res = pd.DataFrame(rows)
    print(res.to_string(index=False))
    print(f"--> {'ALL OK' if bad == 0 else f'{bad} table(s) to check'}  "
          f"(S3 columns keep the old upc by design; DB must have 0 rows / 0 cells with the old upc)")
    return res.assign(survey=f"{old} P{ph}C{cy}", new_upc=new)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", help="old upc of one survey (default: all re-keyed surveys)")
    ap.add_argument("--phase", type=int); ap.add_argument("--cycle", type=int)
    ap.add_argument("--out", default="upc_rekey_check.csv")
    ap.add_argument("--workers", type=int, default=4, help="tables queried at the same time (default 4)")
    a = ap.parse_args()
    todo = [s for s in SURVEYS if (not a.only or key(s[3]) == key(a.only))
            and (a.phase is None or s[1] == a.phase) and (a.cycle is None or s[2] == a.cycle)]
    if not todo:
        sys.exit("no survey matches")
    pd.set_option("display.width", 250); pd.set_option("display.max_columns", 30); pd.set_option("display.max_colwidth", 60)
    s3 = boto3.client("s3")
    db = config.load_db_settings(); sch = db.schema
    engine = config.get_engine(db)
    with engine.connect() as c:
        c.execute(text("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY"))
        cols = pd.read_sql(text("SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = :s"),
                           c, params={"s": sch})
        tcols = cols.groupby("table_name")["column_name"].apply(set).to_dict()
        master_ids = {str(x) for x in pd.read_sql(text(f"SELECT id FROM {sch}.master_upc_project"), c)["id"]}
    out = pd.concat([check(s3, engine, sch, tcols, master_ids, *s, workers=a.workers) for s in todo])
    out.to_csv(a.out, index=False)
    print(f"\nsummary: {(out['result'] == 'OK').sum()} OK / {(out['result'] == 'CHECK').sum()} CHECK   file: {a.out}")


if __name__ == "__main__":
    main()
