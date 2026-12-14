"""READ ONLY: the open-issue checks of the DLM push in one run (S3 silver + the database; nothing is written there).

    python verify_open_issues.py --surveys surveys/all_prod_765.txt --out reports/verify_open_<date>

Writes into --out:
  coverage.csv     every survey: roughness / rutting parent rows, sides, chainage range and km covered in silver
                   -> STUB (<= 2 parent rows or < 1 km: dummy data), CHAINAGE_APART (no overlap with the other
                   cycles of the same UPC), OK
  duplicates.csv   surveys of DIFFERENT UPCs whose silver roughness parent is identical (same rows and IRI values)
  geometry.csv     multi-stretch / --upc surveys: silver geometry_child rows vs the database rows of their parent ids
  master.csv       UPCs not found in the master on the last check: found now or not
  summary.txt      the counts of every check
"""
import argparse, hashlib, io, os, re, sys
from collections import defaultdict

import boto3
import pandas as pd
from sqlalchemy import text

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import functools  # noqa: E402
import batch_push  # noqa: E402
from batch_push import read_surveys, silver_of, key_of  # noqa: E402
batch_push._s3_folders = functools.lru_cache(maxsize=None)(batch_push._s3_folders)   # list each cycle folder once
from dhms_push import config  # noqa: E402
from dhms_push.project_ids import lookup_ids  # noqa: E402

MASTER_RECHECK = ["N/08061/01002/PB", "N/01007/04002/DL"]
s3 = boto3.client("s3")
_cache = {}


def read(folder, table):
    """silver <folder>/<table>.parquet or None"""
    key = (folder, table)
    if key not in _cache:
        b, k = folder[len("s3://"):].split("/", 1)
        try:
            _cache[key] = pd.read_parquet(io.BytesIO(s3.get_object(Bucket=b, Key=f"{k}/{table}.parquet")["Body"].read()))
        except Exception:  # noqa: BLE001
            _cache[key] = None
    return _cache[key]


def num(s):
    return pd.to_numeric(s, errors="coerce")


def under(u):
    return re.sub(r"[-/\s]+", "_", str(u)).upper()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--surveys", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    surveys = read_surveys(a.surveys)
    summary = []
    print(f"{len(surveys)} surveys", flush=True)

    # ---------------- 1. coverage + duplicate signature (silver only)
    cov, sig = [], defaultdict(list)
    for i, s in enumerate(surveys, 1):
        folder, _ = silver_of(s)
        row = {"zone": s["zone"], "phase": s["phase"], "cycle": s["cycle"], "upc": s["upc"],
               "survey_upc": s.get("survey_upc", ""), "silver": folder}
        rp = read(folder, "master_roughness_parent")
        if rp is None or not len(rp):
            row.update(result="NO_SILVER_ROUGHNESS")
        else:
            lo, hi = num(rp.get("start_chainage")).min(), num(rp.get("end_chainage")).max()
            side = sorted(rp["lane"].dropna().astype(str).unique()) if "lane" in rp else []
            km = round(abs(hi - lo) / 1000, 3) if pd.notna(lo) and pd.notna(hi) else None
            row.update(parent_rows=len(rp), sides="/".join(side), chainage_from=lo, chainage_to=hi, km=km,
                       result="STUB" if len(rp) <= 2 or (km is not None and km < 1) else "OK")
            vals = rp.get("iri_value")
            h = hashlib.md5((str(len(rp)) + "|" + ",".join(
                f"{v:.3f}" for v in sorted(num(vals).dropna()))).encode()).hexdigest() if vals is not None else None
            if h and len(rp) > 2:
                sig[h].append(s)
        cov.append(row)
        if i % 50 == 0:
            print(f"  coverage {i}/{len(surveys)}", flush=True)
    cv = pd.DataFrame(cov)
    # cycles of the same UPC that do not overlap at all
    cv["k"] = [key_of(u, 0, 0)[0] for u in cv["upc"]]
    for k, g in cv[(cv["result"] == "OK") & cv["chainage_from"].notna() & cv["chainage_to"].notna()].groupby("k"):
        if len(g) < 2:
            continue
        for idx, r in g.iterrows():
            others = g.drop(idx)
            lo, hi = sorted([r["chainage_from"], r["chainage_to"]])
            overlap = any(max(lo, min(o["chainage_from"], o["chainage_to"])) < min(hi, max(o["chainage_from"], o["chainage_to"]))
                          for _, o in others.iterrows())
            if not overlap:
                cv.loc[idx, "result"] = "CHAINAGE_APART"
    cv.drop(columns="k").to_csv(os.path.join(a.out, "coverage.csv"), index=False)
    summary.append("coverage   " + str(cv["result"].value_counts().to_dict()))
    for _, r in cv[cv["result"] != "OK"].iterrows():
        summary.append(f"   {r['result']:15s} {r['upc']} P{r['phase']}C{r['cycle']}  rows {r.get('parent_rows')}  "
                       f"km {r.get('km')}  {r.get('chainage_from')} -> {r.get('chainage_to')}  {r.get('sides')}")

    dup = []
    for h, group in sig.items():
        if len({key_of(s["upc"], 0, 0)[0] for s in group}) > 1:
            for s in group:
                dup.append({"group": h[:8], "upc": s["upc"], "phase": s["phase"], "cycle": s["cycle"]})
    pd.DataFrame(dup, columns=["group", "upc", "phase", "cycle"]).to_csv(os.path.join(a.out, "duplicates.csv"), index=False)
    summary.append(f"duplicates {len({d['group'] for d in dup})} group(s), {len(dup)} surveys")
    for d in dup:
        summary.append(f"   group {d['group']}  {d['upc']} P{d['phase']}C{d['cycle']}")
    print("\n".join(summary), flush=True)

    # ---------------- 2. database checks
    db = config.load_db_settings()
    with config.get_engine(db).connect() as c:
        c.execute(text("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY"))
        # master
        ms = []
        for u in MASTER_RECHECK:
            m = lookup_ids(c, db.schema, db.master_table, u)
            ms.append({"upc": u, "found": m["found"], "how": m["how"]})
        pd.DataFrame(ms).to_csv(os.path.join(a.out, "master.csv"), index=False)
        summary.append("master     " + "; ".join(f"{m['upc']} {'FOUND' if m['found'] else 'NOT FOUND'}" for m in ms))

        # geometry_child of multi-stretch / --upc surveys
        geo = []
        multi = [s for s in surveys if s.get("survey_upc")]
        print(f"geometry_child check: {len(multi)} surveys with a survey UPC", flush=True)
        for s in multi:
            folder, _ = silver_of(s)
            gc = read(folder, "geometry_child")
            row = {"upc": s["upc"], "phase": s["phase"], "cycle": s["cycle"], "survey_upc": s["survey_upc"],
                   "silver_rows": 0 if gc is None else len(gc)}
            if gc is None or not len(gc) or "parent_id" not in gc:
                row.update(db_rows=None, result="NO_SILVER_GEOMETRY_CHILD")
                geo.append(row)
                continue
            fold_upc = folder.rstrip("/").split("/")[-2].replace("UPC=", "")
            cand = set()
            for v in gc["parent_id"].dropna().astype(str).unique():
                for w in {v, v.replace(fold_upc, under(s["upc"]))}:
                    cand.add(w)
                    if not re.search(r"_P\d+_?C\d+_geometry_parent$", w):
                        cand.add(re.sub(r"_geometry_parent$", f"_P{s['phase']}C{s['cycle']}_geometry_parent", w))
            n = c.execute(text(f'SELECT COUNT(*) FROM "{db.schema}".geometry_child WHERE parent_id = ANY(:ids)'),
                          {"ids": sorted(cand)}).scalar()
            row.update(db_rows=n, parent_ids=" | ".join(sorted(cand))[:500],
                       result="OK" if n == len(gc) else ("MISSING" if n < len(gc) else "MORE_IN_DB"))
            geo.append(row)
        gd = pd.DataFrame(geo)
        gd.to_csv(os.path.join(a.out, "geometry.csv"), index=False)
        summary.append("geometry   " + str(gd["result"].value_counts().to_dict() if len(gd) else {}))
        for _, r in gd[gd["result"] != "OK"].iterrows():
            summary.append(f"   {r['result']:15s} {r['upc']} P{r['phase']}C{r['cycle']}  silver {r['silver_rows']}  db {r['db_rows']}")

    open(os.path.join(a.out, "summary.txt"), "w", encoding="utf-8").write("\n".join(summary) + "\n")
    print("\n".join(summary))


if __name__ == "__main__":
    main()
