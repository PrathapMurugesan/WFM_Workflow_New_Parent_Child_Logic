"""RIS 10m segment union for roughness and rutting only.
Final flag = any retained defect with parent AND CA breaches.
Total status = Closed only when every retained breached defect is Closed.
Cracking and Pothole are not part of intermediate_10m_data (Pothole is counted in ris_view only).
"""
import logging

import pandas as pd

from ris_kpi.ris_view.loaders import SURVEY, num

log = logging.getLogger(__name__)

KEYS = SURVEY + ["lane", "start_chainage", "end_chainage"]
DEFECTS = ["roughness", "rutting"]


def ca_only(child, irc_only_threshold, name):
    """One row per lane + 10m: the 'As per IRC' rows are dropped ('As per CA' / 'As per CA & IRC' kept)."""
    kept = child[child["threshold_name"] != irc_only_threshold]
    log.info("%s: %s of %s rows kept (threshold_name %s)", name, f"{len(kept):,}", f"{len(child):,}",
             kept["threshold_name"].value_counts(dropna=False).to_dict())
    return kept


def _by_key(df, cols):
    if df.empty:                       # 0 rows: agg would return a DataFrame, not a Series
        return pd.Series([], index=df.index, dtype="string")
    return df[cols].astype("string").fillna("").agg("|".join, axis=1)


def assign_ca_rows(child, lookup, by, name):
    """Each 10m row + the as_per_ca row it lies in (merge_asof: 10m end_chainage <= ca_end_chainage, nearest)."""
    left = child.assign(end_chainage=num(child["end_chainage"]), start_chainage=num(child["start_chainage"]),
                        _by=_by_key(child, by)).sort_values("end_chainage")
    right = lookup.assign(ca_end_chainage=num(lookup["ca_end_chainage"]), _by=_by_key(lookup, by))
    right = right.drop(columns=[c for c in by if c in right.columns]).sort_values("ca_end_chainage")
    out = pd.merge_asof(left, right, left_on="end_chainage", right_on="ca_end_chainage", by="_by",
                        direction="forward").drop(columns="_by")
    if len(out) != len(child):
        raise AssertionError(f"{name}: merge_asof changed the row count")
    missing = int(out["ca_id"].isna().sum())
    log.info("%s: %s 10m rows, %s without an as_per_ca row", name, f"{len(out):,}", f"{missing:,}")
    return out


def line_defect_10m(parent, ca, child, name):
    """Roughness / rutting 10m rows with ca_id, both breach flags and the parent status."""
    if child.empty:
        empty = child.copy()
        for col in ("start_chainage", "end_chainage"):
            empty[col] = num(empty[col])
        for col in ("ca_id", "breach_flag_as_per_ca", "breach_flag_as_per_parent", "status"):
            empty[col] = pd.Series(index=empty.index, dtype="object")
        return empty
    parent_cols = parent[SURVEY + ["parent_id", "breach_flag", "final_status"]].rename(
        columns={"breach_flag": "breach_flag_as_per_parent", "final_status": "status"})
    if parent_cols.duplicated(SURVEY + ["parent_id"]).any():
        raise ValueError(f"{name}: parent rows are not unique on survey + parent_id")
    merged = ca.merge(parent_cols, on=SURVEY + ["parent_id"], how="left", validate="many_to_one")
    log.info("%s: as_per_ca rows without a parent: %s", name, int(merged["breach_flag_as_per_parent"].isna().sum()))

    lookup = merged[SURVEY + ["parent_id", "lane", "end_chainage", "id", "breach_flag", "breach_flag_as_per_parent",
                              "status"]].rename(columns={"end_chainage": "ca_end_chainage", "id": "ca_id",
                                                         "breach_flag": "breach_flag_as_per_ca"})
    return assign_ca_rows(child, lookup, SURVEY + ["parent_id", "lane"], name)


def _prep(df, prefix, cols):
    out = df[KEYS + ["pavement_type"] + cols].rename(columns={
        "pavement_type": f"{prefix}_pavement_type",
        "parent_id": f"{prefix}_parent_id",
        "ca_id": f"{prefix}_ca_id",
        "breach_flag": f"{prefix}_breach_flag_10m",
        "breach_flag_as_per_ca": f"{prefix}_breach_flag_as_per_ca",
        "breach_flag_as_per_parent": f"{prefix}_breach_flag_as_per_parent",
        "status": f"{prefix}_status",
    })
    # Same plain key dtypes on both sides: an empty pyarrow-backed column (no roughness / rutting data in the
    # survey) cannot be factorised by pandas in the outer merge ("cannot construct ChunkedArray from empty vector").
    for col in SURVEY + ["lane", f"{prefix}_pavement_type"]:
        out[col] = out[col].astype(object)
    for col in ("start_chainage", "end_chainage"):
        out[col] = num(out[col]).astype("float64")
    dups = out.duplicated(KEYS)
    if dups.any():
        log.warning("%s: %s duplicate lane + chainage rows — first one kept", prefix, int(dups.sum()))
    return out.drop_duplicates(KEYS)


def build_intermediate_10m(rough, rut):
    """Roughness + rutting only (Cracking / Pothole are not part of intermediate_10m_data)."""
    line_cols = ["parent_id", "ca_id", "breach_flag", "breach_flag_as_per_ca", "breach_flag_as_per_parent", "status"]
    m = _prep(rough, "roughness", line_cols).merge(_prep(rut, "rutting", line_cols), on=KEYS, how="outer")
    m.insert(len(KEYS), "pavement_type", m["roughness_pavement_type"].fillna(m["rutting_pavement_type"]))
    m = m.drop(columns=[f"{d}_pavement_type" for d in DEFECTS])

    flag = lambda col: num(m[col]).fillna(0)
    for suffix in ["breach_flag_10m", "breach_flag_as_per_ca", "breach_flag_as_per_parent"]:
        cols = [c for c in m.columns if c.endswith(suffix)]
        m[f"any_{suffix}"] = pd.concat([flag(c) for c in cols], axis=1).max(axis=1).astype(int)

    for d in ("roughness", "rutting"):
        m[f"{d}_final_flag"] = ((flag(f"{d}_breach_flag_as_per_parent") == 1)
                                & (flag(f"{d}_breach_flag_as_per_ca") == 1)).astype(int)
    m["final_flag"] = m[[f"{d}_final_flag" for d in DEFECTS]].max(axis=1)

    # Total status: Closed only when every flagged defect of the row is Closed
    all_closed = pd.Series(True, index=m.index)
    for d in DEFECTS:
        all_closed &= (m[f"{d}_final_flag"] == 0) | (m[f"{d}_status"].fillna("Open") == "Closed")
    m["total_status"] = all_closed.map({True: "Closed", False: "Open"}).where(m["final_flag"] == 1)

    m["length_m"] = (m["end_chainage"] - m["start_chainage"]).round(3)
    m = m.sort_values(SURVEY + ["lane", "start_chainage"]).reset_index(drop=True)
    for col in [f"{d}_final_flag" for d in DEFECTS] + ["final_flag"]:
        log.info("intermediate_10m_data: %-20s %10.2f km", col, m.loc[m[col] == 1, "length_m"].sum() / 1000)
    log.info("intermediate_10m_data — %s rows x %s cols", f"{len(m):,}", m.shape[1])
    return m
