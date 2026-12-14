"""One CSV from the verify_open run: one line per survey, every check as columns, plus the master recheck lines.

    python merge_verify.py --surveys surveys/all_prod_765.txt --dir reports/verify_open_<date> --out <csv>
"""
import argparse, os, re, sys
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from batch_push import read_surveys, key_of  # noqa: E402


def K(u, p, c):
    return key_of(u, str(p).strip(), str(c).strip())


def verdicts(log):
    out, on = {}, False
    if not os.path.exists(log):
        return out
    for line in open(log, encoding="utf-8", errors="replace"):
        if line.startswith("SUMMARY"):
            on = True
            continue
        m = re.match(r"^  (\S+)\s+P(\S+?)C(\S+)\s+(.*)$", line.rstrip("\n")) if on else None
        if m:
            out[K(m.group(1), m.group(2), m.group(3))] = m.group(4).strip()
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--surveys", required=True)
    ap.add_argument("--dir", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    d = a.dir
    rd = lambda f: pd.read_csv(os.path.join(d, f), dtype=str) if os.path.exists(os.path.join(d, f)) else pd.DataFrame()

    cov = {K(r.upc, r.phase, r.cycle): r for r in rd("coverage.csv").itertuples()}
    dup = {K(r.upc, r.phase, r.cycle): r.group for r in rd("duplicates.csv").itertuples()}
    geo = {K(r.upc, r.phase, r.cycle): r for r in rd("geometry.csv").itertuples()}
    ids = {K(r.upc, r.phase, r.cycle): r for r in rd(os.path.join("ids", "check_ids_summary.csv")).itertuples()}
    refs = verdicts(os.path.join(d, "refs_recheck.log"))
    idsv = verdicts(os.path.join(d, "ids_silver.log"))

    rows = []
    for s in read_surveys(a.surveys):
        k = K(s["upc"], s["phase"], s["cycle"])
        c, g, i = cov.get(k), geo.get(k), ids.get(k)
        r = {"zone": s["zone"], "phase": s["phase"], "cycle": s["cycle"], "upc": s["upc"],
             "survey_upc": s.get("survey_upc", ""),
             "silver_coverage": getattr(c, "result", ""), "parent_rows": getattr(c, "parent_rows", ""),
             "km_in_silver": getattr(c, "km", ""), "chainage_from": getattr(c, "chainage_from", ""),
             "chainage_to": getattr(c, "chainage_to", ""), "sides": getattr(c, "sides", ""),
             "duplicate_group": dup.get(k, ""),
             "geometry_child": getattr(g, "result", ""), "geometry_silver_rows": getattr(g, "silver_rows", ""),
             "geometry_db_rows": getattr(g, "db_rows", ""),
             "defect_refs_recheck": refs.get(k, ""),
             "id_check_defect_ids": idsv.get(k, ""), "id_check_project_ids": getattr(i, "result", "")}
        issues = []
        if r["silver_coverage"] not in ("", "OK"):
            issues.append({"STUB": "silver is dummy data (<1 km)", "CHAINAGE_APART": "chainage does not overlap other cycles",
                           "NO_SILVER_ROUGHNESS": "no roughness in silver"}.get(r["silver_coverage"], r["silver_coverage"]))
        if r["duplicate_group"]:
            issues.append("same silver data as another UPC")
        if r["geometry_child"] not in ("", "OK"):
            issues.append(f"geometry_child {r['geometry_child']}")
        v = r["defect_refs_recheck"]
        if v and not v.startswith("OK"):
            issues.append("DHMS defect refs still missing" if "NO_REFERENCES" in v else f"defect refs: {v}")
        elif "REFS_MISSING" in v:
            issues.append("some DHMS defect refs still missing")
        for col in ("id_check_defect_ids", "id_check_project_ids"):
            if r[col] and not r[col].startswith("OK"):
                issues.append(f"{col}: {r[col]}")
        r["open_issue"] = " / ".join(issues)
        r["result"] = "OK" if not issues else "CHECK"
        rows.append(r)

    for m in rd("master.csv").itertuples():
        rows.append({"upc": m.upc, "result": "OK" if str(m.found).lower() == "true" else "CHECK",
                     "open_issue": "" if str(m.found).lower() == "true" else "UPC not in master_upc_project (DHMS to add)",
                     "silver_coverage": "master recheck: " + str(m.how)})
    df = pd.DataFrame(rows)
    df.to_csv(a.out, index=False)
    print(f"{len(df)} lines -> {a.out}")
    print("result:", df["result"].value_counts().to_dict())
    for col in ("silver_coverage", "geometry_child", "defect_refs_recheck", "id_check_project_ids"):
        print(f"  {col:22s}", df[col].fillna("").str.replace(r" \(.*", "", regex=True).value_counts().to_dict())


if __name__ == "__main__":
    main()
