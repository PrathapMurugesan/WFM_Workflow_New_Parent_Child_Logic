"""Read-only: surveys pushed under one UPC whose Correct_FinalUPC (mapped) is another UPC (tools/finalupc_fix_list.csv).

For each survey (zone, phase, cycle, pushed UPC) it shows how the rows can be told apart per target UPC:
  S3 silver   the folder(s) of the pushed UPC / target UPCs (also combined folders that contain them), and per table
              the rows by upc_code and by id prefix (<UPC>_P<p>C<c>: multi-stretch silver ids carry the stretch's
              own UPC), plus the geometry_parent rows (one per stretch) with chainage and lat/long
  prod DB     the same counts per table (one GROUP BY query per table for all UPCs of the list, read only)
  master      master_upc_project rows of every UPC (name, length, start/end lat-long, alternate_upcs)
and a per-row summary: rows whose id already carries the target UPC (S3 / DB), rows under upc_code = target.
Then the fix is: by id prefix (ids already per stretch -> rewrite upc/upc_code/project_id) or by chainage, or a plain
re-key (single stretch). Nothing is changed.

  python tools/check_finalupc_list.py                      # whole list
  python tools/check_finalupc_list.py --only N/04007/11001/MH --no-db
Outputs <out>_summary.csv, <out>_counts.csv (long: source, survey, table, column, value, rows), <out>_stretches.csv,
<out>_master.csv.
"""

import argparse
import io
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import boto3
import pandas as pd
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "push_silver"))
sys.path.insert(0, str(ROOT / "tools"))
from dhms_push import config  # noqa: E402
from check_upc_rekey import BUCKET, SILVER, key, und  # noqa: E402

PRE = re.compile(r"^(.+?)_P(\d)_?C(\d)(?:_|$)")
DEFECT_TABLES = ("master_roughness_child_10m", "master_rutting_child_10m", "master_roughness_parent", "master_pothole",
                 "master_ravelling_10m", "master_cracking_child_10m", "geometry_child", "master_chainage")


def folders_for(s3, zone, ph, cy, upcs):
    """UPC=<...> folders under the cycle whose name contains one of the UPCs (letters/digits compare)."""
    pre = f"{SILVER}/Zone={zone}/Phase={ph}/Cycle={cy}/"
    out = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=pre + "UPC=", Delimiter="/"):
        for p in page.get("CommonPrefixes", []):
            name = key(p["Prefix"][len(pre) + 4:].rstrip("/"))
            if any(key(u) in name for u in upcs):
                out.append(p["Prefix"])
    return out


def id_prefix(v):
    m = PRE.match(str(v))
    return f"{key(m.group(1))}|P{m.group(2)}C{m.group(3)}" if m else "(no prefix)"


def s3_part(s3, sv, upcs, counts, stretches):
    zone, ph, cy, pushed = sv
    for f in folders_for(s3, zone, ph, cy, upcs):
        fname = f.rstrip("/").rsplit("/", 1)[-1]
        keys = [o["Key"] for pg in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=f + "dlm_kpi_new/")
                for o in pg.get("Contents", []) if o["Key"].endswith(".parquet")]
        for k in keys:
            t = Path(k).stem
            d = pd.read_parquet(io.BytesIO(s3.get_object(Bucket=BUCKET, Key=k)["Body"].read()))
            base = {"source": "s3", "survey": f"{pushed} P{ph}C{cy}", "folder": fname, "table": t}
            counts.append({**base, "column": "rows", "value": "", "rows": len(d)})
            for c in ("upc_code", "upc"):
                if c in d.columns:
                    for v, n in d[c].astype(str).map(key).value_counts().items():
                        counts.append({**base, "column": c, "value": v, "rows": int(n)})
            if "id" in d.columns:
                for v, n in d["id"].map(id_prefix).value_counts().items():
                    counts.append({**base, "column": "id_prefix", "value": v, "rows": int(n)})
            if t == "geometry_parent":
                for _, r in d.iterrows():
                    stretches.append({**base, **{c: r[c] for c in ["id", "upc", "start_chainage", "end_chainage",
                                                                     "start_lat", "start_long", "end_lat", "end_long"]
                                                 if c in d.columns}})
            elif t in ("master_roughness_child_10m", "master_chainage") and "start_chainage" in d.columns and "id" in d.columns:
                # chainage range per id prefix (which stretch covers which km)
                g = d.assign(p=d["id"].map(id_prefix)).groupby("p")["start_chainage"].agg(["min", "max", "count"])
                for p, r in g.iterrows():
                    stretches.append({**base, "id": f"(rows of {p})", "start_chainage": r["min"], "end_chainage": r["max"],
                                      "rows": int(r["count"])})


def db_part(engine, sch, t, cols, forms_all):
    """GROUP BY upc_code (if any), id prefix (or parent_id prefix for geometry_child): one read-only query."""
    t0 = time.time()
    idc = "parent_id" if t == "geometry_child" else "id"
    ucol = "upc_code" if "upc_code" in cols else ("upc" if "upc" in cols else None)
    sel = f"{ucol}::text AS u, " if ucol else "NULL AS u, "
    if ucol:
        where, p = f"upper(regexp_replace({ucol}::text, '[^A-Za-z0-9]', '', 'g')) = ANY(CAST(:p AS text[]))", forms_all
    else:
        where = f"upper(regexp_replace(substring({idc}::text from '^(.+?)_P[0-9]_?C[0-9]'), '[^A-Za-z0-9]', '', 'g')) = ANY(CAST(:p AS text[]))"
        p = forms_all
    sql = (f"SELECT {sel} substring({idc}::text from '^(.+?_P[0-9]_?C[0-9])') AS pre, count(*) AS n "
           f'FROM {sch}."{t}" WHERE {where} GROUP BY 1, 2')
    with engine.connect() as c:
        c.execute(text("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY"))
        c.execute(text("SET statement_timeout = '3600s'"))
        d = pd.read_sql(text(sql), c, params={"p": p})
    return t, d, time.time() - t0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", default=str(ROOT / "tools" / "finalupc_fix_list.csv"))
    ap.add_argument("--only", help="pushed UPC (FinalUPC_db_push) to check")
    ap.add_argument("--out", default="finalupc_check")
    ap.add_argument("--no-db", action="store_true"); ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--db-name", default="dhms_production")
    a = ap.parse_args()
    pd.set_option("display.width", 250); pd.set_option("display.max_columns", 30); pd.set_option("display.max_colwidth", 60)
    L = pd.read_csv(a.list, dtype=str)
    if a.only:
        L = L[L["FinalUPC_db_push"].map(key) == key(a.only)]
    surveys = L.groupby(["Zone", "Phase", "Cycle", "FinalUPC_db_push"])["Correct_FinalUPC"].apply(list).to_dict()
    print(f"{len(L)} list rows, {len(surveys)} pushed surveys")

    s3 = boto3.client("s3")
    counts, stretches = [], []
    for (zone, ph, cy, pushed), targets in surveys.items():
        print(f"  s3 {pushed} P{ph}C{cy} -> {', '.join(targets)}", flush=True)
        s3_part(s3, (zone, int(ph), int(cy), pushed), [pushed] + targets, counts, stretches)

    allu = sorted({u for u in L["FinalUPC_db_push"]} | {u for u in L["Correct_FinalUPC"]})
    if not a.no_db:
        dbs = config.load_db_settings(); sch = dbs.schema
        print(f"DB {dbs.name} schema {sch}", flush=True)
        if dbs.name != a.db_name:
            sys.exit(f"STOP: .env points to {dbs.name}, expected {a.db_name}")
        engine = config.get_engine(dbs)
        with engine.connect() as c:
            c.execute(text("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY"))
            cols = pd.read_sql(text("SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = :s"),
                               c, params={"s": sch})
            tcols = cols.groupby("table_name")["column_name"].apply(set).to_dict()
            mup = pd.read_sql(text(f"SELECT * FROM {sch}.master_upc_project"), c)
        m = mup[mup["upc"].map(key).isin({key(u) for u in allu})]
        keepc = [c for c in ["upc", "project_name", "length_km", "lane_length_km", "start_lat", "start_lng", "end_lat",
                             "end_lng", "alternate_upcs", "is_active", "current_stage"] if c in m.columns]
        m[keepc].sort_values("upc").to_csv(f"{a.out}_master.csv", index=False)
        print("\nmaster_upc_project:\n" + m[keepc].sort_values("upc").to_string(index=False))
        missing = [u for u in allu if key(u) not in set(m["upc"].map(key))]
        if missing:
            print(f"NOT in master_upc_project: {', '.join(missing)}")
        s3_tabs = {r["table"] for r in counts}
        tabs = sorted(t for t in s3_tabs | {"geometry_parent", "geometry_child"} if t in tcols and "id" in tcols[t])
        forms_all = sorted({key(u) for u in allu})
        print(f"\nreading {len(tabs)} prod tables (GROUP BY, read only) ...", flush=True)
        with ThreadPoolExecutor(max_workers=a.workers) as ex:
            for f in as_completed([ex.submit(db_part, engine, sch, t, tcols[t], forms_all) for t in tabs]):
                t, d, sec = f.result()
                print(f"   db {t:<32} {int(d['n'].sum()):>11,} rows  ({sec:.0f}s)", flush=True)
                for _, r in d.iterrows():
                    pre = id_prefix(r["pre"] + "_") if r["pre"] else "(no prefix)"
                    counts.append({"source": "db", "survey": "", "folder": "", "table": t, "column": "upc_code|id_prefix",
                                   "value": f"{key(r['u']) if r['u'] else '-'} || {pre}", "rows": int(r["n"])})

    C = pd.DataFrame(counts); C.to_csv(f"{a.out}_counts.csv", index=False)
    S = pd.DataFrame(stretches); S.to_csv(f"{a.out}_stretches.csv", index=False)

    # ---- summary per list row
    out = []
    for _, r in L.iterrows():
        ph, cy, pushed, tgt = r["Phase"], r["Cycle"], r["FinalUPC_db_push"], r["Correct_FinalUPC"]
        sv = f"{pushed} P{ph}C{cy}"; pc = f"P{ph}C{cy}"
        s = C[(C.source == "s3") & (C.survey == sv)] if len(C) else C
        o = {"S_No": r["S_No"], "zone": r["Zone"], "survey": sv, "target": tgt, "multi": r["Is_Multi_Stretch"],
             "s3_folders": ";".join(sorted(set(s["folder"]))) if len(s) else "",
             "s3_10m_rows_total": int(s[(s.table == "master_roughness_child_10m") & (s.column == "rows")]["rows"].sum()) if len(s) else 0,
             "s3_10m_rows_id_target": int(s[(s.table == "master_roughness_child_10m") & (s.column == "id_prefix")
                                           & (s.value == f"{key(tgt)}|{pc}")]["rows"].sum()) if len(s) else 0,
             "s3_10m_rows_id_pushed": int(s[(s.table == "master_roughness_child_10m") & (s.column == "id_prefix")
                                           & (s.value == f"{key(pushed)}|{pc}")]["rows"].sum()) if len(s) else 0}
        if not a.no_db and len(C):
            d = C[(C.source == "db") & (C.table == "master_roughness_child_10m")]
            val = d["value"].str.split(r" \|\| ", expand=True) if len(d) else pd.DataFrame(columns=[0, 1])
            d = d.assign(u=val[0] if len(d) else [], p=val[1] if len(d) else [])
            o["db_10m_upc_pushed_id_target"] = int(d[(d.u == key(pushed)) & (d.p == f"{key(tgt)}|{pc}")]["rows"].sum())
            o["db_10m_upc_pushed_id_pushed"] = int(d[(d.u == key(pushed)) & (d.p == f"{key(pushed)}|{pc}")]["rows"].sum())
            o["db_10m_upc_target_this_cycle"] = int(d[(d.u == key(tgt)) & d.p.str.endswith(f"|{pc}")]["rows"].sum())
        if not o["s3_folders"]:
            o["fix"] = "NO S3 silver folder found (pushed or target UPC)"
        elif o["s3_10m_rows_id_target"]:
            o["fix"] = "split by id prefix (ids already carry the target UPC)"
        elif r["Is_Multi_Stretch"] == "No":
            o["fix"] = "re-key whole survey"
        else:
            o["fix"] = "CHECK: target UPC not in the ids -> split by chainage (see stretches)"
        out.append(o)
    R = pd.DataFrame(out); R.to_csv(f"{a.out}_summary.csv", index=False)
    print("\n" + R.to_string(index=False))
    if len(S):
        print("\nstretches (geometry_parent rows and 10m chainage per id prefix):\n" + S.drop(columns=["source"]).to_string(index=False))
    print(f"\nfiles: {a.out}_summary.csv, _counts.csv, _stretches.csv" + ("" if a.no_db else ", _master.csv") + "   (nothing changed)")


if __name__ == "__main__":
    main()
