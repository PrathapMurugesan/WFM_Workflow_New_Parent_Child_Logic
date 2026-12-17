"""Dry run: which UPCs have DIFFERENT geometry (GPS / chainage) in their different phases / cycles.

Prod keeps ONE geometry_parent per UPC (the survey pushed last), so where the surveys of a UPC were driven on a
different alignment / chainage, the other surveys show the wrong road. Before changing geometry to one set per
phase / cycle, this counts the UPCs where it matters. Read only.

Source: one prod 10 m table (default master_roughness_child_10m: every lane every 10 m, with chainage + lat/long),
ONE pass, aggregated in SQL per (upc, phase, cycle, lane, 1 km block): rows, mean lat/long, min/max chainage.
Per UPC with 2+ surveys, every survey is compared with the survey that has the most rows:
  dist_median_m / dist_p90_m  distance between the mean points of the same lane + km block (haversine)
  km_common_pct               share of the km blocks that both surveys have
  start / end chainage diff   difference of the survey's first / last chainage (m)
  lanes                       lane sets
Verdict per UPC: DIFFERENT when any survey has dist_median_m > --dist (25 m) or dist_p90_m > 4x --dist, or its
start/end chainage differs by more than --chainage (500 m), or km_common_pct < 80; else SAME. ONE_SURVEY = nothing
to compare.

  python tools/geometry_variance_check.py                         # writes geometry_variance_upc.csv + _survey.csv
Needs .env for prod (read only).
"""

import argparse
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "push_silver"))
from dhms_push import config  # noqa: E402


def pick(cols, *names):
    return next((n for n in names if n in cols), None)


def num(col):
    return f"CASE WHEN {col}::text ~ '^-?[0-9]+(\\.[0-9]+)?$' THEN {col}::text::double precision END"


def haversine(lat1, lon1, lat2, lon2):
    r = np.pi / 180
    a = np.sin((lat2 - lat1) * r / 2) ** 2 + np.cos(lat1 * r) * np.cos(lat2 * r) * np.sin((lon2 - lon1) * r / 2) ** 2
    return 2 * 6371000 * np.arcsin(np.sqrt(a))


def read_blocks(engine, sch, table):
    with engine.connect() as c:
        c.execute(text("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY"))
        c.execute(text("SET statement_timeout = '3600s'"))
        cols = {r[0] for r in c.execute(text("SELECT column_name FROM information_schema.columns "
                                             "WHERE table_schema = :s AND table_name = :t"), {"s": sch, "t": table})}
        lat = pick(cols, "start_lat", "start_latitude", "latitude")
        lon = pick(cols, "start_long", "start_longitude", "longitude")
        ch = pick(cols, "start_chainage", "chainage")
        ch2 = pick(cols, "end_chainage", "start_chainage", "chainage")
        lane = pick(cols, "lane", "lane_no")
        if not all([lat, lon, ch, lane]) or "upc_code" not in cols:
            sys.exit(f"{table}: needs upc_code, lane, chainage and lat/long columns; has {sorted(cols)}")
        print(f"{table}: lane={lane} chainage={ch}/{ch2} lat={lat} lon={lon}", flush=True)
        sql = f"""
            WITH r AS (
              SELECT upc_code, substring(id::text from '_P(\\d)_?C\\d_') AS ph, substring(id::text from '_P\\d_?C(\\d)_') AS cy,
                     {lane}::text AS lane, {num(ch)} AS ch, {num(ch2)} AS ch2, {num(lat)} AS lat, {num(lon)} AS lon
              FROM {sch}."{table}")
            SELECT upc_code, ph, cy, lane, floor(ch / 1000)::int AS km, count(*) AS n,
                   avg(lat) AS lat, avg(lon) AS lon, min(ch) AS ch_min, max(ch2) AS ch_max
            FROM r
            WHERE ph IS NOT NULL AND ch IS NOT NULL AND lat BETWEEN 5 AND 40 AND lon BETWEEN 65 AND 100
            GROUP BY 1, 2, 3, 4, 5"""
        t0 = time.time()
        d = pd.read_sql(text(sql), c)
    print(f"read {len(d):,} lane/km blocks in {time.time() - t0:.0f}s", flush=True)
    return d


def compare(d, dist, chain):
    d["survey"] = "P" + d["ph"].astype(str) + "C" + d["cy"].astype(str)
    per_survey, per_upc = [], []
    for upc, g in d.groupby("upc_code"):
        surveys = g.groupby("survey").agg(n=("n", "sum"), ch_min=("ch_min", "min"), ch_max=("ch_max", "max"),
                                          lanes=("lane", lambda s: ",".join(sorted(set(s)))),
                                          kms=("km", "nunique")).reset_index()
        if len(surveys) < 2:
            per_upc.append({"upc_code": upc, "surveys": surveys["survey"].iloc[0], "n_surveys": 1, "verdict": "ONE_SURVEY"})
            continue
        ref = surveys.sort_values("n", ascending=False).iloc[0]
        gr = g[g["survey"] == ref["survey"]].set_index(["lane", "km"])
        diff = False
        for _, s in surveys.iterrows():
            row = {"upc_code": upc, "survey": s["survey"], "reference": ref["survey"], "rows": int(s["n"]),
                   "ch_min": s["ch_min"], "ch_max": s["ch_max"], "lanes": s["lanes"],
                   "start_diff_m": abs(s["ch_min"] - ref["ch_min"]), "end_diff_m": abs(s["ch_max"] - ref["ch_max"])}
            if s["survey"] != ref["survey"]:
                gs = g[g["survey"] == s["survey"]].set_index(["lane", "km"])
                j = gs[["lat", "lon"]].join(gr[["lat", "lon"]].add_suffix("_ref"), how="inner")
                kms_s, kms_r = set(gs.index.get_level_values(1)), set(gr.index.get_level_values(1))
                row["km_common_pct"] = round(100 * len(kms_s & kms_r) / max(len(kms_s | kms_r), 1), 1)
                dd = haversine(j["lat"], j["lon"], j["lat_ref"], j["lon_ref"]) if len(j) else pd.Series(dtype=float)
                row["dist_median_m"] = round(float(np.median(dd)), 1) if len(dd) else None
                row["dist_p90_m"] = round(float(np.percentile(dd, 90)), 1) if len(dd) else None
                why = []
                if row["dist_median_m"] is None:
                    why.append("no common lane/km")
                else:
                    if row["dist_median_m"] > dist:
                        why.append(f"median {row['dist_median_m']} m")
                    if row["dist_p90_m"] > 4 * dist:
                        why.append(f"p90 {row['dist_p90_m']} m")
                if row["start_diff_m"] > chain or row["end_diff_m"] > chain:
                    why.append(f"chainage start/end differs {row['start_diff_m']:.0f}/{row['end_diff_m']:.0f} m")
                if row["km_common_pct"] < 80:
                    why.append(f"only {row['km_common_pct']}% km in common")
                row["why"] = "; ".join(why)
                diff |= bool(why)
            per_survey.append(row)
        per_upc.append({"upc_code": upc, "surveys": ",".join(sorted(surveys["survey"])), "n_surveys": len(surveys),
                        "verdict": "DIFFERENT" if diff else "SAME"})
    return pd.DataFrame(per_upc), pd.DataFrame(per_survey)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--table", default="master_roughness_child_10m")
    ap.add_argument("--dist", type=float, default=25.0, help="median distance (m) above which GPS differs")
    ap.add_argument("--chainage", type=float, default=500.0, help="start/end chainage difference (m)")
    ap.add_argument("--out", default="geometry_variance")
    ap.add_argument("--blocks", help="reuse a saved blocks parquet instead of reading prod")
    a = ap.parse_args()
    pd.set_option("display.width", 250); pd.set_option("display.max_rows", 500); pd.set_option("display.max_colwidth", 90)
    if a.blocks:
        d = pd.read_parquet(a.blocks)
    else:
        db = config.load_db_settings()
        print(f"DB: {db.name} on {db.host}")
        if db.name != "dhms_production":
            sys.exit(f"STOP: connected to '{db.name}', not dhms_production")
        d = read_blocks(config.get_engine(db), db.schema, a.table)
        d.to_parquet(f"{a.out}_blocks.parquet", index=False)
    upc, sv = compare(d, a.dist, a.chainage)
    upc.to_csv(f"{a.out}_upc.csv", index=False); sv.to_csv(f"{a.out}_survey.csv", index=False)
    print("\n=== UPCs by verdict\n" + upc["verdict"].value_counts().to_string())
    print(f"surveys in DIFFERENT UPCs: {int(upc.loc[upc['verdict'] == 'DIFFERENT', 'n_surveys'].sum())}")
    bad = sv[sv.get("why", pd.Series(dtype=str)).fillna("") != ""]
    print("\n=== surveys that differ from their UPC's reference survey\n"
          + (bad[["upc_code", "survey", "reference", "dist_median_m", "dist_p90_m", "km_common_pct",
                  "start_diff_m", "end_diff_m", "lanes", "why"]].to_string(index=False) if len(bad) else "none"))
    print(f"\nfiles: {a.out}_upc.csv  {a.out}_survey.csv  {a.out}_blocks.parquet")


if __name__ == "__main__":
    main()
