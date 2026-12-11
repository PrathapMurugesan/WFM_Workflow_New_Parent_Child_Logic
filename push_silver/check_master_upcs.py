"""Which UPCs of the defect status list are NOT in master_upc_project of the database (read-only).

A UPC counts as found the same way the push finds it (dhms_push/project_ids.py): on `upc`, else on
`alternate_upcs`, ignoring case and / - _ separators. A survey is MAPPED when its UPC or any UPC of its
Survey_UPC (both fields may list several, separated by ; or ,) is in the master.
Default list: every row of the Status_List sheet (surveys/status_list_all.csv); the older
surveys/populated_in_silver.csv holds only the Populated-in-Silver rows.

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
    ap.add_argument("--list", default="surveys/status_list_all.csv",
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

    def split(v):
        return [p.strip() for p in re.split(r"[;,\n|]+", v or "") if p.strip()]

    def check(v):
        """(found parts 'part->master_upc (column)', missing parts) of a field that may list several UPCs."""
        ok, bad = [], []
        for p in split(v):
            how, hit = find(p)
            (ok if how else bad).append(f"{p}->{hit} ({how})" if how else p)
        return ok, bad

    rows = []
    for _, r in s.iterrows():
        u_ok, u_bad = check(r["UPC"])
        s_ok, s_bad = check(r["Survey_UPC"])
        # the survey is mapped when ANY of its UPCs (UPC field or Survey_UPC field) is in the master
        mapped = "upc" if u_ok else ("survey_upc" if s_ok else "NO")
        rows.append({"s_no": r.get("S_No", ""), "ro": r["RO"] or "(no RO)", "zone": r["Zone"],
                     "phase": r["Phase"], "cycle": r["Cycle"], "upc": r["UPC"], "survey_upc": r["Survey_UPC"],
                     "silver_status": r.get("Silver_Status", r.get("Silver Layer Status", "")),
                     "mapped": mapped, "upc_found": ";".join(u_ok), "upc_missing": ";".join(u_bad),
                     "survey_upc_found": ";".join(s_ok), "survey_upc_missing": ";".join(s_bad)})
    out = pd.DataFrame(rows)
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    out.to_csv(a.out, index=False)

    no = lambda x: (x == "NO").sum()
    u = out.drop_duplicates(["ro", "upc"])
    summ = (out.groupby("ro").agg(surveys=("upc", "size"), surveys_not_mapped=("mapped", no),
                                  via_survey_upc=("mapped", lambda x: (x == "survey_upc").sum()))
            .join(u.groupby("ro").agg(upcs=("upc", "size"), upcs_not_mapped=("mapped", no)))
            .sort_values("surveys", ascending=False))
    summ.loc["TOTAL"] = summ.sum()
    print("\n== per RO (mapped = the UPC or any Survey_UPC is in the master)")
    print(summ[["surveys", "surveys_not_mapped", "via_survey_upc", "upcs", "upcs_not_mapped"]].to_string())

    via = out[out["mapped"] == "survey_upc"]
    print(f"\n== mapped only through the Survey_UPC ({via['upc'].nunique()} UPCs, {len(via)} surveys)")
    for (ro, upc), g in via.groupby(["ro", "upc"]):
        pcs = " ".join(f"P{p}C{c}" for p, c in zip(g["phase"], g["cycle"]))
        print(f"  {ro:<22} {upc:<28} {pcs:<16} -> {';'.join(sorted(set(g['survey_upc_found'])))}")

    miss = out[out["mapped"] == "NO"]
    print(f"\n== NOT in {db.master_table}, neither UPC nor Survey_UPC ({miss['upc'].nunique()} UPCs, {len(miss)} surveys)")
    for (ro, upc), g in miss.groupby(["ro", "upc"]):
        pcs = " ".join(f"P{p}C{c}" for p, c in zip(g["phase"], g["cycle"]))
        su = ";".join(sorted(set(x for x in g["survey_upc"] if x)))
        st = ";".join(sorted(set(g["silver_status"])))
        print(f"  {ro:<22} {upc:<28} {pcs:<16} survey_upc: {su or '-'}  [{st}]")
    print(f"\nwritten {a.out}")


if __name__ == "__main__":
    main()
