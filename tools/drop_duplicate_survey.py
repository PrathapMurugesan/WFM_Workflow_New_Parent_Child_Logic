"""Drop a survey that is a duplicate of another UPC's survey (see check_duplicate_surveys.py): prod DB + S3 silver.

Dry run by default: prints per table the rows that would be deleted (drop UPC) and the rows that stay (keep UPC).
--apply:
  1. backs up every row to be deleted (SELECT *, native types) to s3://<bucket>/DHMS/NSV/Backup/drop_duplicate/<stamp>/db/
  2. deletes them in ONE transaction; each table's deleted count must equal the backed-up count, else ROLLBACK of all
  3. copies the S3 silver folder of the dropped survey to .../<stamp>/silver/ and then deletes it
Tables: only the NSV tables of the silver folder + geometry_parent / geometry_child (DHMS tables are never touched).
Stops if: .env is not dhms_production, the drop UPC has rows of another phase/cycle in a table (then a per-UPC delete
would remove more than this survey), or the keep UPC has fewer rows than the drop UPC in a table.

  python tools/drop_duplicate_survey.py --zone B --phase 2 --cycle 1 --drop N/09011/01001/RJ --keep N/09011/01002/RJ
  ... --apply
"""

import argparse
import io
import json
import sys
import time
from pathlib import Path

import boto3
import pandas as pd
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "push_silver"))
sys.path.insert(0, str(ROOT / "tools"))
from dhms_push import config  # noqa: E402
from check_upc_rekey import BUCKET, s3_folder, und  # noqa: E402
from check_duplicate_surveys import forms, keep_survey, s3_tables  # noqa: E402

BACKUP = "DHMS/NSV/Backup/drop_duplicate"


def where(cols, upc):
    """Rows of one UPC: upc_code if the table has it, else the id prefix."""
    if "upc_code" in cols:
        return "upc_code::text = ANY(CAST(:p AS text[]))", forms(upc)
    return "id::text LIKE ANY(CAST(:p AS text[]))", [und(upc).replace("%", "\\%").replace("_", "\\_") + "\\_%"]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--zone", required=True); ap.add_argument("--phase", type=int, required=True)
    ap.add_argument("--cycle", type=int, required=True)
    ap.add_argument("--drop", required=True, help="UPC whose copy is removed"); ap.add_argument("--keep", required=True)
    ap.add_argument("--db-name", default="dhms_production"); ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    ph, cy = a.phase, a.cycle
    stamp = time.strftime("%Y%m%d_%H%M%S"); bk = f"{BACKUP}/{stamp}_{und(a.drop)}_P{ph}C{cy}"
    s3 = boto3.client("s3")

    fdrop, fkeep = s3_folder(s3, a.zone, ph, cy, a.drop), s3_folder(s3, a.zone, ph, cy, a.keep)
    print(f"drop silver: s3://{BUCKET}/{fdrop}\nkeep silver: s3://{BUCKET}/{fkeep}")
    if not fdrop or not fkeep:
        sys.exit("STOP: silver folder of the drop or keep survey not found")
    tables = sorted(set(s3_tables(s3, fdrop)) | {"geometry_parent", "geometry_child"})

    dbs = config.load_db_settings(); sch = dbs.schema
    print(f"DB {dbs.name} schema {sch}")
    if dbs.name != a.db_name:
        sys.exit(f"STOP: .env points to {dbs.name}, expected {a.db_name}")
    engine = config.get_engine(dbs)
    with engine.connect() as c:
        cols = pd.read_sql(text("SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = :s"),
                           c, params={"s": sch})
    tcols = cols.groupby("table_name")["column_name"].apply(set).to_dict()
    tables = [t for t in tables if t in tcols and "id" in tcols[t]]

    plan, stop, backups = [], [], {}
    with engine.connect() as c:
        c.execute(text("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY"))
        c.execute(text("SET statement_timeout = '1800s'"))
        for t in tables:
            t0 = time.time()
            w, p = where(tcols[t], a.drop)
            d = pd.read_sql(text(f'SELECT * FROM {sch}."{t}" WHERE {w}'), c, params={"p": p})
            wk, pk = where(tcols[t], a.keep)
            nkeep = c.execute(text(f'SELECT count(*) FROM {sch}."{t}" WHERE {wk}'), {"p": pk}).scalar()
            other = len(d) - len(keep_survey(d.astype({x: str for x in ["id"] if x in d.columns}), ph, cy))
            r = {"table": t, "delete_rows": len(d), "keep_upc_rows": int(nkeep), "other_survey_rows": other,
                 "sec": round(time.time() - t0)}
            if other:
                stop.append(f"{t}: {other} rows of {a.drop} belong to another phase/cycle")
            if nkeep < len(d):
                stop.append(f"{t}: keep UPC has {nkeep} rows < {len(d)} to delete")
            plan.append(r); backups[t] = d
            print(f"   {t:<32} delete {len(d):>8,}   keep-UPC rows {nkeep:>8,}   other-cycle rows {other}  ({r['sec']}s)", flush=True)
    res = pd.DataFrame(plan)
    print("\n" + res.to_string(index=False))
    print(f"\nrows to delete: {res['delete_rows'].sum():,} in {len(res[res.delete_rows > 0])} tables")
    if stop:
        print("STOP:\n  " + "\n  ".join(stop)); sys.exit(1)
    if not a.apply:
        print("DRY RUN - nothing changed. Re-run with --apply to back up and delete."); return

    # 1. backup (all tables written and read back before anything is deleted)
    json_cols = {}
    for t, d in backups.items():
        if not len(d):
            continue
        d = d.copy()
        # json/jsonb (dict/list values, e.g. geometry_parent.project_details = {}) -> JSON text, parquet cannot hold empty structs
        jc = [c for c in d.columns if d[c].dtype == object and d[c].map(lambda v: isinstance(v, (dict, list))).any()]
        for c in jc:
            d[c] = d[c].map(lambda v: json.dumps(v, default=str) if isinstance(v, (dict, list)) else v)
        json_cols[t] = jc
        buf = io.BytesIO(); d.to_parquet(buf, index=False)
        key_ = f"{bk}/db/{t}.parquet"
        s3.put_object(Bucket=BUCKET, Key=key_, Body=buf.getvalue())
        n = len(pd.read_parquet(io.BytesIO(s3.get_object(Bucket=BUCKET, Key=key_)["Body"].read())))
        if n != len(d):
            sys.exit(f"STOP: backup of {t} has {n} rows != {len(d)} - nothing deleted")
        print(f"   backup {t:<32} {n:>8,} rows" + (f"  (json as text: {','.join(jc)})" if jc else ""), flush=True)
    s3.put_object(Bucket=BUCKET, Key=f"{bk}/plan.json", Body=json.dumps(
        {"drop": a.drop, "keep": a.keep, "zone": a.zone, "phase": ph, "cycle": cy, "db": dbs.name, "tables": plan,
         "json_text_columns": json_cols}, indent=1).encode())
    print(f"backup: s3://{BUCKET}/{bk}/db/", flush=True)

    # 2. delete in one transaction
    with engine.begin() as c:
        c.execute(text("SET LOCAL statement_timeout = '3600s'"))
        for r in plan:
            if not r["delete_rows"]:
                continue
            w, p = where(tcols[r["table"]], a.drop)
            n = c.execute(text(f'DELETE FROM {sch}."{r["table"]}" WHERE {w}'), {"p": p}).rowcount
            print(f"   deleted {r['table']:<32} {n:>8,}", flush=True)
            if n != r["delete_rows"]:
                raise SystemExit(f"STOP: {r['table']} deleted {n} != backed up {r['delete_rows']} -> ROLLBACK, nothing deleted")
    print("DB delete committed", flush=True)

    # 3. S3 silver: copy to backup, then delete
    pre = fdrop.rsplit("dlm_kpi_new/", 1)[0]
    keys = [o["Key"] for pg in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=pre) for o in pg.get("Contents", [])]
    for k in keys:
        s3.copy_object(Bucket=BUCKET, CopySource={"Bucket": BUCKET, "Key": k}, Key=f"{bk}/silver/{k[len(pre):]}")
    for i in range(0, len(keys), 1000):
        s3.delete_objects(Bucket=BUCKET, Delete={"Objects": [{"Key": k} for k in keys[i:i + 1000]]})
    print(f"S3 silver: {len(keys)} files moved s3://{BUCKET}/{pre} -> s3://{BUCKET}/{bk}/silver/")
    print(f"DONE: {a.drop} P{ph}C{cy} dropped, {a.keep} kept. Backup: s3://{BUCKET}/{bk}/")


if __name__ == "__main__":
    main()
