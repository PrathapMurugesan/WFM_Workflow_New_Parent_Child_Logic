"""Push ONLY geometry_parent + geometry_child of one UPC from S3 silver to the database (all its surveys, or one
phase / cycle). Every other table is left as it is.

Per survey (Silver/Zone=*/Phase=*/Cycle=*/UPC=<UPC>/dlm_kpi_new with a geometry_child.parquet), oldest phase /
cycle first, so geometry_parent ends with the latest survey (it holds the last pushed survey of a UPC):
    push_silver/push.py --silver <folder> --tables geometry_parent,geometry_child --prefix-ids --copy [--apply]
push.py --mode replace (default) deletes only this survey's geometry rows (UPC + phase + cycle, geometry_child by
parent_id) and inserts the silver rows, in one transaction; any error -> rolled back. Without --apply: dry run
(READ ONLY check, report only).

    python tools/push_geometry.py --upc N/02004/04001/OR                       # dry run, every survey of the UPC
    python tools/push_geometry.py --upc N/02004/04001/OR --cycle 2             # dry run, P*C2 only
    python tools/push_geometry.py --upc N/02004/04001/OR --phase 1 --cycle 2 --apply
    python tools/push_geometry.py --upc N/02004/04001/OR,N/05012/04001/PB --apply   # several UPCs
"""
import argparse
import re
import subprocess
import sys
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parents[1]
BUCKET = "dhms-new-stgae"
SILVER = "DHMS/NSV/Silver/"
TABLES = "geometry_parent,geometry_child"
s3 = boto3.client("s3")


def subdirs(prefix):
    out = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=prefix, Delimiter="/"):
        out += [p["Prefix"] for p in page.get("CommonPrefixes", [])]
    return out


def has(key):
    try:
        s3.head_object(Bucket=BUCKET, Key=key)
        return True
    except Exception:
        return False


def surveys(u, phase=None, cycle=None):
    res = []
    for z in subdirs(SILVER):
        if not z.rstrip("/").rsplit("/", 1)[-1].startswith("Zone="):
            continue
        for p in subdirs(z):
            ph = p.rstrip("/").rsplit("=", 1)[-1]
            if phase and ph != str(phase):
                continue
            for c in subdirs(p):
                cy = c.rstrip("/").rsplit("=", 1)[-1]
                if cycle and cy != str(cycle):
                    continue
                folder = f"{c}UPC={u}/dlm_kpi_new"
                if has(f"{folder}/geometry_child.parquet"):
                    res.append((int(ph) if ph.isdigit() else 0, int(cy) if cy.isdigit() else 0,
                                z.rstrip("/").rsplit("=", 1)[-1], f"s3://{BUCKET}/{folder}"))
    return sorted(res)


def main():
    ap = argparse.ArgumentParser(description="Push only geometry_parent + geometry_child of a UPC")
    ap.add_argument("--upc", required=True, help="N/02004/04001/OR (or N_02004_04001_OR); several: comma-separated")
    ap.add_argument("--phase"); ap.add_argument("--cycle")
    ap.add_argument("--apply", action="store_true", help="really write (default: dry run)")
    ap.add_argument("--db", help="database (default DB_NAME in .env)")
    a = ap.parse_args()
    results = []
    for upc in [x.strip() for x in a.upc.split(",") if x.strip()]:
        u = re.sub(r"[-/\s]+", "_", upc).strip("_").upper()
        found = surveys(u, a.phase, a.cycle)
        if not found:
            print(f"!! {u}: no silver folder with geometry_child.parquet"
                  + (f" for phase {a.phase}" if a.phase else "") + (f" cycle {a.cycle}" if a.cycle else ""))
            results.append((u, "-", "NO_SILVER"))
            continue
        for ph, cy, zone, folder in found:
            tag = f"{u} P{ph}C{cy} (Zone={zone})"
            print(f"\n===== {'APPLY' if a.apply else 'DRY RUN'} {tag}\n      {folder}", flush=True)
            cmd = [sys.executable, "-u", str(ROOT / "push_silver" / "push.py"), "--silver", folder,
                   "--tables", TABLES, "--prefix-ids", "--copy"] + (["--apply"] if a.apply else []) \
                  + (["--db", a.db] if a.db else [])
            rc = subprocess.call(cmd, cwd=str(ROOT / "push_silver"))
            status = {0: "OK", 1: "BLOCKED/FAILED (nothing written for this survey)", 2: "NO CONNECTION/NO SILVER"}.get(rc, f"exit {rc}")
            print(f"===== {tag}: {status}", flush=True)
            results.append((u, f"P{ph}C{cy}", status))
    print("\nSUMMARY (" + ("APPLY" if a.apply else "DRY RUN - nothing written, re-run with --apply") + ")")
    for r in results:
        print(f"  {r[0]:<20} {r[1]:<6} {r[2]}")
    sys.exit(0 if all(r[2] == "OK" for r in results) else 1)


if __name__ == "__main__":
    main()
