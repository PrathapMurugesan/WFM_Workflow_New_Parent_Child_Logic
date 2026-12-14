"""
lane_merge_check.py - READ ONLY: run the Lane Merge-Correction (common/lane_merge.py) and write a report.
Nothing in bronze / silver / the database is changed.

  # D4 defect reports (bronze parquet / Excel), one project per file or folder (s3:// works too)
  python lane_merge_check.py --d4 path/to/d4_defect_report_data_sheet.parquet [...] --out reports/lane_merge
  # the document's layout: <root>/<project>/<x>_L1.csv, _L2.csv, _R1.csv ... (CHAINAGE, LATITUDE, LONGITUDE)
  python lane_merge_check.py --csv-dir /lanes-data --out reports/lane_merge

Writes into --out:
  audit_log.csv                  one row per project per lane: reference, points, duplicates, parts, merged points /
                                 runs / km, corrected / blended / jitter / end-taper points, max shift, status
  changed_points.csv             every merged / moved point: lane, chainage, original + corrected lat/long, shift
  <project>/corrected_lanes.geojson, corrected_lanes_orig.geojson   one LineString per lane part (for QGIS)
"""
import argparse
import io
import json
import os
import re
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import lane_merge as lm  # noqa: E402


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--d4", nargs="+", help="D4 defect report file(s) (.parquet/.xlsx/.csv, local or s3://)")
    src.add_argument("--csv-dir", help="root folder with one sub folder per project of lane CSVs")
    p.add_argument("--out", required=True)
    p.add_argument("--lane-width", type=float, default=lm.LANE_WIDTH_M)
    p.add_argument("--tolerance", type=float, default=lm.TOLERANCE_M)
    p.add_argument("--gap", type=float, default=lm.GAP_SPLIT_M, help="chainage gap (m) that splits a lane")
    p.add_argument("--min-part", type=float, default=lm.MIN_PART_M)
    p.add_argument("--blend", type=float, default=lm.BLEND_M)
    p.add_argument("--smooth", type=float, default=lm.SMOOTH_M, help="reference smoothing window (m of chainage)")
    p.add_argument("--min-shift", type=float, default=lm.MIN_SHIFT_M, help="GPS jitter limit (m)")
    a = p.parse_args(argv)
    for k in ("lane_width", "gap", "min_part"):
        if getattr(a, k) <= 0:
            p.error(f"--{k.replace('_', '-')} must be > 0")
    for k in ("tolerance", "blend", "smooth", "min_shift"):
        if getattr(a, k) < 0:
            p.error(f"--{k.replace('_', '-')} must be >= 0")
    if a.tolerance >= a.lane_width:
        p.error("--tolerance must be smaller than --lane-width")
    return a


def _read(path):
    if str(path).startswith("s3://"):
        import boto3
        b, k = path[5:].split("/", 1)
        data, name = io.BytesIO(boto3.client("s3").get_object(Bucket=b, Key=k)["Body"].read()), k
    else:
        data, name = path, str(path)
    if name.lower().endswith(".parquet"):
        return pd.read_parquet(data)
    if name.lower().endswith(".csv"):
        return pd.read_csv(data, low_memory=False)
    return pd.read_excel(data)


def projects_from_d4(paths):
    from common.project import d4_to_long
    for p in paths:
        d4 = d4_to_long(_read(p))
        m = re.search(r"N[-_]\d{5}[-_]\d{5}[-_][A-Z]{2}", str(p))
        name = m.group(0).replace("-", "_") if m else Path(str(p)).stem
        if "zone=" in str(p).lower():
            z = re.search(r"phase=(\d+)/cycle=(\d+)", str(p), re.I)
            name += f"_P{z.group(1)}C{z.group(2)}" if z else ""
        yield name, lm.d4_points(d4)


def projects_from_csv(root):
    for proj in sorted(x for x in Path(root).iterdir() if x.is_dir()):
        frames = []
        for f in sorted(proj.glob("*.csv")):                       # sub folders are not scanned
            m = re.search(r"(?:^|[_\-\s])([LR]\d+)$", f.stem, re.I)
            if not m:
                continue
            d = pd.read_csv(f)
            cols = {c.strip().upper(): c for c in d.columns}
            need = [cols.get("CHAINAGE"), cols.get("LATITUDE"), cols.get("LONGITUDE")]
            if None in need:
                print(f"  {proj.name}/{f.name}: skipped - needs CHAINAGE, LATITUDE, LONGITUDE")
                continue
            frames.append(pd.DataFrame({"lane": m.group(1).upper(), "chainage": pd.to_numeric(d[need[0]], errors="coerce"),
                                        "lat": pd.to_numeric(d[need[1]], errors="coerce"),
                                        "lon": pd.to_numeric(d[need[2]], errors="coerce"), "end": "point"}))
        if frames:
            yield proj.name, pd.concat(frames, ignore_index=True)
        else:
            print(f"  {proj.name}: no lane CSVs - excluded")


def geojson(pts, lat, lon, gap, min_part):
    feats = []
    for ln, g in pts.dropna(subset=[lat, lon]).groupby("lane"):
        g = g.sort_values("chainage").drop_duplicates("chainage")
        ch = g["chainage"].to_numpy(dtype=float)
        for k, part in enumerate(lm.split_parts(ch, gap, min_part)):
            sub = g.iloc[part]
            feats.append({"type": "Feature", "properties": {"lane": ln, "part": k + 1,
                                                            "from_ch": float(ch[part[0]]), "to_ch": float(ch[part[-1]])},
                          "geometry": {"type": "LineString",
                                       "coordinates": [[round(x, 8), round(y, 8)] for x, y in zip(sub[lon], sub[lat])]}})
    return {"type": "FeatureCollection", "features": feats}


def main(argv=None):
    a = parse_args(argv)
    os.makedirs(a.out, exist_ok=True)
    kw = dict(lane_width=a.lane_width, tolerance=a.tolerance, blend_m=a.blend, smooth_m=a.smooth,
              min_shift=a.min_shift, gap=a.gap, min_part=a.min_part)
    audits, changed = [], []
    src = projects_from_d4(a.d4) if a.d4 else projects_from_csv(a.csv_dir)
    for name, pts in src:
        parts = []
        for end, g in pts.groupby("end"):                      # D4: start points and end points separately
            o, au = lm.correct_points(g.reset_index(drop=True), **kw)
            parts.append(o)
            audits.append(au.assign(project=name, points_of=end))
        out = pd.concat(parts, ignore_index=True)
        mv = out["merged"] | out["action"].isin(["corrected", "blended"])
        changed.append(out[mv].assign(project=name))
        d = Path(a.out) / name
        d.mkdir(parents=True, exist_ok=True)
        first = out[out["end"] == out["end"].iloc[0]]
        json.dump(geojson(first, "lat_corrected", "lon_corrected", a.gap, a.min_part), open(d / "corrected_lanes.geojson", "w"))
        json.dump(geojson(first, "lat", "lon", a.gap, a.min_part), open(d / "corrected_lanes_orig.geojson", "w"))
        au = pd.concat([x for x in audits if x["project"].iloc[0] == name]) if audits else pd.DataFrame()
        moved = int(out["action"].isin(["corrected", "blended"]).sum())
        print(f"{name}: lanes {sorted(out['lane'].dropna().unique())}  points {len(out):,}  merged {int(out['merged'].sum()):,}"
              f"  moved {moved:,}  max shift {out['shift_m'].max():.2f} m")
    audit = pd.concat(audits, ignore_index=True) if audits else pd.DataFrame()
    cols = ["project", "points_of", "side", "reference", "lane", "status"]
    audit = audit[[c for c in cols if c in audit] + [c for c in audit.columns if c not in cols]]
    audit.to_csv(Path(a.out) / "audit_log.csv", index=False)
    ch = pd.concat(changed, ignore_index=True) if changed else pd.DataFrame()
    keep = [c for c in ("project", "end", "lane", "chainage", "lat", "lon", "lat_corrected", "lon_corrected",
                        "distance_m", "merged", "action", "shift_m") if c in ch]
    ch[keep].to_csv(Path(a.out) / "changed_points.csv", index=False)
    print(f"\naudit_log.csv: {len(audit)} lane rows | changed_points.csv: {len(ch):,} points -> {a.out}")
    return audit


if __name__ == "__main__":
    main()
