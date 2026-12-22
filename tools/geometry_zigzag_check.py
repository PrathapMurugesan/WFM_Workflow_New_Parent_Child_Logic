"""READ-ONLY: why does a UPC's lane geometry zig-zag on the map? Raw D4 GPS vs our silver geometry_child (vs prod).

Per survey (every Zone / Phase / Cycle of the UPC in S3 silver):
  RAW     bronze D4 10 m report -> common.project.d4_to_long (the lane lat / long exactly as the Excel has them)
  CORR    RAW + common.lane_fix.correct_d4_long (lane merge-correction, config.LANE_CORRECTION_PARAMS) = what a
          silver run should give
  SILVER  Silver/.../UPC=<U>/dlm_kpi_new/geometry_child.parquet
  DB      (--db) prod geometry_child rows of the survey (slow: one scan)
Per source and lane (start point of each 10 m, local metres):
  zig      sideways distance of a point from the line through its two neighbours (a straight road ~ 0-0.5 m)
  gap      end point of a 10 m row -> start point of the next row (should be ~0)
  seg      length start -> end of a row (should be ~10 m)
  off      signed distance to the reference lane (L1 for L lanes, R1 for R lanes); nominal (n-1) x 3.5 m;
           flip = rows on the other side of the reference lane (lanes crossing)
  SILVER vs RAW / CORR: rows whose start point differs > 0.5 m (silver = CORR means our code did what it should;
           RAW zig-zag too means the Excel GPS itself zig-zags)
Prints the hot spots (biggest zig), a per-10 m table around --at, and writes an HTML page (satellite map with each
lane RAW dashed / SILVER solid as start->end segments like the portal, + offset chart) to S3 with a link.

  python tools/geometry_zigzag_check.py --upc N/02004/04001/OR --at 97000
  python tools/geometry_zigzag_check.py --upc N/02004/04001/OR --at 97000 --window 2000 --show 150 --db
"""
import argparse
import html
import io
import json
import re
import sys
from pathlib import Path

import boto3
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "silver"))
sys.path.insert(0, str(ROOT / "push_silver"))
import config  # noqa: E402  (silver config)
from common.lane_fix import correct_d4_long  # noqa: E402
from common.project import d4_to_long  # noqa: E402
from patch_lane_correction_s3 import bronze_d4_files, read_table, under  # noqa: E402

BUCKET = "dhms-new-stgae"
BRONZE_ROOT = f"s3://{BUCKET}/DHMS/NSV/Bronze"
OUT = "DHMS/NSV/push_reports/geometry_check"
COLORS = {"L1": "#e6194b", "L2": "#f58231", "L3": "#ffe119", "L4": "#bfef45",
          "R1": "#4363d8", "R2": "#42d4f4", "R3": "#911eb4", "R4": "#f032e6"}
s3 = boto3.client("s3")


def subdirs(prefix):
    out = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=prefix, Delimiter="/"):
        out += [p["Prefix"] for p in page.get("CommonPrefixes", [])]
    return out


def exists(key):
    try:
        s3.head_object(Bucket=BUCKET, Key=key)
        return True
    except Exception:
        return False


def find_surveys(u):
    res = []
    for z in subdirs("DHMS/NSV/Silver/"):
        if "Zone=" not in z:
            continue
        for p in subdirs(z):
            for c in subdirs(p):
                key = f"{c}UPC={u}/dlm_kpi_new/geometry_child.parquet"
                if exists(key):
                    m = re.search(r"Zone=([^/]+)/Phase=([^/]+)/Cycle=([^/]+)/", key)
                    res.append({"zone": m.group(1), "phase": m.group(2), "cycle": m.group(3), "key": key})
    return res


def find_raw_d4(s, u, override=None):
    """bronze D4 10 m report when the standard folder has none: --bronze <s3 prefix>, else every Bronze folder of
    the same Zone / Phase / Cycle whose name has the UPC's numbers (a survey pushed under another / re-keyed UPC),
    any table file in it whose name looks like the D4 data sheet. Prints what it saw."""
    nums = re.findall(r"\d{4,5}", u)
    if override and not override.startswith("s3://"):          # local bronze output (temporary extraction)
        files = [str(p) for p in Path(override).rglob("*")
                 if p.suffix.lower() in (".parquet", ".csv", ".xlsx") and "/meta/" not in p.as_posix()
                 and re.search(r"defect.?report|data.?sheet", p.name, re.I)
                 and not re.search(r"pothole|image|crack", p.name, re.I)]
        best = {}
        for f in files:                                        # one per stem: parquet > csv > xlsx
            stem, ext = f.rsplit(".", 1)
            rank = {"parquet": 0, "csv": 1, "xlsx": 2}[ext.lower()]
            if stem not in best or rank < best[stem][0]:
                best[stem] = (rank, f)
        print(f"  local bronze {override}: {[Path(f).name for _, f in best.values()] or 'no D4 data sheet file'}")
        return [f for _, f in best.values()]
    if override:
        roots = [override.replace(f"s3://{BUCKET}/", "").rstrip("/") + "/"]
    else:
        roots = []
        for z in subdirs("DHMS/NSV/Bronze/"):
            if not re.search(rf"zone={re.escape(s['zone'])}/$", z, re.I):
                continue
            for p in subdirs(z):
                if not re.search(rf"phase={s['phase']}/$", p, re.I):
                    continue
                for c in subdirs(p):
                    if not re.search(rf"cycle={s['cycle']}/$", c, re.I):
                        continue
                    roots += [f for f in subdirs(c) if all(n in f.rsplit("/", 2)[-2] for n in nums)]
        if not roots:                                # any zone / phase / cycle (folder labelled differently)
            for z in subdirs("DHMS/NSV/Bronze/"):
                for p in subdirs(z):
                    for c in subdirs(p):
                        hit = [f for f in subdirs(c) if all(n in f.rsplit("/", 2)[-2] for n in nums)]
                        if hit:
                            print(f"  UPC numbers found under another zone/phase/cycle: {hit}")
                        roots += hit
    print(f"  bronze folders tried: {roots or 'none with ' + '+'.join(nums)}")
    cand = []
    for r in roots:
        keys = [o["Key"] for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=r)
                for o in page.get("Contents", [])]
        tab = [k for k in keys if re.search(r"\.(parquet|csv|xlsx)$", k, re.I) and "/meta/" not in k]
        print(f"  {r}: {len(keys)} files, table files: {[k.rsplit('/', 1)[-1] for k in tab][:25]}")
        d4 = [k for k in tab if re.search(r"(^|/)d4/", k, re.I) or "d4" in k.rsplit("/", 1)[-1].lower()]
        good = [k for k in d4 if re.search(r"defect.?report|data.?sheet", k.rsplit("/", 1)[-1], re.I)
                and not re.search(r"pothole|image|crack", k.rsplit("/", 1)[-1], re.I)]
        runs = sorted({m.group(0) for k in good for m in [re.search(r"run=[^/]+", k)] if m})
        if runs:
            good = [k for k in good if runs[-1] in k]
        cand += [f"s3://{BUCKET}/{k}" for k in good]
    best = {}
    for f in cand:                                   # one per stem: parquet > csv > xlsx
        stem, ext = f.rsplit(".", 1)
        rank = {"parquet": 0, "csv": 1, "xlsx": 2}[ext.lower()]
        if stem not in best or rank < best[stem][0]:
            best[stem] = (rank, f)
    return [f for _, f in best.values()]


def backup_geometry(key):
    """geometry_child as it was BEFORE tools/patch_lane_correction_s3.py patched the silver (the patch copies every
    changed file to Silver/_backup_lane_correction/<time>/<same key>) = the D4 lane GPS without correction.
    Oldest backup first (the one taken before the first patch). (s3 key, DataFrame) or (None, None)."""
    rel = key.split("DHMS/NSV/Silver/", 1)[1]
    for t in sorted(subdirs("DHMS/NSV/Silver/_backup_lane_correction/")):
        for k in (f"{t}{key}", f"{t}{rel}"):        # patch tool: <root>/_backup.../<stamp>/<full key>
            if exists(k):
                return k, pd.read_parquet(io.BytesIO(s3.get_object(Bucket=BUCKET, Key=k)["Body"].read()))
    return None, None


def geom_as_d4(g):
    """geometry_child columns -> the d4_long names correct_d4_long() takes"""
    return g.rename(columns={"start_latitude": "start_lat", "start_longitude": "start_long",
                             "end_latitude": "end_lat", "end_longitude": "end_long"})


def norm(df, kind):
    """lane, ch (10 m floor), s, e, slat, slon, elat, elon - one row per lane per 10 m (first, as silver does)"""
    if df is None or df.empty:
        return pd.DataFrame(columns=["lane", "ch", "s", "e", "slat", "slon", "elat", "elon"])
    if kind == "d4":
        m = {"start_chainage": "s", "end_chainage": "e", "start_lat": "slat", "start_long": "slon",
             "end_lat": "elat", "end_long": "elon"}
    else:
        m = {"start_chainage": "s", "end_chainage": "e", "start_latitude": "slat", "start_longitude": "slon",
             "end_latitude": "elat", "end_longitude": "elon"}
    d = df[["lane"] + list(m)].rename(columns=m).copy()
    d["lane"] = d["lane"].astype(str).str.strip().str.upper()
    for c in m.values():
        d[c] = pd.to_numeric(d[c], errors="coerce")
    d = d.dropna(subset=["s"])
    d["ch"] = (np.floor(d["s"] / 10) * 10).astype("int64")
    d = d.sort_values(["lane", "s"], kind="mergesort")
    g = d.groupby(["lane", "ch"], sort=False, as_index=False).agg(
        s=("s", "min"), e=("e", "max"), slat=("slat", "first"), slon=("slon", "first"),
        elat=("elat", "first"), elon=("elon", "first"))
    return g.sort_values(["lane", "ch"]).reset_index(drop=True)


def project(d, lat0, lon0):
    k = np.cos(np.radians(lat0)) * 111320.0
    d = d.copy()
    d["x0"], d["y0"] = (d["slon"] - lon0) * k, (d["slat"] - lat0) * 110574.0
    d["x1"], d["y1"] = (d["elon"] - lon0) * k, (d["elat"] - lat0) * 110574.0
    return d


def lane_metrics(d):
    parts = []
    for lane, g in d.groupby("lane", sort=True):
        g = g.sort_values("ch").reset_index(drop=True)
        ch, X, Y = g["ch"].values, g["x0"].values, g["y0"].values
        step = np.diff(ch) == 10
        prev_ok, next_ok = np.r_[False, step], np.r_[step, False]
        zig = np.full(len(g), np.nan)
        i = np.where(prev_ok & next_ok)[0]
        if len(i):
            ax, ay, bx, by, px, py = X[i - 1], Y[i - 1], X[i + 1], Y[i + 1], X[i], Y[i]
            L = np.hypot(bx - ax, by - ay)
            with np.errstate(invalid="ignore", divide="ignore"):
                zig[i] = np.where(L > 0, np.abs((bx - ax) * (ay - py) - (ax - px) * (by - ay)) / L, np.nan)
        gap = np.full(len(g), np.nan)
        j = np.where(next_ok)[0]
        if len(j):
            # L rows run start -> end with the chainage, R rows (decreasing) the other way: end of a row meets the
            # start of the next row OR the start of a row meets the end of the next one - the smaller is the gap
            X1, Y1 = g["x1"].values, g["y1"].values
            gap[j] = np.minimum(np.hypot(X[j + 1] - X1[j], Y[j + 1] - Y1[j]), np.hypot(X[j] - X1[j + 1], Y[j] - Y1[j + 1]))
        g["zig"], g["gap"] = zig, gap
        g["seg"] = np.hypot(g["x1"] - g["x0"], g["y1"] - g["y0"])
        parts.append(g)
    return pd.concat(parts, ignore_index=True) if parts else d.assign(zig=np.nan, gap=np.nan, seg=np.nan)


def add_offset(d):
    d = d.copy()
    d["off"] = np.nan
    for side in "LR":
        lanes = sorted(l for l in d["lane"].unique() if l.startswith(side))
        if not lanes:
            continue
        ref = f"{side}1" if f"{side}1" in lanes else lanes[0]
        r = d[d["lane"] == ref].set_index("ch")[["x0", "y0"]].sort_index()
        r = r[~r.index.duplicated()]
        if len(r) < 2:
            continue
        rr = r.reindex(range(int(r.index.min()), int(r.index.max()) + 10, 10))
        dx = (rr["x0"].shift(-1) - rr["x0"].shift(1)).fillna(rr["x0"].shift(-1) - rr["x0"]).fillna(rr["x0"] - rr["x0"].shift(1))
        dy = (rr["y0"].shift(-1) - rr["y0"].shift(1)).fillna(rr["y0"].shift(-1) - rr["y0"]).fillna(rr["y0"] - rr["y0"].shift(1))
        n = np.hypot(dx, dy).replace(0, np.nan)
        ref_t = pd.DataFrame({"rx": rr["x0"], "ry": rr["y0"], "ux": dx / n, "uy": dy / n})
        m = d["lane"].isin(lanes)
        j = d.loc[m, ["ch", "x0", "y0"]].join(ref_t, on="ch")
        d.loc[m, "off"] = (j["ux"] * (j["y0"] - j["ry"]) - j["uy"] * (j["x0"] - j["rx"])).values
    return d


def summary(name, d):
    rows = []
    for lane, g in d.groupby("lane", sort=True):
        off = g["off"].dropna()
        med = float(off.median()) if len(off) else np.nan
        flip = int(((np.sign(off) != np.sign(med)) & (off.abs() > 0.5)).sum()) if len(off) and abs(med) > 0.5 else 0
        rows.append({"source": name, "lane": lane, "rows": len(g),
                     "zig>1m": int((g["zig"] > 1).sum()), "zig>3m": int((g["zig"] > 3).sum()),
                     "zig_max": round(float(g["zig"].max()), 1) if g["zig"].notna().any() else None,
                     "gap>2m": int((g["gap"] > 2).sum()),
                     "gap_med": round(float(g["gap"].median()), 1) if g["gap"].notna().any() else None,
                     "gap_max": round(float(g["gap"].max()), 1) if g["gap"].notna().any() else None,
                     "seg_off10": int(((g["seg"] - 10).abs() > 5).sum()),
                     "off_med": round(med, 1) if pd.notna(med) else None,
                     "off_p5": round(float(off.quantile(.05)), 1) if len(off) else None,
                     "off_p95": round(float(off.quantile(.95)), 1) if len(off) else None,
                     "flip": flip})
    return rows


def diff(a, b, la, lb):
    j = a.merge(b, on=["lane", "ch"], suffixes=("_a", "_b"))
    j["d"] = np.hypot(j["x0_a"] - j["x0_b"], j["y0_a"] - j["y0_b"])
    out = []
    for lane, g in j.groupby("lane"):
        out.append({"compare": f"{la} vs {lb}", "lane": lane, "rows": len(g), ">0.5m": int((g["d"] > 0.5).sum()),
                    ">3m": int((g["d"] > 3).sum()), "max_m": round(float(g["d"].max()), 1)})
    only_a = len(a.merge(b[["lane", "ch"]], on=["lane", "ch"], how="left", indicator=True).query("_merge == 'left_only'"))
    only_b = len(b.merge(a[["lane", "ch"]], on=["lane", "ch"], how="left", indicator=True).query("_merge == 'left_only'"))
    return out, only_a, only_b


def db_rows(u, phase, cycle):
    from dhms_push import config as dbcfg
    from sqlalchemy import text
    dbs = dbcfg.load_db_settings()
    eng = dbcfg.get_engine(dbs)
    pat = u.replace("_", "\\_") + "\\_P%"
    with eng.connect() as c:
        c.execute(text("SET statement_timeout = '1800s'"))
        d = pd.read_sql(text(f"SELECT * FROM {dbs.schema}.geometry_child WHERE id LIKE :p"), c, params={"p": pat})
    keep = d["id"].astype(str).str.contains(rf"_P{phase}_?C{cycle}_", regex=True)
    d = d[keep]
    if "is_deleted" in d:
        d = d[~d["is_deleted"].fillna(False).astype(bool)]
    return d


def svg_offsets(srcs, lo, hi, w=1100, h=360):
    pts = []
    for name, d in srcs.items():
        x = d[(d["ch"] >= lo) & (d["ch"] <= hi) & d["off"].notna()]
        pts.append(x["off"])
    allv = pd.concat(pts) if pts else pd.Series(dtype=float)
    if allv.empty:
        return "<p>no offsets in the window</p>"
    ymin, ymax = float(allv.min()) - 1, float(allv.max()) + 1
    X = lambda c: 50 + (c - lo) / max(hi - lo, 1) * (w - 70)  # noqa: E731
    Y = lambda v: 10 + (ymax - v) / max(ymax - ymin, 1e-9) * (h - 40)  # noqa: E731
    el = [f'<svg width="{w}" height="{h}" style="background:#fff;border:1px solid #ccc">']
    for v in np.arange(np.floor(ymin), np.ceil(ymax) + 1, max(1, round((ymax - ymin) / 10))):
        el.append(f'<line x1="50" x2="{w - 20}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" stroke="#eee"/>'
                  f'<text x="5" y="{Y(v) + 4:.1f}" font-size="10">{v:.0f} m</text>')
    for c in range(int(lo // 100 * 100), int(hi) + 1, max(100, int((hi - lo) / 10 // 100 * 100) or 100)):
        if c >= lo:
            el.append(f'<line y1="10" y2="{h - 30}" x1="{X(c):.1f}" x2="{X(c):.1f}" stroke="#eee"/>'
                      f'<text y="{h - 12}" x="{X(c) - 15:.1f}" font-size="10">{c}</text>')
    dash = {"RAW": "4,3", "CORR": "1,2", "SILVER": "", "DB": "8,2"}
    for name, d in srcs.items():
        for lane, g in d[(d["ch"] >= lo) & (d["ch"] <= hi)].groupby("lane"):
            g = g.sort_values("ch")
            segs, cur, last = [], [], None
            for c, v in zip(g["ch"], g["off"]):
                if pd.isna(v) or (last is not None and c - last != 10):
                    if len(cur) > 1:
                        segs.append(cur)
                    cur = []
                if pd.notna(v):
                    cur.append(f"{X(c):.1f},{Y(v):.1f}")
                last = c
            if len(cur) > 1:
                segs.append(cur)
            for sgm in segs:
                el.append(f'<polyline fill="none" stroke="{COLORS.get(lane, "#000")}" stroke-width="1.3" '
                          f'stroke-dasharray="{dash.get(name, "")}" points="{" ".join(sgm)}"><title>{name} {lane}</title></polyline>')
    el.append("</svg>")
    return "".join(el)


def html_page(title, srcs, lo, hi, summ_html, center):
    layers = {}
    for name, d in srcs.items():
        x = d[(d["ch"] >= lo) & (d["ch"] <= hi)]
        for lane, g in x.groupby("lane"):
            g = g.dropna(subset=["slat", "slon", "elat", "elon"]).sort_values("ch")
            layers[f"{name} {lane}"] = {"color": COLORS.get(lane, "#000"), "dash": name != "SILVER",
                                        "segs": [[[a, b], [c, e]] for a, b, c, e in
                                                 zip(g["slat"], g["slon"], g["elat"], g["elon"])],
                                        "pts": [[a, b, int(ch)] for a, b, ch in zip(g["slat"], g["slon"], g["ch"])]}
    data = json.dumps(layers)
    chart = svg_offsets(srcs, lo, hi)
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>{html.escape(title)}</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"/>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<style>body{{font-family:Arial,sans-serif;margin:10px}} #map{{height:620px}} table{{border-collapse:collapse;font-size:12px}}
td,th{{border:1px solid #ccc;padding:2px 6px;text-align:right}}</style></head><body>
<h3>{html.escape(title)}</h3>
<p>Chainage {lo}-{hi} m. Each 10 m row drawn start&rarr;end (as the portal draws it). SILVER solid, RAW (Excel D4) / CORR /
DB dashed. Toggle layers top-right; dots = row start points (hover for chainage).</p>
<div id="map"></div>
<h4>Offset to reference lane (L1 / R1) by chainage - flat lines = good, saw-tooth = zig-zag</h4>{chart}
<p>solid = SILVER, dashed = RAW, dotted = CORR, long dash = DB</p>
<h4>Summary (whole survey)</h4>{summ_html}
<script>
var map = L.map('map').setView([{center[0]}, {center[1]}], 17);
L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{{z}}/{{y}}/{{x}}',
  {{maxZoom: 21, maxNativeZoom: 19, attribution: 'Esri'}}).addTo(map);
var data = {data}, over = {{}};
for (var k in data) {{
  var v = data[k], g = L.layerGroup();
  L.polyline(v.segs, {{color: v.color, weight: 2, dashArray: v.dash ? '5,4' : null}}).addTo(g);
  v.pts.forEach(function(p) {{ L.circleMarker([p[0], p[1]], {{radius: 2, color: v.color}}).bindTooltip(k + ' ' + p[2]).addTo(g); }});
  if (k.indexOf('SILVER') === 0 || k.indexOf('RAW') === 0) g.addTo(map);
  over[k] = g;
}}
L.control.layers(null, over, {{collapsed: false}}).addTo(map);
</script></body></html>"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--upc", required=True)
    ap.add_argument("--at", type=float, default=None, help="chainage (m) to look at, e.g. 97000")
    ap.add_argument("--window", type=float, default=1500, help="map / chart: +- metres around --at")
    ap.add_argument("--show", type=float, default=100, help="per-10 m table: +- metres around --at")
    ap.add_argument("--phase"); ap.add_argument("--cycle")
    ap.add_argument("--db", action="store_true", help="also prod geometry_child (slow)")
    ap.add_argument("--bronze", help="s3 prefix of the survey's bronze folder when it is not the standard one")
    a = ap.parse_args()
    pd.set_option("display.width", 250); pd.set_option("display.max_columns", 40); pd.set_option("display.max_rows", 2000)
    u = under(a.upc)
    surveys = [s for s in find_surveys(u) if (not a.phase or s["phase"] == a.phase) and (not a.cycle or s["cycle"] == a.cycle)]
    print(f"UPC {u}: {len(surveys)} survey(s) in silver: {[(s['zone'], s['phase'], s['cycle']) for s in surveys]}")
    print(f"silver config: LANE_CORRECTION={config.LANE_CORRECTION} params={config.LANE_CORRECTION_PARAMS}\n")
    stamp = pd.Timestamp.now().strftime("%Y%m%d_%H%M%S")
    for s in surveys:
        tag = f"{u}_P{s['phase']}C{s['cycle']}"
        print(f"================ {tag} (Zone={s['zone']})")
        sil_raw = pd.read_parquet(io.BytesIO(s3.get_object(Bucket=BUCKET, Key=s["key"])["Body"].read()))
        mod = s3.head_object(Bucket=BUCKET, Key=s["key"])["LastModified"]
        print(f"SILVER s3://{BUCKET}/{s['key']}  ({len(sil_raw):,} rows, modified {mod:%Y-%m-%d %H:%M})")
        marker = s["key"].replace("dlm_kpi_new/geometry_child.parquet", "lane_correction.json")
        print(f"  lane_correction.json in silver folder: {'yes' if exists(marker) else 'no'}")
        files = bronze_d4_files(s, BRONZE_ROOT, u)
        if not files:
            files = find_raw_d4(s, u, a.bronze)
        print(f"RAW    bronze D4: {files or 'NOT FOUND'}")
        srcs = {}
        if files:
            raw = pd.concat([d4_to_long(read_table(f)) for f in files], ignore_index=True)
            srcs["RAW"] = norm(raw, "d4")
            fixed, audit = correct_d4_long(raw, tag, config.LANE_CORRECTION_PARAMS)
            srcs["CORR"] = norm(fixed, "d4")
            if audit is not None and len(audit):
                cols = [c for c in ["lane", "status", "reason", "merged_km", "corrected_km", "max_shift_m", "rows_moved",
                                    "max_row_shift_m"] if c in audit]
                print("  lane correction audit:\n" + "\n".join("    " + l for l in audit[cols].to_string(index=False).splitlines()))
        else:
            bk, bg = backup_geometry(s["key"])
            print(f"RAW    = silver geometry_child before the lane-correction patch: "
                  f"{'s3://' + BUCKET + '/' + bk if bk else 'NO BACKUP FOUND'}")
            if bg is not None:
                srcs["RAW"] = norm(bg, "geom")
                fixed, audit = correct_d4_long(geom_as_d4(bg), tag, config.LANE_CORRECTION_PARAMS)
                srcs["CORR"] = norm(fixed, "d4")
                if audit is not None and len(audit):
                    cols = [c for c in ["lane", "status", "reason", "merged_km", "corrected_km", "max_shift_m",
                                        "rows_moved", "max_row_shift_m"] if c in audit]
                    print("  lane correction audit (re-run on RAW):\n"
                          + "\n".join("    " + l for l in audit[cols].to_string(index=False).splitlines()))
        srcs["SILVER"] = norm(sil_raw, "geom")
        if a.db:
            d = db_rows(u, s["phase"], s["cycle"])
            print(f"DB     prod geometry_child active rows: {len(d):,}")
            srcs["DB"] = norm(d, "geom")
        base = srcs["SILVER"].dropna(subset=["slat", "slon"])
        if base.empty:
            print("  no silver points"); continue
        lat0, lon0 = float(base["slat"].iloc[0]), float(base["slon"].iloc[0])
        srcs = {k: add_offset(lane_metrics(project(v, lat0, lon0))) for k, v in srcs.items() if len(v)}

        summ = pd.DataFrame([r for k, v in srcs.items() for r in summary(k, v)])
        print("\nPer source / lane (zig = sideways jump of a point vs its neighbours, gap = end of a row -> start of next,"
              " off = distance to L1 / R1, flip = rows on the wrong side of it):")
        print(summ.to_string(index=False))
        comp = []
        for la, lb in [("SILVER", "RAW"), ("SILVER", "CORR"), ("DB", "SILVER")]:
            if la in srcs and lb in srcs:
                c, oa, ob = diff(srcs[la], srcs[lb], la, lb)
                comp += c
                print(f"  {la} vs {lb}: lane-10m only in {la}: {oa:,}, only in {lb}: {ob:,}")
        if comp:
            print("\nStart point differences (m):")
            print(pd.DataFrame(comp).to_string(index=False))

        sv = srcs["SILVER"]
        hot = sv[sv["zig"] > 3].sort_values("zig", ascending=False)
        if len(hot):
            h = hot.head(20)[["lane", "ch", "zig", "gap", "off"]].copy()
            if "RAW" in srcs:
                h = h.merge(srcs["RAW"][["lane", "ch", "zig", "gap", "off"]], on=["lane", "ch"], how="left",
                            suffixes=("_silver", "_raw"))
            print(f"\nHot spots: {len(hot):,} SILVER points with zig > 3 m; top 20 (with RAW at the same place):")
            print(h.round(1).to_string(index=False))
            b = (hot["ch"] // 1000).value_counts().sort_index()
            print("  per km: " + ", ".join(f"km {int(k)}: {v}" for k, v in b.items()))

        at = a.at if a.at is not None else float(hot["ch"].iloc[0]) if len(hot) else float(sv["ch"].median())
        lo, hi = at - a.show, at + a.show
        t = None
        for k, v in srcs.items():
            x = v[(v["ch"] >= lo) & (v["ch"] <= hi)][["lane", "ch", "slat", "slon", "zig", "gap", "off"]]
            x = x.rename(columns={c: f"{c}_{k}" for c in ["slat", "slon", "zig", "gap", "off"]})
            t = x if t is None else t.merge(x, on=["lane", "ch"], how="outer")
        if t is not None and len(t):
            if "slat_RAW" in t:
                k = np.cos(np.radians(lat0)) * 111320.0
                t["moved_m"] = np.hypot((t["slon_SILVER"] - t["slon_RAW"]) * k, (t["slat_SILVER"] - t["slat_RAW"]) * 110574.0)
            show = ["lane", "ch"] + [c for c in t.columns if c.startswith(("zig_", "gap_", "off_"))] + \
                   (["moved_m"] if "moved_m" in t else [])
            print(f"\nPer 10 m around {at:.0f} (+-{a.show:.0f} m), metres:")
            print(t.sort_values(["lane", "ch"])[show].round(1).to_string(index=False))

        wlo, whi = at - a.window, at + a.window
        near = sv[(sv["ch"] - at).abs() <= 50].dropna(subset=["slat"])
        center = (float(near["slat"].mean()), float(near["slon"].mean())) if len(near) else (lat0, lon0)
        page = html_page(f"{tag} geometry: RAW (Excel D4) vs SILVER around chainage {at:.0f}", srcs, wlo, whi,
                         summ.to_html(index=False), center)
        key = f"{OUT}/{tag}_{int(at)}_{stamp}.html"
        s3.put_object(Bucket=BUCKET, Key=key, Body=page.encode(), ContentType="text/html")
        csvk = f"{OUT}/{tag}_{int(at)}_{stamp}_per10m.csv"
        if t is not None:
            s3.put_object(Bucket=BUCKET, Key=csvk, Body=t.to_csv(index=False).encode())
        url = s3.generate_presigned_url("get_object", Params={"Bucket": BUCKET, "Key": key}, ExpiresIn=6 * 3600)
        print(f"\nHTML  s3://{BUCKET}/{key}\n  open (6 h): {url}\n")


if __name__ == "__main__":
    main()
