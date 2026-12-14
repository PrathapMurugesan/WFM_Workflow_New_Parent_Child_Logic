"""
lane_fix.py - the data team's Lane Merge-Correction (common/lane_correction.py, unchanged algorithm) applied to the
D4 lane-wise 10 m rows that every silver table takes its lat / long from (Project.d4_long).

  correct_d4_long(d4, pid)  ->  (d4 with corrected start / end lat / long, audit DataFrame)

How:
  1. per lane (L1..L4, R1..R4) the 10 m START points (start_chainage, start_long, start_lat) go into
     lane_correction.correct_project() - reference L1 / R1 (else the lowest lane) is never moved; a lane is moved
     sideways only where it comes closer than lane_width - tolerance (3.5 - 0.5 = 3.0 m) to an adjacent lane, back to
     its nominal offset (lane# - ref#) x 3.5 m, blended over 30 m, plus the 5-point despike of the corrected line
  2. the shift (UTM metres) of every point the correction kept is interpolated by chainage to every D4 row of the
     lane - its start point AND its end point - but only inside the lane parts the correction kept (a point in a
     dropped part / an excluded lane / outside the lane's span keeps its original position)
  3. rows whose shift is < 1 mm keep their original value exactly
Parameters (config.LANE_CORRECTION_PARAMS): the data team's defaults except smooth_win = 3 points (their 21 points at
1 m backup-GPS spacing = 21 m; the D4 points are 10 m apart - checked on N/04018/05004/AP against their 1 m result).
"""
import contextlib
import io

import numpy as np
import pandas as pd

from common import lane_correction as lc

DEFAULTS = dict(W=3.5, T=0.5, gap=1000.0, min_part=30.0, min_valid=0.5, blend_m=30.0, win=3)
MIN_MOVE_M = 0.001


def _lane_ok(ln):
    return any(ln in side for side in lc.CARR)


def correct_d4_long(d4, pid="survey", params=None, verbose=False):
    """(corrected copy of d4, audit DataFrame). d4 = silver d4_long (lane, start/end_chainage, start/end_lat/long)."""
    p = {**DEFAULTS, **(params or {})}
    out = d4.copy()
    audit_cols = ["project", "lane", "status", "reason", "total_coords", "valid_coords", "dup_chainage",
                  "merged_km", "corrected_km", "max_shift_m", "rows", "rows_moved", "max_row_shift_m"]
    if d4 is None or d4.empty or "lane" not in d4:
        return out, pd.DataFrame(columns=audit_cols)
    lanes = d4["lane"].astype(str).str.strip().str.upper()
    points = {}
    for ln in sorted(lanes.unique()):
        if not _lane_ok(ln):
            continue
        g = d4[lanes == ln]
        points[ln] = list(zip(pd.to_numeric(g["start_chainage"], errors="coerce"),
                              pd.to_numeric(g["start_long"], errors="coerce"),
                              pd.to_numeric(g["start_lat"], errors="coerce")))
    audit_rows = []
    logbuf = io.StringIO()
    with contextlib.redirect_stdout(logbuf):
        res = lc.correct_project(pid, points, p["W"], p["T"], p["gap"], p["min_part"], p["min_valid"],
                                 p["blend_m"], p["win"], audit_rows=audit_rows) if points else None
    if verbose:
        print(logbuf.getvalue().rstrip())
    audit = pd.DataFrame(audit_rows)
    for c in audit_cols:
        if c not in audit:
            audit[c] = None
    audit["rows"], audit["rows_moved"], audit["max_row_shift_m"] = 0, 0, 0.0
    if not res:
        return out, audit[audit_cols]

    from pyproj import Transformer
    fwd = Transformer.from_crs(4326, res["epsg"], always_xy=True)
    inv = Transformer.from_crs(res["epsg"], 4326, always_xy=True)
    for ln in res["corr"]:
        if res["is_ref"].get(ln):
            continue
        ch = np.asarray(res["chain"][ln], float)
        d = res["corr"][ln] - res["xy0"][ln]
        if not len(ch) or not np.any(np.hypot(d[:, 0], d[:, 1]) >= MIN_MOVE_M):
            continue
        order = np.argsort(ch, kind="stable")
        ch, dx, dy = ch[order], d[order, 0], d[order, 1]
        spans = res["spans"].get(ln, [])
        idx = d4.index[lanes == ln]
        moved, worst = 0, 0.0
        for c_col, lat_col, lon_col in (("start_chainage", "start_lat", "start_long"),
                                        ("end_chainage", "end_lat", "end_long")):
            c = pd.to_numeric(d4.loc[idx, c_col], errors="coerce").to_numpy(float)
            la = pd.to_numeric(d4.loc[idx, lat_col], errors="coerce").to_numpy(float)
            lo = pd.to_numeric(d4.loc[idx, lon_col], errors="coerce").to_numpy(float)
            inside = np.zeros(len(c), bool)
            for a, b in spans:
                inside |= (c >= min(a, b)) & (c <= max(a, b))
            ok = inside & np.isfinite(c) & np.isfinite(la) & np.isfinite(lo)
            if not ok.any():
                continue
            sx, sy = np.interp(c[ok], ch, dx), np.interp(c[ok], ch, dy)
            s = np.hypot(sx, sy)
            mv = s >= MIN_MOVE_M
            if not mv.any():
                continue
            x, y = fwd.transform(lo[ok][mv], la[ok][mv])
            nlo, nla = inv.transform(np.asarray(x) + sx[mv], np.asarray(y) + sy[mv])
            rows = idx[ok][mv]
            out.loc[rows, lat_col] = np.asarray(nla)
            out.loc[rows, lon_col] = np.asarray(nlo)
            if c_col == "start_chainage":
                moved = int(mv.sum())
            worst = max(worst, float(s.max()))
        a = audit["lane"] == ln
        audit.loc[a, "rows"] = int(len(idx))
        audit.loc[a, "rows_moved"] = moved
        audit.loc[a, "max_row_shift_m"] = round(worst, 3)
    for ln in audit["lane"]:
        audit.loc[audit["lane"] == ln, "rows"] = int((lanes == ln).sum())
    ref = {ln for ln, v in res["is_ref"].items() if v}
    audit.loc[audit["lane"].isin(ref) & (audit["status"] == "included"), "status"] = "reference"
    return out, audit[audit_cols]


def summary(audit):
    """one line for the silver log"""
    if audit is None or audit.empty:
        return "lane correction: no lanes"
    parts = []
    for _, r in audit.iterrows():
        if r["status"] == "reference":
            parts.append(f"{r['lane']} ref")
        elif r["status"] == "excluded":
            parts.append(f"{r['lane']} excluded ({r['reason']})")
        else:
            parts.append(f"{r['lane']} merged {r['merged_km'] or 0:.2f} km, {int(r['rows_moved'])} rows moved"
                         f" (max {r['max_row_shift_m'] or 0:.1f} m)")
    return "lane correction: " + "; ".join(parts)
