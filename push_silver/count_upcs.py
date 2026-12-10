"""Read-only: the distinct UPCs in database tables, with their row counts (and phase / cycle when the table has them).

    python count_upcs.py                                        # geometry_parent + master_roughness_parent
    python count_upcs.py --tables geometry_parent,master_pothole --out reports/upcs

Uses the DB settings of the environment (run it through ../logs/manual/with_env.py for prod). The UPC column is the
first of config.UPC_COLUMNS the table has (upc_code, upc). UPCs are also counted ignoring case and - / _ , so
N_01001_06001_GJ and N/01001/06001/GJ are one UPC. Writes <out>/<table>_upcs.csv.
"""

import argparse
import os
import re
from datetime import datetime

import pandas as pd
from sqlalchemy import text

from dhms_push import config


def main() -> int:
    ap = argparse.ArgumentParser(description="Distinct UPCs per table (read-only)")
    ap.add_argument("--tables", default="geometry_parent,master_roughness_parent")
    ap.add_argument("--out", default=os.path.join("reports", f"upcs_{datetime.now():%Y%m%d_%H%M%S}"))
    a = ap.parse_args()

    db = config.load_db_settings()
    os.makedirs(a.out, exist_ok=True)
    engine = config.get_engine(db)
    print(f"database {db.name} | schema {db.schema} | read-only\n")
    with engine.connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        for table in [t.strip() for t in a.tables.split(",") if t.strip()]:
            cols = [r[0] for r in conn.execute(text(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = :s AND table_name = :t"),
                {"s": db.schema, "t": table})]
            ucol = next((c for c in config.UPC_COLUMNS if c in cols), None)
            if ucol is None:
                print(f"== {table}: no UPC column ({', '.join(config.UPC_COLUMNS)}) - skipped\n")
                continue
            extra = [c for c in config.SURVEY_COLUMNS if c in cols]
            sel = ", ".join([f'"{ucol}"'] + [f'"{c}"' for c in extra])
            df = pd.read_sql(text(f'SELECT {sel}, count(*) AS rows FROM "{db.schema}"."{table}" '
                                  f'GROUP BY {sel} ORDER BY {sel}'), conn)
            df["upc_key"] = df[ucol].map(lambda v: re.sub(r"[^0-9a-z]", "", str(v).lower()))
            per_upc = (df.groupby("upc_key")
                         .agg(upc=(ucol, lambda s: " | ".join(sorted({str(v) for v in s}))), rows=("rows", "sum"),
                              **({"surveys": ("rows", "size")} if extra else {}))
                         .reset_index(drop=True).sort_values("upc"))
            if extra:
                pc = df.assign(pc="P" + df[extra[0]].astype(str) + ("C" + df[extra[1]].astype(str) if len(extra) > 1 else ""))
                per_upc["phase_cycle"] = per_upc["upc"].map(
                    lambda u: ", ".join(pc[pc[ucol].astype(str).isin(u.split(" | "))]["pc"]))
            print(f"== {table} (column {ucol}): {df[ucol].nunique()} distinct values, "
                  f"{len(per_upc)} unique UPCs (ignoring case and - / _), {int(df['rows'].sum()):,} rows")
            with pd.option_context("display.max_rows", None, "display.width", 250, "display.max_colwidth", 80):
                print(per_upc.to_string(index=False))
            f = os.path.join(a.out, f"{table}_upcs.csv")
            per_upc.to_csv(f, index=False)
            print(f"-> {f}\n")
    engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
