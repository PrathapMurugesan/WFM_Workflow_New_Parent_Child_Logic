"""READ-ONLY check before re-activating potholes by the silver is_defect column (nothing is written to the DB).

1. Every S3 silver folder Silver/Zone=*/Phase=*/Cycle=*/UPC=*/dlm_kpi_new/master_pothole.parquet (.csv if no parquet):
   has it an is_defect column, rows, is_defect = 1 / 0 / blank.
2. Prod master_pothole (NSV ids) against those silver ids: which prod rows are found in silver and with which
   is_defect value, prod rows with no silver row, silver is_defect = 1 ids missing in prod.
   -> the plan: prod rows (number < 100000) with silver is_defect = 1 -> active again; all other potholes stay
      is_deleted; the 244 re-inserted area/depth rows (number >= 100000) -> is_deleted.

Outputs (S3, nothing on local disk): <out>_files.csv (one row per silver file), <out>_surveys.csv (one row per prod survey).

  python tools/pothole_is_defect_check.py
"""

import argparse
import io
import re
import sys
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
SILVER = "DHMS/NSV/Silver/Zone="
NSV = "^[NM]_.*_P[0-9]_?C[0-9]_"
PRE = r"regexp_replace(substring(id from '^(.+?_P[0-9]_?C[0-9])(_|$)'), '_P([0-9])_?C([0-9])$', '_P\1C\2')"
ID_COLS = {"id", "parent_id", "record_id", "source_defect_id", "defect_id"}
TRUE = {"1", "1.0", "true", "t", "yes", "y"}
FALSE = {"0", "0.0", "false", "f", "no", "n"}


def flag(v):
    if v is None or (isinstance(v, float) and v != v):
        return None
    s = str(v).strip().lower()
    return 1 if s in TRUE else 0 if s in FALSE else None


def put_csv(s3, df, key):
    s3.put_object(Bucket=BUCKET, Key=key, Body=df.to_csv(index=False).encode())
    print(f"   -> s3://{BUCKET}/{key}", flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--column", default="is_defect")
    ap.add_argument("--stamp", default="2026-12-22T06:48:35+00:00", help="deleted_at of the refresh_all pothole run")
    ap.add_argument("--jobs", type=int, default=16)
    ap.add_argument("--out", default=f"DHMS/NSV/push_reports/refresh_all/pothole_is_defect_check_{time.strftime('%Y%m%d_%H%M%S')}")
    ap.add_argument("--db-name", default="dhms_production")
    a = ap.parse_args()
    pd.set_option("display.width", 250); pd.set_option("display.max_columns", 30); pd.set_option("display.max_rows", 200)
    s3 = boto3.client("s3")

    # ── 1. silver files ──
    t0 = time.time()
    keys = {}
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=SILVER):
        for o in page.get("Contents", []):
            m = re.search(r"/dlm_kpi_new/master_pothole\.(parquet|csv)$", o["Key"])
            if m:
                folder = o["Key"][: m.start()]
                if m.group(1) == "parquet" or folder not in keys:
                    keys[folder] = o["Key"]
    print(f"silver master_pothole files: {len(keys):,} ({time.time() - t0:.0f}s)", flush=True)

    def read(folder):
        key = keys[folder]
        body = s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()
        df = pd.read_parquet(io.BytesIO(body)) if key.endswith(".parquet") else pd.read_csv(io.BytesIO(body), low_memory=False)
        part = dict(re.findall(r"(Zone|Phase|Cycle|UPC)=([^/]+)", folder))
        defect_cols = [c for c in df.columns if "defect" in c.lower() and c.lower() not in ID_COLS]
        col = a.column if a.column in df.columns else None
        f = df[col].map(flag) if col else pd.Series([None] * len(df), dtype=object)
        vals = df[col].astype(str).value_counts().head(6).to_dict() if col else {}
        row = dict(zone=part.get("Zone"), phase=part.get("Phase"), cycle=part.get("Cycle"), upc_folder=part.get("UPC"),
                   file=key.rsplit("/", 1)[-1], rows=len(df), has_column=bool(col), defect_1=int((f == 1).sum()),
                   defect_0=int((f == 0).sum()), defect_blank=int(f.isna().sum()) if col else len(df),
                   values=str(vals), other_defect_cols="|".join(c for c in defect_cols if c != a.column))
        ids = pd.DataFrame({"id": df["id"].astype(str) if "id" in df else pd.Series(dtype=str), "flag": f.values,
                            "folder": folder}) if "id" in df else pd.DataFrame(columns=["id", "flag", "folder"])
        return row, ids

    with ThreadPoolExecutor(a.jobs) as ex:
        res = list(ex.map(read, sorted(keys)))
    files = pd.DataFrame([r for r, _ in res])
    sil = pd.concat([i for _, i in res], ignore_index=True)
    print(f"read in {time.time() - t0:.0f}s\n", flush=True)

    tot = files[["rows", "defect_1", "defect_0", "defect_blank"]].sum()
    print("== SILVER ==")
    print(f"folders                       : {len(files):,}")
    print(f"with column '{a.column}'      : {int(files.has_column.sum()):,}   without: {int((~files.has_column).sum()):,}")
    print(f"rows                          : {int(tot.rows):,}")
    print(f"{a.column} = 1                : {int(tot.defect_1):,}")
    print(f"{a.column} = 0                : {int(tot.defect_0):,}")
    print(f"{a.column} blank / no column  : {int(tot.defect_blank):,}")
    if (~files.has_column).any():
        print(f"\nfolders WITHOUT '{a.column}' (first 40):")
        print(files.loc[~files.has_column, ["zone", "phase", "cycle", "upc_folder", "rows", "other_defect_cols"]].head(40).to_string(index=False))
    odd = files[files.has_column & (files.defect_blank > 0)]
    if len(odd):
        print(f"\nfolders with blank / unreadable {a.column} values (first 20):")
        print(odd[["phase", "cycle", "upc_folder", "rows", "defect_blank", "values"]].head(20).to_string(index=False))
    dup = sil[sil.id.duplicated(keep=False)]
    print(f"\nsilver ids in more than one folder: {dup.id.nunique():,} ids ({dup.folder.nunique():,} folders)")
    put_csv(s3, files, f"{a.out}_files.csv")

    # ── 2. prod ──
    dbs = config.load_db_settings(); sch = dbs.schema
    if dbs.name != a.db_name:
        sys.exit(f"STOP: .env points to {dbs.name}, expected {a.db_name}")
    engine = config.get_engine(dbs)
    # one flag per id: 1 wins over 0 over blank when an id is in several folders
    s1 = sil.assign(r=sil.flag.map({1: 0, 0: 1}).fillna(2)).sort_values("r").drop_duplicates("id")[["id", "flag"]]
    raw = engine.raw_connection()
    try:
        cur = raw.cursor()
        cur.execute("SET statement_timeout = '3600s'")
        cur.execute("CREATE TEMP TABLE sil (id text PRIMARY KEY, flag smallint)")
        buf = io.StringIO(); s1.assign(flag=s1.flag.map(lambda v: "" if v is None or v != v else str(int(v)))).to_csv(buf, index=False, header=False); buf.seek(0)
        cur.copy_expert("COPY sil (id, flag) FROM STDIN WITH (FORMAT csv, NULL '')", buf)
        cur.execute("ANALYZE sil")
        cur.execute(f"""CREATE TEMP TABLE pr AS
            SELECT id::text AS id, {PRE} AS survey, substring(id from '_master_pothole_([0-9]+)$')::int AS num,
                   coalesce(is_deleted, false) AS del, deleted_at = CAST(%s AS timestamptz) AS this_run
            FROM {sch}.master_pothole WHERE id::text ~ '{NSV}'""", (a.stamp,))
        q = lambda sql: pd.read_sql(sql, raw)
        print("\n== PROD master_pothole (NSV ids) ==")
        print(q("""SELECT CASE WHEN num >= 100000 THEN 're-inserted (area/depth)' ELSE 'original' END AS kind,
                          count(*) AS rows, count(*) FILTER (WHERE NOT del) AS active,
                          count(*) FILTER (WHERE this_run) AS deleted_this_run,
                          count(*) FILTER (WHERE del AND NOT coalesce(this_run, false)) AS deleted_earlier
                   FROM pr GROUP BY 1 ORDER BY 1""").to_string(index=False))
        print("\noriginal prod rows (number < 100000) vs silver:")
        print(q("""SELECT CASE WHEN s.id IS NULL THEN 'not in silver' WHEN s.flag = 1 THEN 'silver is_defect = 1'
                               WHEN s.flag = 0 THEN 'silver is_defect = 0' ELSE 'silver is_defect blank' END AS silver,
                          count(*) AS rows, count(*) FILTER (WHERE pr.this_run) AS deleted_this_run,
                          count(*) FILTER (WHERE pr.del AND NOT coalesce(pr.this_run, false)) AS deleted_earlier,
                          count(*) FILTER (WHERE NOT pr.del) AS active, count(DISTINCT pr.survey) AS surveys
                   FROM pr LEFT JOIN sil s ON s.id = pr.id WHERE pr.num < 100000 GROUP BY 1 ORDER BY 1""").to_string(index=False))
        print("\nsilver ids NOT in prod:")
        print(q("""SELECT coalesce(s.flag::text, 'blank') AS flag, count(*) AS ids FROM sil s
                   WHERE NOT EXISTS (SELECT 1 FROM pr WHERE pr.id = s.id) GROUP BY 1 ORDER BY 1""").to_string(index=False))
        sv = q("""SELECT pr.survey, count(*) AS prod_rows,
                         count(*) FILTER (WHERE pr.this_run) AS deleted_this_run,
                         count(*) FILTER (WHERE pr.del AND NOT coalesce(pr.this_run, false)) AS deleted_earlier,
                         count(s.id) AS in_silver, count(*) FILTER (WHERE s.flag = 1) AS defect_1,
                         count(*) FILTER (WHERE s.flag = 0) AS defect_0,
                         count(*) FILTER (WHERE s.id IS NOT NULL AND s.flag IS NULL) AS defect_blank,
                         count(*) FILTER (WHERE s.id IS NULL) AS not_in_silver,
                         count(*) FILTER (WHERE s.flag = 1 AND pr.this_run) AS would_reactivate
                  FROM pr LEFT JOIN sil s ON s.id = pr.id WHERE pr.num < 100000 GROUP BY 1 ORDER BY 1""")
        print(f"\nprod surveys: {len(sv):,} | fully in silver: {int((sv.not_in_silver == 0).sum()):,} | "
              f"with rows not in silver: {int((sv.not_in_silver > 0).sum()):,} | with is_defect = 1 rows: {int((sv.defect_1 > 0).sum()):,}")
        print(f"WOULD RE-ACTIVATE (deleted this run, silver is_defect = 1): {int(sv.would_reactivate.sum()):,} rows in "
              f"{int((sv.would_reactivate > 0).sum()):,} surveys")
        miss = sv[sv.not_in_silver > 0]
        if len(miss):
            print("\nsurveys with prod rows NOT found in silver (first 40):")
            print(miss.head(40).to_string(index=False))
        put_csv(s3, sv, f"{a.out}_surveys.csv")
        raw.rollback()
    finally:
        raw.close()
    print(f"\nDRY RUN done in {time.time() - t0:.0f}s - nothing changed in the database.")


if __name__ == "__main__":
    main()
