"""Which UPCs of the 'Populated in Silver' list are NOT in master_upc_project of the database (read-only).

A UPC counts as found the same way the push finds it (dhms_push/project_ids.py): on `upc`, else on
`alternate_upcs`, ignoring case and / - _ separators. For a missing UPC the Survey_UPC is also looked up.

    python check_master_upcs.py                                   # surveys/populated_in_silver.csv
    python check_master_upcs.py --ro "RO Nagpur" --out reports/master_nagpur.csv

Prints a per-RO summary and the missing UPCs per RO; writes one row per survey to --out.
"""

import argparse
import os
import re

import pandas as pd
from sqlalchemy import text

from dhms_push import config
from dhms_push.project_ids import upc_key


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--list", default="surveys/populated_in_silver.csv",
                    help="CSV with RO,Zone,Phase,Cycle,UPC,Survey_UPC (from the Status_List sheet)")
    ap.add_argument("--ro", action="append", help="only this RO (repeatable), e.g. 'RO Nagpur'")
    ap.add_argument("--out", default="reports/check_master_upcs.csv")
    a = ap.parse_args()

    s = pd.read_csv(a.list, dtype=str).fillna("")
    if a.ro:
        want = {r.strip().lower() for r in a.ro}
        s = s[s["RO"].str.strip().str.lower().isin(want) | s["RO"].str.lower().str.replace("ro ", "").isin(want)]

    db = config.load_db_settings()
    with config.get_engine(db).connect() as c:
        c.execute(text("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY"))
        m = pd.read_sql(text(f'SELECT * FROM "{db.schema}"."{db.master_table}"'), c)
    print(f"db {db.name} | {db.schema}.{db.master_table}: {len(m):,} rows | {len(s)} surveys, "
          f"{s['UPC'].nunique()} UPCs")

    main_keys = {}
    for v in m.get(config.MASTER_UPC_COLUMN, pd.Series(dtype=str)).dropna():
        main_keys.setdefault(upc_key(v), str(v))
    alt_keys = {}
    for v, alts in zip(m.get(config.MASTER_UPC_COLUMN, pd.Series([""] * len(m))),
                       m.get(config.MASTER_ALT_UPC_COLUMN, pd.Series([""] * len(m)))):
        for x in re.split(r"[\n,;|]+", "" if pd.isna(alts) else str(alts)):
            if x.strip():
                alt_keys.setdefault(upc_key(x), str(v))

    def find(u):
        if not u:
            return "", ""
        k = upc_key(u)
        if k in main_keys:
            return "upc", main_keys[k]
        if k in alt_keys:
            return "alternate_upcs", alt_keys[k]
        return "", ""

    rows = []
    for _, r in s.iterrows():
        how, hit = find(r["UPC"])
        shows, shit = ("", "")
        if r["Survey_UPC"] and upc_key(r["Survey_UPC"]) != upc_key(r["UPC"]):
            # a multi-stretch Survey_UPC lists several UPCs: all must be in the master
            parts = [p for p in re.split(r"[;,\n|]+", r["Survey_UPC"]) if p.strip()]
            res = [find(p.strip()) for p in parts]
            shows = "yes" if all(h for h, _ in res) else "no (" + ";".join(
                p.strip() for p, (h, _) in zip(parts, res) if not h) + ")"
        rows.append({"ro": r["RO"], "zone": r["Zone"], "phase": r["Phase"], "cycle": r["Cycle"], "upc": r["UPC"],
                     "survey_upc": r["Survey_UPC"], "in_master": "yes" if how else "NO", "matched_on": how,
                     "master_upc": hit, "survey_upc_in_master": shows})
    out = pd.DataFrame(rows)
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    out.to_csv(a.out, index=False)

    u = out.drop_duplicates(["ro", "upc"])
    summ = (out.groupby("ro").agg(surveys=("upc", "size"),
                                  surveys_missing=("in_master", lambda x: (x == "NO").sum()))
            .join(u.groupby("ro").agg(upcs=("upc", "size"),
                                      upcs_missing=("in_master", lambda x: (x == "NO").sum())))
            .sort_values("surveys", ascending=False))
    summ.loc["TOTAL"] = summ.sum()
    print("\n== per RO")
    print(summ[["surveys", "surveys_missing", "upcs", "upcs_missing"]].to_string())

    miss = out[out["in_master"] == "NO"]
    print(f"\n== UPCs NOT in {db.master_table} ({miss['upc'].nunique()} UPCs, {len(miss)} surveys)")
    for ro, g in miss.groupby("ro"):
        print(f"\n{ro}")
        for upc, gg in g.groupby("upc"):
            pcs = " ".join(f"P{p}C{c}" for p, c in zip(gg["phase"], gg["cycle"]))
            su = gg[gg["survey_upc_in_master"] != ""]
            extra = "".join(sorted({f"  | survey_upc {x} in master: {y}"
                                    for x, y in zip(su["survey_upc"], su["survey_upc_in_master"])}))
            print(f"  {upc:<28} {pcs}{extra}")
    print(f"\nwritten {a.out}")


if __name__ == "__main__":
    main()
