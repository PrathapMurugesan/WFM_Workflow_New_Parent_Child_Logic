"""silver lane merge-correction: the data team's code (common/lane_correction.py) + the D4 adapter (common/lane_fix.py)."""
import contextlib
import glob
import io
import json
import os
import sys
import unittest
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "silver"))

from common import lane_correction as lc  # noqa: E402
from common import lane_fix  # noqa: E402

TEAM = Path(os.environ.get("LANE_CORRECTION_SHARE", r"C:\Users\Softsensor\Downloads\Correction\3. Lane correction - Share"))
LOCAL_D4 = os.environ.get("LANE_CORRECTION_D4", "")


def test_data_team_self_tests_pass():
    suite = unittest.TestLoader().loadTestsFromModule(lc)
    with contextlib.redirect_stdout(io.StringIO()):
        res = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)
    assert res.testsRun == 26 and res.wasSuccessful(), (res.failures, res.errors)


@pytest.mark.skipif(not (TEAM / "data" / "raw" / "N-04018-05004-AP").is_dir(), reason="data team share not here")
def test_copy_reproduces_the_data_team_output_exactly(tmp_path):
    proj = TEAM / "data" / "raw" / "N-04018-05004-AP"
    with contextlib.redirect_stdout(io.StringIO()), pytest.raises(SystemExit) as e:
        lc.main(["--indir", str(proj), "--project-id", "N-04018-05004-AP", "--out-dir", str(tmp_path)])
    assert e.value.code == 0
    mine = {f["properties"]["lane"]: f["geometry"] for f in json.load(open(tmp_path / "corrected_lanes.geojson"))["features"]}
    theirs = {f["properties"]["lane"]: f["geometry"]
              for f in json.load(open(TEAM / "data" / "processed" / "N-04018-05004-AP" / "corrected_lanes.geojson"))["features"]}
    assert set(mine) == set(theirs)
    for ln in theirs:
        a, b = np.array(theirs[ln]["coordinates"], dtype=object), np.array(mine[ln]["coordinates"], dtype=object)
        a = np.array([p for part in (a if theirs[ln]["type"] == "MultiLineString" else [a]) for p in part], float)
        b = np.array([p for part in (b if mine[ln]["type"] == "MultiLineString" else [b]) for p in part], float)
        assert a.shape == b.shape and np.abs(a - b).max() <= 1.01e-6, ln      # 6-decimal rounding


# ----------------------------------------------------------------------------- synthetic D4
LAT0, LON0, R = 18.2, 83.2, 6371008.8
W = 3.5


def _ll(x, y):
    k = np.cos(np.radians(LAT0))
    return LAT0 + np.degrees(y / R), LON0 + np.degrees(x / (R * k))


def d4_road(lanes=("L1", "L2", "L3", "R1", "R2"), length=4000, merge=None):
    """D4-like rows every 10 m on a road heading north-east; merge = (lane, from, to, offset_m from the centre)"""
    ch = np.arange(0, length + 10, 10.0)
    t = np.array([np.cos(0.7), np.sin(0.7)])
    n = np.array([-t[1], t[0]])
    rows = []
    for ln in lanes:
        side, k = (1 if ln[0] == "L" else -1), int(ln[1:])
        off = np.full(len(ch), side * (k - 0.5) * W)
        if merge and merge[0] == ln:
            m = (ch >= merge[1]) & (ch <= merge[2])
            off[m] = merge[3]
        xy = ch[:, None] * t + off[:, None] * n
        la, lo = _ll(xy[:, 0], xy[:, 1])
        rows.append(pd.DataFrame({"lane": ln, "start_chainage": ch[:-1], "end_chainage": ch[1:],
                                  "start_lat": la[:-1], "start_long": lo[:-1], "end_lat": la[1:], "end_long": lo[1:],
                                  "iri": 2.0, "nh_number": "NH-16"}))
    return pd.concat(rows, ignore_index=True)


def lateral(df, lane):
    """signed offset (m) of the lane's start points from the road centre line"""
    g = df[df["lane"] == lane]
    k = np.cos(np.radians(LAT0))
    x = np.radians(g["start_long"] - LON0) * R * k
    y = np.radians(g["start_lat"] - LAT0) * R
    n = np.array([-np.sin(0.7), np.cos(0.7)])
    return pd.Series(x * n[0] + y * n[1], index=g.index), g["start_chainage"]


def test_clean_road_no_row_moves():
    d4 = d4_road()
    out, audit = lane_fix.correct_d4_long(d4, "T")
    pd.testing.assert_frame_equal(out, d4)
    assert set(audit.loc[audit["lane"].isin(["L1", "R1"]), "status"]) == {"reference"}
    assert (audit["rows_moved"] == 0).all()


def test_merged_lane_goes_back_to_its_offset_and_nothing_else_changes():
    d4 = d4_road(merge=("L2", 1500, 1900, 0.5 * W + 0.6))       # L2 at 0.6 m from L1
    out, audit = lane_fix.correct_d4_long(d4, "T")
    off, ch = lateral(out, "L2")
    m = ch.between(1500, 1900)
    assert np.abs(off[m] - 1.5 * W).max() < 0.15                # back at 3.5 m from L1 (5.25 m from centre)
    r = audit[audit["lane"] == "L2"].iloc[0]
    assert r["merged_km"] > 0.3 and r["rows_moved"] >= m.sum() and 2.5 < r["max_row_shift_m"] < 3.2
    # reference + far rows untouched, end points moved with the start points, other columns untouched
    pd.testing.assert_frame_equal(out[out["lane"] == "L1"], d4[d4["lane"] == "L1"])
    far = (out["lane"] == "L2") & ~out["start_chainage"].between(1400, 2000)
    pd.testing.assert_frame_equal(out[far], d4[far])
    inner = (out["lane"] == "L2") & out["start_chainage"].between(1550, 1850)
    assert (out.loc[inner, "end_lat"] != d4.loc[inner, "end_lat"]).all()
    assert out.index.equals(d4.index)
    pd.testing.assert_frame_equal(out.drop(columns=["start_lat", "start_long", "end_lat", "end_long"]),
                                  d4.drop(columns=["start_lat", "start_long", "end_lat", "end_long"]))


def test_inner_merge_cascades_to_outer_lane():
    d4 = d4_road(merge=("L2", 2000, 2400, 0.5 * W + 0.4))
    out, audit = lane_fix.correct_d4_long(d4, "T")
    r3 = audit[audit["lane"] == "L3"].iloc[0]
    assert r3["merged_km"] > 0                                   # L2 merged -> L3 checked as merged too (their rule)


def test_lane_without_gps_and_unknown_lane_are_left_alone():
    d4 = d4_road(lanes=("L1", "L2", "R1"))
    d4.loc[d4["lane"] == "R1", ["start_lat", "start_long", "end_lat", "end_long"]] = np.nan
    extra = d4[d4["lane"] == "L2"].assign(lane="X9")
    d4 = pd.concat([d4, extra], ignore_index=True)
    out, audit = lane_fix.correct_d4_long(d4, "T")
    assert audit.loc[audit["lane"] == "R1", "status"].iloc[0] == "excluded"
    pd.testing.assert_frame_equal(out[d4["lane"].isin(["R1", "X9"])], d4[d4["lane"].isin(["R1", "X9"])])


def test_empty_and_missing_columns():
    out, audit = lane_fix.correct_d4_long(pd.DataFrame(), "T")
    assert out.empty and audit.empty


# ----------------------------------------------------------------------------- real D4 against the team's 1 m result
def _real_d4():
    if LOCAL_D4 and os.path.isfile(LOCAL_D4):
        return LOCAL_D4
    hits = sorted(glob.glob(r"C:\Users\Softsensor\Downloads\37ce3d8c*\bronze\nsv\zone=D\phase=2\cycle=1\*\d4\run=*\d4_defect_report_data_sheet.parquet"))
    return hits[-1] if hits else None


@pytest.mark.skipif(not _real_d4() or not (TEAM / "data" / "processed" / "N-04018-05004-AP").is_dir(),
                    reason="local D4 of N/04018/05004/AP or the team share not here")
def test_real_d4_moves_towards_the_team_corrected_lanes():
    from pyproj import Transformer
    from shapely import STRtree, points
    from shapely.geometry import LineString
    from common.project import d4_to_long
    d4 = d4_to_long(pd.read_parquet(_real_d4()))
    out, audit = lane_fix.correct_d4_long(d4, "N_04018_05004_AP_P2C1")
    T = Transformer.from_crs(4326, 32644, always_xy=True)
    team = {f["properties"]["lane"]: f["geometry"] for f in
            json.load(open(TEAM / "data" / "processed" / "N-04018-05004-AP" / "corrected_lanes.geojson"))["features"]}
    for ln in ("L2", "L3", "R3"):
        g = team[ln]
        parts = g["coordinates"] if g["type"] == "MultiLineString" else [g["coordinates"]]
        segs = []
        for pp in parts:
            xy = np.column_stack(T.transform(*np.array(pp).T))
            segs += [LineString(xy[i:i + 2]) for i in range(len(xy) - 1)]
        tree = STRtree(segs)

        def p95(df):
            g2 = df[df["lane"] == ln].dropna(subset=["start_lat", "start_long"])
            x, y = T.transform(g2["start_long"].values, g2["start_lat"].values)
            _, d = tree.query_nearest(points(x, y), return_distance=True, all_matches=False)
            return np.percentile(d, 95)
        assert p95(out) < p95(d4), ln                              # closer to the team's corrected lane
    assert (audit.loc[audit["status"] == "reference", "rows_moved"] == 0).all()


# ----------------------------------------------------------------------------- patch tool (surveys built before it)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))


def test_patch_coordinate_pairs_and_chainage_priority():
    import patch_lane_correction_s3 as pt
    cols = ["lane", "start_chainage", "end_chainage", "chainage_start", "l2_start_chainage", "start_lat", "start_long",
            "end_lat", "end_long", "l2_start_lat", "l2_start_long", "defect_lat", "defect_long", "start_latitude",
            "start_longitude", "lat_only"]
    pairs = {la: (lo, ch) for la, lo, ch in pt.coord_pairs(cols)}
    assert pairs["start_lat"] == ("start_long", ["start_chainage", "chainage_start", "end_chainage"])
    assert pairs["end_lat"][1][0] == "end_chainage"
    assert pairs["l2_start_lat"][1][0] == "l2_start_chainage"
    assert pairs["start_latitude"][0] == "start_longitude" and "lat_only" not in pairs


def test_patch_repeated_position_is_told_apart_by_chainage_and_end_kind():
    import patch_lane_correction_s3 as pt
    d4 = pd.DataFrame({"lane": "L2", "start_chainage": [100.0, 107.0], "end_chainage": [110.0, 117.0],
                       "start_lat": [18.1, 18.2], "start_long": [83.1, 83.2],
                       "end_lat": [18.2, 18.3], "end_long": [83.2, 83.3]})     # end of row 1 = start of row 2
    fixed = d4.copy()
    fixed.loc[0, "end_lat"] = 18.2001                                         # the two copies corrected differently
    fixed.loc[1, "start_lat"] = 18.2002
    idx, moved = pt.point_index(d4, fixed)
    assert moved == 2
    assert pt.lookup(idx, 18.2, 83.2, [110.0], "end") == (18.2001, 83.2)
    assert pt.lookup(idx, 18.2, 83.2, [107.0], "start") == (18.2002, 83.2)
    assert pt.lookup(idx, 18.2, 83.2, [], None) == "AMBIGUOUS"
    assert pt.lookup(idx, 18.9, 83.9, [100.0], None) is None
    df = pd.DataFrame({"start_chainage": [107], "end_chainage": [110], "start_lat": [18.2], "start_long": [83.2],
                       "end_lat": [18.2], "end_long": [83.2], "other": ["x"]})
    edits, changed, worst, amb = pt.patch_frame(df, idx)
    assert edits["start_lat"] == ([0], [18.2002]) and edits["end_lat"] == ([0], [18.2001]) and amb == 0


def _local_bronze():
    hits = sorted(glob.glob(r"C:\Users\Softsensor\Downloads\37ce3d8c*\bronze\nsv"))
    return hits[0] if hits else None


@pytest.mark.skipif(not _local_bronze(), reason="local bronze of N/04018/05004/AP not here")
def test_patch_of_old_silver_equals_a_corrected_silver_run(tmp_path):
    """silver without the correction + patch tool == silver with the correction (every value), nothing else changes"""
    import re
    import shutil
    import subprocess
    silver = Path(__file__).resolve().parents[1] / "silver"
    proj = os.path.join(_local_bronze(), "zone=D", "phase=2", "cycle=1", "N-04018-05004-AP")
    for mode in ("0", "1"):
        subprocess.run([sys.executable, "main.py", "--project", proj, "--out", str(tmp_path / f"s{mode}"), "--no-excel"],
                       cwd=silver, env={**os.environ, "NSV_LANE_CORRECTION": mode, "PYTHONIOENCODING": "utf-8"},
                       capture_output=True)
    shutil.copytree(tmp_path / "s0", tmp_path / "patched")
    lst = tmp_path / "one.txt"
    lst.write_text("D\t2\t1\tN/04018/05004/AP\n")
    import patch_lane_correction_s3 as pt
    with contextlib.redirect_stdout(io.StringIO()):
        rep = pt.main(["--surveys", str(lst), "--silver-root", str(tmp_path / "patched"), "--bronze-root", _local_bronze(),
                       "--out", str(tmp_path / "rep"), "--apply"])
    assert rep["status"].tolist() == ["PATCHED"] and int(rep["ambiguous_values"].iloc[0]) == 0
    with contextlib.redirect_stdout(io.StringIO()):                # a second run never corrects twice
        again = pt.main(["--surveys", str(lst), "--silver-root", str(tmp_path / "patched"), "--bronze-root",
                         _local_bronze(), "--out", str(tmp_path / "rep2"), "--apply"])
    assert again["status"].tolist() == ["ALREADY_CORRECTED"]
    assert (tmp_path / "s1" / "Zone=D/Phase=2/Cycle=1/UPC=N_04018_05004_AP" / "lane_correction.json").is_file()
    sub = Path("Zone=D/Phase=2/Cycle=1/UPC=N_04018_05004_AP")
    coord = re.compile(r"(lat|long|latitude|longitude)$")
    for f in (tmp_path / "patched" / sub).rglob("*.parquet"):
        rel = f.relative_to(tmp_path / "patched" / sub)
        P, C, O = (pd.read_parquet(r / sub / rel) for r in (tmp_path / "patched", tmp_path / "s1", tmp_path / "s0"))
        cc = [c for c in P.columns if coord.search(c) and pd.api.types.is_numeric_dtype(P[c])]
        for c in P.columns:
            if c in cc:
                assert np.allclose(P[c].astype(float), C[c].astype(float), atol=1e-12, equal_nan=True), (rel, c)
            else:
                assert P[c].equals(O[c]), (rel, c)
