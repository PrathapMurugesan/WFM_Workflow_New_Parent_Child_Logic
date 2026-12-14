#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
===============================================================================
Project Information
===============================================================================
Project Name : Lane Merge-Correction (bronze-layer CSV -> GeoJSON)
Source        : "Correction/3. Lane correction - Share/src/lane_correction.py" (data team), copied as is.
                Changes for the silver pipeline, all marked "SILVER:" -
                  1. correct_project() also takes the lane points as a list of (chainage, lon, lat)
                     instead of a CSV path (silver passes the D4 lane-wise 10 m points, see lane_fix.py)
                  2. correct_project() also returns the UTM EPSG and every lane's part chainage spans,
                     so the correction can be applied back to the D4 rows
                  3. self-test test_batch_isolates_per_project_errors looked for the output in
                     <project>/processed, batch mode writes <out-dir>/<project> -> fixed the test only
                The correction itself (detection, target, blend, cap, despike) is unchanged.
Description   : Detects lanes that have "merged" onto a neighbouring lane in
                raw LCMS survey data and pushes them back to the correct
                perpendicular offset from the carriageway's reference lane.
                Combines the older lane_overlap_analysis.py + chainage_analysis.py
                + correct_lanes.py into one self-contained script.

Correction rule (per project, per carriageway -- L is never compared with R)
-------------------------------------------------------------------------------
  * L1 / R1 is TRUTH and is never modified (or the lowest-numbered lane
    present, if L1/R1 itself is missing from a project).
  * Every other lane should run parallel to its reference at a fixed
    perpendicular offset of (lane# - ref#) x W (L2 = 1xW from L1, L3 = 2xW
    from L1, ...), on whichever side the data says it sits.
  * A chainage counts as "failing" (merged) where the lane's perpendicular
    distance to an adjacent same-carriageway lane drops below (W - T). This
    check is one-sided: a wide gap is never treated as a defect.
  * Over a failing stretch, the lane is replaced by
        referencePoint(chainage) + nominalOffset x normal(reference)
    -- i.e. run parallel to a lightly-smoothed L1/R1 at the correct width --
    and blended over roughly `blend_m` into the untouched good stretches on
    either side.

Inputs
-------------------------------------------------------------------------------
  A folder containing per-lane CSVs named LCMS_{LANE}_All_Distress.csv
  (LANE in L1, L2, L3, L4, R1, R2, R3, R4 -- only the lanes actually present
  are used). Each CSV needs at least the columns CHAINAGE, LATITUDE,
  LONGITUDE (any other LCMS columns are ignored).

Outputs (written to --out-dir)
-------------------------------------------------------------------------------
  corrected_lanes.geojson       Corrected lane lines (props: project, lane,
                                 is_reference).
  corrected_lanes_orig.geojson  The original, uncorrected lines, so any GIS
                                 can show a before/after comparison.
  audit_log.csv                 Optional (--audit-log): a per-lane data
                                 quality / correction summary, for tracing
                                 results across a batch run.

Command-line options
-------------------------------------------------------------------------------
  --lane-width       W  nominal lane width in metres              (default 3.5)
  --tolerance        T  one-sided merge tolerance in metres        (default 0.5)
                         a lane is "failing" where spacing < W - T
  --gap              G  split a lane line where points jump > G m (default 1000)
  --min-part-m          drop line fragments shorter than this       (default 30)
  --min-valid-frac      exclude a lane if fewer valid coords than this (0.5)
  --blend-m             chainage distance the correction ramps over (default 30)
  --smooth-win          smoothing window applied to the L1/R1 reference (21)
  --audit-log            (flag) also write audit_log.csv per project
  --strict                (flag) re-raise exceptions per project instead of
                           logging + skipping (useful for CI / debugging)

Workflow
-------------------------------------------------------------------------------
  Discover Projects/Lanes -> Load & Validate CSVs -> Build Lane Geometry ->
  Compute Reference Offsets -> Detect & Correct Merged Stretches ->
  Export GeoJSON (+ optional audit log)

Deployment note (whole-of-India batch use)
-------------------------------------------------------------------------------
  Each project independently picks its own UTM zone from the median
  coordinate of its own data (India spans UTM zones ~42N-46N), so a batch
  run covering many projects across the country is safe. A single project
  whose corridor itself crosses a UTM zone boundary gets a warning logged
  (see _zone_boundary_warning) -- the maths still runs, but positional
  distortion increases toward the corridor's far ends.
===============================================================================
"""

# ==============================================================================
# IMPORTS
# ==============================================================================
# STANDARD LIBRARY
import argparse
import contextlib
import csv
import io
import json
import math
import os
import shutil
import sys
import tempfile
import time
import traceback
import unittest
from collections import defaultdict
from unittest import mock

# THIRD-PARTY LIBRARIES
import numpy as np
import pyproj
import shapely
from shapely import STRtree
from shapely.geometry import LineString, MultiLineString


# ==============================================================================
# CONFIGURATION
# Values below are the defaults used when the matching CLI flag is not
# given (see build_arg_parser). Safe to tune per project type.
# ==============================================================================

# Processing Parameters
LANE_WIDTH = 3.5        # metres -- nominal lane spacing (L2 = 1xW from L1, L3 = 2xW, ...)
GAP_SPLIT_M = 1000.0     # metres -- break a lane line where consecutive points jump more
                          # than this. Set high (1000m) so short data gaps get bridged with
                          # a straight line instead of being cut into separate parts.
MIN_PART_M = 30.0        # metres -- drop line fragments shorter than this (stray outliers)
MIN_VALID_FRAC = 0.5     # exclude a lane entirely if fewer than this fraction of its
                          # coordinates are valid (in-bounds, parseable)

# Threshold Values
TOLERANCE = 0.5          # metres -- one-sided merge tolerance: a chainage is "failing"
                          # (merged) once its spacing to a neighbour lane drops below
                          # (LANE_WIDTH - TOLERANCE). A wide gap is never a defect.


# ==============================================================================
# CONSTANTS  (fixed internal values, not exposed as CLI flags)
# ==============================================================================
FAR_PART_KM = 250.0      # drop a lane part whose centroid sits more than this from the
                          # lane's main run -- catches gross coordinate garbage only,
                          # since a real project's road is far shorter than this.
DO_CAP_MARGIN_M = 30.0   # don't re-anchor a lane sitting farther than (nominal_offset +
                          # this) from its reference -- protects ramps / service-road
                          # split-offs and severe GPS drift from being dragged sideways
                          # onto the main carriageway. Scales with lane width/index
                          # rather than a fixed absolute cap, so wide-lane / L4 projects
                          # aren't silently zeroed out.
CORRECTED_MIN_W = 0.01   # blend weight above which a point counts toward corrected_km
                          # in the summary log / audit log

# Carriageway definitions: L lanes are only ever compared against other L
# lanes, and R against R -- the two carriageways are corrected independently.
CARR = [["L1", "L2", "L3", "L4"], ["R1", "R2", "R3", "R4"]]

# Input Field Names
REQUIRED_COLS = ("CHAINAGE", "LATITUDE", "LONGITUDE")   # must be present in every lane CSV
FALLBACK_ENCODINGS = ("utf-8-sig", "latin-1")             # encodings tried in this order

# Coordinate Systems -- whole-of-India bounding box used to reject bad /
# placeholder coordinates (e.g. (0, 0) "null island", GPS dropouts).
LON_MIN, LON_MAX = 68.0, 98.0
LAT_MIN, LAT_MAX = 6.0, 38.0


# ==============================================================================
# LOGGER
# ==============================================================================
def log(msg):
    """
    Print a message immediately (flush=True), so log lines interleave
    correctly with any other process writing to the same console.
    """
    print(msg, flush=True)


# ==============================================================================
# HELPER FUNCTIONS
# ==============================================================================
def writable_path(path, retries=3):
    """Return a path we can write to (handles a locked/open file gracefully)."""
    if os.path.exists(path):
        for k in range(retries):
            try:
                os.remove(path)
                return path
            except OSError:
                if k < retries - 1:
                    time.sleep(1.0)
        root, ext = os.path.splitext(path)
        alt = "%s_%s%s" % (root, time.strftime("%Y%m%d_%H%M%S"), ext)
        log("WARNING: %s is locked -- writing %s instead."
            % (os.path.basename(path), os.path.basename(alt)))
        return alt
    return path


# ---- Geometry helpers --------------------------------------------------
def utm_epsg_for_lon(lon, lat):
    """EPSG code of the UTM zone containing (lon, lat). India -> northern zones."""
    zone = int(math.floor((lon + 180.0) / 6.0)) + 1
    zone = min(60, max(1, zone))          # clamp: guards the lon==180 edge case
    return (32600 if lat >= 0 else 32700) + zone


def _zone_boundary_warning(lon_min, lon_max, epsg):
    """Log a warning if a project's coordinates straddle a UTM zone boundary --
    doesn't change behaviour, just flags increasing positional distortion toward
    the corridor ends so a human can sanity-check long/boundary-crossing corridors."""
    zone = epsg % 100
    zlo = -180.0 + (zone - 1) * 6.0
    zhi = zlo + 6.0
    if lon_min < zlo or lon_max > zhi:
        log("  WARNING: project longitude range (%.4f to %.4f) crosses UTM zone %d "
            "boundary (%.1f to %.1f) -- distortion increases toward corridor ends"
            % (lon_min, lon_max, zone, zlo, zhi))


def _inbounds(lon, lat):
    """
    Check that (lon, lat) is a real, in-bounds coordinate.

    Rejects non-finite values, the (0, 0) "null island" placeholder that
    GPS units sometimes emit on a dropout, and anything outside the
    whole-of-India bounding box (LON_MIN/MAX, LAT_MIN/MAX).
    """
    return (math.isfinite(lon) and math.isfinite(lat)
            and not (abs(lon) < 1e-6 and abs(lat) < 1e-6)
            and LON_MIN <= lon <= LON_MAX and LAT_MIN <= lat <= LAT_MAX)


def _line_parts(geom):
    """
    Return the individual LineString parts of a (Multi)LineString.
    A plain LineString is returned as a single-item list.
    """
    return list(geom.geoms) if geom.geom_type.startswith("Multi") else [geom]


def _segments(line):
    """List the individual 2-point segments of a (Multi)LineString."""
    out = []
    for ls in _line_parts(line):
        c = list(ls.coords)
        out.extend(LineString([c[i], c[i + 1]]) for i in range(len(c) - 1))
    return out


# ==============================================================================
# DATA LOADING
# ==============================================================================
def _read_csv_rows(path, encoding):
    """Single-encoding read attempt. Returns (rows, diag, err) where err is a
    human-readable reason string (or None) explaining why rows might be empty."""
    rows = []
    tot = val = 0
    seen_ch = set()
    dup = 0
    with open(path, newline="", encoding=encoding) as fh:
        r = csv.DictReader(fh)
        if r.fieldnames is None:
            return rows, dict(total_coords=0, valid_coords=0, dup_chainage=0), \
                "empty file or no header row"
        # Normalize column headers to be case-insensitive
        r.fieldnames = [str(f).strip().upper() if f else "" for f in r.fieldnames]
        missing = [c for c in REQUIRED_COLS if c not in r.fieldnames]
        if missing:
            return rows, dict(total_coords=0, valid_coords=0, dup_chainage=0), \
                "missing required column(s) %s (columns found: %s)" % (missing, r.fieldnames)
        for row in r:
            tot += 1
            try:
                ch = float(row["CHAINAGE"])
                lat = float(row["LATITUDE"])
                lon = float(row["LONGITUDE"])
            except (TypeError, ValueError):
                continue
            if not _inbounds(lon, lat):
                continue
            val += 1
            key = round(ch, 3)
            if key in seen_ch:
                dup += 1
            seen_ch.add(key)
            rows.append((ch, lon, lat))
    return rows, dict(total_coords=tot, valid_coords=val, dup_chainage=dup), None


def load_lane_csv(path):
    """Read one lane's CSV robustly. Returns (rows, diag) where rows is a list of
    (chainage, lon, lat) for VALID, in-bounds coordinates only, and diag carries
    total/valid coordinate counts, a duplicate-chainage count, and an 'error' key
    (str or None) explaining any data-quality / I/O problem encountered.

    Never raises: any read failure (bad encoding, malformed CSV, missing file,
    permission error) is captured in diag['error'] so the caller can skip this
    lane/project without taking down the whole batch run."""
    empty_diag = dict(total_coords=0, valid_coords=0, dup_chainage=0)
    if not os.path.isfile(path):
        return [], dict(empty_diag, error="file not found: %s" % path)

    last_err = None
    for enc in FALLBACK_ENCODINGS:
        try:
            rows, diag, err = _read_csv_rows(path, enc)
        except UnicodeDecodeError:
            last_err = "could not decode as %s" % enc
            continue
        except (OSError, PermissionError) as e:
            return [], dict(empty_diag, error="I/O error reading %s: %r" % (path, e))
        except csv.Error as e:
            return [], dict(empty_diag, error="CSV parse error in %s: %r" % (path, e))
        else:
            diag["error"] = err
            if err is None and enc != FALLBACK_ENCODINGS[0]:
                log("  NOTE: %s decoded using fallback encoding '%s'" % (os.path.basename(path), enc))
            return rows, diag
    return [], dict(empty_diag, error="could not decode file with any of %s (%s)"
                     % (FALLBACK_ENCODINGS, last_err))


def rows_from_points(points):
    """SILVER: (rows, diag) like load_lane_csv() from in-memory (chainage, lon, lat) points - same
    validity rules (numbers, in-bounds, not (0, 0)) and the same duplicate-chainage count."""
    rows, tot, val, dup, seen = [], 0, 0, 0, set()
    for p in points:
        tot += 1
        try:
            ch, lon, lat = float(p[0]), float(p[1]), float(p[2])
        except (TypeError, ValueError, IndexError):
            continue
        if not (math.isfinite(ch) and _inbounds(lon, lat)):
            continue
        val += 1
        key = round(ch, 3)
        if key in seen:
            dup += 1
        seen.add(key)
        rows.append((ch, lon, lat))
    err = None if tot else "no points"
    return rows, dict(total_coords=tot, valid_coords=val, dup_chainage=dup, error=err)


def discover_lane_paths(proj_dir):
    """
    Find the CSV file for each lane inside a project folder.

    Searches proj_dir recursively (skipping 'processed'/'outputs'
    sub-folders) and matches lanes in two passes:
      1. A CSV sitting inside a folder named after the lane, e.g.
         L1/LCMS_L1_All_Distress.csv.
      2. Otherwise, any CSV whose filename contains the lane code
         as a whole word (so 'L1' does not wrongly match 'L10').

    Returns
    -------
    dict
        {lane_code: csv_path} for every lane that was found.
    """
    lane_paths = {}
    
    # Recursively collect all CSVs in proj_dir and its subdirectories
    all_csvs = []
    for root, dirs, files in os.walk(proj_dir):
        # Skip processed/outputs
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("processed", "outputs")]
        for f in files:
            if f.lower().endswith(".csv"):
                all_csvs.append(os.path.join(root, f))

    import re
    for side in CARR:
        for ln in side:
            found = False
            # First preference: file inside a subdirectory named after the lane (e.g. L1/file_L1.csv)
            for csv_path in all_csvs:
                parent_dir = os.path.basename(os.path.dirname(csv_path))
                filename = os.path.basename(csv_path)
                if parent_dir == ln and ln in filename:
                    lane_paths[ln] = csv_path
                    found = True
                    break
            
            # Second preference: any CSV containing the lane name in the filename
            if not found:
                for csv_path in all_csvs:
                    filename = os.path.basename(csv_path)
                    # Using regex to ensure we match 'L1' and not 'L10' or 'R1' in 'R11'
                    if re.search(r'\b' + ln + r'\b', filename) or ln in filename:
                        lane_paths[ln] = csv_path
                        break
                        
    return lane_paths


def discover_projects(base_dir):
    """Batch-mode project discovery. Recursively scans base_dir for folders 
    that look like projects (contain lane subdirectories or CSV files)."""
    projects = []
    
    for root, dirs, files in os.walk(base_dir):
        # Skip hidden/output directories
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("processed", "outputs", "Correction of lane")]
        
        has_lanes = any(d in {"L1", "L2", "L3", "L4", "R1", "R2", "R3", "R4"} for d in dirs)
        has_csvs = any(f.lower().endswith(".csv") for f in files)
        
        if has_lanes or has_csvs:
            rel_path = os.path.relpath(root, base_dir)
            if rel_path == ".":
                item_name = os.path.basename(os.path.abspath(base_dir))
            else:
                item_name = rel_path.replace(os.sep, "_")
            projects.append((item_name, root))
            
            # Don't recurse into this project folder's subdirectories for project discovery
            dirs[:] = []
            
    return projects


# ==============================================================================
# DATA PREPROCESSING
# ==============================================================================
def build_lane_parts(rows, to_utm, gap=GAP_SPLIT_M, min_part_m=MIN_PART_M):
    """Clean chainage points -> list of (chain ndarray, xy Nx2 ndarray) parts (UTM).

    Exact-duplicate chainages collapse to their mean; ordered points are split
    wherever consecutive points jump more than `gap` m, and parts shorter than
    `min_part_m` are DROPPED (stray outliers)."""
    by_ch = {}          # chainage -> [sum_lon, sum_lat, count]
    for ch, lon, lat in rows:
        acc = by_ch.get(ch)
        if acc is None:
            by_ch[ch] = [lon, lat, 1]
        else:
            acc[0] += lon; acc[1] += lat; acc[2] += 1
    if len(by_ch) < 2:
        return [], 0.0

    chs = np.asarray(sorted(by_ch), dtype=float)
    lons = [by_ch[c][0] / by_ch[c][2] for c in chs]
    lats = [by_ch[c][1] / by_ch[c][2] for c in chs]
    xs, ys = to_utm(lons, lats)
    xs = np.asarray(xs, float); ys = np.asarray(ys, float)
    ok = np.isfinite(xs) & np.isfinite(ys)
    xs, ys, chs = xs[ok], ys[ok], chs[ok]
    if len(xs) < 2:
        return [], 0.0
    # Filter out GPS knots and back-tracking loops: keep only points that are 
    # at least 0.5m away from ALL previously kept points in this lane.
    # Uses a spatial hash grid for O(n) efficiency.
    keep = []
    grid = {}
    cell_size = 0.5
    for i in range(len(xs)):
        x, y = xs[i], ys[i]
        cx, cy = int(x / cell_size), int(y / cell_size)
        
        conflict = False
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                cell = (cx + dx, cy + dy)
                if cell in grid:
                    for j in grid[cell]:
                        if np.hypot(x - xs[j], y - ys[j]) < 0.5:
                            conflict = True
                            break
                if conflict: break
            if conflict: break
            
        if not conflict:
            keep.append(i)
            if (cx, cy) not in grid:
                grid[(cx, cy)] = []
            grid[(cx, cy)].append(i)
            
    keep = np.array(keep, dtype=int)
    
    if len(keep) < len(xs):
        log("    Dropped %d stationary point(s) (< 0.5m)" % (len(xs) - len(keep)))
        xs, ys, chs = xs[keep], ys[keep], chs[keep]
        
    if len(xs) < 2:
        return [], 0.0

    step = np.hypot(np.diff(xs), np.diff(ys))
    brk = np.nonzero(step > gap)[0]
    bounds, start = [], 0
    for b in brk:
        bounds.append((start, int(b))); start = int(b) + 1
    bounds.append((start, len(xs) - 1))

    parts, length_m = [], 0.0
    for s, e in bounds:
        if e <= s:
            continue
        sx, sy, sc = xs[s:e + 1], ys[s:e + 1], chs[s:e + 1]
        seglen = float(np.hypot(np.diff(sx), np.diff(sy)).sum())
        if seglen < min_part_m:
            continue
        parts.append((sc, np.column_stack([sx, sy])))
        length_m += seglen
    return parts, length_m


def drop_far_parts(parts, max_km=FAR_PART_KM):
    """Drop parts whose centroid sits more than `max_km` from the lane's LONGEST
    part -- gross coordinate outliers (e.g. a point hundreds of km off the road)."""
    if len(parts) <= 1:
        return parts
    lens = [np.hypot(np.diff(xy[:, 0]), np.diff(xy[:, 1])).sum() for _sc, xy in parts]
    m = int(np.argmax(lens))
    cx, cy = parts[m][1][:, 0].mean(), parts[m][1][:, 1].mean()
    return [(sc, xy) for sc, xy in parts
            if np.hypot(xy[:, 0].mean() - cx, xy[:, 1].mean() - cy) <= max_km * 1000.0]


def parts_to_geom(parts):
    """
    Turn cleaned line parts into a single Shapely geometry.

    Returns a LineString if there is exactly one usable part, a
    MultiLineString if there are several, or None if none qualify.
    """
    lines = [LineString(xy) for _sc, xy in parts if len(xy) >= 2]
    if not lines:
        return None
    return lines[0] if len(lines) == 1 else MultiLineString(lines)


# ==============================================================================
# CORE BUSINESS LOGIC
# ==============================================================================
def reference_offsets(lane_xy, trees, order):
    """Each lane's PERPENDICULAR distance to its carriageway source-of-truth line.

    The reference at a chainage is the lowest-index present lane whose chainage
    span covers it (L1, else L2, ...). The reference's own offset is 0. The
    inter-lane gap is |offset_a - offset_b| (computed by the caller).
    Returns {lane: {chainage: offset_m}} for the lanes present in `order`."""
    present = [ln for ln in order if ln in lane_xy and ln in trees]
    offset = {ln: {} for ln in present}
    if not present:
        return offset
    spans = {ln: (min(lane_xy[ln]), max(lane_xy[ln])) for ln in present}

    def ref_of(ch):
        for cand in present:                       # lowest index first
            lo_s, hi_s = spans[cand]
            if lo_s <= ch <= hi_s:
                return cand
        return present[0]

    for x in present:
        groups = defaultdict(list)
        for ch in sorted(lane_xy[x]):
            groups[ref_of(ch)].append(ch)
        for ref, chlist in groups.items():
            if ref == x:
                for ch in chlist:
                    offset[x][ch] = 0.0
                continue
            pts = shapely.points([lane_xy[x][c][0] for c in chlist],
                                 [lane_xy[x][c][1] for c in chlist])
            _, dd = trees[ref].query_nearest(pts, return_distance=True, all_matches=False)
            for i, ch in enumerate(chlist):
                offset[x][ch] = float(dd[i])
    return offset


# ---- Correction maths ---------------------------------------------------
def _smooth(xy, win):
    """
    Smooth a polyline with a simple centred moving-average filter.

    Used to lightly smooth the L1/R1 reference line before using it
    to compute target offsets for the other lanes, so small GPS jitter
    in the reference doesn't get copied into every other lane.

    Parameters
    ----------
    xy : ndarray, shape (n, 2)
        Polyline coordinates to smooth.
    win : int
        Smoothing window size (rounded down to odd, capped at n).

    Returns
    -------
    ndarray, shape (n, 2)
        Smoothed coordinates. Returned unchanged if there are too
        few points or the window is smaller than 3.
    """
    n = len(xy)
    if n < 3 or win < 3:
        return xy.astype(float).copy()
    win = min(win, n if n % 2 else n - 1)
    if win % 2 == 0:
        win -= 1
    half = win // 2
    pad = np.pad(xy.astype(float), ((half, half), (0, 0)), mode="edge")
    ker = np.ones(win) / win
    return np.column_stack([np.convolve(pad[:, 0], ker, "valid"),
                            np.convolve(pad[:, 1], ker, "valid")])


def _despike_runs(cxy, oxy, gap, win=5):
    """Median-filter the corrected line within each gap-free run to remove isolated
    single-point spikes without rounding off real curves."""
    half = win // 2
    d = np.hypot(np.diff(oxy[:, 0]), np.diff(oxy[:, 1]))
    brk = list(np.nonzero(d > gap)[0])
    out = cxy.copy()
    s = 0
    for b in brk + [len(cxy) - 1]:
        e = b + 1
        if e - s >= win:
            run = cxy[s:e]
            for ax in (0, 1):
                pad = np.pad(run[:, ax], half, mode="edge")
                sw = np.lib.stride_tricks.sliding_window_view(pad, win)
                out[s:e, ax] = np.median(sw, axis=1)
        s = e
    return out


def _normals(sxy):
    """
    Compute a unit normal vector at every point of a polyline.

    Parameters
    ----------
    sxy : ndarray, shape (n, 2)
        Polyline coordinates (typically the smoothed reference line).

    Returns
    -------
    ndarray, shape (n, 2)
        Unit vector perpendicular to the local tangent at each point.
    """
    n = len(sxy)
    t = np.zeros((n, 2))
    t[1:-1] = sxy[2:] - sxy[:-2]
    t[0] = sxy[1] - sxy[0]
    t[-1] = sxy[-1] - sxy[-2]
    ln = np.hypot(t[:, 0], t[:, 1]); ln[ln == 0] = 1.0
    t /= ln[:, None]
    return np.column_stack([-t[:, 1], t[:, 0]])


def _seg_len(xy, gap):
    """
    Consecutive-point spacing along a polyline, with any jump bigger
    than `gap` zeroed out so it doesn't get treated as real length
    (the two points either side of a data gap aren't really adjacent).
    """
    d = np.hypot(np.diff(xy[:, 0]), np.diff(xy[:, 1]))
    d[d > gap] = 0.0
    return np.append(d, 0.0)


def _blend_weight(ch, fail, blend_m):
    """1 on failing points, linear ramp to 0 within blend_m (chainage). O(n)."""
    n = len(ch)
    w = fail.astype(float)
    if not fail.any() or blend_m <= 0:
        return w
    INF = 1e18
    dist = np.full(n, INF)
    last = -INF
    for i in range(n):                 # nearest failing on the left
        if fail[i]:
            last = ch[i]; dist[i] = 0.0
        elif last > -INF:
            dist[i] = ch[i] - last
    last = INF
    for i in range(n - 1, -1, -1):     # nearest failing on the right
        if fail[i]:
            last = ch[i]; dist[i] = 0.0
        elif last < INF:
            dist[i] = min(dist[i], last - ch[i])
    return np.maximum(w, np.clip(1.0 - dist / blend_m, 0.0, 1.0))


def _offsets_for(geom_xy, chain, trees):
    """{lane: {chainage: perpendicular distance to its L1/R1 reference line}}."""
    lane_xy = {ln: {round(float(chain[ln][i]), 3):
                    (float(geom_xy[ln][i, 0]), float(geom_xy[ln][i, 1]))
                    for i in range(len(chain[ln]))} for ln in geom_xy}
    offs = {}
    for order in CARR:
        offs.update(reference_offsets(lane_xy, trees, order))
    return offs


def _mind_offdiff(k, order, present, pk, trees):
    """Min physical distance from lane k to its adjacent lanes.
    Replaces the old chainage-matching offset logic to natively handle 
    severe longitudinal chainage drift in raw GPS data."""
    idx = order.index(k)
    nbrs = [order[j] for j in (idx - 1, idx + 1)
            if 0 <= j < len(order) and order[j] in present]
    mind = np.full(len(pk), np.inf)
    if not nbrs or len(pk) == 0:
        return mind
    pts = shapely.points(pk[:, 0], pk[:, 1])
    for nb in nbrs:
        if nb in trees:
            _, dd = trees[nb].query_nearest(pts, return_distance=True, all_matches=False)
            mind = np.minimum(mind, dd)
    return mind


def correct_project(pid, lane_paths, W, T, gap, min_part, min_valid, blend_m, win,
                     audit_rows=None):
    """lane_paths: {lane_name: csv_path}. Returns dict or None if nothing usable.

    If `audit_rows` is a list, per-lane diagnostic dicts are appended to it for
    later CSV export (data-quality / correction traceability)."""
    epsg = None
    to_utm = inv = None
    chain, xy0, parts_by_lane = {}, {}, {}
    lon_min_all, lon_max_all = math.inf, -math.inf

    for ln in sorted(lane_paths):
        if isinstance(lane_paths[ln], (str, bytes, os.PathLike)):
            rows, diag = load_lane_csv(lane_paths[ln])
        else:                                   # SILVER: [(chainage, lon, lat)] already in memory
            rows, diag = rows_from_points(lane_paths[ln])
        audit = dict(project=pid, lane=ln, path=lane_paths[ln],
                     total_coords=diag.get("total_coords", 0),
                     valid_coords=diag.get("valid_coords", 0),
                     dup_chainage=diag.get("dup_chainage", 0),
                     status=None, reason=None, merged_km=None, corrected_km=None,
                     max_shift_m=None)

        if diag.get("error"):
            log("  %s: %s -- skipped" % (ln, diag["error"]))
            audit.update(status="excluded", reason=diag["error"])
            if audit_rows is not None:
                audit_rows.append(audit)
            continue
        if not rows:
            log("  %s: no valid rows -- skipped" % ln)
            audit.update(status="excluded", reason="no valid rows")
            if audit_rows is not None:
                audit_rows.append(audit)
            continue

        if diag.get("dup_chainage"):
            log("  %s: %d duplicate-chainage collision(s) after rounding to mm"
                % (ln, diag["dup_chainage"]))

        if epsg is None:
            lons0 = [r[1] for r in rows]; lats0 = [r[2] for r in rows]
            lon0, lat0 = float(np.median(lons0)), float(np.median(lats0))
            epsg = utm_epsg_for_lon(lon0, lat0)
            t1 = pyproj.Transformer.from_crs(4326, epsg, always_xy=True)
            t2 = pyproj.Transformer.from_crs(epsg, 4326, always_xy=True)
            to_utm = lambda lo, la: t1.transform(lo, la)   # noqa: E731
            inv = lambda x, y: t2.transform(x, y)          # noqa: E731
            log("  Using EPSG:%d (UTM) based on median coordinate (%.4f, %.4f)"
                % (epsg, lon0, lat0))

        lon_vals = [r[1] for r in rows]
        lon_min_all = min(lon_min_all, min(lon_vals))
        lon_max_all = max(lon_max_all, max(lon_vals))

        vf = diag["valid_coords"] / diag["total_coords"] if diag["total_coords"] else 0.0
        parts, length_m = build_lane_parts(rows, to_utm, gap=gap, min_part_m=min_part)
        if not parts or vf < min_valid or length_m <= 0:
            reason = "valid_frac=%.2f (min=%.2f), length_m=%.0f" % (vf, min_valid, length_m)
            log("  %s: excluded (%s)" % (ln, reason))
            audit.update(status="excluded", reason=reason)
            if audit_rows is not None:
                audit_rows.append(audit)
            continue
        parts = drop_far_parts(parts)
        if not parts:
            log("  %s: excluded after far-part filter" % ln)
            audit.update(status="excluded", reason="all parts >%.0fkm from main run" % FAR_PART_KM)
            if audit_rows is not None:
                audit_rows.append(audit)
            continue

        chain[ln] = np.concatenate([p[0] for p in parts])
        xy0[ln] = np.concatenate([p[1] for p in parts])
        parts_by_lane[ln] = parts
        audit.update(status="included", reason=None)
        if audit_rows is not None:
            audit_rows.append(audit)

    if not xy0:
        return None

    if math.isfinite(lon_min_all):
        _zone_boundary_warning(lon_min_all, lon_max_all, epsg)

    geoms = {ln: parts_to_geom(parts_by_lane[ln]) for ln in xy0}
    trees = {ln: STRtree(_segments(g)) for ln, g in geoms.items() if g is not None}
    off_orig = _offsets_for(xy0, chain, trees)
    close_thr = W - T
    corr = {ln: xy0[ln].copy() for ln in xy0}
    is_ref = {}
    audit_by_lane = {a["lane"]: a for a in (audit_rows or []) if a["project"] == pid}

    for order in CARR:
        present = [ln for ln in order if ln in xy0]
        if not present:
            continue
        ref = present[0]
        is_ref[ref] = True
        refnum = int(ref[1:])

        ref_parts = []
        all_pch = []
        all_psx = []
        all_pn = []
        for pch, pxy in parts_by_lane[ref]:
            if len(pxy) >= 2:
                psx = _smooth(pxy, win)
                pn = _normals(psx)
                ref_parts.append((pch, psx, pn))
                all_pch.append(pch)
                all_psx.append(psx)
                all_pn.append(pn)
                
        if not ref_parts:
            continue
            
        all_pch = np.concatenate(all_pch)
        all_psx = np.concatenate(all_psx)
        all_pn = np.concatenate(all_pn)

        # L1/R1 is TRUTH -- never modified. Published geometry for the reference
        # lane is the raw, untouched original (a lightly-smoothed COPY, ref_parts
        # above, is used only internally to compute the normal/target line for
        # the *other* lanes -- it is never written out as corr[ref]).
        corr[ref] = xy0[ref].copy()

        def ref_at(xq):
            rx = np.interp(xq, all_pch, all_psx[:, 0])
            ry = np.interp(xq, all_pch, all_psx[:, 1])
            nx = np.interp(xq, all_pch, all_pn[:, 0])
            ny = np.interp(xq, all_pch, all_pn[:, 1])
            
            inr = np.zeros(len(xq), bool)
            for pch, psx, pn in ref_parts:
                inr |= (xq >= pch[0]) & (xq <= pch[-1])
                
            nl = np.hypot(nx, ny); nl[(nl == 0) | ~np.isfinite(nl)] = 1.0
            return rx, ry, nx / nl, ny / nl, inr

        mind_by_lane = {}          # propagated gap per lane (inner merges cascade out)
        for k in present[1:]:
            off = (int(k[1:]) - refnum) * W
            ck, pk = chain[k], xy0[k]
            
            # Initial guess based on same chainage
            rx0, ry0, nx0, ny0, inr0 = ref_at(ck)
            
            # One step of Newton-Raphson to find true orthogonal cross-section
            # (kept new addition: fixes L1/L2 chainage-label misalignment)
            tx = ny0
            ty = -nx0
            dp_long = (pk[:, 0] - rx0) * tx + (pk[:, 1] - ry0) * ty
            
            # Smooth dp_long across the ENTIRE array to prevent step-functions at gap boundaries.
            win_drift = 15
            if len(dp_long) >= win_drift:
                half = win_drift // 2
                pad = np.pad(dp_long, half, mode="edge")
                sw = np.lib.stride_tricks.sliding_window_view(pad, win_drift)
                med = np.median(sw, axis=1)
                ker = np.ones(win_drift) / win_drift
                pad2 = np.pad(med, half, mode="edge")
                dp_long = np.convolve(pad2, ker, "valid")
                
            # Clamp the longitudinal realignment to a generous 200m limit.
            dp_long = np.clip(dp_long, -200.0, 200.0)
            
            # Re-evaluate reference at the orthogonal chainage
            rx, ry, nx, ny, inr = ref_at(ck + dp_long)
            
            # signed lateral offset of the ORIGINAL from the (orthogonally re-aligned) reference
            d_orig = (pk[:, 0] - rx) * nx + (pk[:, 1] - ry) * ny

            # ---- RESTORED: merge detection drives correction, NOT mere reference
            # presence. A chainage is "failing" only where its reference-offset-diff
            # gap to an adjacent lane is < (W - T) -- same rule as chainage_analysis.py
            # / correct_lanes.py. Inner-lane merges cascade outward (L3, L4 ...).
            mind = _mind_offdiff(k, order, present, pk, trees)
            idx = order.index(k)
            inner = order[idx - 1] if idx - 1 >= 0 else None
            if inner in mind_by_lane:
                lut = {round(float(c), 3): mind_by_lane[inner][j]
                       for j, c in enumerate(chain[inner])}
                mind_inner = np.array([lut.get(round(float(c), 3), np.inf) for c in ck])
            else:
                mind_inner = np.full(len(ck), np.inf)
            mfail = np.minimum(mind, mind_inner)
            mind_by_lane[k] = mfail
            fail = mfail < close_thr             # correct ONLY merged stretches

            base = inr if inr.any() else np.ones(len(pk), bool)
            sgn = np.sign(np.median(d_orig[base])) or 1.0
            d_target = sgn * off
            w = _blend_weight(ck, fail, blend_m)
            w = np.where(inr, w, 0.0)             # correct only where the reference exists

            # ---- RESTORED: don't re-anchor a lane sitting far from its reference
            # (ramp / service-road split-off, or garbage) -- re-anchoring those
            # would fling the line sideways toward the main carriageway.
            do_cap = off + DO_CAP_MARGIN_M
            w = np.where(np.abs(d_orig) <= do_cap, w, 0.0)

            # shift the ORIGINAL sideways along the normal toward the target offset --
            # purely lateral, so w=0 keeps the original exactly in good stretches
            shift = w * (d_target - d_orig)
            corr[k] = np.column_stack([pk[:, 0] + shift * nx, pk[:, 1] + shift * ny])
            corr[k] = _despike_runs(corr[k], pk, gap)

            seg = _seg_len(pk, gap)
            merged_km = float(seg[mfail < close_thr].sum() / 1000.0)     # actually-merged length
            corrected_km = float(seg[w > CORRECTED_MIN_W].sum() / 1000.0)  # length actually touched
            max_shift = float(np.hypot(corr[k][:, 0] - pk[:, 0], corr[k][:, 1] - pk[:, 1]).max()
                              if len(pk) else 0.0)
            log("  %-3s ref=%-3s off=%+.1fm  merged=%.2f km  corrected=%.2f km  max_shift=%.2fm"
                % (k, ref, sgn * off, merged_km, corrected_km, max_shift))
            if k in audit_by_lane:
                audit_by_lane[k]["merged_km"] = round(merged_km, 3)
                audit_by_lane[k]["corrected_km"] = round(corrected_km, 3)
                audit_by_lane[k]["max_shift_m"] = round(max_shift, 3)

    spans = {ln: [(float(pc[0]), float(pc[-1])) for pc, _xy in parts_by_lane[ln]] for ln in parts_by_lane}
    return dict(inv=inv, chain=chain, xy0=xy0, corr=corr, is_ref=is_ref,
                epsg=epsg, spans=spans)               # SILVER: epsg + part chainage spans


# ==============================================================================
# OUTPUT GENERATION
# ==============================================================================
def _line_feature(pid, ln, chain, xy, inv, gap, props):
    """
    Build one GeoJSON Feature (LineString or MultiLineString) for a lane.

    Converts the lane's UTM coordinates back to WGS84 and splits the
    line wherever consecutive points are farther apart than `gap`, so
    a data gap is drawn as separate line parts instead of one long
    straight segment jumping across missing data.

    Parameters
    ----------
    pid : str
        Project id, used only for context (not written into geometry).
    chain : ndarray
        Chainage values for this lane (unused here beyond length checks).
    xy : ndarray, shape (n, 2)
        UTM coordinates for this lane.
    inv : callable
        Inverse projection UTM -> (lon, lat).
    gap : float
        Chainage/point-spacing gap threshold used to split the line.
    props : dict
        Properties to attach to the output GeoJSON Feature.

    Returns
    -------
    dict or None
        A GeoJSON Feature dict, or None if no usable line part remains.
    """
    lon, lat = inv(xy[:, 0], xy[:, 1])
    lon, lat = np.atleast_1d(lon), np.atleast_1d(lat)
    d = np.hypot(np.diff(xy[:, 0]), np.diff(xy[:, 1]))
    parts, cur = [], [[round(float(lon[0]), 6), round(float(lat[0]), 6)]]
    for i in range(1, len(lon)):
        if i - 1 < len(d) and d[i - 1] > gap:
            if len(cur) >= 2:
                parts.append(cur)
            cur = []
        cur.append([round(float(lon[i]), 6), round(float(lat[i]), 6)])
    if len(cur) >= 2:
        parts.append(cur)
    if not parts:
        return None
    geom = ({"type": "LineString", "coordinates": parts[0]} if len(parts) == 1
            else {"type": "MultiLineString", "coordinates": parts})
    return {"type": "Feature", "properties": props, "geometry": geom}


def _write_geojson(path, feats):
    """
    Write a FeatureCollection to disk as GeoJSON.

    Parameters
    ----------
    path : str
        Destination file path (see writable_path for locked-file handling).
    feats : list of dict
        GeoJSON Feature dicts to write.

    Returns
    -------
    bool
        True on success, False if the file could not be written.
    """
    path = writable_path(path)
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"type": "FeatureCollection",
                       "crs": {"type": "name", "properties": {"name": "urn:ogc:def:crs:EPSG::4326"}},
                       "features": feats}, fh)
    except OSError as e:
        log("  ERROR: could not write %s: %r" % (path, e))
        return False
    log("wrote %s (%d features)" % (os.path.basename(path), len(feats)))
    return True


def _write_audit_log(path, rows):
    """
    Write per-lane audit rows to a CSV file for traceability.

    Parameters
    ----------
    path : str
        Destination file path.
    rows : list of dict
        One row per lane, as accumulated during correct_project.

    Does nothing if `rows` is empty (no audit_log.csv is written).
    """
    if not rows:
        return
    path = writable_path(path)
    fields = ["project", "lane", "path", "status", "reason", "total_coords",
              "valid_coords", "dup_chainage", "merged_km", "corrected_km", "max_shift_m"]
    try:
        with open(path, "w", newline="", encoding="utf-8") as fh:
            wtr = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
            wtr.writeheader()
            wtr.writerows(rows)
    except OSError as e:
        log("  ERROR: could not write audit log %s: %r" % (path, e))
        return
    log("wrote %s (%d rows)" % (os.path.basename(path), len(rows)))


# ==============================================================================
# SELF-TESTS
# Embedded test-suite covering normal / edge / stress / failure scenarios.
# Kept in the same file (behind --self-test) rather than a separate test
# file so the whole pipeline ships and travels as one unit. Run with:
#     python correct_new.py --self-test
# or standard unittest discovery:
#     python -m unittest correct_new -v
# ==============================================================================
def _st_write_lane_csv(path, chainages, lons, lats,
                        header=("CHAINAGE", "LATITUDE", "LONGITUDE"), encoding="utf-8-sig"):
    """
    Write one lane's chainage/lat/lon rows out to a CSV file,
    creating the parent folder(s) if needed. Test helper only.
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="", encoding=encoding) as fh:
        w = csv.writer(fh)
        w.writerow(header)
        for ch, lo, la in zip(chainages, lons, lats):
            w.writerow([ch, la, lo])


def _st_straight_lane(n=200, lon0=77.10, lat0=28.60, dlat=0.00006, offset_lon=0.0):
    """A ~straight north-south lane near Delhi, n points, ~6.6m spacing."""
    chain = np.arange(n, dtype=float) * 6.6
    lats = lat0 + np.arange(n) * dlat
    lons = np.full(n, lon0 + offset_lon)
    return chain.tolist(), lons.tolist(), lats.tolist()


class _STTempDirCase(unittest.TestCase):
    """Base class giving each test a fresh scratch directory."""

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="correct_new_selftest_")

    def tearDown(self):
        shutil.rmtree(self._tmp, ignore_errors=True)

    @property
    def tmp_path(self):
        return self._tmp


class TestNormal(_STTempDirCase):
    """Normal-path scenarios: clean data, no defects; genuine merge gets fixed."""

    def test_single_project_no_merge(self):
        proj = os.path.join(self.tmp_path, "PROJ_A")
        ch, lo, la = _st_straight_lane(n=100)
        _st_write_lane_csv(os.path.join(proj, "L1", "LCMS_L1_All_Distress.csv"), ch, lo, la)
        ch2, lo2, la2 = _st_straight_lane(n=100, offset_lon=3.5e-5)
        _st_write_lane_csv(os.path.join(proj, "L2", "LCMS_L2_All_Distress.csv"), ch2, lo2, la2)

        lane_paths = discover_lane_paths(proj)
        self.assertEqual(set(lane_paths), {"L1", "L2"})
        r = correct_project("PROJ_A", lane_paths, W=3.5, T=0.5, gap=50.0,
                             min_part=30.0, min_valid=0.5, blend_m=30.0, win=7)
        self.assertIsNotNone(r)
        self.assertTrue(r["is_ref"].get("L1"))
        shift = np.hypot(r["corr"]["L2"][:, 0] - r["xy0"]["L2"][:, 0],
                          r["corr"]["L2"][:, 1] - r["xy0"]["L2"][:, 1])
        self.assertLess(shift.max(), 2.0)

    def test_genuine_merge_gets_corrected(self):
        proj = os.path.join(self.tmp_path, "PROJ_B")
        n = 200
        ch, lo, la = _st_straight_lane(n=n)
        _st_write_lane_csv(os.path.join(proj, "L1", "LCMS_L1_All_Distress.csv"), ch, lo, la)
        ch2, lo2, la2 = _st_straight_lane(n=n, offset_lon=3.5e-5)
        lo2 = np.array(lo2)
        lo2[70:130] = lo[0]   # collapse onto L1 in the middle third -> "merged"
        _st_write_lane_csv(os.path.join(proj, "L2", "LCMS_L2_All_Distress.csv"), ch2, lo2.tolist(), la2)

        lane_paths = discover_lane_paths(proj)
        r = correct_project("PROJ_B", lane_paths, W=3.5, T=0.5, gap=50.0,
                             min_part=30.0, min_valid=0.5, blend_m=30.0, win=7)
        self.assertIsNotNone(r)
        shift = np.hypot(r["corr"]["L2"][:, 0] - r["xy0"]["L2"][:, 0],
                          r["corr"]["L2"][:, 1] - r["xy0"]["L2"][:, 1])
        self.assertGreater(shift.max(), 1.0)


class TestEdge(_STTempDirCase):
    """Boundary conditions: minimum-size inputs, missing lanes, bad coordinates,
    duplicate chainages, UTM zone edges, encoding/column edge cases."""

    def test_minimum_two_point_lane(self):
        proj = os.path.join(self.tmp_path, "PROJ_MIN")
        # ~44m apart in UTM -- below the default 50m gap-split threshold
        _st_write_lane_csv(os.path.join(proj, "L1", "LCMS_L1_All_Distress.csv"),
                            [0.0, 40.0], [77.10, 77.1003], [28.60, 28.6003])
        lane_paths = discover_lane_paths(proj)
        r = correct_project("PROJ_MIN", lane_paths, W=3.5, T=0.5, gap=50.0,
                             min_part=30.0, min_valid=0.5, blend_m=30.0, win=7)
        self.assertIsNotNone(r)
        self.assertEqual(len(r["xy0"]["L1"]), 2)

    def test_missing_l1_falls_back_to_l2_as_reference(self):
        proj = os.path.join(self.tmp_path, "PROJ_NOL1")
        ch, lo, la = _st_straight_lane(n=50)
        _st_write_lane_csv(os.path.join(proj, "L2", "LCMS_L2_All_Distress.csv"), ch, lo, la)
        ch3, lo3, la3 = _st_straight_lane(n=50, offset_lon=3.5e-5)
        _st_write_lane_csv(os.path.join(proj, "L3", "LCMS_L3_All_Distress.csv"), ch3, lo3, la3)

        lane_paths = discover_lane_paths(proj)
        self.assertNotIn("L1", lane_paths)
        r = correct_project("PROJ_NOL1", lane_paths, W=3.5, T=0.5, gap=50.0,
                             min_part=30.0, min_valid=0.5, blend_m=30.0, win=7)
        self.assertIsNotNone(r)
        self.assertTrue(r["is_ref"].get("L2"))

    def test_duplicate_chainage_logs_no_crash(self):
        proj = os.path.join(self.tmp_path, "PROJ_DUP")
        ch, lo, la = _st_straight_lane(n=50)
        ch[10] = ch[9]   # exact duplicate chainage
        _st_write_lane_csv(os.path.join(proj, "L1", "LCMS_L1_All_Distress.csv"), ch, lo, la)
        lane_paths = discover_lane_paths(proj)
        r = correct_project("PROJ_DUP", lane_paths, W=3.5, T=0.5, gap=50.0,
                             min_part=30.0, min_valid=0.5, blend_m=30.0, win=7)
        self.assertIsNotNone(r)

    def test_null_island_coords_filtered(self):
        self.assertFalse(_inbounds(0.0, 0.0))
        self.assertTrue(_inbounds(77.1, 28.6))

    def test_out_of_india_bbox_filtered(self):
        self.assertFalse(_inbounds(200.0, 28.6))
        self.assertFalse(_inbounds(77.1, 90.0))

    def test_utm_zone_boundary_lon_180_clamped(self):
        epsg = utm_epsg_for_lon(180.0, 20.0)
        zone = epsg % 100
        self.assertTrue(1 <= zone <= 60)

    def test_missing_required_column(self):
        p = os.path.join(self.tmp_path, "bad.csv")
        _st_write_lane_csv(p, [0, 1], [77.1, 77.2], [28.6, 28.7],
                            header=("CHAINAGE", "LAT", "LON"))
        rows, diag = load_lane_csv(p)
        self.assertEqual(rows, [])
        self.assertIsNotNone(diag["error"])
        self.assertIn("missing required column", diag["error"])

    def test_encoding_fallback_latin1(self):
        p = os.path.join(self.tmp_path, "latin1.csv")
        with open(p, "wb") as fh:
            fh.write("CHAINAGE,LATITUDE,LONGITUDE,NOTE\n".encode("latin-1"))
            fh.write("0.0,28.60,77.10,r\xe9sum\xe9\n".encode("latin-1"))
            fh.write("10.0,28.61,77.11,ok\n".encode("latin-1"))
        rows, diag = load_lane_csv(p)
        self.assertIsNone(diag.get("error"))
        self.assertEqual(len(rows), 2)

    def test_zone_boundary_warning_logs(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            _zone_boundary_warning(77.5, 78.5, 32643)   # zone 43 spans 72-78E
        self.assertIn("WARNING", buf.getvalue())


class TestFailure(_STTempDirCase):
    """Failure scenarios: bad/missing files, bad CLI args, per-project crash
    isolation in batch mode, strict-mode re-raise, unreadable folders."""

    def test_file_not_found(self):
        rows, diag = load_lane_csv("/nonexistent/path/file.csv")
        self.assertEqual(rows, [])
        self.assertIn("not found", diag["error"])

    def test_empty_file(self):
        p = os.path.join(self.tmp_path, "empty.csv")
        open(p, "w").close()
        rows, diag = load_lane_csv(p)
        self.assertEqual(rows, [])
        self.assertIsNotNone(diag["error"])

    def test_undecodable_file(self):
        p = os.path.join(self.tmp_path, "binary.csv")
        with open(p, "wb") as fh:
            fh.write(bytes(range(0x80, 0xA0)) * 4)   # invalid in both tried encodings
        rows, diag = load_lane_csv(p)
        self.assertEqual(rows, [])
        self.assertIsNotNone(diag["error"])

    def test_no_lanes_present_returns_empty(self):
        proj = os.path.join(self.tmp_path, "PROJ_EMPTY")
        os.makedirs(proj)
        lane_paths = discover_lane_paths(proj)
        self.assertEqual(lane_paths, {})

    def test_all_lanes_below_min_valid_frac(self):
        proj = os.path.join(self.tmp_path, "PROJ_LOWQUAL")
        n = 50
        ch = list(range(n))
        lo_bad = [200.0] * (n - 5) + [77.10] * 5
        la_bad = [90.0] * (n - 5) + [28.60] * 5
        _st_write_lane_csv(os.path.join(proj, "L1", "LCMS_L1_All_Distress.csv"), ch, lo_bad, la_bad)
        lane_paths = discover_lane_paths(proj)
        r = correct_project("PROJ_LOWQUAL", lane_paths, W=3.5, T=0.5, gap=50.0,
                             min_part=30.0, min_valid=0.5, blend_m=30.0, win=7)
        self.assertIsNone(r)

    def test_cli_rejects_indir_without_project_id(self):
        proj = os.path.join(self.tmp_path, "P")
        os.makedirs(proj)
        buf = io.StringIO()
        with self.assertRaises(SystemExit) as cm, contextlib.redirect_stderr(buf):
            main(["--indir", proj])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("must be provided together", buf.getvalue())

    def test_cli_rejects_tolerance_ge_lane_width(self):
        buf = io.StringIO()
        with self.assertRaises(SystemExit) as cm, contextlib.redirect_stderr(buf):
            main(["--tolerance", "5", "--lane-width", "3.5", "--base-dir", self.tmp_path])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("must be <", buf.getvalue())

    def test_cli_rejects_zero_gap(self):
        with self.assertRaises(SystemExit) as cm, contextlib.redirect_stderr(io.StringIO()):
            main(["--gap", "0"])
        self.assertEqual(cm.exception.code, 2)

    def test_cli_rejects_bad_min_valid_frac(self):
        with self.assertRaises(SystemExit) as cm, contextlib.redirect_stderr(io.StringIO()):
            main(["--min-valid-frac", "1.5"])
        self.assertEqual(cm.exception.code, 2)

    def test_batch_isolates_per_project_errors(self):
        base = self.tmp_path
        good = os.path.join(base, "GOOD_PROJ")
        ch, lo, la = _st_straight_lane(n=60)
        _st_write_lane_csv(os.path.join(good, "L1", "LCMS_L1_All_Distress.csv"), ch, lo, la)
        bad = os.path.join(base, "BAD_PROJ")
        _st_write_lane_csv(os.path.join(bad, "L1", "LCMS_L1_All_Distress.csv"), ch, lo, la)

        real_correct = correct_project

        def boom(pid, *a, **kw):
            if pid == "BAD_PROJ":
                raise RuntimeError("simulated corruption")
            return real_correct(pid, *a, **kw)

        buf = io.StringIO()
        with mock.patch(__name__ + ".correct_project", side_effect=boom):
            with self.assertRaises(SystemExit) as cm, contextlib.redirect_stdout(buf):
                main(["--base-dir", base, "--out-dir", "processed"])
        out = buf.getvalue()
        self.assertIn("Successfully processed GOOD_PROJ", out)
        self.assertIn("simulated corruption", out)
        self.assertIn("1 processed, 0 skipped, 1 errored", out)
        self.assertEqual(cm.exception.code, 1)
        # SILVER: batch mode writes <out-dir>/<project>, i.e. <base>/processed/GOOD_PROJ
        self.assertTrue(os.path.exists(os.path.join(base, "processed", "GOOD_PROJ", "corrected_lanes.geojson")))

    def test_strict_mode_reraises(self):
        base = self.tmp_path
        bad = os.path.join(base, "BAD_PROJ")
        ch, lo, la = _st_straight_lane(n=10)
        _st_write_lane_csv(os.path.join(bad, "L1", "LCMS_L1_All_Distress.csv"), ch, lo, la)

        def boom(*a, **kw):
            raise RuntimeError("simulated corruption")

        with mock.patch(__name__ + ".correct_project", side_effect=boom):
            with self.assertRaises(RuntimeError), contextlib.redirect_stdout(io.StringIO()):
                main(["--base-dir", base, "--strict"])

    def test_unreadable_base_dir_subfolder_does_not_crash_scan(self):
        base = self.tmp_path
        os.makedirs(os.path.join(base, "GOOD"))
        os.makedirs(os.path.join(base, "LOCKED"))

        real_listdir = os.listdir

        def flaky_listdir(path):
            if os.path.basename(str(path)) == "LOCKED":
                raise PermissionError("no access")
            return real_listdir(path)

        with mock.patch("os.listdir", side_effect=flaky_listdir):
            projects = discover_projects(base)
        self.assertTrue(all(p[0] != "LOCKED" for p in projects))


class TestStress(_STTempDirCase):
    """Large-input scenarios: dense long corridors, heavy chainage duplication,
    and a multi-project batch run."""

    def test_large_dense_corridor_completes(self):
        proj = os.path.join(self.tmp_path, "PROJ_BIG")
        n = 20000   # ~130km at 6.6m spacing
        ch, lo, la = _st_straight_lane(n=n)
        _st_write_lane_csv(os.path.join(proj, "L1", "LCMS_L1_All_Distress.csv"), ch, lo, la)
        ch2, lo2, la2 = _st_straight_lane(n=n, offset_lon=3.5e-5)
        _st_write_lane_csv(os.path.join(proj, "L2", "LCMS_L2_All_Distress.csv"), ch2, lo2, la2)
        lane_paths = discover_lane_paths(proj)
        r = correct_project("PROJ_BIG", lane_paths, W=3.5, T=0.5, gap=50.0,
                             min_part=30.0, min_valid=0.5, blend_m=30.0, win=7)
        self.assertIsNotNone(r)
        self.assertEqual(len(r["xy0"]["L1"]), n)

    def test_many_duplicate_chainages_no_crash(self):
        proj = os.path.join(self.tmp_path, "PROJ_DUPHEAVY")
        n = 500
        ch, lo, la = _st_straight_lane(n=n)
        ch = np.array(ch)
        ch[::2] = ch[1::2][: len(ch[::2])]   # force heavy duplication
        _st_write_lane_csv(os.path.join(proj, "L1", "LCMS_L1_All_Distress.csv"), ch.tolist(), lo, la)
        lane_paths = discover_lane_paths(proj)
        r = correct_project("PROJ_DUPHEAVY", lane_paths, W=3.5, T=0.5, gap=50.0,
                             min_part=30.0, min_valid=0.5, blend_m=30.0, win=7)
        self.assertIsNotNone(r)

    def test_batch_of_many_projects(self):
        base = self.tmp_path
        for i in range(15):
            ch, lo, la = _st_straight_lane(n=80, lon0=77.0 + i * 0.05)
            _st_write_lane_csv(os.path.join(base, "PROJ_%02d" % i, "L1", "LCMS_L1_All_Distress.csv"),
                                ch, lo, la)
        with self.assertRaises(SystemExit) as cm, contextlib.redirect_stdout(io.StringIO()):
            main(["--base-dir", base, "--out-dir", os.path.join(base, "processed")])
        self.assertEqual(cm.exception.code, 0)


def run_self_tests():
    """Discover and run every unittest.TestCase defined in this module.
    Returns a process exit code (0 = all passed) suitable for sys.exit()."""
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromModule(sys.modules[__name__])
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    return 0 if result.wasSuccessful() else 1


# ==============================================================================
# PROJECT PROCESSING
# ==============================================================================
def process_one_project(proj_id, proj_dir, out_d, args, audit_rows):
    """Runs the full pipeline for one project. Returns True on success, False on
    a handled failure (already logged). Does not raise unless args.strict."""
    log("  lanes found: %s" % (", ".join(sorted(discover_lane_paths(proj_dir))) or "(none)"))
    lane_paths = discover_lane_paths(proj_dir)
    if not lane_paths:
        log("  No valid CSV files found for %s, skipping." % proj_id)
        return False

    r = correct_project(proj_id, lane_paths, args.lane_width, args.tolerance,
                        args.gap, args.min_part_m, args.min_valid_frac,
                        args.blend_m, args.smooth_win, audit_rows=audit_rows)
    if not r:
        log("  ERROR: no usable lane geometry found for %s" % proj_id)
        return False

    os.makedirs(out_d, exist_ok=True)
    corr_feats, orig_feats = [], []
    for ln in sorted(r["corr"]):
        cf = _line_feature(proj_id, ln, r["chain"][ln], r["corr"][ln], r["inv"], args.gap,
                           dict(project=proj_id, lane=ln,
                                is_reference=bool(r["is_ref"].get(ln)),
                                stroke="#0000FF",  # Blue for corrected lanes
                                color="#0000FF"))
        of = _line_feature(proj_id, ln, r["chain"][ln], r["xy0"][ln], r["inv"], args.gap,
                           dict(project=proj_id, lane=ln,
                                stroke="#FF0000",  # Red for original lanes
                                color="#FF0000"))
        if cf:
            corr_feats.append(cf)
        if of:
            orig_feats.append(of)

    ok1 = _write_geojson(os.path.join(out_d, "corrected_lanes.geojson"), corr_feats)
    ok2 = _write_geojson(os.path.join(out_d, "corrected_lanes_orig.geojson"), orig_feats)
    if args.audit_log:
        proj_audit = [a for a in audit_rows if a["project"] == proj_id]
        _write_audit_log(os.path.join(out_d, "audit_log.csv"), proj_audit)
    return bool(ok1 and ok2)


# ==============================================================================
# COMMAND LINE ARGUMENTS
# ==============================================================================
def build_arg_parser():
    """
    Define the script's CLI flags. All processing-parameter flags
    default to the values set in the CONFIGURATION section above.
    """
    ap = argparse.ArgumentParser(description="Lane merge-correction (CSV in, GeoJSON out)")
    ap.add_argument("--indir", required=False,
                    help="folder containing LCMS_{LANE}_All_Distress.csv files (single-project mode)")
    ap.add_argument("--project-id", required=False, help="UPC / project id (for output props)")
    ap.add_argument("--base-dir", default="/home/softsensor/Desktop/NHAI@Shivam/3. AP/data/raw", help="Base directory to scan for project folders (batch mode)")
    ap.add_argument("--out-dir", default="/home/softsensor/Desktop/NHAI@Shivam/3. AP/data/processed", help="Master output directory for results")
    ap.add_argument("--lane-width", type=float, default=LANE_WIDTH)
    ap.add_argument("--tolerance", type=float, default=TOLERANCE)
    ap.add_argument("--gap", type=float, default=GAP_SPLIT_M)
    ap.add_argument("--min-part-m", type=float, default=MIN_PART_M)
    ap.add_argument("--min-valid-frac", type=float, default=MIN_VALID_FRAC)
    ap.add_argument("--blend-m", type=float, default=30.0)
    ap.add_argument("--smooth-win", type=int, default=21)
    ap.add_argument("--audit-log", action="store_true",
                    help="also write audit_log.csv (per-lane data-quality/correction summary)")
    ap.add_argument("--strict", action="store_true",
                    help="re-raise exceptions per-project instead of logging + skipping")
    ap.add_argument("--self-test", action="store_true",
                    help="run the embedded test-suite (normal/edge/stress/failure) and exit")
    return ap


def validate_args(ap, args):
    """Fail fast (ap.error -> SystemExit(2)) on CLI values that would otherwise
    cause silent no-op / wrong-output behaviour deep inside the correction math."""
    if bool(args.indir) != bool(args.project_id):
        ap.error("--indir and --project-id must be provided together (or neither, for batch mode)")
    if args.indir and not os.path.isdir(args.indir):
        ap.error("--indir %s is not a directory" % args.indir)
    if args.lane_width <= 0:
        ap.error("--lane-width must be > 0 (got %.3f)" % args.lane_width)
    if args.tolerance < 0:
        ap.error("--tolerance must be >= 0 (got %.3f)" % args.tolerance)
    if args.tolerance >= args.lane_width:
        ap.error("--tolerance (%.3f) must be < --lane-width (%.3f), else no chainage is ever "
                  "flagged as merged and the run will silently apply zero corrections"
                  % (args.tolerance, args.lane_width))
    if args.gap <= 0:
        ap.error("--gap must be > 0 (got %.3f)" % args.gap)
    if args.min_part_m < 0:
        ap.error("--min-part-m must be >= 0 (got %.3f)" % args.min_part_m)
    if not (0.0 <= args.min_valid_frac <= 1.0):
        ap.error("--min-valid-frac must be within [0, 1] (got %.3f)" % args.min_valid_frac)
    if args.blend_m < 0:
        ap.error("--blend-m must be >= 0 (got %.3f)" % args.blend_m)
    if args.smooth_win < 1:
        ap.error("--smooth-win must be >= 1 (got %d)" % args.smooth_win)


# ==============================================================================
# MAIN WORKFLOW
# ==============================================================================
def main(argv=None):
    """
    Entry point: parse arguments, then either run the self-test suite,
    or process one project (--indir/--project-id) or every project
    found under --base-dir (batch mode).

    Each project is processed independently -- an unhandled exception
    in one project is logged and skipped (not fatal) unless --strict
    is given, in which case it is re-raised immediately.

    Exits with status 1 if any project errored, else 0.
    """
    ap = build_arg_parser()
    args = ap.parse_args(argv)

    if args.self_test:
        sys.exit(run_self_tests())

    validate_args(ap, args)

    if args.indir and args.project_id:
        out_d = args.out_dir if os.path.isabs(args.out_dir) else os.path.join(args.indir, args.out_dir)
        projects_to_process = [(args.project_id, args.indir, out_d)]
    else:
        log("No --indir/--project-id provided, scanning '%s' for project folders..." % args.base_dir)
        found = discover_projects(args.base_dir)
        out_base = args.out_dir if os.path.isabs(args.out_dir) else os.path.join(args.base_dir, args.out_dir)
        projects_to_process = [
            (pid, d, os.path.join(out_base, pid))
            for pid, d in found
        ]
        if not projects_to_process:
            log("ERROR: No project folders found in %s." % args.base_dir)
            sys.exit(2)

    audit_rows = []
    n_ok = n_skipped = n_errored = 0
    for proj_id, proj_dir, out_d in projects_to_process:
        log("\n" + "=" * 60)
        log("Processing project: %s" % proj_id)
        try:
            ok = process_one_project(proj_id, proj_dir, out_d, args, audit_rows)
            if ok:
                n_ok += 1
                log("  Successfully processed %s" % proj_id)
            else:
                n_skipped += 1
        except Exception:
            n_errored += 1
            log("  ERROR: unhandled exception while processing %s:" % proj_id)
            log("  " + traceback.format_exc().replace("\n", "\n  "))
            if args.strict:
                raise
            continue

    log("\n" + "=" * 60)
    log("Batch summary: %d processed, %d skipped, %d errored (of %d total)"
        % (n_ok, n_skipped, n_errored, len(projects_to_process)))
    sys.exit(1 if n_errored else 0)


# ==============================================================================
# ENTRY POINT
# ==============================================================================
if __name__ == "__main__":
    main()

