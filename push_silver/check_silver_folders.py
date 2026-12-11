"""For every survey of the status list: which S3 silver folder(s) it has and which one the push would use (read-only).

For each row (zone, phase, cycle, UPC, Survey_UPC) under Silver/Zone=/Phase=/Cycle=/ it reports:
  own_folder        UPC=<UPC> exists, and how many files its dlm_kpi_new has
  survey_folders    the Survey_UPC folder(s) and their file counts
  combined_folders  any folder whose name holds this UPC together with another UPC (e.g. A_..._B_...)
  push_uses         the folder batch_push.silver_of picks: own folder first, then the Survey_UPC folder(s)
  verdict           OWN / SURVEY_UPC / COMBINED_ONLY / OWN_EMPTY (picked folder has no files) / NO_FOLDER

    python check_silver_folders.py                               # all rows of surveys/status_list_all.csv
    python check_silver_folders.py --ro Nagpur --out reports/silver_folders_nagpur.csv
"""

import argparse
import os
import re

import boto3
import pandas as pd

ROOT = os.getenv("SILVER_ROOT", "s3://dhms-new-stgae/DHMS/NSV/Silver")
UPC_RE = r"[NM]_\d{4,5}_\d{5}_[A-Z]{2}(?:-RCW)?"


def key(v):
    return re.sub(r"[^0-9a-z]", "", str(v).lower())


def split(v):
    return [p.strip() for p in re.split(r"[;,|\n]+", str(v or "")) if p.strip()]


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--list", default="surveys/status_list_all.csv")
    ap.add_argument("--ro", action="append", help="only this RO (repeatable), e.g. Nagpur")
    ap.add_argument("--out", default="reports/check_silver_folders.csv")
    a = ap.parse_args()

    s = pd.read_csv(a.list, dtype=str).fillna("")
    if a.ro:
        want = {r.lower().replace("ro ", "").strip() for r in a.ro}
        s = s[s["RO"].str.lower().str.replace("ro ", "").str.strip().isin(want)]

    bucket, base = ROOT[len("s3://"):].split("/", 1)
    s3 = boto3.client("s3")
    pg = s3.get_paginator("list_objects_v2")
    folders, files = {}, {}

    def list_cycle(z, p, c):
        k = (z, p, c)
        if k not in folders:
            names = []
            for page in pg.paginate(Bucket=bucket, Prefix=f"{base}/Zone={z}/Phase={p}/Cycle={c}/", Delimiter="/"):
                names += [x["Prefix"].rstrip("/").rsplit("/", 1)[-1] for x in page.get("CommonPrefixes", [])]
            folders[k] = [n for n in names if n.startswith("UPC=")]
        return folders[k]

    def n_files(z, p, c, name):
        k = (z, p, c, name)
        if k not in files:
            n = 0
            for page in pg.paginate(Bucket=bucket, Prefix=f"{base}/Zone={z}/Phase={p}/Cycle={c}/{name}/dlm_kpi_new/"):
                n += sum(1 for o in page.get("Contents", []) if not o["Key"].endswith("/"))
            files[k] = n
        return files[k]

    rows = []
    for _, r in s.iterrows():
        z, p, c = r["Zone"], r["Phase"], r["Cycle"]
        names = list_cycle(z, p, c)
        by_key = {key(n[4:]): n for n in names}
        upcs = split(r["UPC"]) or [r["UPC"]]
        surveys = [u for u in split(r["Survey_UPC"]) if key(u) not in {key(x) for x in upcs}]

        own = [by_key[key(u)] for u in upcs if key(u) in by_key]
        sur = [by_key[key(u)] for u in surveys if key(u) in by_key]
        comb = [n for n in names if len(re.findall(UPC_RE, n[4:])) > 1
                and any(key(u) in key(n) for u in upcs + surveys)]
        fmt = lambda lst: "; ".join(f"{n[4:]} ({n_files(z, p, c, n)} files)" for n in lst)

        uses = (own or sur or [None])[0]
        if uses is None:
            verdict = "COMBINED_ONLY" if comb else "NO_FOLDER"
        elif n_files(z, p, c, uses) == 0:
            verdict = "OWN_EMPTY" if own else "SURVEY_UPC_EMPTY"
        else:
            verdict = "OWN" if own else "SURVEY_UPC"
        rows.append({"ro": r["RO"] or "(no RO)", "zone": z, "phase": p, "cycle": c, "upc": r["UPC"],
                     "survey_upc": r["Survey_UPC"], "silver_status": r.get("Silver_Status", ""),
                     "own_folder": fmt(own), "survey_folders": fmt(sur), "combined_folders": fmt(comb),
                     "push_uses": uses[4:] if uses else "", "verdict": verdict})

    out = pd.DataFrame(rows)
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    out.to_csv(a.out, index=False)

    print(f"{len(out)} surveys | {sum(len(v) for v in folders.values())} UPC folders in {len(folders)} cycles\n")
    print("== per RO")
    print(pd.crosstab(out["ro"], out["verdict"], margins=True, margins_name="TOTAL").to_string())
    bad = out[~out["verdict"].isin(["OWN"])]
    print(f"\n== not from the own folder ({len(bad)} surveys)")
    for _, r in bad.sort_values(["ro", "upc", "phase", "cycle"]).iterrows():
        print(f"  {r.ro:<22} {r.zone} P{r.phase}C{r.cycle} {r.upc:<22} {r.verdict:<16} uses: {r.push_uses or '-'}"
              + (f" | survey: {r.survey_folders}" if r.survey_folders else "")
              + (f" | combined: {r.combined_folders}" if r.combined_folders else ""))
    print(f"\nwritten {a.out}")


if __name__ == "__main__":
    main()
