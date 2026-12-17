"""Standardize pavement type spellings in the prod NSV DLM tables (same map as silver/common/road.py PAVEMENT_STANDARD).

  Ashpalt / Aphalt / Asphlat                                         -> Asphalt
  Concrete / Rigid / Cememt Concrete / Cement concrete / CC / Cemente Concrete -> Cement Concrete
(compared lower-case and trimmed; values already exactly 'Asphalt' / 'Cement Concrete' and every other value -
Hybrid, Under Maintenance, Descope, ... - are not touched).

Tables: NSV tables (master_roughness_* / rutting_* / cracking_* / ravelling* / pothole / chainage) that have a
pavement_type, lhs_pavement_type or rhs_pavement_type column. DHMS tables are never touched.
Dry run by default: rows per table / column / old value -> new value.
--apply: backs up (id, old value) of every row to s3://<bucket>/DHMS/NSV/Backup/pavement_standard/<stamp>/, then one
transaction: UPDATE per table/column, each must change exactly the counted rows (else ROLLBACK of all), then checks
that no variant is left.

  python tools/standardize_pavement_type.py            # dry run
  python tools/standardize_pavement_type.py --apply
"""

import argparse
import io
import json
import re
import sys
import time
from pathlib import Path

import boto3
import pandas as pd
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "push_silver"))
from dhms_push import config  # noqa: E402

BUCKET = "dhms-new-stgae"
BACKUP = "DHMS/NSV/Backup/pavement_standard"
NSV_TABLE = re.compile(r"^master_(roughness|rutting|cracking|ravelling|pothole|chainage)")
PAV_COLS = ["pavement_type", "lhs_pavement_type", "rhs_pavement_type"]
# same map as silver/common/road.py PAVEMENT_STANDARD (lower-case, trimmed key); a value already equal to its
# standard name is not a change
VARIANTS = {
    'ashpalt': 'Asphalt', 'aphalt': 'Asphalt', 'asphlat': 'Asphalt', 'asphalt': 'Asphalt',
    'concrete': 'Cement Concrete', 'rigid': 'Cement Concrete', 'cememt concrete': 'Cement Concrete',
    'cement concrete': 'Cement Concrete', 'cc': 'Cement Concrete', 'cemente concrete': 'Cement Concrete',
}


def cond(col):
    """rows whose value is a variant and differs from its standard name."""
    keys = ", ".join(f"'{k}'" for k in VARIANTS)
    case = " ".join(f"WHEN '{k}' THEN '{v}'" for k, v in VARIANTS.items())
    new = f"CASE lower(btrim({col}::text)) {case} END"
    return f"lower(btrim({col}::text)) IN ({keys}) AND {col}::text <> {new}", new


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--db-name", default="dhms_production")
    a = ap.parse_args()
    pd.set_option("display.width", 200); pd.set_option("display.max_rows", 500)
    dbs = config.load_db_settings(); sch = dbs.schema
    print(f"DB {dbs.name} schema {sch}")
    if dbs.name != a.db_name:
        sys.exit(f"STOP: .env points to {dbs.name}, expected {a.db_name}")
    engine = config.get_engine(dbs)
    with engine.connect() as c:
        cols = pd.read_sql(text("SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = :s "
                                "AND column_name = ANY(:c)"), c, params={"s": sch, "c": PAV_COLS})
    cols = cols[cols["table_name"].str.match(NSV_TABLE)].sort_values(["table_name", "column_name"])
    print(f"{len(cols)} table/column pairs: " + ", ".join(f"{t}.{x}" for t, x in cols.values))

    plan, backups = [], {}
    with engine.connect() as c:
        c.execute(text("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY"))
        c.execute(text("SET statement_timeout = '3600s'"))
        for t, col in cols.values:
            t0 = time.time()
            w, new = cond(col)
            d = pd.read_sql(text(f'SELECT id::text AS id, {col}::text AS old, {new} AS new FROM {sch}."{t}" WHERE {w}'), c)
            for (o, n), k in d.groupby(["old", "new"]).size().items():
                plan.append({"table": t, "column": col, "old": o, "new": n, "rows": int(k)})
            backups[(t, col)] = d
            print(f"   {t}.{col:<20} {len(d):>8,} rows to change  ({time.time() - t0:.0f}s)", flush=True)
    P = pd.DataFrame(plan, columns=["table", "column", "old", "new", "rows"])
    print("\n" + (P.to_string(index=False) if len(P) else "nothing to change"))
    print(f"\nrows to change: {int(P['rows'].sum()) if len(P) else 0:,}")
    if not a.apply:
        print("DRY RUN - nothing changed. Re-run with --apply."); return
    if not len(P):
        return

    s3 = boto3.client("s3"); stamp = time.strftime("%Y%m%d_%H%M%S"); bk = f"{BACKUP}/{stamp}"
    for (t, col), d in backups.items():
        if len(d):
            buf = io.BytesIO(); d.to_parquet(buf, index=False)
            s3.put_object(Bucket=BUCKET, Key=f"{bk}/{t}__{col}.parquet", Body=buf.getvalue())
    s3.put_object(Bucket=BUCKET, Key=f"{bk}/plan.json", Body=json.dumps(plan, indent=1).encode())
    print(f"backup: s3://{BUCKET}/{bk}/", flush=True)

    with engine.begin() as c:
        c.execute(text("SET LOCAL statement_timeout = '3600s'"))
        for (t, col), d in backups.items():
            if not len(d):
                continue
            w, new = cond(col)
            n = c.execute(text(f'UPDATE {sch}."{t}" SET {col} = {new} WHERE {w}')).rowcount
            print(f"   updated {t}.{col:<20} {n:>8,}", flush=True)
            if n != len(d):
                raise SystemExit(f"STOP: {t}.{col} updated {n} != counted {len(d)} -> ROLLBACK, nothing changed")
        for (t, col) in backups:
            w, _ = cond(col)
            left = c.execute(text(f'SELECT count(*) FROM {sch}."{t}" WHERE {w}')).scalar()
            if left:
                raise SystemExit(f"STOP: {t}.{col} still has {left} variant rows -> ROLLBACK")
    print(f"DONE: committed. Backup s3://{BUCKET}/{bk}/  (silver code standardizes new pushes: silver/common/road.py)")


if __name__ == "__main__":
    main()
