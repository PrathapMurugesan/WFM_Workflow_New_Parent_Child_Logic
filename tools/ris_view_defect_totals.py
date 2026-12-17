"""Read-only: total_defects_ca of ris_view_kpi in prod - overall, per defect_type, per defect_type x pavement_type,
per status, per phase/cycle. Rows with defect_type 'Total' (the per-survey sum the view also carries) are shown
separately and NOT added into the overall, so nothing is counted twice.

  python tools/ris_view_defect_totals.py [--out ris_view_defect_totals]
Outputs CSVs: <out>_by_type.csv, <out>_by_type_pavement.csv, <out>_by_status.csv, <out>_by_cycle.csv
"""

import argparse
import sys
from pathlib import Path

import pandas as pd
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "push_silver"))
from dhms_push import config  # noqa: E402

AGG = ("count(*) AS rows, count(DISTINCT upc) AS upcs, "
       "sum(total_defects_ca) AS total_defects_ca, round(sum(affected_length_ca_km)::numeric, 3) AS affected_km")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="ris_view_defect_totals")
    ap.add_argument("--table", default="ris_view_kpi")
    a = ap.parse_args()
    pd.set_option("display.width", 250); pd.set_option("display.max_columns", 20); pd.set_option("display.max_rows", 500)
    dbs = config.load_db_settings(); sch = dbs.schema
    print(f"DB {dbs.name} schema {sch} table {a.table}")
    t = f'{sch}."{a.table}"'
    not_total = "coalesce(defect_type, '') <> 'Total'"
    q = {
        "overall (defect types, without the 'Total' rows)": f"SELECT {AGG} FROM {t} WHERE {not_total}",
        "'Total' rows (should equal the overall)": f"SELECT {AGG} FROM {t} WHERE defect_type = 'Total'",
        "by_type": f"SELECT defect_type, {AGG} FROM {t} GROUP BY 1 ORDER BY 1",
        "by_type_pavement": f"SELECT defect_type, pavement_type, {AGG} FROM {t} GROUP BY 1, 2 ORDER BY 1, 2",
        "by_status": f"SELECT defect_type, status, {AGG} FROM {t} GROUP BY 1, 2 ORDER BY 1, 2",
        "by_cycle": f"SELECT phase, cycle, defect_type, {AGG} FROM {t} GROUP BY 1, 2, 3 ORDER BY 1, 2, 3",
    }
    with config.get_engine(dbs).connect() as c:
        c.execute(text("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY"))
        for name, sql in q.items():
            d = pd.read_sql(text(sql), c)
            print(f"\n== {name}\n{d.to_string(index=False)}")
            if name.startswith("by_"):
                d.to_csv(f"{a.out}_{name}.csv", index=False)
    print(f"\nfiles: {a.out}_by_type.csv, _by_type_pavement.csv, _by_status.csv, _by_cycle.csv   (read only)")


if __name__ == "__main__":
    main()
