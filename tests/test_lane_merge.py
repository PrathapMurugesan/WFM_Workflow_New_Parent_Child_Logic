"""silver/common/lane_merge.py on synthetic roads with known lane positions (metres -> lat/long near 18 N 83 E)."""
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "silver"))

from common import lane_merge as lm  # noqa: E402

LAT0, LON0, R = 18.2, 83.2, 6371008.8
W = 3.5


def centerline(length=5000, step=10):
    """straight 1 km, curve (radius 1500 m) 2 km, straight to the end: (chainage, xy, left normal)"""
    ch = np.arange(0, length + step, step, dtype=float)
    xy, n, heading, pos = [], [], 0.6, np.array([0.0, 0.0])
    for c in ch:
        xy.append(pos.copy())
        n.append([-np.sin(heading), np.cos(heading)])
        if 1000 <= c < 3000:
            heading += step / 1500
        pos = pos + step * np.array([np.cos(heading), np.sin(heading)])
    return ch, np.array(xy), np.array(n)


def to_ll(xy):
    k = np.cos(np.radians(LAT0))
    return LAT0 + np.degrees(xy[:, 1] / R), LON0 + np.degrees(xy[:, 0] / (R * k))


def road(lanes=("L1", "L2", "R1", "R2"), noise=0.0, seed=1, length=5000):
    """one row per lane point; true lane position = centre + side * (k - 0.5) * W along the left normal"""
    ch, c, n = centerline(length)
    rng = np.random.default_rng(seed)
    rows, truth = [], {}
    for ln in lanes:
        side, k = (1 if ln[0] == "L" else -1), int(ln[1:])
        xy = c + side * (k - 0.5) * W * n[:len(c)]
        truth[ln] = xy.copy()
        noisy = xy + rng.normal(0, noise, xy.shape) if noise else xy
        la, lo = to_ll(noisy)
        rows.append(pd.DataFrame({"lane": ln, "chainage": ch, "lat": la, "lon": lo, "_x": xy[:, 0], "_y": xy[:, 1]}))
    return pd.concat(rows, ignore_index=True), (ch, c, n)


def move(df, lane, lo, hi, geo, to_offset):
    """put lane points with lo <= chainage <= hi at to_offset (m, signed, left normal) from the centre line"""
    ch, c, n = geo
    m = (df["lane"] == lane) & df["chainage"].between(lo, hi)
    i = (df.loc[m, "chainage"].values / 10).astype(int)
    la, lo_ = to_ll(c[i] + to_offset * n[i])
    df.loc[m, "lat"], df.loc[m, "lon"] = la, lo_
    return m


def err_m(out, mask):
    """distance (m) of the corrected points to their true position"""
    k = np.cos(np.radians(LAT0))
    x = np.radians(out.loc[mask, "lon_corrected"] - LON0) * R * k
    y = np.radians(out.loc[mask, "lat_corrected"] - LAT0) * R
    return np.hypot(x - out.loc[mask, "_x"], y - out.loc[mask, "_y"])


def audit_of(a, lane):
    return a[a["lane"] == lane].iloc[0]


def test_clean_road_nothing_changes():
    df, _ = road(noise=0.0)
    out, a = lm.correct_points(df)
    assert not out["merged"].any()
    assert (out["action"].isin(["", "reference"])).all()
    assert set(a.loc[a["status"] != "reference", "status"]) == {"ok"}


def test_gps_jitter_is_not_corrected():
    df, _ = road(noise=0.15)
    out, a = lm.correct_points(df)
    assert not out["merged"].any()
    assert (out["shift_m"] == 0).all()


def test_merged_section_on_curve_is_corrected():
    df, geo = road(noise=0.05)
    m = move(df, "L2", 1500, 1800, geo, 1.75 * 1 + 0.5)      # L2 drifted to 0.5 m from L1
    out, a = lm.correct_points(df)
    r = audit_of(a, "L2")
    assert r["merged_points"] == m.sum() and r["runs"] == 1 and r["corrected_points"] == m.sum()
    assert r["status"] == "corrected" and 2.8 < r["max_shift_m"] < 3.5
    assert err_m(out, m).max() < 0.35                         # back at its own lane (noise + smoothing)
    far = (df["lane"] == "L2") & ~df["chainage"].between(1500 - 100, 1800 + 100)
    assert (out.loc[far, "shift_m"] == 0).all()               # nothing outside run + blend window moved
    assert (out.loc[df["lane"] == "L1", "shift_m"] == 0).all()  # reference never moved
    near = (df["lane"] == "L2") & df["chainage"].between(1440, 1490)
    assert set(out.loc[near, "action"]) <= {"blended", ""}


def test_right_side_without_r1_uses_r2_as_reference():
    df, geo = road(lanes=("L1", "R2", "R3"))
    m = move(df, "R3", 3500, 3700, geo, -(1.5 * W) - 0.4)    # R3 on top of R2
    out, a = lm.correct_points(df)
    assert audit_of(a, "R2")["status"] == "reference"
    r = audit_of(a, "R3")
    assert r["reference"] == "R2" and r["corrected_points"] == m.sum()
    assert err_m(out, m).max() < 0.3


def test_outer_lane_merged_into_reference_keeps_its_own_offset():
    df, geo = road(lanes=("L1", "L2", "L3"))
    m = move(df, "L3", 600, 800, geo, 0.5 * W + 1.0)          # L3 (7 m out) drifted to 1 m from L1
    out, a = lm.correct_points(df)
    r = audit_of(a, "L3")
    assert r["corrected_points"] == m.sum() and abs(r["offset_m"] - 2 * W) < 0.1
    assert err_m(out, m).max() < 0.3


def test_gap_over_1km_splits_and_does_not_crash():
    df, geo = road()
    df = df[~df["chainage"].between(2000, 3300)].reset_index(drop=True)
    m = move(df, "L2", 3800, 3900, geo, 0.5 * W + 0.3)
    out, a = lm.correct_points(df)
    assert audit_of(a, "L2")["parts"] == 2 and audit_of(a, "L1")["parts"] == 2
    assert audit_of(a, "L2")["corrected_points"] == m.sum()


def test_duplicate_chainages_are_counted_and_ignored():
    df, _ = road()
    dup = df[df["lane"] == "L2"].head(60)
    df = pd.concat([df, dup], ignore_index=True)
    out, a = lm.correct_points(df)
    assert audit_of(a, "L2")["duplicates"] == 60
    assert (out["action"] == "duplicate").sum() == 60
    assert audit_of(a, "L2")["status"] == "ok"


def test_outer_lane_tapering_into_neighbour_at_road_end_is_kept():
    df, geo = road(lanes=("L1", "L2", "R1"))
    ch, c, n = geo
    m = (df["lane"] == "L2") & (df["chainage"] >= 4700)
    i = (df.loc[m, "chainage"].values / 10).astype(int)
    off = np.interp(df.loc[m, "chainage"], [4700, 5000], [1.5 * W, 0.5 * W + 0.2])  # 5.25 m -> 0.2 m off L1
    la, lo = to_ll(c[i] + np.asarray(off)[:, None] * n[i])
    df.loc[m, "lat"], df.loc[m, "lon"] = la, lo
    out, a = lm.correct_points(df)
    r = audit_of(a, "L2")
    assert r["merged_points"] > 0 and r["corrected_points"] == 0 and r["end_taper_points"] == r["merged_points"]
    assert (out.loc[df["lane"] == "L2", "shift_m"] == 0).all()


def test_one_lane_per_side_only_references():
    df, _ = road(lanes=("L1", "R1"))
    out, a = lm.correct_points(df)
    assert list(a["status"]) == ["reference", "reference"]


def test_missing_positions_are_left_alone():
    df, _ = road()
    df.loc[df.index[:20], ["lat", "lon"]] = np.nan
    out, a = lm.correct_points(df)
    assert (out.loc[df.index[:20], "action"] == "no_position").all()


def test_lane_without_any_position_is_excluded_not_crash():
    df, _ = road(lanes=("L1", "L2", "L3", "R1"))
    df.loc[df["lane"] == "L3", ["lat", "lon"]] = np.nan
    out, a = lm.correct_points(df)
    assert audit_of(a, "L3")["status"] == "excluded: no points"
    df.loc[df["lane"] == "L1", ["lat", "lon"]] = np.nan          # reference without positions
    out, a = lm.correct_points(df)
    assert audit_of(a, "L2")["status"] == "excluded: no reference points"


def test_lane_with_broken_gps_is_excluded():
    df, _ = road(lanes=("L1", "L2", "L3"))
    m = df["lane"] == "L2"
    df.loc[m, "lat"] = df.loc[m, "lon"]                         # real case: L2 latitude column holds longitude
    out, a = lm.correct_points(df)
    assert audit_of(a, "L2")["status"].startswith("excluded: lane GPS far from L1")
    assert (out.loc[m, "shift_m"] == 0).all()
    assert audit_of(a, "L3")["status"] == "ok"


def test_merge_with_lane_chainage_out_of_step_moves_only_across_the_road():
    df, geo = road(lanes=("L1", "L2"))
    m = move(df, "L2", 2500, 2700, geo, 0.5 * W + 0.3)
    df.loc[df["lane"] == "L2", "chainage"] += 40               # L2 chainage 40 m out of step with L1
    out, a = lm.correct_points(df)
    r = audit_of(a, "L2")
    assert r["corrected_points"] == m.sum() and r["max_shift_m"] < 3.6   # ~3.2 m across, no 40 m slide
    assert err_m(out, m).max() < 0.35


def test_correct_d4_moves_start_and_end_of_merged_rows():
    pts, geo = road(lanes=("L1", "L2"))
    move(pts, "L2", 2000, 2310, geo, 0.5 * W + 0.4)
    rows = []
    for ln, g in pts.groupby("lane"):
        g = g.sort_values("chainage")
        rows.append(pd.DataFrame({"lane": ln, "start_chainage": g["chainage"].values[:-1],
                                  "end_chainage": g["chainage"].values[1:],
                                  "start_lat": g["lat"].values[:-1], "start_long": g["lon"].values[:-1],
                                  "end_lat": g["lat"].values[1:], "end_long": g["lon"].values[1:]}))
    d4 = pd.concat(rows, ignore_index=True)
    out, audit, _ = lm.correct_d4(d4)
    hit = (d4["lane"] == "L2") & d4["start_chainage"].between(2000, 2300)
    assert (out.loc[hit, "start_lat"] != d4.loc[hit, "start_lat"]).all()
    assert (out.loc[hit, "end_lat"] != d4.loc[hit, "end_lat"]).all()
    assert (out.loc[d4["lane"] == "L1", ["start_lat", "end_lat"]].values == d4.loc[d4["lane"] == "L1", ["start_lat", "end_lat"]].values).all()
    assert set(audit["points_of"]) == {"start", "end"}


@pytest.mark.parametrize("bad", [0, -5])
def test_invalid_gap_is_rejected_by_cli(bad):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "silver"))
    import lane_merge_check as cli
    with pytest.raises(SystemExit):
        cli.parse_args(["--csv-dir", ".", "--out", "x", "--gap", str(bad)])
