"""One-off patch: put the lane merge-correction (silver/common/lane_fix.py, now part of every silver run) into the
S3 silver of surveys that were built BEFORE it - without re-running silver (ids, display ids, values stay as they are).

Per survey (zone phase cycle upc [survey upc] per line, as the push_silver lists):
  1. bronze D4 10 m report (<bronze root>/Zone=/Phase=/Cycle=/UPC=<upc>/d4/*defect*report*) -> silver d4_to_long ->
     lane_fix.correct_d4_long() with config.LANE_CORRECTION_PARAMS = exactly what a new silver run does
  2. every D4 point the correction moved: original (lat, long, chainage) -> corrected (lat, long)
  3. every parquet / csv of the survey's silver folder: each lat / long column pair (start_lat + start_long,
     l2_end_lat + l2_end_long, start_latitude + start_longitude ...) whose ORIGINAL value is such a point (matched with
     the row's start / end chainage, else by the position alone when that is unambiguous) gets the corrected value.
     Nothing else changes: no other column, no row added / removed. Values that are not a moved D4 point (reference
     lanes L1 / R1 ...) stay as they are; pothole and image files are not touched (their positions come from the
     pothole sheet / the images - a silver run does not move them either). An end_* value is matched to a D4 end
     point, a start_* value to a D4 start point (D4 rows can overlap: 365033-365043 then 365040-365050).
Dry run by default: report only (<out>/lane_patch_report.csv, <out>/lane_patch_tables.csv, <out>/audit/<survey>.csv).
--apply: each changed file is first copied to <silver root>/_backup_lane_correction/<time>/<same key>, then written.
The database is NOT changed: re-push the patched surveys with push_silver/batch_push.py afterwards.

    python tools/patch_lane_correction_s3.py --surveys push_silver/surveys/all_prod_765.txt            # dry run
    python tools/patch_lane_correction_s3.py --surveys push_silver/surveys/all_prod_765.txt --apply
"""
import argparse
import io
import re
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "silver"))
sys.path.insert(0, str(ROOT / "push_silver"))
from fix_display_ids_s3 import env_value, list_files, read_bytes, write_bytes  # noqa: E402
import config  # noqa: E402  (silver config)
from common.lane_fix import correct_d4_long  # noqa: E402
from common.project import d4_to_long  # noqa: E402

BACKUP = "_backup_lane_correction"
SKIP_PARTS = ("/_backup", "/dq/", "/logs/", "/dlm_logs/")
SKIP_NAMES = ("pothole", "image")      # their positions come from the pothole sheet / the images, not the lane GPS
LAT_RE = re.compile(r"^(.*?)(lat|latitude)$", re.I)
CELL = 1e5                                           # index grid: 1e-5 degree (~1 m) cells
MATCH_DEG = 1e-7                                     # same position = within 1e-7 degree (~1 cm)
MATCH_CH_M = 50.0                                    # a repeated D4 position is told apart by chainage within this


def read_surveys(path):
    """batch_push.read_surveys (zone, phase, cycle, upc, survey_upc)"""
    from batch_push import read_surveys as rs
    return rs(path)


def under(u):
    return re.sub(r"[-/\s]+", "_", str(u or "")).strip("_").upper()


def silver_folder(s, silver_root):
    """the survey's silver folder (UPC folder, else its survey-UPC folder) - batch_push.silver_of when the root is
    the push default, else <root>/Zone=/Phase=/Cycle=/UPC=<upc>"""
    base = f"{silver_root.rstrip('/')}/Zone={s['zone']}/Phase={s['phase']}/Cycle={s['cycle']}"
    if silver_root.startswith("s3://"):
        from batch_push import silver_of, SILVER_ROOT
        if silver_root.rstrip("/") == SILVER_ROOT.rstrip("/"):
            folder, _ = silver_of(s)                  # .../UPC=<x>/dlm_kpi_new
            return folder.rsplit("/dlm_kpi_new", 1)[0]
    for u in [s["upc"]] + [x for x in re.split(r"[;|]", s.get("survey_upc") or "") if x.strip()]:
        f = f"{base}/UPC={under(u)}"
        if list_files(f):
            return f
    return f"{base}/UPC={under(s['upc'])}"


def bronze_d4_files(s, bronze_root, upc_folder):
    """D4 10 m report files of the survey (same choice as silver Project.d4_long: name with 'defect' + 'report',
    parquet over csv / xlsx; else 'data_sheet'). Both layouts: Zone=/Phase=/Cycle=/UPC=<U>/d4 and
    zone=/phase=/cycle=/<U-with-dashes>/d4[/run=<newest>]."""
    root = bronze_root.rstrip("/")
    cands = [f"{root}/Zone={s['zone']}/Phase={s['phase']}/Cycle={s['cycle']}/UPC={upc_folder}/d4",
             f"{root}/zone={s['zone']}/phase={s['phase']}/cycle={s['cycle']}/{upc_folder.replace('_', '-')}/d4"]
    for c in cands:
        files = [f for f, _ in list_files(c) if "/meta/" not in f.replace("\\", "/")]
        if not files:
            continue
        runs = sorted({m.group(0) for f in files for m in [re.search(r"run=[^/\\]+", f)] if m})
        if runs:
            files = [f for f in files if runs[-1] in f]
        name = lambda f: re.split(r"[/\\]", f)[-1].lower()  # noqa: E731
        for words in (("defect", "report"), ("data_sheet",)):
            hit = [f for f in files if all(w in name(f) for w in words) and name(f).endswith((".parquet", ".csv", ".xlsx"))]
            if hit:
                best = {}
                for f in hit:                         # one per stem: parquet > csv > xlsx
                    stem = re.sub(r"\.(parquet|csv|xlsx)$", "", name(f))
                    rank = {".parquet": 0, ".csv": 1, ".xlsx": 2}[re.search(r"\.\w+$", name(f)).group(0)]
                    if stem not in best or rank < best[stem][0]:
                        best[stem] = (rank, f)
                return [f for _, f in sorted(best.values(), key=lambda x: x[1])]
    return []


def read_table(location, data=None):
    data = data if data is not None else read_bytes(location)
    low = location.lower()
    if low.endswith(".parquet"):
        return pd.read_parquet(io.BytesIO(data))
    if low.endswith(".csv"):
        return pd.read_csv(io.BytesIO(data), low_memory=False)
    return pd.read_excel(io.BytesIO(data))


def point_index(d4, fixed):
    """{grid cell: [(lat0, long0, chainage, new lat, new long), ...]} for EVERY D4 point (start and end of each row),
    moved or not. D4 repeats some positions at several chainages and only some of them may be moved, so a silver
    value is matched to the occurrence nearest its own chainage. Second value: number of D4 points moved."""
    idx, moved_n = {}, 0
    for c_col, la, lo in (("start_chainage", "start_lat", "start_long"), ("end_chainage", "end_lat", "end_long")):
        a = d4[[c_col, la, lo]].apply(pd.to_numeric, errors="coerce")
        b = fixed[[la, lo]].apply(pd.to_numeric, errors="coerce")
        ok = a[la].notna() & a[lo].notna()
        moved_n += int((ok & ((a[la] != b[la]) | (a[lo] != b[lo]))).sum())
        for (ch, la0, lo0), (la1, lo1) in zip(a.loc[ok, [c_col, la, lo]].itertuples(index=False, name=None),
                                             b.loc[ok, [la, lo]].itertuples(index=False, name=None)):
            idx.setdefault(_cell(la0, lo0), []).append((la0, lo0, ch, la1, lo1, c_col[:-len("_chainage")]))
    return idx, moved_n


def _cell(lat, lon):
    return int(np.floor(lat * CELL)), int(np.floor(lon * CELL))


def lookup(idx, lat, lon, chs, kind=None):
    """corrected (lat, long) of an original D4 position (equal within MATCH_DEG), None when it is no D4 point,
    'AMBIGUOUS' when it repeats at several chainages with different corrections and the chainage cannot tell.
    chs = the row's chainage values in priority order (the pair's own, start / end, ...): an occurrence at one of
    them (within 0.5 m, first value first) wins, else the occurrence nearest to any of them (within MATCH_CH_M)."""
    cy, cx = _cell(lat, lon)
    ent = [e for dy in (-1, 0, 1) for dx in (-1, 0, 1) for e in idx.get((cy + dy, cx + dx), ())
           if abs(e[0] - lat) <= MATCH_DEG and abs(e[1] - lon) <= MATCH_DEG]
    if not ent:
        return None
    if kind and any(e[5] == kind for e in ent):           # an end_* value comes from a D4 END point, start_* START
        ent = [e for e in ent if e[5] == kind]
    news = {(e[3] - e[0], e[4] - e[1]) for e in ent}         # the correction, as a change of lat / long
    pick = ent[0]
    if len(news) > 1:
        chs = [c for c in (chs or []) if c is not None and np.isfinite(c)]
        exact = next((e for c in chs for e in ent if np.isfinite(e[2]) and abs(e[2] - c) <= 0.5), None)
        if exact is not None:
            pick = exact
        else:
            dist = lambda e: min((abs(e[2] - c) for c in chs), default=np.inf) if np.isfinite(e[2]) else np.inf  # noqa: E731
            pick = min(ent, key=dist)
            if not dist(pick) <= MATCH_CH_M:
                return "AMBIGUOUS"
    return pick[3], pick[4]


def coord_pairs(columns):
    """[(lat col, long col, [chainage cols in priority order])]: the pair's own chainage column (l2_start_ ->
    l2_start_chainage), then the row's start / end chainage (end first for an 'end' pair), then 'chainage'"""
    cols = list(columns)
    out = []
    for c in cols:
        m = LAT_RE.match(str(c))
        if not m:
            continue
        pre = m.group(1)
        order = (pre + "longitude", pre + "long") if m.group(2).lower() == "latitude" else (pre + "long", pre + "longitude")
        lon = next((x for x in order + (pre + "lon", pre + "lng") if x in cols), None)
        if not lon:
            continue
        end = "end" in pre.lower()
        st, en = ["start_chainage", "chainage_start", "from_chainage"], ["end_chainage", "chainage_end", "to_chainage"]
        cands = [pre + "chainage"] + (en + st if end else st + en) + ["chainage"]
        out.append((c, lon, list(dict.fromkeys(x for x in cands if x in cols))))
    return out


def patch_frame(df, idx):
    """({column: (row positions, new values)} or {}, {pair: n changed}, max shift m, n ambiguous)"""
    edits, changed, worst, amb = {}, {}, 0.0, 0
    for la, lo, chc in coord_pairs(df.columns):
        pre = LAT_RE.match(la).group(1).lower()
        kind = "end" if "end" in pre else "start" if "start" in pre else None
        a = pd.to_numeric(df[la], errors="coerce").to_numpy(float)
        b = pd.to_numeric(df[lo], errors="coerce").to_numpy(float)
        chv = [pd.to_numeric(df[x], errors="coerce").to_numpy(float) for x in chc]
        pos, nla, nlo = [], [], []
        for i in np.where(np.isfinite(a) & np.isfinite(b))[0]:
            hit = lookup(idx, a[i], b[i], [v[i] for v in chv], kind)
            if hit is None:
                continue
            if hit == "AMBIGUOUS":
                amb += 1
                continue
            d = np.hypot((hit[0] - a[i]) * 111320.0, (hit[1] - b[i]) * 111320.0 * np.cos(np.radians(a[i])))
            if d < 0.0005:
                continue                               # a D4 point the correction did not move
            pos.append(int(i)); nla.append(hit[0]); nlo.append(hit[1])
            worst = max(worst, float(d))
        if pos:
            edits[la], edits[lo] = (pos, nla), (pos, nlo)
            changed[f"{la}/{lo}"] = len(pos)
    return edits, changed, worst, amb


def write_like(location, original_bytes, edits):
    """the original file with only the edited cells changed (parquet: same schema; csv: only those cells' text)"""
    if location.lower().endswith(".parquet"):
        import pyarrow as pa
        import pyarrow.parquet as pq
        old = pq.read_table(io.BytesIO(original_bytes))
        cols = []
        for i, name in enumerate(old.column_names):
            if name in edits:
                v = old.column(i).to_pandas().to_numpy(dtype=float, na_value=np.nan).copy()
                pos, vals = edits[name]
                v[pos] = vals
                cols.append(pa.array(v, type=old.schema.field(i).type, from_pandas=True))
            else:
                cols.append(old.column(i))
        buf = io.BytesIO()
        pq.write_table(pa.Table.from_arrays(cols, schema=old.schema), buf)
        return buf.getvalue()
    bom = original_bytes.startswith(b"\xef\xbb\xbf")
    df = pd.read_csv(io.BytesIO(original_bytes), dtype=str, keep_default_na=False, encoding="utf-8-sig")
    for name, (pos, vals) in edits.items():
        col = df[name].copy()
        col.iloc[pos] = [repr(float(x)) for x in vals]
        df[name] = col
    return df.to_csv(index=False).encode("utf-8-sig" if bom else "utf-8")


def backup_location(location, silver_root, stamp):
    root = silver_root.rstrip("/\\")
    if location.startswith("s3://"):
        bucket, _, key = location[5:].partition("/")
        sroot = root[5:].partition("/")[2]
        return f"s3://{bucket}/{sroot}/{BACKUP}/{stamp}/{key}"
    rel = Path(location).resolve().relative_to(Path(root).resolve())
    return str(Path(root) / BACKUP / stamp / rel)


def patch_survey(s, silver_root, bronze_root, apply, stamp, out_dir, log=print):
    rep = {"zone": s["zone"], "phase": s["phase"], "cycle": s["cycle"], "upc": s["upc"], "status": "", "note": ""}
    folder = silver_folder(s, silver_root)
    rep["silver_folder"] = folder
    upc_folder = re.sub(r"^.*UPC=", "", folder.rstrip("/\\"))
    d4_files = bronze_d4_files(s, bronze_root, upc_folder)
    rep["d4_files"] = " | ".join(re.split(r"[/\\]", f)[-1] for f in d4_files)
    if not d4_files:
        rep.update(status="NO_BRONZE_D4", note=f"no D4 report under {bronze_root} for UPC={upc_folder}")
        return rep, []
    d4 = pd.concat([d4_to_long(read_table(f)) for f in d4_files], ignore_index=True)
    fixed, audit = correct_d4_long(d4, f"{under(s['upc'])}_P{s['phase']}C{s['cycle']}", config.LANE_CORRECTION_PARAMS)
    (Path(out_dir) / "audit").mkdir(parents=True, exist_ok=True)
    audit.assign(upc=s["upc"], phase=s["phase"], cycle=s["cycle"]).to_csv(
        Path(out_dir) / "audit" / f"{under(s['upc'])}_P{s['phase']}C{s['cycle']}.csv", index=False)
    rep["d4_rows"] = len(d4)
    rep["lanes_moved"] = ",".join(audit.loc[audit["rows_moved"] > 0, "lane"].astype(str))
    rep["d4_rows_moved"] = int(audit["rows_moved"].sum())
    rep["merged_km"] = round(float(pd.to_numeric(audit["merged_km"], errors="coerce").fillna(0).sum()), 3)
    idx, moved_n = point_index(d4, fixed)
    if not moved_n:
        rep.update(status="NOTHING_TO_CORRECT", files_changed=0, values_changed=0)
        return rep, []
    files = [f for f, _ in list_files(folder)
             if f.lower().endswith((".parquet", ".csv")) and not any(x in f.replace("\\", "/") for x in SKIP_PARTS)
             and not any(x in re.split(r"[/\\]", f)[-1].lower() for x in SKIP_NAMES)]
    tables, todo = [], []
    for f in files:
        data = read_bytes(f)
        try:
            df = read_table(f, data)
        except Exception as e:  # noqa: BLE001
            tables.append({"upc": s["upc"], "phase": s["phase"], "cycle": s["cycle"], "file": f, "note": f"unreadable: {e}"})
            continue
        edits, changed, worst, amb = patch_frame(df, idx)
        rep["ambiguous_values"] = rep.get("ambiguous_values", 0) + amb
        if not edits:
            continue
        tables.append({"upc": s["upc"], "phase": s["phase"], "cycle": s["cycle"], "file": f, "rows": len(df),
                       "values_changed": sum(changed.values()), "max_shift_m": round(worst, 2),
                       "pairs": "; ".join(f"{k} {v}" for k, v in changed.items())})
        todo.append((f, data, write_like(f, data, edits)))
    rep["files_changed"] = len(todo)
    rep["values_changed"] = int(sum(t.get("values_changed", 0) for t in tables))
    if apply and todo:
        for f, old, _ in todo:
            write_bytes(backup_location(f, silver_root, stamp), old)
        for f, _, new in todo:
            write_bytes(f, new)
        rep["backup"] = f"{silver_root.rstrip('/')}/{BACKUP}/{stamp}/"
    rep["status"] = ("PATCHED" if apply else "WOULD_PATCH") if todo else "NO_SILVER_MATCH"
    if not todo:
        rep["note"] = "D4 points were moved but no silver value matched them - check the silver folder"
    log(f"  {s['upc']} P{s['phase']}C{s['cycle']}: {rep['status']}  D4 rows moved {rep['d4_rows_moved']:,} "
        f"({rep['lanes_moved'] or '-'})  silver files {rep['files_changed']}  values {rep['values_changed']:,}")
    return rep, tables


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter,
                                epilog="\n".join(__doc__.split("\n")[1:]))
    p.add_argument("--surveys", required=True, help="list file: zone phase cycle upc [survey upc] per line")
    p.add_argument("--silver-root", default=env_value("S3_SILVER_INPUT_DIR", "s3://dhms-new-stgae/DHMS/NSV/Silver"))
    p.add_argument("--bronze-root", default=env_value("S3_BRONZE_DIR", "s3://dhms-new-stgae/DHMS/NSV/Bronze"))
    p.add_argument("--apply", action="store_true", help="back up and write (default: dry run)")
    p.add_argument("--out", default=str(ROOT / "logs" / "manual" / f"lane_patch_{datetime.now():%Y%m%d_%H%M%S}"))
    o = p.parse_args(argv)
    out = Path(o.out)
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    surveys = read_surveys(o.surveys)
    print(f"{len(surveys)} survey(s) | silver {o.silver_root} | bronze {o.bronze_root} | "
          f"{'APPLY (backup ' + BACKUP + '/' + stamp + ')' if o.apply else 'dry run'} | params {config.LANE_CORRECTION_PARAMS}")
    reps, tabs = [], []
    for i, s in enumerate(surveys, 1):
        try:
            r, t = patch_survey(s, o.silver_root, o.bronze_root, o.apply, stamp, out)
        except Exception as e:  # noqa: BLE001  one survey never stops the batch
            r, t = {**{k: s[k] for k in ("zone", "phase", "cycle", "upc")}, "status": "ERROR",
                    "note": f"{type(e).__name__}: {str(e)[:300]}"}, []
            print(f"  {s['upc']} P{s['phase']}C{s['cycle']}: ERROR {r['note']}")
        reps.append(r)
        tabs += t
        if i % 25 == 0:
            pd.DataFrame(reps).to_csv(out / "lane_patch_report.csv", index=False)
            print(f"  ... {i}/{len(surveys)}", flush=True)
    rep = pd.DataFrame(reps)
    rep.to_csv(out / "lane_patch_report.csv", index=False)
    pd.DataFrame(tabs).to_csv(out / "lane_patch_tables.csv", index=False)
    print("\n" + str(rep["status"].value_counts().to_dict()))
    print(f"D4 rows moved {int(pd.to_numeric(rep.get('d4_rows_moved'), errors='coerce').fillna(0).sum()):,} | "
          f"silver values changed {int(pd.to_numeric(rep.get('values_changed'), errors='coerce').fillna(0).sum()):,} -> {out}")
    return rep


if __name__ == "__main__":
    main()
