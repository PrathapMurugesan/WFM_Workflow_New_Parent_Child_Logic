"""One-off patch: put the lane merge-correction (silver/common/lane_fix.py, now part of every silver run) into the
S3 silver of surveys that were built BEFORE it - without re-running silver (ids, display ids, values stay as they are).

Per survey (zone phase cycle upc [survey upc] per line, as the push_silver lists):
  1. the lane GPS of the survey: by default its own silver geometry_child (dlm_kpi_new; one row per lane per 10 m with
     start / end lat / long - the D4 lane points every table took its coordinates from; written by the new silver and
     by the NSV v8 dlm-extraction silver), --source d4 the bronze D4 10 m report instead -> lane_fix.correct_d4_long()
     with config.LANE_CORRECTION_PARAMS = exactly what a new silver run does (geometry_child gives the same result as
     D4: checked on N/04018/05004/AP and N/04018/05002/AP, 0 rows different)
  2. every D4 point the correction moved: original (lat, long, chainage) -> corrected (lat, long)
  3. every parquet / csv of the survey's silver folder: each lat / long column pair (start_lat + start_long,
     l2_end_lat + l2_end_long, start_latitude + start_longitude ...) whose ORIGINAL value is such a point (matched with
     the row's start / end chainage, else by the position alone when that is unambiguous) gets the corrected value.
     Nothing else changes: no other column, no row added / removed. Values that are not a moved D4 point (reference
     lanes L1 / R1 ...) stay as they are; pothole and image files are not touched (their positions come from the
     pothole sheet / the images - a silver run does not move them either). An end_* value is matched to a D4 end
     point, a start_* value to a D4 start point (D4 rows can overlap: 365033-365043 then 365040-365050).
  4. --db: the pushed tables (push_silver TARGETS, dlm_kpi_new) - ONLY the rows that got a new coordinate, only their
     lat / long columns: ids turned into the database form exactly as push.py does (--upc override for a survey stored
     under another UPC, then --prefix-ids; the untagged form is tried too), matched with phase / cycle / UPC.
     Surveys / rows without a merge are not touched at all.
A survey whose silver folder has lane_correction.json (written by a silver run that already has the correction, and
by this tool after a patch) is skipped: ALREADY_CORRECTED - running the tool twice never corrects twice.
Dry run by default: nothing changes; with --db a READ ONLY check that every corrected row is in the database.
Report: <out>/lane_patch_report.csv (per survey: rows, database rows, seconds), lane_patch_tables.csv,
audit/<survey>.csv, changes/<survey>/<table>.parquet (the rows + new values, for --db-from).
--apply: with --db first the database (one transaction per survey, committed only when every table updated exactly
its rows), then each changed S3 file is copied to <silver root>/_backup_lane_correction/<time>/<same key> and
written. A database failure leaves that survey's S3 as it was (status DB_FAILED) - re-run it.

    python tools/patch_lane_correction_s3.py --surveys LIST                       # dry run, S3 only
    python tools/patch_lane_correction_s3.py --surveys LIST --db --limit 1        # + read-only database check, 1 survey
    python tools/patch_lane_correction_s3.py --surveys LIST --db --apply          # database UPDATE + S3 write
    python tools/patch_lane_correction_s3.py --surveys LIST --db-from <out of a run> --apply   # database step only
"""
import argparse
import io
import json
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
MARKER = "lane_correction.json"        # in the survey's silver folder: written by a silver run with the correction and
                                       # by this tool after a patch -> the survey is never corrected twice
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


# ----------------------------------------------------------------------------- database: only the corrected rows
COORD_RE = re.compile(r"(lat|long|latitude|longitude|lon|lng)$", re.I)


def pushed_tables():
    """{silver file stem: database table} of the push (push_silver/dhms_push/config.TARGETS)"""
    from dhms_push import config as pcfg
    return {silver: table for table, silver, _ in pcfg.TARGETS}


def change_rows(df, edits, keep=("id", "upc_code", "upc", "phase", "cycle", "parent_id")):
    """rows of df that got a new coordinate: their id / survey columns + EVERY coordinate column (patched values)"""
    pos = sorted({p for col, (pp, _) in edits.items() for p in pp})
    coords = [c for c in df.columns if COORD_RE.search(str(c)) and pd.api.types.is_numeric_dtype(df[c])]
    out = df.iloc[pos][[c for c in keep if c in df.columns] + coords].copy().reset_index(drop=True)
    at = {p: i for i, p in enumerate(pos)}
    for col, (pp, vals) in edits.items():
        if col in out.columns:
            v = out[col].to_numpy(dtype=float, na_value=np.nan).copy()
            v[[at[x] for x in pp]] = vals
            out[col] = v
    return out


def db_ids(s, frames, folder):
    """the frames' ids as the database has them: same steps as push.py (--upc override for a survey stored under
    another UPC, then --prefix-ids). Adds column db_id (tagged) and db_id_plain (without the P<p>C<c> tag)."""
    from dhms_push.id_prefix import prefix_ids
    from dhms_push.survey import survey_of
    from dhms_push.upc_override import override_upc
    fr = {t: f.copy() for t, f in frames.items()}
    survey = survey_of(fr, folder)
    if s.get("survey_upc"):
        override_upc(fr, survey["upc"], s["upc"])
        survey = survey_of(fr, folder)
        survey["upc"] = s["upc"]
    plain = {t: f["id"].copy() for t, f in fr.items()}
    prefix_ids(fr, survey)
    for t, f in fr.items():
        frames[t] = frames[t].assign(db_id=f["id"].values, db_id_plain=plain[t].values)
    return survey


def db_columns(conn, schema, table):
    from sqlalchemy import text
    rows = conn.execute(text("SELECT column_name, data_type FROM information_schema.columns "
                             "WHERE table_schema = :s AND table_name = :t"), {"s": schema, "t": table}).fetchall()
    return {r[0]: r[1] for r in rows}


def _scope(cols, s):
    """extra filter so only this survey's rows can match (phase / cycle / UPC columns when the table has them)"""
    w, prm = [], {}
    for c in ("phase", "cycle"):
        if c in cols:
            w.append(f"regexp_replace(CAST(t.{c} AS text), '\\.0+$', '') = :{c}")
            prm[c] = str(s[c])
    ucol = next((c for c in ("upc_code", "upc") if c in cols), None)
    if ucol:
        w.append(f"upper(regexp_replace(CAST(t.{ucol} AS text), '[-/ ]', '_', 'g')) = :u")
        prm["u"] = under(s["upc"])
    return (" AND " + " AND ".join(w)) if w else "", prm


def db_step(conn, schema, s, changes, apply):
    """changes {db table: rows with db_id + coordinates}. Dry run: counts the matching rows (read only).
    apply: UPDATE only those rows' coordinate columns (via a temp table), each table must update exactly its
    number of rows, else ValueError (the caller rolls the survey back). Returns per-table report rows."""
    from sqlalchemy import text
    out = []
    for table, f in changes.items():
        cols = db_columns(conn, schema, table)
        if not cols:
            out.append({"table": table, "rows": len(f), "matched": 0, "updated": 0, "note": "table not in database"})
            continue
        coords = [c for c in f.columns if COORD_RE.search(c) and c in cols and c not in ("db_id", "db_id_plain")]
        where, prm = _scope(cols, s)
        fq = f'"{schema}"."{table}"'
        n = {}
        for key in ("db_id", "db_id_plain"):
            ids = f[key].dropna().astype(str).unique().tolist()
            n[key] = conn.execute(text(f"SELECT count(*) FROM {fq} t WHERE t.id = ANY(CAST(:ids AS text[])){where}"),
                                  {"ids": ids, **prm}).scalar()
        key = "db_id" if n["db_id"] >= n["db_id_plain"] else "db_id_plain"
        row = {"table": table, "rows": len(f), "matched": int(n[key]), "id_form": "tagged" if key == "db_id" else "plain",
               "columns": ",".join(coords), "updated": 0}
        if row["matched"] != len(f):
            row["note"] = f"{len(f) - row['matched']} row(s) not found in the database"
        if apply and coords:
            if row["matched"] != len(f):
                raise ValueError(f"{table}: {row['note']}")
            tmp = f"lc_{re.sub(r'[^a-z0-9]', '', table.lower())[:40]}"
            conn.execute(text(f"CREATE TEMP TABLE {tmp} (id text, {', '.join(f'{c} double precision' for c in coords)}) ON COMMIT DROP"))
            from psycopg2.extras import execute_values
            cur = conn.connection.cursor()
            vals = [(str(r[key]),) + tuple(None if pd.isna(r[c]) else float(r[c]) for c in coords) for _, r in f.iterrows()]
            execute_values(cur, f"INSERT INTO {tmp} VALUES %s", vals, page_size=2000)
            sets = ", ".join(f'"{c}" = CAST(v.{c} AS {cols[c] if cols[c] != "USER-DEFINED" else "double precision"})' for c in coords)
            res = conn.execute(text(f"UPDATE {fq} t SET {sets} FROM {tmp} v WHERE t.id = v.id{where}"), prm)
            row["updated"] = int(res.rowcount)
            if row["updated"] != len(f):
                raise ValueError(f"{table}: updated {row['updated']} rows, expected {len(f)}")
        out.append(row)
    return out


def geometry_points(folder):
    """the survey's own lane GPS from its silver geometry_child (one row per lane per 10 m, start / end lat / long:
    the same D4 lane points every silver table took its coordinates from - both the new silver and the NSV v8
    dlm-extraction silver write it) as a d4_long-like frame; None when the survey has no geometry_child"""
    for ext in ("parquet", "csv"):
        loc = f"{folder.rstrip('/')}/dlm_kpi_new/geometry_child.{ext}" if folder.startswith("s3://") else \
            str(Path(folder) / "dlm_kpi_new" / f"geometry_child.{ext}")
        try:
            g = read_table(loc)
        except Exception:  # noqa: BLE001
            continue
        need = ["lane", "start_chainage", "end_chainage", "start_latitude", "start_longitude", "end_latitude", "end_longitude"]
        if g.empty or any(c not in g.columns for c in need):
            continue
        g = g[need].rename(columns={"start_latitude": "start_lat", "start_longitude": "start_long",
                                    "end_latitude": "end_lat", "end_longitude": "end_long"})
        return g.reset_index(drop=True)
    return None


def patch_survey(s, silver_root, bronze_root, apply, stamp, out_dir, db=None, log=print, force=False, source="geometry"):
    """S3 silver (+ with db: the database rows) of one survey. db = (engine, schema) or None.
    Order with db + apply: database UPDATE in one transaction (committed only when every table updated exactly its
    rows), THEN the S3 files (backup first). A database failure leaves S3 as it is, so the survey can be re-run."""
    import time
    t0 = time.time()
    rep = {"zone": s["zone"], "phase": s["phase"], "cycle": s["cycle"], "upc": s["upc"], "status": "", "note": ""}
    folder = silver_folder(s, silver_root)
    rep["silver_folder"] = folder
    upc_folder = re.sub(r"^.*UPC=", "", folder.rstrip("/\\"))
    marker = f"{folder.rstrip('/')}/{MARKER}" if folder.startswith("s3://") else str(Path(folder) / MARKER)
    try:
        done = json.loads(read_bytes(marker).decode("utf-8"))
    except Exception:  # noqa: BLE001  no marker = not corrected yet
        done = None
    if done and not force:
        rep.update(status="ALREADY_CORRECTED", note=f"{MARKER}: by {done.get('by')} at {done.get('at')}",
                   secs_total=round(time.time() - t0, 1))
        log(f"  {s['upc']} P{s['phase']}C{s['cycle']}: ALREADY_CORRECTED ({rep['note']})")
        return rep, []
    d4, rep["source"] = None, ""
    if source in ("geometry", "auto"):
        d4 = geometry_points(folder)
        if d4 is not None:
            rep["source"] = "silver geometry_child"
    if d4 is None and source in ("d4", "auto"):
        d4_files = bronze_d4_files(s, bronze_root, upc_folder)
        if d4_files:
            d4 = pd.concat([d4_to_long(read_table(f)) for f in d4_files], ignore_index=True)
            rep["source"] = "bronze D4: " + " | ".join(re.split(r"[/\\]", f)[-1] for f in d4_files)
    if d4 is None:
        rep.update(status="NO_LANE_GPS", note=f"no geometry_child in {folder}/dlm_kpi_new"
                   + ("" if source == "geometry" else f" and no D4 report under {bronze_root} for UPC={upc_folder}"),
                   secs_total=round(time.time() - t0, 1))
        log(f"  {s['upc']} P{s['phase']}C{s['cycle']}: NO_LANE_GPS")
        return rep, []
    fixed, audit = correct_d4_long(d4, f"{under(s['upc'])}_P{s['phase']}C{s['cycle']}", config.LANE_CORRECTION_PARAMS)
    tag = f"{under(s['upc'])}_P{s['phase']}C{s['cycle']}"
    (Path(out_dir) / "audit").mkdir(parents=True, exist_ok=True)
    audit.assign(upc=s["upc"], phase=s["phase"], cycle=s["cycle"]).to_csv(Path(out_dir) / "audit" / f"{tag}.csv", index=False)
    rep["d4_rows"] = len(d4)
    rep["lanes_moved"] = ",".join(audit.loc[audit["rows_moved"] > 0, "lane"].astype(str))
    rep["d4_rows_moved"] = int(audit["rows_moved"].sum())
    rep["merged_km"] = round(float(pd.to_numeric(audit["merged_km"], errors="coerce").fillna(0).sum()), 3)
    rep["secs_correction"] = round(time.time() - t0, 1)
    idx, moved_n = point_index(d4, fixed)
    if not moved_n:
        if apply:
            write_bytes(marker, json.dumps({"lane_correction": True, "by": "patch_lane_correction_s3.py", "at": stamp,
                                            "params": config.LANE_CORRECTION_PARAMS, "d4_rows_moved": 0}).encode())
        rep.update(status="NOTHING_TO_CORRECT", files_changed=0, values_changed=0, secs_total=round(time.time() - t0, 1))
        log(f"  {s['upc']} P{s['phase']}C{s['cycle']}: NOTHING_TO_CORRECT ({rep['secs_total']} s)")
        return rep, []
    t1 = time.time()
    files = [f for f, _ in list_files(folder)
             if f.lower().endswith((".parquet", ".csv")) and not any(x in f.replace("\\", "/") for x in SKIP_PARTS)
             and not any(x in re.split(r"[/\\]", f)[-1].lower() for x in SKIP_NAMES)]
    targets = pushed_tables()
    tables, todo, changes = [], [], {}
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
        name = re.split(r"[/\\]", f)[-1]
        stem = re.sub(r"\.(parquet|csv)$", "", name, flags=re.I)
        in_new = "/dlm_kpi_new/" in f.replace("\\", "/")
        if in_new and name.lower().endswith(".parquet") and stem in targets and "id" in df.columns:
            changes[targets[stem]] = change_rows(df, edits)
        tables.append({"upc": s["upc"], "phase": s["phase"], "cycle": s["cycle"], "file": f, "rows": len(df),
                       "rows_changed": len({p for pp, _ in edits.values() for p in pp}),
                       "values_changed": sum(changed.values()), "max_shift_m": round(worst, 2),
                       "db_table": targets.get(stem, "") if in_new else "",
                       "pairs": "; ".join(f"{k} {v}" for k, v in changed.items())})
        todo.append((f, data, write_like(f, data, edits)))
    rep["files_changed"] = len(todo)
    rep["values_changed"] = int(sum(t.get("values_changed", 0) for t in tables))
    rep["db_rows_to_update"] = int(sum(len(v) for v in changes.values()))
    rep["db_tables"] = ",".join(f"{t} {len(v)}" for t, v in changes.items())
    rep["secs_s3_read"] = round(time.time() - t1, 1)
    if changes:
        db_ids(s, changes, folder)
        cdir = Path(out_dir) / "changes" / tag
        cdir.mkdir(parents=True, exist_ok=True)
        for t, v in changes.items():
            v.to_parquet(cdir / f"{t}.parquet", index=False)        # replay: --db-from
    if db is not None and changes:
        t2 = time.time()
        engine, schema = db
        try:
            if apply:
                with engine.begin() as conn:                          # one transaction: all tables or nothing
                    drows = db_step(conn, schema, s, changes, True)
            else:
                with engine.connect() as conn:
                    conn.execute(__import__("sqlalchemy").text("SET TRANSACTION READ ONLY"))
                    drows = db_step(conn, schema, s, changes, False)
                    conn.rollback()
            rep["db_matched"] = int(sum(r["matched"] for r in drows))
            rep["db_updated"] = int(sum(r["updated"] for r in drows))
            rep["db_note"] = "; ".join(f"{r['table']}: {r.get('note')}" for r in drows if r.get("note"))
            for r in drows:
                tables.append({"upc": s["upc"], "phase": s["phase"], "cycle": s["cycle"], "file": "(database)", **r})
        except Exception as e:  # noqa: BLE001
            rep.update(status="DB_FAILED", note=f"{type(e).__name__}: {str(e)[:300]} - database rolled back, S3 not written",
                       secs_db=round(time.time() - t2, 1), secs_total=round(time.time() - t0, 1))
            log(f"  {s['upc']} P{s['phase']}C{s['cycle']}: DB_FAILED {rep['note']}")
            return rep, tables
        rep["secs_db"] = round(time.time() - t2, 1)
    t3 = time.time()
    if apply and todo:
        for f, old, _ in todo:
            write_bytes(backup_location(f, silver_root, stamp), old)
        for f, _, new in todo:
            write_bytes(f, new)
        rep["backup"] = f"{silver_root.rstrip('/')}/{BACKUP}/{stamp}/"
    if apply and (todo or not moved_n):
        write_bytes(marker, json.dumps({"lane_correction": True, "by": "patch_lane_correction_s3.py", "at": stamp,
                                        "params": config.LANE_CORRECTION_PARAMS, "d4_rows_moved": rep["d4_rows_moved"],
                                        "silver_values_changed": rep["values_changed"],
                                        "db_rows_updated": rep.get("db_updated"), "backup": rep.get("backup")}).encode())
    rep["secs_s3_write"] = round(time.time() - t3, 1)
    rep["status"] = ("PATCHED" if apply else "WOULD_PATCH") if todo else "NO_SILVER_MATCH"
    if not todo:
        rep["note"] = "D4 points were moved but no silver value matched them - check the silver folder"
    rep["secs_total"] = round(time.time() - t0, 1)
    dbt = (f"  db rows {rep.get('db_rows_to_update', 0):,} (in db {rep.get('db_matched', '-')}, updated {rep.get('db_updated', '-')})"
           if db is not None else f"  db rows to update {rep.get('db_rows_to_update', 0):,}")
    log(f"  {s['upc']} P{s['phase']}C{s['cycle']}: {rep['status']}  lane rows moved {rep['d4_rows_moved']:,} "
        f"({rep['lanes_moved'] or '-'})  silver files {rep['files_changed']}  values {rep['values_changed']:,}{dbt}"
        f"  [{rep['secs_total']} s]")
    return rep, tables


def replay_db(from_dir, surveys, engine, schema, apply, log=print):
    """--db-from: database step only, from the change files a run saved (<out>/changes/<survey>/<table>.parquet)"""
    reps = []
    for s in surveys:
        tag = f"{under(s['upc'])}_P{s['phase']}C{s['cycle']}"
        cdir = Path(from_dir) / "changes" / tag
        files = sorted(cdir.glob("*.parquet")) if cdir.is_dir() else []
        if not files:
            continue
        changes = {f.stem: pd.read_parquet(f) for f in files}
        try:
            with (engine.begin() if apply else engine.connect()) as conn:
                drows = db_step(conn, schema, s, changes, apply)
            reps.append({**{k: s[k] for k in ("zone", "phase", "cycle", "upc")}, "status": "DB_UPDATED" if apply else "DB_CHECKED",
                         "db_matched": sum(r["matched"] for r in drows), "db_updated": sum(r["updated"] for r in drows)})
        except Exception as e:  # noqa: BLE001
            reps.append({**{k: s[k] for k in ("zone", "phase", "cycle", "upc")}, "status": "DB_FAILED", "note": str(e)[:300]})
        log(f"  {s['upc']} P{s['phase']}C{s['cycle']}: {reps[-1]['status']}")
    return pd.DataFrame(reps)


def main(argv=None):
    import time
    if hasattr(sys.stdout, "reconfigure"):          # line by line also through | tee (live progress)
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter,
                                epilog="\n".join(__doc__.split("\n")[1:]))
    p.add_argument("--surveys", required=True, help="list file: zone phase cycle upc [survey upc] per line")
    p.add_argument("--silver-root", default=env_value("S3_SILVER_INPUT_DIR", "s3://dhms-new-stgae/DHMS/NSV/Silver"))
    p.add_argument("--bronze-root", default=env_value("S3_BRONZE_DIR", "s3://dhms-new-stgae/DHMS/NSV/Bronze"))
    p.add_argument("--db", action="store_true", help="also the database (env DB_* as push.py): dry run = read-only "
                                                     "check that every corrected row is there; with --apply = UPDATE")
    p.add_argument("--db-from", help="database step only, from the change files of an earlier run (its --out)")
    p.add_argument("--apply", action="store_true", help="write (default: dry run, nothing changes anywhere)")
    p.add_argument("--limit", type=int, help="only the first N surveys of the list (timing test)")
    p.add_argument("--source", choices=["geometry", "d4", "auto"], default="geometry",
                   help="lane GPS: the survey's silver geometry_child (default; every pushed survey has it), bronze D4, "
                        "or geometry_child then D4 (auto)")
    p.add_argument("--force", action="store_true", help=f"also surveys whose silver has {MARKER} (NOT safe: corrects twice)")
    p.add_argument("--out", default=str(ROOT / "logs" / "manual" / f"lane_patch_{datetime.now():%Y%m%d_%H%M%S}"))
    o = p.parse_args(argv)
    out = Path(o.out)
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    surveys = read_surveys(o.surveys)[: o.limit] if o.limit else read_surveys(o.surveys)
    db = None
    if o.db or o.db_from:
        from dhms_push import config as pcfg
        st = pcfg.load_db_settings()
        db = (pcfg.get_engine(st), st.schema)
        print(f"database {st.name} | schema {st.schema} | host {st.host} | {'UPDATE' if o.apply else 'read-only check'}")
    if o.db_from:
        rep = replay_db(o.db_from, surveys, db[0], db[1], o.apply)
        rep.to_csv(out / "lane_patch_db_replay.csv", index=False)
        print(rep["status"].value_counts().to_dict() if len(rep) else "no change files found")
        return rep
    print(f"{len(surveys)} survey(s) | silver {o.silver_root} | bronze {o.bronze_root} | "
          f"{'APPLY (backup ' + BACKUP + '/' + stamp + ')' if o.apply else 'dry run'}{' + database' if db else ''} | "
          f"params {config.LANE_CORRECTION_PARAMS}")
    reps, tabs, t0 = [], [], time.time()
    for i, s in enumerate(surveys, 1):
        try:
            r, t = patch_survey(s, o.silver_root, o.bronze_root, o.apply, stamp, out, db, force=o.force, source=o.source)
        except Exception as e:  # noqa: BLE001  one survey never stops the batch
            import traceback
            tb = traceback.extract_tb(e.__traceback__)
            where = " <- ".join(f"{Path(f.filename).name}:{f.lineno} {f.name}" for f in reversed(tb[-4:]))
            r, t = {**{k: s[k] for k in ("zone", "phase", "cycle", "upc")}, "status": "ERROR",
                    "note": f"{type(e).__name__}: {str(e)[:200]} at {where}"}, []
            print(f"  {s['upc']} P{s['phase']}C{s['cycle']}: ERROR {r['note']}")
        reps.append(r)
        tabs += t
        if i % 25 == 0:
            pd.DataFrame(reps).to_csv(out / "lane_patch_report.csv", index=False)
            print(f"  ... {i}/{len(surveys)}  ({time.time() - t0:,.0f} s so far)", flush=True)
    rep = pd.DataFrame(reps)
    if rep.empty:
        print(f"no survey read from {o.surveys} (zone phase cycle upc per line) - nothing done")
        return rep
    rep.to_csv(out / "lane_patch_report.csv", index=False)
    pd.DataFrame(tabs).to_csv(out / "lane_patch_tables.csv", index=False)
    num = lambda c: (pd.to_numeric(rep[c], errors="coerce").fillna(0) if c in rep  # noqa: E731
                     else pd.Series(0.0, index=rep.index))
    print("\n" + str(rep["status"].value_counts().to_dict()))
    print(f"lane rows moved {int(num('d4_rows_moved').sum()):,} | silver values changed {int(num('values_changed').sum()):,} | "
          f"database rows to update {int(num('db_rows_to_update').sum()):,}"
          + (f" (in database {int(num('db_matched').sum()):,}, updated {int(num('db_updated').sum()):,})" if db else ""))
    t = num("secs_total")
    print(f"time: {time.time() - t0:,.0f} s for {len(rep)} survey(s) | per survey avg {t.mean():.1f} s, max {t.max():.1f} s"
          + (f" | database part avg {num('secs_db').mean():.1f} s" if db else "") + f" -> {out}")
    return rep


if __name__ == "__main__":
    main()
