"""
lane_merge.py - Lane Merge-Correction (GPS) built from the "Lane Merge-Correction" document (15-Jul-2026).
NOT wired into the silver run yet: call it yourself or use lane_merge_check.py (read only, writes a report).

Problem: GPS drift makes a lane run on top of / too close to its neighbour ("merged" lanes).
Per side (L lanes, R lanes) the lowest-numbered lane (L1 / R1, else L2 / R2 ...) is the REFERENCE and is never moved.
For every other lane of that side:
  1. points (chainage, lat, long) -> UTM metres (zone from the median longitude)
  2. lanes are split into parts where the chainage jumps more than GAP_SPLIT_M (1 km); parts < MIN_PART_M dropped
  3. reference: lightly smoothed (moving average over SMOOTH_M of chainage), unit normal at every vertex
  4. perpendicular distance of every lane point to the reference line (nearest reference segment in a chainage
     window); distance < lane_width - tolerance (3.5 - 1.0 = 2.5 m) = MERGED point; consecutive merged points = run
  5. each merged point -> nearest reference point + offset * normal (straight across the road, never along it;
     a shift > offset + lane width is not applied: 'suspect_not_moved'), offset = the lane's own normal
     offset from the reference (median of its good points; k * lane_width when it has none), same side as the lane
  6. jitter: a shift <= MIN_SHIFT_M (0.2 m) is not applied
  7. blend: points up to BLEND_M (100 m) of chainage before / after a run move part of the way (linear weight);
     neighbours more than a lane width off their normal offset (GPS spikes) are not blended
  8. genuine end merge (an outer lane that tapers into its neighbour where it ends): a run that reaches the
     first / last point of a lane part and gets >= 1 m closer to the reference step by step is KEPT
  9. a lane whose GPS is far from the reference (median > 3 x its expected offset, min 30 m: e.g. lat / long
     columns shifted in D4) is EXCLUDED with that reason - nothing is moved
Audit per lane: points, duplicates removed, parts, merged points / runs / km, corrected points, max shift, status.

Differences from the document (on purpose, for 10 m NSV data):
  - smoothing window in metres of chainage (SMOOTH_M = 100 m = 11 points at 10 m), not 100 points (= 1 km at
    10 m, which would pull the reference inside curves)
  - distance search by chainage window instead of an STRtree (same nearest-segment result, no shapely needed)
"""
import numpy as np
import pandas as pd

GAP_SPLIT_M = 1000.0      # chainage gap that splits a lane into parts
MIN_PART_M = 10.0         # shorter parts are dropped
LANE_WIDTH_M = 3.5
TOLERANCE_M = 1.0         # merged when distance < LANE_WIDTH_M - TOLERANCE_M
BLEND_M = 100.0
SMOOTH_M = 100.0
MIN_SHIFT_M = 0.2         # GPS jitter: smaller shifts are not applied
SEARCH_M = 200.0          # reference segments within +- this chainage are searched for the nearest one
TAPER_MIN_M = 50.0        # an end run must be at least this long (chainage) to count as a genuine end merge
TAPER_DROP_M = 1.0        # ... and get at least this much closer to the reference towards the lane end
FAR_LANES = 3.0           # a lane whose median distance to the reference is > FAR_LANES x its expected offset
FAR_MIN_M = 30.0          # (at least FAR_MIN_M) has broken GPS (e.g. lat/long columns shifted): excluded


# ----------------------------------------------------------------------------- projection
def _projector(lat, lon):
    """(to_xy, to_latlon) for the UTM zone of the median point; pyproj when installed, else a local
    equirectangular plane (good to a few cm over a project)."""
    lat0, lon0 = float(np.nanmedian(lat)), float(np.nanmedian(lon))
    try:
        from pyproj import Transformer
        zone = int((lon0 + 180) // 6) + 1
        epsg = (32600 if lat0 >= 0 else 32700) + zone
        fwd = Transformer.from_crs(4326, epsg, always_xy=True)
        inv = Transformer.from_crs(epsg, 4326, always_xy=True)
        return (lambda la, lo: np.column_stack(fwd.transform(lo, la)),
                lambda x, y: tuple(reversed(inv.transform(x, y))))
    except ImportError:
        r = 6371008.8
        k = np.cos(np.radians(lat0))
        return (lambda la, lo: np.column_stack([np.radians(lo - lon0) * r * k, np.radians(la - lat0) * r]),
                lambda x, y: (lat0 + np.degrees(y / r), lon0 + np.degrees(x / (r * k))))


# ----------------------------------------------------------------------------- helpers
def lane_side_no(lane):
    s = str(lane).strip().upper()
    if len(s) >= 2 and s[0] in "LR" and s[1:].isdigit():
        return s[0], int(s[1:])
    return None, None


def split_parts(ch, gap=GAP_SPLIT_M, min_part=MIN_PART_M):
    """[index arrays] of the sorted chainage array split where it jumps more than gap"""
    if not len(ch):
        return []
    cut = np.where(np.diff(ch) > gap)[0] + 1
    return [p for p in np.split(np.arange(len(ch)), cut) if ch[p[-1]] - ch[p[0]] >= min_part]


def _smooth(ch, xy, smooth_m):
    """moving average of xy over +- smooth_m/2 of chainage (inside one part)"""
    if smooth_m <= 0 or len(ch) < 3:
        return xy.copy()
    cs = np.vstack([np.zeros((1, 2)), np.cumsum(xy, axis=0)])
    half = np.minimum(smooth_m / 2, np.minimum(ch - ch[0], ch[-1] - ch))   # symmetric near the ends: no pull-back
    lo = np.searchsorted(ch, ch - half, "left")
    hi = np.searchsorted(ch, ch + half, "right")
    return (cs[hi] - cs[lo]) / (hi - lo)[:, None]


def _normals(xy):
    """unit LEFT normal of the line direction at every vertex"""
    t = np.gradient(xy, axis=0)
    n = np.column_stack([-t[:, 1], t[:, 0]])
    ln = np.linalg.norm(n, axis=1)
    ln[ln == 0] = 1
    return n / ln[:, None]


class Reference:
    """one reference lane: smoothed parts, interpolation by chainage, nearest-segment distance"""

    def __init__(self, ch, xy, smooth_m=SMOOTH_M, gap=GAP_SPLIT_M, min_part=MIN_PART_M):
        self.parts = []
        for p in split_parts(ch, gap, min_part):
            c, s = ch[p], _smooth(ch[p], xy[p], smooth_m)
            self.parts.append((c, s, _normals(s)))

    def at(self, c):
        """(xy, normal, covered mask) of the reference at chainages c (linear interpolation inside a part)"""
        xy, nm = np.full((len(c), 2), np.nan), np.full((len(c), 2), np.nan)
        for pc, ps, pn in self.parts:
            m = (c >= pc[0]) & (c <= pc[-1])
            if m.any():
                for k in (0, 1):
                    xy[m, k] = np.interp(c[m], pc, ps[:, k])
                    nm[m, k] = np.interp(c[m], pc, pn[:, k])
        ln = np.linalg.norm(nm, axis=1)
        ok = np.isfinite(ln) & (ln > 0)
        nm[ok] /= ln[ok, None]
        return xy, nm, ok

    def distance(self, c, pts, search=SEARCH_M):
        """(distance, foot, normal): perpendicular distance of every point to the nearest reference segment within
        +- search chainage, the nearest point on it (foot) and the segment's unit left normal"""
        d = np.full(len(c), np.inf)
        foot, nrm = np.full((len(c), 2), np.nan), np.full((len(c), 2), np.nan)
        for pc, ps, _ in self.parts:
            if len(pc) < 2:
                continue
            a, b = ps[:-1], ps[1:]
            ab = b - a
            l2 = np.maximum((ab ** 2).sum(1), 1e-12)
            lo = np.searchsorted(pc, c - search, "left")
            hi = np.searchsorted(pc, c + search, "right")
            for i in np.where(hi - lo > 1)[0]:
                s, e = lo[i], min(hi[i], len(pc)) - 1
                if e <= s:
                    continue
                aa, vv, ll = a[s:e], ab[s:e], l2[s:e]
                t = np.clip(((pts[i] - aa) * vv).sum(1) / ll, 0, 1)
                fp = aa + t[:, None] * vv
                dd = np.sqrt(((fp - pts[i]) ** 2).sum(1))
                j = int(dd.argmin())
                if dd[j] < d[i]:
                    d[i], foot[i] = float(dd[j]), fp[j]
                    nrm[i] = np.array([-vv[j, 1], vv[j, 0]]) / np.sqrt(ll[j])
        return d, foot, nrm


def _runs(mask):
    """[(start, end)] inclusive index runs of True"""
    if not mask.any():
        return []
    e = np.diff(np.concatenate([[0], mask.astype(int), [0]]))
    return list(zip(np.where(e == 1)[0], np.where(e == -1)[0] - 1))


# ----------------------------------------------------------------------------- main
def correct_points(df, lane="lane", chainage="chainage", lat="lat", lon="lon", lane_width=LANE_WIDTH_M,
                   tolerance=TOLERANCE_M, blend_m=BLEND_M, smooth_m=SMOOTH_M, min_shift=MIN_SHIFT_M,
                   gap=GAP_SPLIT_M, min_part=MIN_PART_M, keep_end_taper=True):
    """
    df: one row per lane point. Returns (out, audit):
      out   = df + lat_corrected, lon_corrected, distance_m (to the reference), merged (bool), shift_m, action
              action: '' | 'reference' | 'corrected' | 'blended' | 'jitter' | 'end_taper_kept' | 'no_reference'
              | 'duplicate'
      audit = one row per lane (side, reference, points, duplicates, parts, merged_points, runs, merged_km,
              corrected_points, max_shift_m, status)
    """
    out = df.copy()
    out["lat_corrected"], out["lon_corrected"] = out[lat].astype(float), out[lon].astype(float)
    out["distance_m"], out["merged"], out["shift_m"], out["action"] = np.nan, False, 0.0, ""
    audit = []
    good = out[[chainage, lat, lon]].apply(pd.to_numeric, errors="coerce").notna().all(axis=1)
    if not good.any():
        return out, pd.DataFrame(audit)
    to_xy, to_ll = _projector(out.loc[good, lat].astype(float).values, out.loc[good, lon].astype(float).values)
    close_thr = lane_width - tolerance

    sides = {}
    for ln in out[lane].dropna().unique():
        sd, no = lane_side_no(ln)
        if sd:
            sides.setdefault(sd, []).append((no, ln))

    def pts_of(ln):
        idx = out.index[(out[lane] == ln) & good]
        sub = out.loc[idx].sort_values(chainage, kind="stable")
        c = sub[chainage].astype(float).values
        dup = np.zeros(len(c), bool)
        dup[1:] = np.diff(c) == 0
        return sub.index[~dup], sub.index[dup], c[~dup], to_xy(sub[lat].astype(float).values[~dup],
                                                                sub[lon].astype(float).values[~dup])

    for sd, lanes in sorted(sides.items()):
        lanes.sort()
        ref_no, ref_lane = lanes[0]
        r_idx, r_dup, r_ch, r_xy = pts_of(ref_lane)
        out.loc[r_idx, "action"] = "reference"
        out.loc[r_dup, "action"] = "duplicate"
        ref = Reference(r_ch, r_xy, smooth_m, gap, min_part)
        audit.append({"side": sd, "reference": ref_lane, "lane": ref_lane, "points": len(r_idx),
                      "duplicates": len(r_dup), "parts": len(ref.parts), "status": "reference"})
        for no, ln in lanes[1:]:
            idx, dup, ch, xy = pts_of(ln)
            out.loc[dup, "action"] = "duplicate"
            row = {"side": sd, "reference": ref_lane, "lane": ln, "points": len(idx), "duplicates": len(dup),
                   "parts": len(split_parts(ch, gap, min_part)), "merged_points": 0, "runs": 0, "merged_km": 0.0,
                   "corrected_points": 0, "blended_points": 0, "jitter_points": 0, "end_taper_points": 0,
                   "max_shift_m": 0.0}
            if not len(idx) or not ref.parts:
                row["status"] = "excluded: no reference points" if not ref.parts else "excluded: no points"
                audit.append(row)
                continue
            _, _, cov = ref.at(ch)
            dist, foot, rn = ref.distance(ch, xy)
            cov = cov & np.isfinite(dist)
            signed = np.where(cov, ((xy - np.nan_to_num(foot)) * np.nan_to_num(rn)).sum(1), np.nan)
            out.loc[idx, "distance_m"] = np.where(np.isfinite(dist), dist, np.nan)
            far = max(FAR_LANES * (no - ref_no) * lane_width, FAR_MIN_M)
            med = float(np.nanmedian(dist[cov])) if cov.any() else np.inf
            if not cov.any() or med > far:
                row["status"] = (f"excluded: lane GPS far from {ref_lane} (median {med:,.0f} m) - check its lat/long"
                                 if cov.any() else f"excluded: no {ref_lane} points near this lane")
                row["median_distance_m"] = round(med, 1) if np.isfinite(med) else None
                audit.append(row)
                continue
            ok_pts = cov & (dist >= close_thr)
            if ok_pts.sum() >= 3:
                sign = np.sign(np.nanmedian(signed[ok_pts]))
                offset = float(np.nanmedian(np.abs(signed[ok_pts])))
            else:                                       # no clean points: side of the median, k lane widths
                sign = np.sign(np.nanmedian(signed[cov])) if cov.any() else 0
                offset = (no - ref_no) * lane_width
            row.update(offset_m=round(offset, 2), side_sign=int(sign) if sign else 0)
            if sign == 0:
                row["status"] = "excluded: side of reference unknown"
                audit.append(row)
                continue
            merged = cov & (dist < close_thr)
            out.loc[idx, "merged"] = merged
            new = xy.copy()
            target = foot + sign * offset * rn          # straight across from the nearest reference point
            shift = np.zeros(len(ch))
            action = np.array([""] * len(ch), dtype=object)
            parts = split_parts(ch, gap, min_part)
            part_of = np.full(len(ch), -1)
            for k, p in enumerate(parts):
                part_of[p] = k
            runs = _runs(merged)
            row["merged_points"], row["runs"] = int(merged.sum()), len(runs)
            row["merged_km"] = round(sum(ch[e] - ch[s] + 10 for s, e in runs) / 1000, 3)
            for s, e in runs:
                pk = part_of[s]
                at_end = pk >= 0 and (s == parts[pk][0] or e == parts[pk][-1])
                if keep_end_taper and at_end and ch[e] - ch[s] >= TAPER_MIN_M:
                    seg = dist[s:e + 1] if e == parts[pk][-1] else dist[s:e + 1][::-1]   # inner end -> lane end
                    sm = pd.Series(seg).rolling(5, center=True, min_periods=1).mean().to_numpy()
                    if len(seg) >= 3 and sm[0] - sm[-1] >= TAPER_DROP_M and np.mean(np.diff(sm) <= 0.02) >= 0.8:
                        action[s:e + 1] = "end_taper_kept"
                        continue
                for i in range(s, e + 1):
                    d = float(np.linalg.norm(target[i] - xy[i]))
                    if not np.isfinite(d):
                        continue
                    if d <= min_shift:
                        action[i] = "jitter"
                    elif d > offset + lane_width:
                        action[i] = "suspect_not_moved"
                    else:
                        new[i], shift[i], action[i] = target[i], d, "corrected"
                # blend into the neighbours on both sides (same part, not merged themselves)
                for walk, edge in ((range(s - 1, -1, -1), s), (range(e + 1, len(ch)), e)):
                    for i in walk:
                        gapc = abs(ch[i] - ch[edge])
                        if gapc > blend_m or part_of[i] != pk:
                            break
                        if merged[i] or action[i] or not np.all(np.isfinite(target[i])):
                            continue
                        if not abs(dist[i] - offset) <= lane_width:      # a GPS spike, not part of the lane
                            continue
                        cand = xy[i] + (1 - gapc / blend_m) * (target[i] - xy[i])
                        d = float(np.linalg.norm(cand - xy[i]))
                        if d > min_shift:
                            new[i], shift[i], action[i] = cand, d, "blended"
            out.loc[idx, "action"] = action
            out.loc[idx, "shift_m"] = np.round(shift, 3)
            ch_mask = action == "corrected"
            bl_mask = action == "blended"
            mv = ch_mask | bl_mask
            if mv.any():
                la, lo = to_ll(new[mv, 0], new[mv, 1])
                out.loc[idx[mv], "lat_corrected"] = np.asarray(la)
                out.loc[idx[mv], "lon_corrected"] = np.asarray(lo)
            row.update(corrected_points=int(ch_mask.sum()), blended_points=int(bl_mask.sum()),
                       jitter_points=int((action == "jitter").sum()),
                       end_taper_points=int((action == "end_taper_kept").sum()),
                       suspect_points=int((action == "suspect_not_moved").sum()),
                       max_shift_m=round(float(shift.max()), 2) if len(shift) else 0.0)
            row["status"] = "corrected" if mv.any() else ("merged, kept" if merged.any() else "ok")
            audit.append(row)
    out.loc[~good, "action"] = "no_position"
    return out, pd.DataFrame(audit)


def d4_points(d4):
    """silver d4_long (lane, start/end chainage, start/end lat/long) -> one row per point (start and end of every
    10 m row), with the row index and which end it is, for correct_points()"""
    a = pd.DataFrame({"row": d4.index, "end": "start", "lane": d4["lane"].values,
                      "chainage": pd.to_numeric(d4["start_chainage"], errors="coerce").values,
                      "lat": pd.to_numeric(d4["start_lat"], errors="coerce").values,
                      "lon": pd.to_numeric(d4["start_long"], errors="coerce").values})
    b = a.assign(end="end", chainage=pd.to_numeric(d4["end_chainage"], errors="coerce").values,
                 lat=pd.to_numeric(d4["end_lat"], errors="coerce").values,
                 lon=pd.to_numeric(d4["end_long"], errors="coerce").values)
    return pd.concat([a, b], ignore_index=True)


def correct_d4(d4, **kw):
    """(d4 with corrected start/end lat/long, audit, point table). Start points and end points are corrected as
    two separate point sets (each one point per chainage), so a 10 m row keeps both of its ends."""
    res, audits = [], []
    pts = d4_points(d4)
    for end in ("start", "end"):
        o, a = correct_points(pts[pts["end"] == end].reset_index(drop=True), **kw)
        res.append(o)
        audits.append(a.assign(points_of=end))
    p = pd.concat(res, ignore_index=True)
    out = d4.copy()
    for end, la, lo in (("start", "start_lat", "start_long"), ("end", "end_lat", "end_long")):
        s = p[p["end"] == end].set_index("row")
        moved = s["action"].isin(["corrected", "blended"])
        out.loc[s.index[moved], la] = s.loc[moved, "lat_corrected"].values
        out.loc[s.index[moved], lo] = s.loc[moved, "lon_corrected"].values
    return out, pd.concat(audits, ignore_index=True), p
