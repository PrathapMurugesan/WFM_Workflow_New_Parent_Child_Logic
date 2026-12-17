"""Combine master_chainage of every survey in S3 silver into ONE CSV in S3 (nothing written on the EC2 disk).

Walks s3://<bucket>/DHMS/NSV/Silver/Zone=*/Phase=*/Cycle=*/UPC=*/dlm_kpi_new/master_chainage.parquet, adds
zone / phase / cycle / upc_folder from the path, and streams the rows as CSV straight to S3 with a multipart
upload (parts of ~50 MB from memory). Columns = union of all files (missing ones empty), one header.

  python tools/export_master_chainage.py                       # -> DHMS/NSV/push_reports/master_chainage/master_chainage_all_<date>.csv
  python tools/export_master_chainage.py --gzip                # .csv.gz (much smaller)
  python tools/export_master_chainage.py --out-key DHMS/NSV/exports/master_chainage_all.csv
"""

import argparse
import gzip
import io
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import boto3
import pandas as pd
import pyarrow.parquet as pq

BUCKET = "dhms-new-stgae"
SILVER = "DHMS/NSV/Silver/"
KEY_RE = re.compile(r"^DHMS/NSV/Silver/Zone=([^/]+)/Phase=(\d+)/Cycle=(\d+)/UPC=([^/]+)/dlm_kpi_new/master_chainage\.parquet$")
PART = 50 * 1024 * 1024
PATH_COLS = ["zone", "phase", "cycle", "upc_folder"]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bucket", default=BUCKET)
    ap.add_argument("--out-key", default=None)
    ap.add_argument("--gzip", action="store_true")
    ap.add_argument("--workers", type=int, default=16)
    a = ap.parse_args()
    s3 = boto3.client("s3")
    ext = ".csv.gz" if a.gzip else ".csv"
    out_key = a.out_key or f"DHMS/NSV/push_reports/master_chainage/master_chainage_all_{time.strftime('%Y%m%d')}{ext}"

    keys = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=a.bucket, Prefix=SILVER + "Zone="):
        keys += [o["Key"] for o in page.get("Contents", []) if KEY_RE.match(o["Key"])]
    keys.sort()
    print(f"{len(keys)} master_chainage files", flush=True)
    if not keys:
        sys.exit("nothing found")

    def fetch(k):
        return k, s3.get_object(Bucket=a.bucket, Key=k)["Body"].read()

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        blobs = list(ex.map(fetch, keys))                       # compressed parquet bytes, small
    cols, empty = [], 0
    for _, b in blobs:
        sch = pq.read_schema(io.BytesIO(b))
        cols += [c for c in sch.names if c not in cols and c not in PATH_COLS]
    header = PATH_COLS + cols
    print(f"downloaded {sum(len(b) for _, b in blobs) / 1e6:.0f} MB in {time.time() - t0:.0f}s, {len(header)} columns", flush=True)

    mp = s3.create_multipart_upload(Bucket=a.bucket, Key=out_key,
                                    ContentType="application/gzip" if a.gzip else "text/csv")
    parts, buf, rows, n_part = [], io.BytesIO(), 0, 0
    gz = gzip.GzipFile(fileobj=buf, mode="wb") if a.gzip else None

    def write(text):
        (gz or buf).write(text.encode("utf-8"))

    def flush(final=False):
        nonlocal buf, gz, n_part
        if gz and final:
            gz.close()
        data = buf.getvalue()
        if not data or (len(data) < PART and not final):
            return
        n_part += 1
        r = s3.upload_part(Bucket=a.bucket, Key=out_key, UploadId=mp["UploadId"], PartNumber=n_part, Body=data)
        parts.append({"ETag": r["ETag"], "PartNumber": n_part})
        buf = io.BytesIO()
        if a.gzip and not final:
            gz = gzip.GzipFile(fileobj=buf, mode="wb")         # each part a gzip member; concatenated members = valid gzip

    try:
        write(",".join(header) + "\n")
        for i, (k, b) in enumerate(blobs, 1):
            zone, ph, cy, upc = KEY_RE.match(k).groups()
            d = pd.read_parquet(io.BytesIO(b))
            if d.empty:
                empty += 1
                continue
            d = d.drop(columns=[c for c in PATH_COLS if c in d.columns])
            d.insert(0, "upc_folder", upc); d.insert(0, "cycle", int(cy)); d.insert(0, "phase", int(ph)); d.insert(0, "zone", zone)
            write(d.reindex(columns=header).to_csv(index=False, header=False))
            rows += len(d)
            if gz:
                gz.flush()
            if buf.tell() >= PART:
                if gz:
                    gz.close()
                flush()
            if i % 100 == 0:
                print(f"   {i}/{len(blobs)} files, {rows:,} rows", flush=True)
        flush(final=True)
        s3.complete_multipart_upload(Bucket=a.bucket, Key=out_key, UploadId=mp["UploadId"], MultipartUpload={"Parts": parts})
    except BaseException:
        s3.abort_multipart_upload(Bucket=a.bucket, Key=out_key, UploadId=mp["UploadId"])
        raise
    print(f"DONE: {rows:,} rows from {len(blobs) - empty} surveys ({empty} empty files skipped) -> s3://{a.bucket}/{out_key}  "
          f"({time.time() - t0:.0f}s)")


if __name__ == "__main__":
    main()
