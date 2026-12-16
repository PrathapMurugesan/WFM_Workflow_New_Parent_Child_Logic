"""Re-key the S3 silver of the re-keyed surveys to the master upc, so S3 silver matches prod.

The 2026-12-15 re-key rewrote the upc only while pushing (push.py --upc); S3 silver still has the old upc in its
folder name (UPC=N_04014_08001_MH-RCW) and in upc_code / upc / project_id / id / parent_id / record_id /
source_defect_id / defect_id. This tool applies the SAME rewrite the push used (dhms_push.upc_override) to every
parquet of the survey folder and moves the folder to UPC=<master upc>:

  dry run (default)  read every file, show per table rows / cells that would change / a sample id before-after,
                     block if the target folder already has files. Nothing is written.
  --apply            1. copy the whole old folder to   <backup>/<stamp>/<old folder key>   (server-side copy)
                     2. write the rewritten parquet (+ other files, text ones with the upc replaced) to the new folder
                     3. read every new file back: same rows as the old one, no cell with the old upc
                     4. only if 3 passed: delete the old folder (it stays in the backup)
                     A failure in 1-3 stops that survey before anything is deleted.
  target folder already there: blocked, with a per-file compare (rows, same ids) of the target vs the rewritten
                     old folder. --replace-target backs the target up to <backup>/<stamp>/replaced_target/ and
                     replaces it (with --apply), then continues as above.

  python tools/rekey_silver_s3.py                                   # dry run, all re-keyed surveys
  python tools/rekey_silver_s3.py --only "N/04014/08001/MH-RCW" --phase 1 --cycle 1
  python tools/rekey_silver_s3.py --apply                           # all, backup + write + verify + delete old
Not touched: Silver/Latest or gold lake copies, the tracker, prod DB (already re-keyed).
"""

import argparse
import io
import json
import re
import sys
import time
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "push_silver"))
sys.path.insert(0, str(ROOT / "tools"))
from dhms_push.upc_override import COLUMNS, override_upc  # noqa: E402
from check_upc_rekey import SURVEYS, key, und  # noqa: E402

BUCKET = "dhms-new-stgae"
SILVER = "DHMS/NSV/Silver"
BACKUP = "DHMS/NSV/Backup/rekey_silver"
TEXT_EXT = (".json", ".csv", ".txt", ".log")


class S3Store:
    def __init__(self, bucket):
        import boto3
        self.b, self.s3 = bucket, boto3.client("s3")

    def list(self, prefix):
        out = []
        for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.b, Prefix=prefix):
            out += [o["Key"] for o in page.get("Contents", [])]
        return out

    def dirs(self, prefix):
        out = []
        for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.b, Prefix=prefix, Delimiter="/"):
            out += [p["Prefix"] for p in page.get("CommonPrefixes", [])]
        return out

    def get(self, k):
        return self.s3.get_object(Bucket=self.b, Key=k)["Body"].read()

    def put(self, k, data):
        self.s3.put_object(Bucket=self.b, Key=k, Body=data)

    def copy(self, src, dst):
        self.s3.copy({"Bucket": self.b, "Key": src}, self.b, dst)

    def delete(self, keys):
        for i in range(0, len(keys), 1000):
            self.s3.delete_objects(Bucket=self.b, Delete={"Objects": [{"Key": k} for k in keys[i:i + 1000]]})


class LocalStore(S3Store):
    """Same interface on a local folder (tests)."""
    def __init__(self, root):
        self.root = Path(root)

    def list(self, prefix):
        base = self.root / prefix
        top = base if base.is_dir() else base.parent
        return sorted(str(p.relative_to(self.root)).replace("\\", "/") for p in top.rglob("*")
                      if p.is_file() and str(p.relative_to(self.root)).replace("\\", "/").startswith(prefix))

    def dirs(self, prefix):
        base = self.root / prefix.rsplit("/", 1)[0]
        stem = prefix.rsplit("/", 1)[1]
        return [str(p.relative_to(self.root)).replace("\\", "/") + "/" for p in sorted(base.glob(stem + "*")) if p.is_dir()]

    def get(self, k):
        return (self.root / k).read_bytes()

    def put(self, k, data):
        (self.root / k).parent.mkdir(parents=True, exist_ok=True); (self.root / k).write_bytes(data)

    def copy(self, src, dst):
        self.put(dst, self.get(src))

    def delete(self, keys):
        for k in keys:
            (self.root / k).unlink()


def old_forms(upc):
    raw = str(upc).strip()
    return [f for f in dict.fromkeys([und(raw), raw, raw.replace("_", "/")]) if f]


def count_old(df, old, new):
    """Cells that still hold the old upc (the new one may be its prefix: MH inside MH-RCW)."""
    n = 0
    pats = [re.compile(rf"(?<![A-Za-z0-9]){re.escape(f)}(?![A-Za-z0-9])") for f in old_forms(old) if key(f) != key(new)]
    for c in [c for c in COLUMNS if c in df.columns]:          # the columns the push rewrites
        if df[c].dtype == object or str(df[c].dtype).startswith("str"):
            s = df[c].dropna().astype(str)
            n += int(sum(s.str.contains(p).sum() for p in pats))
    return n


def rewrite(data, name, old, new):
    """(new bytes, info) for one file of the survey folder."""
    if name.endswith(".parquet"):
        df = pd.read_parquet(io.BytesIO(data))
        sample = str(df["id"].iloc[0]) if "id" in df.columns and len(df) else ""
        changed = override_upc({"t": df}, old, new).get("t", 0)
        buf = io.BytesIO(); df.to_parquet(buf, index=False)
        return buf.getvalue(), {"rows": len(df), "cells_changed": changed, "id_before": sample,
                                "id_after": str(df["id"].iloc[0]) if "id" in df.columns and len(df) else ""}
    if name.endswith(TEXT_EXT):
        txt = data.decode("utf-8", errors="replace")
        n = 0
        for f in sorted(old_forms(old), key=len, reverse=True):
            rep = new if "/" in f else und(new)
            txt, k = re.subn(rf"(?<![A-Za-z0-9]){re.escape(f)}(?![A-Za-z0-9-])", rep, txt); n += k
        return txt.encode("utf-8"), {"rows": None, "cells_changed": n}
    return data, {"rows": None, "cells_changed": 0}


def find_folder(st, zone, ph, cy, upc):
    pre = f"{SILVER}/Zone={zone}/Phase={ph}/Cycle={cy}/UPC="
    hits = [d for d in st.dirs(pre) if key(d[len(pre):].rstrip("/")) == key(upc)]
    return hits[0] if hits else None


def compare(st, existing, dst, out):
    """Existing target files vs the rewritten old folder: rows and ids per file."""
    rows = []
    rel_new = {k[len(dst):]: v for k, v in out.items()}
    for k in sorted(set(existing) | {dst + r for r in rel_new}):
        rel = k[len(dst):]
        r = {"file": rel, "in_target": k in existing, "in_old": rel in rel_new}
        if rel.endswith(".parquet"):
            t = pd.read_parquet(io.BytesIO(st.get(k))) if k in existing else None
            n = pd.read_parquet(io.BytesIO(rel_new[rel][0])) if rel in rel_new else None
            r["target_rows"] = None if t is None else len(t)
            r["old_rows"] = None if n is None else len(n)
            if t is not None and n is not None and "id" in t.columns and "id" in n.columns:
                ti, ni = set(t["id"].astype(str)), set(n["id"].astype(str))
                r["same_ids"] = ti == ni
                r["ids_only_target"] = len(ti - ni); r["ids_only_old"] = len(ni - ti)
            if t is not None and "id" in t.columns and len(t):
                r["target_sample_id"] = str(t["id"].iloc[0])
        rows.append(r)
    return pd.DataFrame(rows)


def one(st, zone, ph, cy, old, new, apply, stamp, log, replace_target=False):
    head = f"{old} P{ph}C{cy} (zone {zone}) -> {new}"
    print(f"\n{'=' * 100}\n{head}", flush=True)
    src = find_folder(st, zone, ph, cy, old)
    dst = f"{SILVER}/Zone={zone}/Phase={ph}/Cycle={cy}/UPC={und(new)}/"
    rec = {"survey": head, "src": src, "dst": dst}
    if not src:
        print("   old folder not found in S3 (already moved?)"); rec["status"] = "NO_SOURCE"; return rec
    if key(src) == key(dst):
        print("   folder already has the master upc"); rec["status"] = "ALREADY"; return rec
    keys = st.list(src)
    existing = st.list(dst)
    if not keys:
        print("   old folder is empty (already moved?)"); rec["status"] = "NO_SOURCE"; return rec
    print(f"   from s3://{BUCKET}/{src}  ({len(keys)} files)\n   to   s3://{BUCKET}/{dst}")
    out, rows = {}, []
    for k in keys:
        rel = k[len(src):]
        data, info = rewrite(st.get(k), rel, old, new)
        out[dst + rel] = (data, k, info)
        rows.append({"file": rel, **info})
    if existing:
        print(f"   TARGET FOLDER ALREADY EXISTS ({len(existing)} files) - compare with the rewritten old folder:")
        print(compare(st, existing, dst, out).to_string(index=False))
        rec["target_files"] = existing
        if not replace_target:
            print("   BLOCKED (nothing written). Rerun with --replace-target to back up and replace the target folder.")
            rec["status"] = "BLOCKED_TARGET_EXISTS"; return rec
    print(pd.DataFrame(rows).to_string(index=False))
    rec["files"] = rows
    if not apply:
        rec["status"] = "DRY_RUN" + ("_WOULD_REPLACE_TARGET" if existing else ""); return rec
    if existing:
        bt = f"{BACKUP}/{stamp}/replaced_target/{dst}"
        for k in existing:
            st.copy(k, bt + k[len(dst):])
        if len(st.list(bt)) != len(existing):
            rec["status"] = "FAILED_BACKUP"; print("   FAILED: target backup incomplete - nothing written"); return rec
        st.delete(existing)
        rec["target_backup"] = bt
        print(f"   existing target backed up to s3://{BUCKET}/{bt} and removed")
    bk = f"{BACKUP}/{stamp}/{src}"
    for k in keys:
        st.copy(k, bk + k[len(src):])
    if len(st.list(bk)) != len(keys):
        rec["status"] = "FAILED_BACKUP"; print("   FAILED: backup incomplete - nothing written"); return rec
    print(f"   backup: s3://{BUCKET}/{bk}")
    for nk, (data, _, _) in out.items():
        st.put(nk, data)
    bad = []
    for nk, (_, okey, info) in out.items():
        if nk.endswith(".parquet"):
            df = pd.read_parquet(io.BytesIO(st.get(nk)))
            left = count_old(df, old, new)
            if len(df) != info["rows"] or left:
                bad.append(f"{nk}: rows {len(df)} vs {info['rows']}, old-upc cells {left}")
    if bad or len(st.list(dst)) != len(keys):
        rec["status"] = "FAILED_VERIFY"; rec["verify"] = bad
        print("   FAILED verify - old folder kept:\n   " + "\n   ".join(bad or ["file count differs"])); return rec
    st.delete(keys)
    rec["status"] = "DONE"; rec["backup"] = bk
    print(f"   verified ({len(keys)} files, rows equal, 0 old-upc cells) - old folder deleted (kept in backup)")
    return rec


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only"); ap.add_argument("--phase", type=int); ap.add_argument("--cycle", type=int)
    ap.add_argument("--apply", action="store_true", help="backup, write, verify, delete old (default: dry run)")
    ap.add_argument("--replace-target", action="store_true",
                    help="if the master-upc folder already exists: back it up, then replace it (default: block)")
    ap.add_argument("--local", help=argparse.SUPPRESS)          # tests: a local folder instead of the bucket
    ap.add_argument("--log", default="rekey_silver_s3.json")
    a = ap.parse_args()
    todo = [s for s in SURVEYS if (not a.only or key(s[3]) == key(a.only))
            and (a.phase is None or s[1] == a.phase) and (a.cycle is None or s[2] == a.cycle)]
    if not todo:
        sys.exit("no survey matches")
    pd.set_option("display.width", 250); pd.set_option("display.max_colwidth", 70)
    st = LocalStore(a.local) if a.local else S3Store(BUCKET)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    print(f"MODE: {'APPLY' if a.apply else 'DRY RUN (nothing written)'}   surveys: {len(todo)}")
    recs = [one(st, *s, apply=a.apply, stamp=stamp, log=a.log, replace_target=a.replace_target) for s in todo]
    Path(a.log).write_text(json.dumps(recs, indent=1, default=str))
    print("\nsummary: " + ", ".join(f"{k} {v}" for k, v in pd.Series([r["status"] for r in recs]).value_counts().items())
          + f"   log: {a.log}")


if __name__ == "__main__":
    main()
