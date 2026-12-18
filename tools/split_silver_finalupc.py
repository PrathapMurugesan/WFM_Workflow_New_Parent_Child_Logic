"""S3 silver counterpart of apply_finalupc.py: move surveys / stretches to their Correct_FinalUPC in S3 silver.

Same map (tools/finalupc_stretch_map.csv). For every pushed survey (old_upc, phase, cycle) the silver folder
Silver/Zone=*/Phase=p/Cycle=c/UPC=<old>/dlm_kpi_new/ is read table by table and each row goes to
  - the map line of its stretch (S1/S2/S3 tag in id, else parent_id) -> written to UPC=<NEW>/dlm_kpi_new/<table>.parquet
  - no map line (stretch that stays, e.g. 04024/03001 S2)          -> stays in the old folder
  - '*' line                                                         -> whole survey moves
Tables without an id column (master_chainage): each row goes to the stretch of the nearest geometry_child point
(lat/long), so overlapping chainages (03010/02002 S2/S3) are handled.
Moved rows: the old id prefix (the UPC / combined-folder name before _P<p>C<c>) is replaced by the new UPC in the
id-like columns, and upc / upc_code / project_id get the new UPC (same slash / underscore style) - the same rewrite
as the database tool.
Dry run (default): rows per table / target, STOPs (target folder already has data, rows without a stretch tag).
--apply: the old folder is copied to s3://<bucket>/DHMS/NSV/Backup/finalupc_silver/<stamp>/ first, then the target
folders are written, every file read back and row-checked, then the old folder keeps only the rows that stay
(deleted when nothing stays). Nothing is written on the local disk.

  python tools/split_silver_finalupc.py                         # dry run, all map lines
  python tools/split_silver_finalupc.py --only N/04007/11001/MH --apply
"""

import argparse
import io
import re
import sys
import time
from pathlib import Path

import boto3
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
BUCKET = "dhms-new-stgae"
SILVER = "DHMS/NSV/Silver"
BACKUP = "DHMS/NSV/Backup/finalupc_silver"
ID_COLS = ["id", "parent_id", "defect_id", "record_id", "source_defect_id", "child_id", "ca_id"]
UPC_COLS = ["upc", "upc_code", "project_id"]
PRE_RE = re.compile(r"^(.+?)_P(\d)_?C(\d)(?:_|$)")
S_RE = re.compile(r"_P\d_?C\d_(S\d+)(?:_|/|$)")


def us(u):
    return re.sub(r"[-/\s]+", "_", str(u).strip()).upper()


def key(u):
    return re.sub(r"[^A-Z0-9]", "", str(u).upper())


def ls(s3, prefix, delim=None):
    out = []
    kw = {"Delimiter": delim} if delim else {}
    for pg in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=prefix, **kw):
        out += [c["Prefix"] for c in pg.get("CommonPrefixes", [])] if delim else [o["Key"] for o in pg.get("Contents", [])]
    return out


def read(s3, k):
    return pd.read_parquet(io.BytesIO(s3.get_object(Bucket=BUCKET, Key=k)["Body"].read()))


def write(s3, k, d):
    buf = io.BytesIO(); d.to_parquet(buf, index=False)
    s3.put_object(Bucket=BUCKET, Key=k, Body=buf.getvalue())
    if len(read(s3, k)) != len(d):
        raise SystemExit(f"STOP: read-back of s3://{BUCKET}/{k} has a different row count")


def find_folder(s3, ph, cy, old):
    """(zone, folder prefix) of the old survey: UPC=<folder> matching the old UPC (or a combined folder starting with
    it) that has data. Returns all candidates with data."""
    hits = []
    for z in ls(s3, f"{SILVER}/Zone=", "/"):
        base = f"{z}Phase={ph}/Cycle={cy}/"
        for f in ls(s3, base + "UPC=", "/"):
            name = key(f[len(base) + 4:].rstrip("/"))
            if name == key(old) or name.startswith(key(old)):
                files = [k for k in ls(s3, f + "dlm_kpi_new/") if k.endswith(".parquet")]
                if any(len(read(s3, k)) for k in files):           # empty leftover folders (0 rows) do not count
                    hits.append((z[len(SILVER) + 6:].rstrip("/"), f, files))
    return hits


def stretch_of(d):
    s = pd.Series(None, index=d.index, dtype="object")
    for c in ("id", "parent_id"):
        if c in d.columns:
            e = d[c].astype(str).str.extract(S_RE, expand=False)
            s = s.where(s.notna(), e)
    return s


def rewrite(d, old_pre, line):
    """ids: <old_pre>_P -> <NEW>_P anywhere in the value; upc columns -> new UPC (same style)."""
    d = d.copy()
    new_us, new_slash = us(line.new_upc), line.new_upc
    for c in ID_COLS:
        if c in d.columns:
            d[c] = d[c].map(lambda v: v.replace(old_pre + "_P", new_us + "_P") if isinstance(v, str) else v)
    for c in UPC_COLS:
        if c in d.columns:
            d[c] = d[c].map(lambda v: (new_slash if "/" in v else new_us)
                            if isinstance(v, str) and (key(v) == key(line.old_upc) or key(v) == key(old_pre)) else v)
    return d


def nearest_stretch(points, pts_s, lat, lon):
    """stretch of the nearest geometry point for each (lat, lon) (equirectangular, chunks of 500)."""
    out = np.empty(len(lat), dtype=object)
    plat, plon = np.radians(points[:, 0]), np.radians(points[:, 1])
    for i in range(0, len(lat), 500):
        la, lo = np.radians(lat[i:i + 500])[:, None], np.radians(lon[i:i + 500])[:, None]
        dist = ((lo - plon) * np.cos((la + plat) / 2)) ** 2 + (la - plat) ** 2
        out[i:i + 500] = pts_s[dist.argmin(axis=1)]
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--map", default=str(ROOT / "tools" / "finalupc_stretch_map.csv"))
    ap.add_argument("--only", help="old (pushed) UPC")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--replace-target", action="store_true", help="target folder may already have data (backed up, replaced)")
    a = ap.parse_args()
    pd.set_option("display.width", 220); pd.set_option("display.max_rows", 500)
    M = pd.read_csv(a.map, dtype=str).fillna("")
    if a.only:
        M = M[M.old_upc.map(key) == key(a.only)]
    if M.empty:
        sys.exit("no map line")
    s3 = boto3.client("s3")
    stamp = time.strftime("%Y%m%d_%H%M%S")
    report, stop, plans = [], [], []
    for (old, ph, cy), lines in M.groupby(["old_upc", "phase", "cycle"], sort=False):
        print(f"\n=== {old} P{ph}C{cy} -> {', '.join(f'{r.stretch}:{r.new_upc}' for r in lines.itertuples())}", flush=True)
        hits = find_folder(s3, ph, cy, old)
        if len(hits) != 1:
            stop.append(f"{old} P{ph}C{cy}: {len(hits)} silver folders with data ({', '.join(h[1] for h in hits)})"); continue
        zone, folder, files = hits[0]
        print(f"   source s3://{BUCKET}/{folder}  ({len(files)} parquet)")
        tabs = {Path(k).stem: read(s3, k) for k in files}
        # id prefix actually used in this folder (own UPC, or the combined folder name)
        pres = pd.concat([t["id"].astype(str).str.extract(PRE_RE)[0] for t in tabs.values() if "id" in t.columns]).dropna()
        old_pre = pres.mode().iloc[0] if len(pres) else us(old)
        whole = (lines.stretch == "*").any()
        by_s = {r.stretch: r for r in lines.itertuples()}
        # geometry points for tables without id
        g = tabs.get("geometry_child")
        pts = None
        if g is not None and not whole:
            la = next((c for c in g.columns if c in ("start_latitude", "start_lat")), None)
            lo = next((c for c in g.columns if c in ("start_longitude", "start_long")), None)
            gs = stretch_of(g)
            ok = gs.notna() & g[la].notna() & g[lo].notna() if la and lo else pd.Series(False, index=g.index)
            pts = (g.loc[ok, [la, lo]].astype(float).to_numpy(), gs[ok].to_numpy()) if ok.any() else None
        out = {}                                                   # (target_upc or None) -> {table: df}
        for t, d in tabs.items():
            if whole:
                s = pd.Series("*", index=d.index)
            elif "id" in d.columns:
                s = stretch_of(d)
            else:
                la = next((c for c in d.columns if "lat" in c.lower()), None)
                lo = next((c for c in d.columns if "lon" in c.lower() or "lng" in c.lower()), None)
                if pts is None or not la or not lo or d.empty:
                    stop.append(f"{old} P{ph}C{cy} {t}: no id and no lat/long to assign stretches"); continue
                okr = d[la].notna() & d[lo].notna()
                s = pd.Series(None, index=d.index, dtype="object")
                s[okr] = nearest_stretch(pts[0], pts[1], d.loc[okr, la].astype(float).to_numpy(), d.loc[okr, lo].astype(float).to_numpy())
                gap = s.isna()
                if gap.any():                                      # no GPS: stretch of the neighbouring rows (file is in road order)
                    s = s.ffill().bfill()
                    print(f"   {t}: {int(gap.sum())} rows without lat/long -> stretch of the neighbouring rows", flush=True)
            if not whole and s.isna().any():
                stop.append(f"{old} P{ph}C{cy} {t}: {int(s.isna().sum())} rows without a stretch")
            for sv, part in d.groupby(s.fillna("?"), sort=False):
                line = by_s.get("*") or by_s.get(sv)
                tgt = line.new_upc if line is not None else None
                out.setdefault(tgt, {})[t] = rewrite(part, old_pre, line) if line is not None else part
                report.append({"survey": f"{old} P{ph}C{cy}", "table": t, "stretch": sv, "rows": len(part),
                               "to": tgt or "stays"})
        for tgt in [x for x in out if x]:
            tf = f"{SILVER}/Zone={zone}/Phase={ph}/Cycle={cy}/UPC={us(tgt)}/"
            existing = [k for k in ls(s3, tf) if k.endswith(".parquet")]
            if existing and not a.replace_target:
                have = sum(len(read(s3, k)) for k in existing)
                if have:
                    stop.append(f"target s3://{BUCKET}/{tf} already has {have} rows (--replace-target)")
        plans.append((old, ph, cy, zone, folder, files, out))

    R = pd.DataFrame(report)
    if len(R):
        print("\n" + R.pivot_table(index=["survey", "to"], columns="table", values="rows", aggfunc="sum", fill_value=0).to_string())
    if stop:
        print("\nSTOP (nothing changed):\n  " + "\n  ".join(stop))
        sys.exit(1)
    if not a.apply:
        print("\nDRY RUN - nothing changed. Re-run with --apply."); return
    for old, ph, cy, zone, folder, files, out in plans:
            print(f"\n--- apply {old} P{ph}C{cy}", flush=True)
            bk = f"{BACKUP}/{stamp}/{folder[len(SILVER) + 1:]}"
            for k in ls(s3, folder):
                s3.copy_object(Bucket=BUCKET, CopySource={"Bucket": BUCKET, "Key": k}, Key=bk + k[len(folder):])
            for tgt, tt in out.items():
                if not tgt:
                    continue
                tf = f"{SILVER}/Zone={zone}/Phase={ph}/Cycle={cy}/UPC={us(tgt)}/"
                for k in ls(s3, tf):                                 # replaced target (only with --replace-target)
                    s3.copy_object(Bucket=BUCKET, CopySource={"Bucket": BUCKET, "Key": k},
                                   Key=f"{BACKUP}/{stamp}/replaced_target/{k[len(SILVER) + 1:]}")
                    s3.delete_object(Bucket=BUCKET, Key=k)
                for t, d in tt.items():
                    write(s3, f"{tf}dlm_kpi_new/{t}.parquet", d)
                print(f"   wrote  s3://{BUCKET}/{tf}  ({sum(len(d) for d in tt.values()):,} rows, {len(tt)} tables)", flush=True)
            stay = out.get(None, {})
            for k in files:
                t = Path(k).stem
                if t in stay:
                    write(s3, k, stay[t])
                else:
                    s3.delete_object(Bucket=BUCKET, Key=k)
            if not stay:                                             # nothing stays: remove the whole old folder
                for k in ls(s3, folder):
                    s3.delete_object(Bucket=BUCKET, Key=k)
            print(f"   old folder: {'kept ' + str(sum(len(d) for d in stay.values())) + ' rows that stay' if stay else 'removed'}"
                  f"   backup s3://{BUCKET}/{bk}", flush=True)
    print("\nDONE")


if __name__ == "__main__":
    main()
