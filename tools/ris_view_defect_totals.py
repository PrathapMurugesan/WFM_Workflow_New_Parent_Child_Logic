"""Read-only: total_defects_ca of ris_view_kpi in prod - overall, per defect_type, per defect_type x pavement_type,
per status, per phase/cycle, per UPC (CSV); only the columns the table has. Rows with defect_type 'Total' (the per-survey sum the view also carries) are shown
separately and NOT added into the overall, so nothing is counted twice.

  python tools/ris_view_defect_totals.py [--out ris_view_defect_totals]
Outputs CSVs: <out>_by_type.csv, <out>_by_type_pavement.csv, <out>_by_status.csv, <out>_by_cycle.csv
"""

import argparse
import re
import sys
from pathlib import Path

import pandas as pd
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "push_silver"))
from dhms_push import config  # noqa: E402

def agg(cols):
    """count / distinct upcs / sums of the count and length columns the table has."""
    a = ["count(*) AS rows"] + (["count(DISTINCT upc) AS upcs"] if "upc" in cols else [])
    for c in ("total_defects_ca", "total_defects", "affected_length_ca_km", "affected_length_ca_m"):
        if c in cols:
            a.append(f"round(sum({c})::numeric, 3) AS {c}")
    return ", ".join(a)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="ris_view_defect_totals")
    ap.add_argument("--table", default="ris_view_kpi")
    a = ap.parse_args()
    pd.set_option("display.width", 250); pd.set_option("display.max_columns", 20); pd.set_option("display.max_rows", 500)
    dbs = config.load_db_settings(); sch = dbs.schema
    print(f"DB {dbs.name} schema {sch} table {a.table}")
    t = f'{sch}."{a.table}"'
    with config.get_engine(dbs).connect() as c:
        c.execute(text("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY"))
        cols = list(pd.read_sql(text("SELECT column_name FROM information_schema.columns WHERE table_schema = :s "
                                     "AND table_name = :t ORDER BY ordinal_position"), c,
                                params={"s": sch, "t": a.table})["column_name"])
        print("columns: " + ", ".join(cols))
        A = agg(cols)
        not_total = "coalesce(defect_type::text, '') <> 'Total'"
        q = {"overall (defect types, without the 'Total' rows)": ([], f"WHERE {not_total}"),
             "'Total' rows (should equal the overall)": ([], "WHERE defect_type::text = 'Total'"),
             "by_type": (["defect_type"], "")}
        extra = [x for x in cols if re.search(r"pavement|asset|surface", x) and not x.endswith("_id")]
        if extra:
            q["by_type_" + extra[0]] = (["defect_type", extra[0]], "")
        for g in (["defect_type", "status"], ["phase", "cycle", "defect_type"], ["upc", "phase", "cycle", "defect_type"]):
            if all(x in cols for x in g):
                q["by_" + "_".join(x for x in g if x != "defect_type") or "by_type"] = (g, "")
        files = []
        for name, (g, w) in q.items():
            gs = ", ".join(g)
            sql = (f"SELECT {gs + ', ' if g else ''}{A} FROM {t} {w}"
                   + (f" GROUP BY {', '.join(str(i + 1) for i in range(len(g)))} ORDER BY {gs}" if g else ""))
            d = pd.read_sql(text(sql), c)
            if name.startswith("by_"):
                d.to_csv(f"{a.out}_{name}.csv", index=False); files.append(f"{a.out}_{name}.csv")
            if name != "by_upc_phase_cycle":       # per-UPC table goes to the CSV only (long)
                print(f"\n== {name}\n{d.to_string(index=False)}")
            else:
                print(f"\n== {name}: {len(d):,} rows -> {a.out}_{name}.csv")
    print(f"\nfiles: {', '.join(files)}   (read only)")


if __name__ == "__main__":
    main()
