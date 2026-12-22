"""READ-ONLY: where does the silver master_pothole is_defect come from, and what rule gives it?
(Our silver code - silver/tables/master_pothole.py, common/hierarchy.py - never writes is_defect.)

Per survey folder (the 4 test surveys + a sample with is_defect = 1 and a sample without):
  SILVER  dlm_kpi_new/master_pothole.parquet: last modified, writer metadata, column position of is_defect,
          is_defect against breach_flag / severity / area_sqm > 0.1 / max_depth_mm > 100 / depth bands,
          the is_defect = 1 rows; which OTHER silver tables of the folder also have is_defect.
  BRONZE  every pothole file under Bronze/Zone=/Phase=/Cycle=/UPC=/ (NHAI One Potholes sheet, extracted csv /
          parquet / xlsx): columns, any 'defect' column and its values, rows (vs silver rows).

  python tools/pothole_is_defect_trace.py                       # default sample
  python tools/pothole_is_defect_trace.py --folders N_08063_01003_GJ,N_02008_08002_MP --sample 0
"""

import argparse
import io
import json
import random
import re

import boto3
import pandas as pd
import pyarrow.parquet as pq

BUCKET = "dhms-new-stgae"
SILVER = "DHMS/NSV/Silver/"
BRONZE = "DHMS/NSV/Bronze/"
TEST = ["N_08063_01003_GJ", "N_02008_08002_MP", "N_08004_04001_RJ", "N_08012_01001_RJ"]
s3 = boto3.client("s3")


def ls(prefix):
    out = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=prefix):
        out += page.get("Contents", [])
    return out


def get(key):
    return s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()


def depth_of(v):
    try:
        d = v if isinstance(v, dict) else json.loads(v)
        return d.get("max_depth_mm")
    except Exception:
        return None


def silver_report(key, mod):
    body = get(key)
    meta = pq.ParquetFile(io.BytesIO(body)).metadata
    kv = {k.decode(): v.decode()[:300] for k, v in (meta.metadata or {}).items()}
    df = pd.read_parquet(io.BytesIO(body))
    cols = list(df.columns)
    print(f"  SILVER {key}\n    modified {mod} | rows {len(df):,} | writer {meta.created_by}")
    if "pandas" in kv:
        try:
            print(f"    pandas version in file: {json.loads(kv['pandas']).get('pandas_version')}")
        except Exception:
            pass
    other = [k for k in kv if k != "pandas"]
    if other:
        print(f"    other file metadata keys: {other}")
    if "is_defect" not in cols:
        print(f"    NO is_defect column; defect-like columns: {[c for c in cols if 'defect' in c.lower()]}")
        return len(df)
    i = cols.index("is_defect")
    print(f"    is_defect = column {i + 1} of {len(cols)} (between {cols[i - 1] if i else '-'} and "
          f"{cols[i + 1] if i + 1 < len(cols) else '- (LAST column)'})")
    print(f"    is_defect values: {df['is_defect'].astype(str).value_counts(dropna=False).to_dict()}")
    area = pd.to_numeric(df.get("area_sqm"), errors="coerce")
    depth = pd.to_numeric(df["nsv"].map(depth_of), errors="coerce") if "nsv" in df else pd.Series(float("nan"), index=df.index)
    x = pd.DataFrame({
        "is_defect": df["is_defect"].astype(str),
        "breach_flag": df.get("breach_flag", pd.Series(None, index=df.index)).astype(str),
        "severity": df.get("severity", pd.Series(None, index=df.index)).astype(str),
        "area>0.1": area > 0.1,
        "depth>100": depth > 100,
        "depth_band": pd.cut(depth, [-1, 25, 50, 75, 100, 150, 1e9],
                             labels=["<25", "25-50", "50-75", "75-100", "100-150", ">150"]).astype(str),
    })
    for c in ["breach_flag", "severity", "area>0.1", "depth>100", "depth_band"]:
        print(f"    is_defect x {c}:\n" + "\n".join("      " + l for l in pd.crosstab(x["is_defect"], x[c]).to_string().splitlines()))
    rule = (area > 0.1) & (depth > 100)
    flag = df["is_defect"].astype(str).str.lower().isin(["1", "1.0", "true"])
    print(f"    is_defect = 1: {int(flag.sum())} | area>0.1 AND depth>100: {int(rule.sum())} | both: {int((flag & rule).sum())}")
    show = [c for c in ["id", "is_defect", "breach_flag", "severity", "area_sqm", "lane", "start_chainage"] if c in df]
    if flag.any():
        print("    is_defect = 1 rows (first 10):")
        print("\n".join("      " + l for l in df.loc[flag, show].assign(max_depth_mm=depth[flag]).head(10).to_string(index=False).splitlines()))
    return len(df)


def bronze_report(part, silver_rows):
    objs = [o for o in ls(f"{BRONZE}{part}/") if "pothole" in o["Key"].lower()
            and not re.search(r"\.(jpe?g|png|tif+|bmp|gif|zip)$", o["Key"], re.I)]
    if not objs:
        print(f"  BRONZE {BRONZE}{part}/ : no pothole file (non-image)")
        return
    for o in objs[:6]:
        k = o["Key"]
        print(f"  BRONZE {k}  (modified {o['LastModified']:%Y-%m-%d %H:%M}, {o['Size']:,} B)")
        try:
            b = get(k)
            if k.lower().endswith(".parquet"):
                frames = {"": pd.read_parquet(io.BytesIO(b))}
            elif k.lower().endswith(".csv"):
                frames = {"": pd.read_csv(io.BytesIO(b), low_memory=False)}
            elif re.search(r"\.xls[xm]?$", k, re.I):
                frames = pd.read_excel(io.BytesIO(b), sheet_name=None, header=None)
            else:
                print("    (not read: unknown type)"); continue
        except Exception as e:
            print(f"    read failed: {e}"); continue
        for sh, d in frames.items():
            if sh:   # raw excel sheet: header rows unknown -> show the first rows, find a header row with 'defect'
                print(f"    sheet '{sh}': {len(d):,} rows x {d.shape[1]} cols; first 3 rows:")
                for r in range(min(3, len(d))):
                    print("      " + " | ".join(str(v) for v in d.iloc[r].tolist())[:600])
                for r in range(min(4, len(d))):
                    hit = [j for j, v in enumerate(d.iloc[r].tolist()) if "defect" in str(v).lower()]
                    for j in hit:
                        vals = d.iloc[r + 1:, j].astype(str).value_counts().head(8).to_dict()
                        print(f"      'defect' column '{d.iat[r, j]}' (row {r + 1}, col {j + 1}) values: {vals}")
            else:
                dc = [c for c in d.columns if "defect" in str(c).lower()]
                print(f"    {len(d):,} rows (silver {silver_rows:,}) | columns: {list(d.columns)}")
                for c in dc:
                    print(f"    '{c}' values: {d[c].astype(str).value_counts(dropna=False).head(8).to_dict()}")
                if not dc:
                    print("    no column with 'defect' in its name")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--folders", default=",".join(TEST), help="UPC folder names (N_08063_01003_GJ ...)")
    ap.add_argument("--sample", type=int, default=4, help="extra folders with is_defect = 1 (and the same number without)")
    ap.add_argument("--files-csv", default="", help="the _files.csv of pothole_is_defect_check.py (s3:// key) for the sample")
    a = ap.parse_args()

    keys = {}
    for o in ls(SILVER + "Zone="):
        if o["Key"].endswith("/dlm_kpi_new/master_pothole.parquet"):
            keys[o["Key"]] = o["LastModified"]
    want = [f.strip() for f in a.folders.split(",") if f.strip()]
    pick = [k for k in keys if any(f"/UPC={f}/" in k for f in want)]
    if a.sample and a.files_csv:
        f = pd.read_csv(io.BytesIO(get(a.files_csv.replace(f"s3://{BUCKET}/", ""))))
        random.seed(1)
        yes = f[f.defect_1 > 0].upc_folder.tolist(); no = f[(f.defect_1 == 0) & f.has_column].upc_folder.tolist()
        extra = random.sample(yes, min(a.sample, len(yes))) + random.sample(no, min(a.sample, len(no)))
        pick += [k for k in keys if any(f"/UPC={u}/" in k for u in extra) and k not in pick]
    elif a.sample:
        rest = sorted(set(keys) - set(pick)); random.seed(1)
        pick += random.sample(rest, min(2 * a.sample, len(rest)))

    mods = pd.Series(keys).map(lambda t: t.strftime("%Y-%m-%d"))
    print(f"silver master_pothole files: {len(keys):,}; by last-modified date: {mods.value_counts().sort_index().to_dict()}\n")

    for k in pick:
        part = re.search(r"(Zone=[^/]+/Phase=[^/]+/Cycle=[^/]+/UPC=[^/]+)/", k).group(1)
        print(f"=== {part}")
        try:
            n = silver_report(k, keys[k])
        except Exception as e:
            print(f"  silver read failed: {e}"); n = 0
        folder = k.rsplit("/", 1)[0] + "/"
        with_col = []
        for o in ls(folder):
            if (o["Key"].endswith(".parquet") and not o["Key"].endswith("/master_pothole.parquet")
                    and o["Size"] < 300_000_000):
                try:
                    names = pq.read_schema(io.BytesIO(get(o["Key"]))).names
                    if "is_defect" in names:
                        with_col.append(o["Key"].rsplit("/", 1)[-1])
                except Exception:
                    pass
        print(f"  other silver tables in the folder WITH is_defect: {with_col or 'none'}")
        bronze_report(part, n)
        print()
    print("READ-ONLY - nothing changed.")


if __name__ == "__main__":
    main()
