"""READ ONLY (S3 only, no database): is a survey's silver data complete? Compares cycles of the same UPC.

usage: python inspect_survey.py <UPC> <zone> <phase> <cycle> [<cycle> ...]
  e.g. python inspect_survey.py N/02021/04003/UP E 1 1 2

Per cycle it prints:
  bronze  files under Bronze/Zone=/Phase=/Cycle=/UPC=  (count, MB, top folders, a few names)
  silver  every <table>.parquet in Silver/.../UPC=/dlm_kpi_new: rows, chainage range + covered km, lanes, pci
"""
import io, re, sys
from collections import Counter
import boto3
import pandas as pd

BUCKET, BASE = "dhms-new-stgae", "DHMS/NSV"
upc, zone, phase, cycles = sys.argv[1], sys.argv[2].upper(), sys.argv[3], sys.argv[4:]
UPC_ = re.sub(r"[-/\s]+", "_", upc).upper()
s3 = boto3.client("s3")


def keys(prefix):
    out = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=prefix):
        out += [(o["Key"], o["Size"]) for o in page.get("Contents", [])]
    return out


def num(s):
    return pd.to_numeric(s, errors="coerce")


for cy in cycles:
    print(f"\n{'=' * 100}\n{upc}  Zone={zone} Phase={phase} Cycle={cy}")
    b = keys(f"{BASE}/Bronze/Zone={zone}/Phase={phase}/Cycle={cy}/UPC={UPC_}/")
    print(f"\nBRONZE  {len(b)} files, {sum(s for _, s in b) / 1e6:,.1f} MB")
    tops = Counter(k.split(f"UPC={UPC_}/", 1)[1].split("/")[0] for k, _ in b)
    print("  top folders:", dict(tops))
    for k, s in sorted(b, key=lambda x: -x[1])[:8]:
        print(f"  {s / 1e6:9.2f} MB  {k.split(f'UPC={UPC_}/', 1)[1]}")

    sp = f"{BASE}/Silver/Zone={zone}/Phase={phase}/Cycle={cy}/UPC={UPC_}/dlm_kpi_new/"
    files = [k for k, _ in keys(sp) if k.endswith(".parquet")]
    print(f"\nSILVER  {len(files)} parquet files in s3://{BUCKET}/{sp}")
    for k in sorted(files):
        t = k.rsplit("/", 1)[1].replace(".parquet", "")
        df = pd.read_parquet(io.BytesIO(s3.get_object(Bucket=BUCKET, Key=k)["Body"].read()))
        line = f"  {t:30s} rows {len(df):>8,}"
        sc = next((c for c in df.columns if c.lower() in ("start_chainage", "from_chainage", "chainage_from")), None)
        ec = next((c for c in df.columns if c.lower() in ("end_chainage", "to_chainage", "chainage_to")), None)
        if sc and len(df):
            lo, hi = num(df[sc]).min(), num(df[ec] if ec else df[sc]).max()
            line += f" | chainage {lo:,.0f} -> {hi:,.0f} ({(hi - lo) / 1000:,.3f} km)"
        lane = next((c for c in df.columns if c.lower() in ("lane", "lane_no", "lane_name")), None)
        if lane and len(df):
            line += f" | lanes {sorted(df[lane].dropna().astype(str).unique().tolist())[:6]}"
        pci = [c for c in df.columns if "pci" in c.lower()]
        if pci and len(df):
            v = num(df[pci[0]])
            line += f" | {pci[0]} min {v.min():.1f} mean {v.mean():.1f} max {v.max():.1f}"
        print(line)
        if t in ("master_roughness_parent", "master_rutting_parent") and 0 < len(df) <= 5:
            show = [c for c in df.columns if any(w in c.lower() for w in
                    ("chainage", "lane", "iri", "rut", "pci", "breach", "survey_date", "length"))][:14]
            print(df[show].to_string(index=False))
