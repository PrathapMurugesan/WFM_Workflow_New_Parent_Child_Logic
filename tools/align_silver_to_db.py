"""Make S3 silver carry exactly the ids prod has, for surveys whose push changed the ids on the way in.

push.py can rewrite ids while pushing (--upc: other UPC; --prefix-ids: {UPC} -> {UPC}_P{p}C{c}); the S3 silver
then keeps the old ids and no longer matches prod / udm_defect_reference. Per survey this tool:
  1. reads the silver folder (found by its UPC, letters/digits only)
  2. applies the push transforms: --upc rewrite (dhms_push.upc_override) when the DB upc differs, and
     --prefix-ids (dhms_push.id_prefix) - "auto" tries without and with the prefix and keeps the one that matches
  3. compares, per table, the transformed silver ids (and defect_id) with the ids prod has for that survey
  4. --apply, only if EVERY table matches prod exactly: backup the folder, write the transformed files
     (to UPC=<db upc> when the upc changes, else in place), read back, then delete the old folder if renamed
Nothing is written in the dry run or when any table does not match.

  python tools/align_silver_to_db.py                       # dry run, all surveys below
  python tools/align_silver_to_db.py --only N/05035/02001/PB --phase 1 --cycle 1
  python tools/align_silver_to_db.py --apply
Needs .env for prod (read only) and S3 access.
"""

import argparse
import io
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "push_silver"))
sys.path.insert(0, str(ROOT / "tools"))
from dhms_push import config  # noqa: E402
from dhms_push.id_prefix import prefix_ids  # noqa: E402
from dhms_push.upc_override import override_upc  # noqa: E402
from check_upc_rekey import key, und  # noqa: E402
from rekey_silver_s3 import BACKUP, BUCKET, SILVER, LocalStore, S3Store, find_folder, rewrite  # noqa: E402

# (zone, phase, cycle, upc in the silver folder, upc in prod)
SURVEYS = [
    ("A", 1, 1, "N/01007/04002/DL", "N/01007/04001/DL"), ("A", 1, 2, "N/01007/04002/DL", "N/01007/04001/DL"),
    ("A", 1, 1, "N/05035/02001/PB", "N/05035/02001/PB"), ("A", 1, 2, "N/05035/02001/PB", "N/05035/02001/PB"),
    ("B", 1, 1, "N_02017_04002_RJ_N_02017_04003_GJ", "N/02017/04002/RJ"),
]
SILVER_TO_DB = {name: table for table, name, _ in config.TARGETS}


def like_any(upc, ph, cy):
    u = und(upc).upper().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return [f"%{u}\\_P{ph}\\_C{cy}%", f"%{u}\\_P{ph}C{cy}%"]


def read_table(engine, sch, table, cols, upcs):
    """All rows of the given upcs in one prod table, one pass: by upc_code when the table has it,
    else by id prefix (ids start with the upc). Returns (table, DataFrame, seconds)."""
    t0 = time.time()
    want = [c for c in ("id", "defect_id") if c in cols]
    sel = ", ".join(f'"{x}"::text AS "{x}"' for x in want)
    with engine.connect() as c:
        c.execute(text("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY"))
        c.execute(text("SET statement_timeout = '3600s'"))
        if "upc_code" in cols:
            forms = sorted({f for u in upcs for f in (und(u).upper(), str(u).replace("_", "/"))})
            d = pd.read_sql(text(f'SELECT {sel} FROM {sch}."{table}" WHERE upc_code = ANY(:v)'), c, params={"v": forms})
        else:
            pats = [und(u).upper().replace("_", "\\_") + "\\_%" for u in upcs]
            d = pd.read_sql(text(f'SELECT {sel} FROM {sch}."{table}" WHERE id::text LIKE ANY(CAST(:p AS text[]))'),
                            c, params={"p": pats})
    return table, d, time.time() - t0


def survey_rows(d, upc, ph, cy):
    """Rows of one survey: the id holds {UPC}_P{ph}C{cy} or {UPC}_P{ph}_C{cy}."""
    rx = rf"(?<![A-Za-z0-9]){re.escape(und(upc).upper())}_P{ph}_?C{cy}(?![0-9])"
    return d[d["id"].astype(str).str.contains(rx, regex=True)]


def transformed(frames, silver_upc, db_upc, ph, cy, prefix):
    out = {t: df.copy() for t, df in frames.items()}
    if key(silver_upc) != key(db_upc):
        override_upc(out, silver_upc, db_upc)
    if prefix:
        prefix_ids(out, {"upc": db_upc, "phase": ph, "cycle": cy})
    return out


ONE_PER_UPC = {"geometry_parent"}      # prod keeps one row per UPC: the cycle pushed last holds it


def compare(frames, prod):
    rows, ok, examples = [], True, []
    for t, df in frames.items():
        dbt = SILVER_TO_DB.get(t)
        if dbt not in prod:
            continue
        r = {"silver_table": t, "db_table": dbt, "silver_rows": len(df)}
        if dbt in ONE_PER_UPC and not prod[dbt].get("id"):
            r["note"] = "prod row held by another cycle of this UPC - not compared"
            rows.append(r); continue
        for c in ("id", "defect_id"):
            if c in df.columns and c in prod[dbt]:
                s, p = set(df[c].dropna().astype(str)), prod[dbt][c]
                r[f"{c}_match"] = s == p
                r[f"{c}_only_silver"] = len(s - p); r[f"{c}_only_db"] = len(p - s)
                ok &= s == p
                if s != p:
                    examples.append((dbt, c, sorted(s - p)[:3], sorted(p - s)[:3]))
        rows.append(r)
    return pd.DataFrame(rows), ok, examples


def one(st, bulk, zone, ph, cy, silver_upc, db_upc, mode, apply, stamp, replace_target=False):
    head = f"{silver_upc} P{ph}C{cy} (zone {zone}) -> prod {db_upc}"
    print(f"\n{'=' * 100}\n{head}", flush=True)
    rec = {"survey": head}
    src = find_folder(st, zone, ph, cy, silver_upc)
    if not src:
        print("   silver folder not found"); rec["status"] = "NO_SOURCE"; return rec
    dst = f"{SILVER}/Zone={zone}/Phase={ph}/Cycle={cy}/UPC={und(db_upc).upper()}/"
    keys = st.list(src)
    print(f"   silver s3://{BUCKET}/{src} ({len(keys)} files)")
    frames, fkey, other = {}, {}, {}
    for k in keys:
        rel = k[len(src):]
        if rel.endswith(".parquet") and Path(rel).stem in SILVER_TO_DB and Path(rel).stem not in frames:
            frames[Path(rel).stem] = pd.read_parquet(io.BytesIO(st.get(k))); fkey[Path(rel).stem] = rel
        else:
            other[rel] = k
    prod = {}
    for t in frames:
        dbt = SILVER_TO_DB[t]
        if dbt in bulk:
            d = survey_rows(bulk[dbt], db_upc, ph, cy)
            prod[dbt] = {c: set(d[c].dropna()) for c in ("id", "defect_id") if c in d.columns}
    print(f"   prod rows of this survey: " + ", ".join(f"{t} {len(v.get('id', ())):,}" for t, v in sorted(prod.items())))
    tries = [False, True] if mode == "auto" else [mode == "on"]
    best = None
    for pre in tries:
        tf = transformed(frames, silver_upc, db_upc, ph, cy, pre)
        res, ok, ex = compare(tf, prod)
        print(f"   transform: {'--upc + ' if key(silver_upc) != key(db_upc) else ''}{'prefix-ids' if pre else 'no prefix'}"
              f" -> {'ALL TABLES MATCH PROD' if ok else 'mismatch'}")
        if best is None or ok:
            best = (pre, tf, res, ok, ex)
        if ok:
            break
    pre, tf, res, ok, ex = best
    print(res.to_string(index=False))
    for dbt, c, only_s, only_p in ex[:6]:
        print(f"   e.g. {dbt}.{c}: silver {only_s}\n        {' ' * len(dbt + c)}   prod   {only_p}")
    sample = next((df["id"].iloc[0] for df in frames.values() if "id" in df.columns and len(df)), "")
    sample_t = next((df["id"].iloc[0] for df in tf.values() if "id" in df.columns and len(df)), "")
    print(f"   sample id: {sample}  ->  {sample_t}")
    rec.update(prefix=pre, compare=res.to_dict("records"))
    if not ok:
        print("   NOT WRITTEN: silver after the push transforms does not equal prod (see *_only_* counts)")
        rec["status"] = "MISMATCH"; return rec
    if not apply:
        rec["status"] = "DRY_RUN_MATCH"; return rec
    rename = src != dst
    existing = st.list(dst) if rename else []
    if existing:
        parq = [k for k in existing if k.endswith(".parquet")]
        rows = {Path(k).stem: len(pd.read_parquet(io.BytesIO(st.get(k)))) for k in parq}
        print(f"   target {dst} already has {len(existing)} files; parquet rows: {rows}")
        if not replace_target:
            print("   BLOCKED (nothing written) - rerun with --replace-target to back it up and replace it")
            rec["status"] = "BLOCKED_TARGET_EXISTS"; return rec
        bt = f"{BACKUP}/align_{stamp}/replaced_target/{dst}"
        for k in existing:
            st.copy(k, bt + k[len(dst):])
        if len(st.list(bt)) != len(existing):
            print("   FAILED target backup - nothing written"); rec["status"] = "FAILED_BACKUP"; return rec
        st.delete(existing)
        print(f"   existing target backed up to s3://{BUCKET}/{bt} and removed")
    bk = f"{BACKUP}/align_{stamp}/{src}"
    for k in keys:
        st.copy(k, bk + k[len(src):])
    if len(st.list(bk)) != len(keys):
        print("   FAILED backup - nothing written"); rec["status"] = "FAILED_BACKUP"; return rec
    print(f"   backup: s3://{BUCKET}/{bk}")
    written = {}
    for t, df in tf.items():
        buf = io.BytesIO(); df.to_parquet(buf, index=False)
        nk = dst + fkey[t]
        st.put(nk, buf.getvalue()); written[nk] = len(df)
    if rename:                                   # other files move along, with the upc replaced
        for rel, k in other.items():
            data, _ = rewrite(st.get(k), rel, silver_upc, db_upc)
            st.put(dst + rel, data)
    bad = [nk for nk, n in written.items() if len(pd.read_parquet(io.BytesIO(st.get(nk)))) != n]
    if bad:
        print(f"   FAILED verify: {bad}"); rec["status"] = "FAILED_VERIFY"; return rec
    if rename:
        st.delete(keys)
    rec.update(status="DONE", backup=bk, dst=dst)
    print(f"   written to s3://{BUCKET}/{dst} and verified{' - old folder deleted (kept in backup)' if rename else ''}")
    return rec


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only"); ap.add_argument("--phase", type=int); ap.add_argument("--cycle", type=int)
    ap.add_argument("--prefix", choices=["auto", "on", "off"], default="auto")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--replace-target", action="store_true",
                    help="when the folder is renamed and the new folder already exists: back it up and replace it")
    ap.add_argument("--workers", type=int, default=6, help="prod tables read at the same time")
    ap.add_argument("--cache", default="/root/align_cache",
                    help="keep the prod reads here and reuse them on the next run ('' = off; delete to re-read)")
    ap.add_argument("--local", help=argparse.SUPPRESS)
    ap.add_argument("--log", default="align_silver_to_db.json")
    a = ap.parse_args()
    todo = [s for s in SURVEYS if (not a.only or key(s[3]) == key(a.only))
            and (a.phase is None or s[1] == a.phase) and (a.cycle is None or s[2] == a.cycle)]
    if not todo:
        sys.exit("no survey matches")
    pd.set_option("display.width", 250); pd.set_option("display.max_columns", 20)
    st = LocalStore(a.local) if a.local else S3Store(BUCKET)
    db = config.load_db_settings(); engine = config.get_engine(db)
    with engine.connect() as c:
        cols = pd.read_sql(text("SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = :s"),
                           c, params={"s": db.schema})
    tcols = cols.groupby("table_name")["column_name"].apply(set).to_dict()
    stamp = time.strftime("%Y%m%d_%H%M%S")
    print(f"MODE: {'APPLY' if a.apply else 'DRY RUN (nothing written)'}   surveys: {len(todo)}   "
          f"DB: {db.name} on {db.host} (schema {db.schema})")
    if db.name != "dhms_production" and not a.local:
        sys.exit(f"STOP: connected to database '{db.name}', not dhms_production - check the .env / wrapper")
    upcs = sorted({s[4] for s in todo})
    tables = sorted({t for t in SILVER_TO_DB.values() if "id" in tcols.get(t, set())})
    print(f"reading {len(tables)} prod tables once for {len(upcs)} upc(s), {a.workers} at a time ...", flush=True)
    bulk, t0 = {}, time.time()
    cache = Path(a.cache) if a.cache else None
    if cache:
        cache.mkdir(parents=True, exist_ok=True)
        tag = re.sub(r"[^A-Za-z0-9]+", "_", "-".join(upcs))
        for t in list(tables):
            f = cache / f"{tag}__{t}.parquet"
            if f.exists():
                bulk[t] = pd.read_parquet(f); tables.remove(t)
                print(f"   {t:<30} {len(bulk[t]):>9,} rows  (cache)", flush=True)
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        for t, d, sec in ex.map(lambda t: read_table(engine, db.schema, t, tcols[t], upcs), tables):
            bulk[t] = d
            if cache:
                d.to_parquet(cache / f"{tag}__{t}.parquet", index=False)
            print(f"   {t:<30} {len(d):>9,} rows  {sec:5.0f}s", flush=True)
    print(f"prod read in {time.time() - t0:.0f}s")
    recs = [one(st, bulk, *s, mode=a.prefix, apply=a.apply, stamp=stamp, replace_target=a.replace_target) for s in todo]
    Path(a.log).write_text(json.dumps(recs, indent=1, default=str))
    print("\nsummary: " + ", ".join(f"{k} {v}" for k, v in pd.Series([r["status"] for r in recs]).value_counts().items())
          + f"   log: {a.log}")


if __name__ == "__main__":
    main()
