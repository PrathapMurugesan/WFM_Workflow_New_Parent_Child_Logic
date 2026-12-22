"""READ-ONLY: the pothole rule area_sqm > --min-area AND max_depth_mm > --min-depth on ALL S3 silver
master_pothole files (Silver/Zone=*/Phase=*/Cycle=*/UPC=*/dlm_kpi_new/master_pothole.parquet).

area  = area_sqm column (else measures.area_sqm / nsv.area_sqm)
depth = nsv.max_depth_mm (else measures.max_depth_mm / measures.max_depth / nsv.max_depth)
Prints: rows kept / filtered, rows with no area / no depth, the same counts for other depth limits
(25 / 50 / 75 / 100 / 150 mm and area only), depth bands, agreement with is_defect where the column exists,
and the folders with missing depth. One row per folder -> <out>.csv on S3.

  python tools/pothole_rule_check.py                         # area > 0.1 AND depth > 100
  python tools/pothole_rule_check.py --min-depth 50
"""

import argparse
import io
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor

import boto3
import numpy as np
import pandas as pd

BUCKET = "dhms-new-stgae"
SILVER = "DHMS/NSV/Silver/Zone="
DEPTHS = [25, 50, 75, 100, 150]


def js(v):
    if isinstance(v, dict):
        return v
    try:
        d = json.loads(v) if isinstance(v, str) and v.strip() else {}
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def first(dicts, names):
    for d in dicts:
        for n in names:
            if d.get(n) is not None:
                return d[n]
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--min-area", type=float, default=0.1)
    ap.add_argument("--min-depth", type=float, default=100.0)
    ap.add_argument("--jobs", type=int, default=16)
    ap.add_argument("--out", default=f"DHMS/NSV/push_reports/refresh_all/pothole_rule_check_{time.strftime('%Y%m%d_%H%M%S')}")
    a = ap.parse_args()
    pd.set_option("display.width", 250); pd.set_option("display.max_columns", 30); pd.set_option("display.max_rows", 300)
    s3 = boto3.client("s3")
    t0 = time.time()
    keys = {}
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=SILVER):
        for o in page.get("Contents", []):
            if o["Key"].endswith("/dlm_kpi_new/master_pothole.parquet"):
                keys[o["Key"].rsplit("/dlm_kpi_new/", 1)[0]] = o["Key"]
    print(f"silver master_pothole files: {len(keys):,}", flush=True)

    def read(folder):
        df = pd.read_parquet(io.BytesIO(s3.get_object(Bucket=BUCKET, Key=keys[folder])["Body"].read()))
        part = dict(re.findall(r"(Zone|Phase|Cycle|UPC)=([^/]+)", folder))
        n = len(df)
        nsv = df["nsv"].map(js) if "nsv" in df else pd.Series([{}] * n)
        mea = df["measures"].map(js) if "measures" in df else pd.Series([{}] * n)
        area = pd.to_numeric(df["area_sqm"], errors="coerce") if "area_sqm" in df else pd.Series(np.nan, index=range(n))
        area = area.fillna(pd.to_numeric(pd.Series([first([m, s], ["area_sqm"]) for m, s in zip(mea, nsv)]), errors="coerce"))
        depth = pd.to_numeric(pd.Series([first([s, m], ["max_depth_mm", "max_depth"]) for s, m in zip(nsv, mea)], dtype=object),
                              errors="coerce")
        area, depth = area.reset_index(drop=True), depth.reset_index(drop=True)
        ok_a = area > a.min_area
        keep = ok_a & (depth > a.min_depth)
        r = dict(zone=part.get("Zone"), phase=part.get("Phase"), cycle=part.get("Cycle"), upc_folder=part.get("UPC"),
                 rows=n, no_area=int(area.isna().sum()), no_depth=int(depth.isna().sum()),
                 area_gt=int(ok_a.sum()), depth_gt=int((depth > a.min_depth).sum()), keep=int(keep.sum()),
                 filtered=int(n - keep.sum()),
                 max_area=round(float(area.max()), 3) if area.notna().any() else None,
                 max_depth=round(float(depth.max()), 1) if depth.notna().any() else None)
        for d in DEPTHS:
            r[f"keep_area_depth{d}"] = int((ok_a & (depth > d)).sum())
        r["keep_area_only"] = int(ok_a.sum())
        bands = pd.cut(depth, [-np.inf, 25, 50, 75, 100, 150, np.inf], labels=["<=25", "25-50", "50-75", "75-100", "100-150", ">150"])
        for b, c in bands.value_counts().items():
            r[f"depth_{b}"] = int(c)
        if "is_defect" in df:
            f = df["is_defect"].astype(str).str.strip().str.lower().isin(["1", "1.0", "true"]).reset_index(drop=True)
            r.update(is_defect_1=int(f.sum()), rule_and_is_defect=int((f & keep).sum()),
                     rule_not_is_defect=int((keep & ~f).sum()), is_defect_not_rule=int((f & ~keep).sum()))
        return r

    with ThreadPoolExecutor(a.jobs) as ex:
        files = pd.DataFrame(list(ex.map(read, sorted(keys)))).fillna(0)
    print(f"read in {time.time() - t0:.0f}s\n")
    s = files.drop(columns=["zone", "phase", "cycle", "upc_folder", "max_area", "max_depth"]).sum()
    N = int(s.rows)
    pc = lambda x: f"{int(x):>9,}  ({100 * x / max(N, 1):5.2f}%)"
    print(f"== RULE area_sqm > {a.min_area} AND max_depth_mm > {a.min_depth} on {len(files):,} silver folders ==")
    print(f"rows                   : {N:>9,}")
    print(f"KEPT (defect)          : {pc(s.keep)}   in {int((files.keep > 0).sum()):,} folders")
    print(f"FILTERED OUT           : {pc(s.filtered)}")
    print(f"  area > {a.min_area:<14}: {pc(s.area_gt)}")
    print(f"  depth > {a.min_depth:<13}: {pc(s.depth_gt)}")
    print(f"  no area value        : {pc(s.no_area)}")
    print(f"  no depth value       : {pc(s.no_depth)}   in {int((files.no_depth > 0).sum()):,} folders")
    print(f"\nother limits (area > {a.min_area} AND depth > X):")
    for d in DEPTHS:
        print(f"  depth > {d:>3} mm         : {pc(s[f'keep_area_depth{d}'])}")
    print(f"  area only (no depth) : {pc(s.keep_area_only)}")
    print("\ndepth bands (mm):")
    for b in ["<=25", "25-50", "50-75", "75-100", "100-150", ">150"]:
        print(f"  {b:<8}: {pc(s.get(f'depth_{b}', 0))}")
    if "is_defect_1" in s:
        print(f"\nvs is_defect (folders that have it): is_defect = 1 {int(s.is_defect_1):,} | rule AND is_defect "
              f"{int(s.rule_and_is_defect):,} | rule only {int(s.rule_not_is_defect):,} | is_defect only {int(s.is_defect_not_rule):,}")
    nd = files[files.no_depth > 0].sort_values("no_depth", ascending=False)
    if len(nd):
        print(f"\nfolders with rows WITHOUT depth ({len(nd)}):")
        print(nd[["zone", "phase", "cycle", "upc_folder", "rows", "no_depth", "keep", "max_depth"]].to_string(index=False))
    print("\ntop 20 folders by kept rows:")
    print(files.sort_values("keep", ascending=False)[["phase", "cycle", "upc_folder", "rows", "keep", "max_area", "max_depth"]].head(20).to_string(index=False))
    s3.put_object(Bucket=BUCKET, Key=f"{a.out}.csv", Body=files.to_csv(index=False).encode())
    print(f"\n-> s3://{BUCKET}/{a.out}.csv\nREAD-ONLY - nothing changed.")


if __name__ == "__main__":
    main()
