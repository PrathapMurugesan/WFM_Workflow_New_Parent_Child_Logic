"""One-off repair: give the S3 silver of the listed surveys the ids the database has ({UPC}_P<phase>C<cycle>).

Silver built before the phase / cycle tag has ids with the UPC only (N_02001_13003_GJ_master_pothole_000001). Such
surveys were pushed with push_silver --prefix-ids, so the database (master_* tables) and the DHMS references
(udm_defect_reference.defect_id) carry N_02001_13003_GJ_P1C1_master_pothole_000001, while S3 still has the old form;
gold then finds no reference for these rows (every status Open). push_silver/check_silver_ids.py shows it
(verdict SILVER_NO_TAG). This tool rewrites the S3 copies the same way push.py did (push_silver/dhms_push/id_prefix.py):
in the id columns (id, parent_id, record_id, source_defect_id, defect_id) the UPC not yet followed by _P<n> becomes
{UPC}_P<phase>C<cycle>; ids that already carry a tag and every other column stay as they are.

Files changed, only rows / files of the listed surveys (upc + phase + cycle):
  silver   <silver root>/Zone=/Phase=/Cycle=/UPC=<upc>/**/*.parquet|csv   (dlm_kpi_new, dlm_kpi, image_uploads.csv)
  gold     <gold dir>/<status table>.csv of every --gold-dir and its newest dated copy        (rows of the survey)
  lake     <lake root>/<table>/*.parquet (WFM Silver/Latest, one file per table, all surveys)  (rows of the survey)
Dry run by default: the list of files and changed ids goes to logs/manual/cycle_tag_fix_<time>/, nothing in S3
changes. --apply: every changed file is first copied to <bucket>/<silver root key>/_backup_cycle_tag/<time>/<same key>,
then overwritten. The database is NOT changed (it already has the tagged ids).

    python tools/fix_cycle_tag_ids_s3.py --surveys push_silver/surveys/gandhinagar_13.txt            # dry run
    python tools/fix_cycle_tag_ids_s3.py --surveys push_silver/surveys/gandhinagar_13.txt --apply    # back up + write
"""
import argparse
import io
import re
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from fix_display_ids_s3 import env_value, gold_targets, list_files, read_bytes, rel, write_bytes  # noqa: E402

ID_COLUMNS = ["id", "parent_id", "record_id", "source_defect_id", "defect_id"]   # = push_silver id_prefix.py
BACKUP = "_backup_cycle_tag"


def norm_upc(u):
    return re.sub(r"[-/\s]+", "_", str(u or "")).strip("_").upper()


def norm_num(v):
    return re.sub(r"\.0+$", "", str(v if v is not None else "").strip())


def read_survey_list(path):
    """zone phase cycle upc per line (as push_silver batch lists); comments / headers skipped."""
    out = []
    for line in open(path, encoding="utf-8"):
        parts = [p for p in re.split(r"[\t,; ]+", line.strip()) if p]
        at = next((i for i, x in enumerate(parts) if "/" in x or x.upper().startswith("N_")), None)
        if line.lstrip().startswith("#") or at is None or at < 3:
            continue
        z, p, c, u = parts[at - 3:at + 1]
        out.append({"zone": z.upper(), "phase": re.sub(r"\D", "", p), "cycle": re.sub(r"\D", "", c), "upc": u})
    return out


def tagger(upc, phase, cycle):
    """value -> value with {UPC} (not followed by _P<n>) written as {UPC}_P<phase>C<cycle> (same rule as push.py)."""
    key = norm_upc(upc)
    pat = re.compile(rf"(?<![A-Za-z0-9]){re.escape(key)}(?!_P\d)(?![A-Za-z0-9])")
    new = f"{key}_P{phase}C{cycle}"
    return lambda v: pat.sub(new, v) if isinstance(v, str) else v


# --- rewrites (only the id columns; rows limited by `rows` when given) -------------------------------------------
def rewrite_parquet(data, fn_of_row):
    """fn_of_row: None -> every row with one fn (a survey file) | (row mask array, fn) list for stacked files."""
    import pyarrow as pa
    import pyarrow.parquet as pq
    table = pq.read_table(io.BytesIO(data))
    changed, examples = 0, []
    for col in [c for c in ID_COLUMNS if c in table.column_names]:
        i = table.column_names.index(col)
        if not (pa.types.is_string(table.schema.field(i).type) or pa.types.is_large_string(table.schema.field(i).type)):
            continue
        old = table.column(col).to_pylist()
        new = list(old)
        for mask, fn in fn_of_row(table):
            for k in mask:
                new[k] = fn(old[k])
        diff = [(a, b) for a, b in zip(old, new) if a != b]
        if diff:
            changed += len(diff)
            examples += diff[:2]
            table = table.set_column(i, col, pa.array(new, type=table.schema.field(i).type))
    if not changed:
        return None, 0, []
    buf = io.BytesIO()
    pq.write_table(table, buf)
    return buf.getvalue(), changed, examples


def rewrite_csv(data, fn_of_row):
    text = data.decode("utf-8-sig")
    df = pd.read_csv(io.StringIO(text), dtype=str, keep_default_na=False)
    changed, examples = 0, []
    for col in [c for c in ID_COLUMNS if c in df.columns]:
        new = df[col].copy()
        for mask, fn in fn_of_row(df):
            new.iloc[mask] = df[col].iloc[mask].map(lambda v: fn(v) if v != "" else v).to_numpy()
        diff = new != df[col]
        if diff.any():
            changed += int(diff.sum())
            examples += list(zip(df.loc[diff, col].head(2), new[diff].head(2)))
            df[col] = new
    if not changed:
        return None, 0, []
    bom = data.startswith(b"\xef\xbb\xbf")
    return df.to_csv(index=False).encode("utf-8-sig" if bom else "utf-8"), changed, examples


def whole_file(fn):
    """A survey's own file: every row."""
    def rows(t):
        n = t.num_rows if hasattr(t, "num_rows") else len(t)
        return [(list(range(n)), fn)]
    return rows


def stacked(surveys):
    """A file with many surveys (gold status table, lake table): only the rows of the listed surveys."""
    def rows(t):
        df = t.select([c for c in ("upc", "phase", "cycle") if c in t.column_names]).to_pandas() \
            if hasattr(t, "num_rows") else t
        if not {"upc", "phase", "cycle"} <= set(df.columns):
            return []
        key = df["upc"].map(norm_upc) + "|" + df["phase"].map(norm_num) + "|" + df["cycle"].map(norm_num)
        out = []
        for s in surveys:
            idx = [int(i) for i in (key == f"{norm_upc(s['upc'])}|{s['phase']}|{s['cycle']}").to_numpy().nonzero()[0]]
            if idx:
                out.append((idx, tagger(s["upc"], s["phase"], s["cycle"])))
        return out
    return rows


def backup_key(location, silver_root, stamp):
    if location.startswith("s3://"):
        bucket, _, key = location[5:].partition("/")
        sroot = silver_root[5:].partition("/")[2].rstrip("/")
        return f"s3://{bucket}/{sroot}/{BACKUP}/{stamp}/{key}"
    return str(Path(silver_root) / BACKUP / stamp / rel(location, Path(silver_root).parent))


def fix_survey_folder(folder, upc, phase, cycle, silver_root, apply, log=print):
    """One survey's own silver folder (<root>/Zone=/Phase=/Cycle=/UPC=<upc>): id columns to {UPC}_P<p>C<c>.
    Used by push_silver/batch_push.py before a --prefix-ids push, so S3 has the ids the database gets.
    Returns {'files': n changed, 'ids': n changed, 'backup': folder or ''}; apply=False only counts."""
    folder = str(folder).rstrip("/\\")
    fn = whole_file(tagger(upc, phase, cycle))
    files = [f for f, _ in list_files(folder) if f"/{BACKUP}/" not in f.replace("\\", "/")
             and f.endswith((".parquet", ".csv"))]
    changed = []
    for f in files:
        data = read_bytes(f)
        new, n, ex = (rewrite_parquet if f.endswith(".parquet") else rewrite_csv)(data, fn)
        if new is not None:
            changed.append((f, data, new, n, ex))
    ids = sum(c[3] for c in changed)
    backup = ""
    if changed and apply:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        for f, old, _, _, _ in changed:
            write_bytes(backup_key(f, silver_root, stamp), old)
        for f, _, new, _, _ in changed:
            write_bytes(f, new)
        backup = f"{str(silver_root).rstrip('/')}/{BACKUP}/{stamp}/"
    ex = next((c[4][0] for c in changed if c[4]), None)
    log(f"Silver ids: {len(changed)} of {len(files)} files {'tagged' if apply else 'would be tagged'} "
        f"P{phase}C{cycle} ({ids:,} ids)" + (f", e.g. {ex[0]} -> {ex[1]}" if ex else "")
        + (f"; originals in {backup}" if backup else ""))
    return {"files": len(changed), "ids": ids, "backup": backup}


def main(argv=None):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    gold = env_value("S3_GOLD_OUTPUT_DIR", "s3://dhms-new-stgae/DHMS/NSV/Gold").rstrip("/")
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter,
                                epilog="\n".join(__doc__.split("\n")[1:]))
    p.add_argument("--surveys", required=True, help="list file: zone phase cycle upc per line")
    p.add_argument("--silver-root", default=env_value("S3_SILVER_INPUT_DIR", "s3://dhms-new-stgae/DHMS/NSV/Silver"))
    p.add_argument("--gold-dir", action="append", help=f"gold folder with the status tables (default {gold}/Latest "
                                                       f"and {gold}/Latest_v2)")
    p.add_argument("--lake-root", action="append",
                   help="Latest lake folder(s) with <table>/<table>.parquet (default s3://dhms-new-stgae/NSV/Silver/Latest)")
    p.add_argument("--no-gold", action="store_true")
    p.add_argument("--no-lake", action="store_true")
    p.add_argument("--apply", action="store_true", help="back up and write (default: dry run)")
    p.add_argument("--out", default=str(ROOT / "logs" / "manual" / f"cycle_tag_fix_{datetime.now():%Y%m%d_%H%M%S}"))
    o = p.parse_args(argv)
    silver = o.silver_root.rstrip("/\\")
    gold_dirs = [] if o.no_gold else (o.gold_dir or [f"{gold}/Latest", f"{gold}/Latest_v2"])
    lakes = [] if o.no_lake else (o.lake_root or ["s3://dhms-new-stgae/NSV/Silver/Latest"])
    surveys = read_survey_list(o.surveys)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out = Path(o.out)
    out.mkdir(parents=True, exist_ok=True)
    print(f"{'APPLY' if o.apply else 'DRY RUN'} | {len(surveys)} surveys | silver {silver}\n"
          f"gold {gold_dirs or '-'} | lake {lakes or '-'}\n", flush=True)

    jobs = []                                                   # (location, kind, rows-function, label)
    for s in surveys:
        folder = f"{silver}/Zone={s['zone']}/Phase={s['phase']}/Cycle={s['cycle']}/UPC={norm_upc(s['upc'])}"
        files = [f for f, _ in list_files(folder) if f"/{BACKUP}/" not in f.replace("\\", "/")
                 and f.endswith((".parquet", ".csv"))]
        print(f"{s['upc']} P{s['phase']}C{s['cycle']}: {len(files)} silver files in {folder}", flush=True)
        if not files:
            print("   WARNING: no silver files found - check zone / folder name")
        fn = whole_file(tagger(s["upc"], s["phase"], s["cycle"]))
        jobs += [(f, "parquet" if f.endswith(".parquet") else "csv", fn, f"{s['upc']} P{s['phase']}C{s['cycle']}")
                 for f in files]
    many = stacked(surveys)
    if gold_dirs:
        try:
            g = gold_targets(gold_dirs, list_files)
        except Exception as e:                                  # gold folder missing / not readable: report, go on
            g = []
            print(f"gold: could not list {gold_dirs}: {e}")
        print(f"\ngold status files: {len(g)}")
        jobs += [(f, "csv", many, "gold") for f in g]
    for lake in lakes:
        try:
            lf = [f for f, _ in list_files(lake) if f.endswith(".parquet")]
        except Exception as e:
            lf = []
            print(f"lake: could not list {lake}: {e}")
        print(f"lake {lake}: {len(lf)} parquet files")
        jobs += [(f, "parquet", many, "lake") for f in lf]

    changed, report = [], []
    for f, kind, rows, label in jobs:
        data = read_bytes(f)
        new, n, ex = (rewrite_parquet if kind == "parquet" else rewrite_csv)(data, rows)
        report.append({"file": f, "what": label, "ids_changed": n,
                       "example": "; ".join(f"{a} -> {b}" for a, b in ex[:1])})
        if new is not None:
            changed.append((f, data, new, n, label, ex))

    print(f"\nfiles that change: {len(changed)} of {len(jobs)} read")
    for f, _, _, n, label, ex in changed:
        print(f"  {n:8,} ids  [{label}]  {f}")
        if ex:
            print(f"           e.g. {ex[0][0]}  ->  {ex[0][1]}")
    pd.DataFrame(report, columns=["file", "what", "ids_changed", "example"]).to_csv(out / "files.csv", index=False)
    print(f"\nreport: {out / 'files.csv'}")
    if not o.apply:
        print("\nDRY RUN - nothing written. Check the list, then run again with --apply")
        return 0
    for f, old, _, _, _, _ in changed:
        write_bytes(backup_key(f, silver, stamp), old)
    for f, _, new, _, _, _ in changed:
        write_bytes(f, new)
    write_bytes(backup_key(f"{silver}/files.csv", silver, stamp) if silver.startswith("s3://")
                else str(Path(silver) / BACKUP / stamp / "files.csv"), (out / "files.csv").read_bytes())
    print(f"\nAPPLIED: {len(changed)} files written; originals in {silver}/{BACKUP}/{stamp}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
