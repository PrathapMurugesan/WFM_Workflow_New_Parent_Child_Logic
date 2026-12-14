"""READ ONLY (S3 only): find a survey's raw / bronze files and look inside its Excel files.

usage: python inspect_raw.py <UPC> <zone> <phase> <cycle> [<cycle> ...] [--roots DHMS/NSV/Bronze,DHMS/NSV/WFM_Raw]
  e.g. python inspect_raw.py N/02021/04003/UP E 1 1 2

1. walks each root (bucket dhms-new-stgae) folder by folder, following only folders that match the zone / phase /
   cycle (any spelling: Zone=E, Zone E, zone=e ...), year folders (2025) and the UPC folder (N_02021_04003_UP,
   N-02021-04003-UP ...)
2. lists every file of the UPC folder: deliverable folder, size, name
3. opens each Excel / CSV / parquet file (up to --max-mb) and prints per sheet: rows, columns, and the chainage range of
   columns whose name contains 'chainage' / 'from' / 'to' / 'km'
"""
import argparse, io, re
import boto3
import pandas as pd

ap = argparse.ArgumentParser()
ap.add_argument("upc"); ap.add_argument("zone"); ap.add_argument("phase"); ap.add_argument("cycles", nargs="+")
ap.add_argument("--bucket", default="dhms-new-stgae")
ap.add_argument("--roots", default="DHMS/NSV/Bronze,DHMS/NSV/WFM_Raw")
ap.add_argument("--max-mb", type=float, default=80)
a = ap.parse_args()
s3 = boto3.client("s3")
n = lambda x: re.sub(r"[^0-9a-z]", "", str(x).lower())
U = n(a.upc)


def children(prefix):
    out = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=a.bucket, Prefix=prefix, Delimiter="/"):
        out += [p["Prefix"] for p in page.get("CommonPrefixes", [])]
    return out


def files(prefix):
    out = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=a.bucket, Prefix=prefix):
        out += [(o["Key"], o["Size"]) for o in page.get("Contents", [])]
    return out


def find(root, cycle):
    want = {n(f"zone{a.zone}"), n(f"phase{a.phase}"), n(f"cycle{cycle}")}
    hits, todo = [], [(root.rstrip("/") + "/", 0)]
    while todo:
        p, depth = todo.pop()
        if depth > 7:
            continue
        for c in children(p):
            name = n(c[len(p):])
            if U in name:
                hits.append(c)
            elif name in want or re.fullmatch(r"20\d\d", name) or name in ("nsv", "raw", "reports"):
                todo.append((c, depth + 1))
    return hits


def chain_range(df):
    out = []
    for c in df.columns:
        lc = str(c).lower()
        if any(w in lc for w in ("chainage", "from", "to ", " to", "km")) and "date" not in lc and "time" not in lc:
            v = pd.to_numeric(df[c], errors="coerce").dropna()
            if len(v):
                out.append(f"{str(c)[:28]}: {v.min():,.3f} -> {v.max():,.3f}")
    return out[:4]


def show_excel(key, size):
    body = s3.get_object(Bucket=a.bucket, Key=key)["Body"].read()
    if key.lower().endswith(".csv"):
        sheets = {"csv": pd.read_csv(io.BytesIO(body), low_memory=False)}
    elif key.lower().endswith(".parquet"):
        sheets = {"parquet": pd.read_parquet(io.BytesIO(body))}
    else:
        sheets = pd.read_excel(io.BytesIO(body), sheet_name=None, header=None)
    for name, raw in sheets.items():
        df = raw
        if key.lower().endswith((".xlsx", ".xls", ".xlsm")) and len(raw):
            hdr = next((i for i in range(min(15, len(raw))) if raw.iloc[i].notna().sum() >= max(3, raw.shape[1] // 2)), 0)
            df = raw.iloc[hdr + 1:].copy()
            df.columns = [str(x).strip() for x in raw.iloc[hdr]]
        rng = chain_range(df)
        print(f"        sheet {str(name)[:35]:35s} rows {len(df):>8,}  cols {df.shape[1]:>3}  {' | '.join(rng)}")


for cy in a.cycles:
    print(f"\n{'=' * 110}\n{a.upc}  Zone {a.zone}  Phase {a.phase}  Cycle {cy}")
    for root in a.roots.split(","):
        hits = find(root, cy)
        print(f"\n  root s3://{a.bucket}/{root}: {len(hits)} UPC folder(s)")
        for h in hits:
            fl = files(h)
            print(f"    {h}  -> {len(fl)} files, {sum(s for _, s in fl) / 1e6:,.1f} MB")
            for k, s in sorted(fl):
                rel = k[len(h):]
                print(f"      {s / 1e6:9.2f} MB  {rel}")
                if rel.lower().endswith((".xlsx", ".xls", ".xlsm", ".csv", ".parquet")) and s <= a.max_mb * 1e6:
                    try:
                        show_excel(k, s)
                    except Exception as e:  # noqa: BLE001
                        print(f"        (could not read: {type(e).__name__}: {str(e)[:80]})")
