"""master_pothole push filter: keep a pothole only when area_sqm > config.POTHOLE_MIN_AREA_SQM AND
max_depth_mm (in the nsv JSON) > config.POTHOLE_MIN_DEPTH_MM. Blank / unreadable area or depth -> dropped."""

import json

import pandas as pd

from dhms_push import config


def _depth(v):
    if isinstance(v, dict):
        d = v
    else:
        try:
            d = json.loads(v) if isinstance(v, str) and v.strip() else {}
        except ValueError:
            d = {}
    return d.get("max_depth_mm") if isinstance(d, dict) else None


def filter_potholes(df):
    if df is None or not len(df):
        return df, None
    if "area_sqm" not in df or "nsv" not in df:
        return df, "Potholes filter NOT applied: no area_sqm / nsv column in the silver master_pothole"
    area = pd.to_numeric(df["area_sqm"], errors="coerce")
    depth = pd.to_numeric(df["nsv"].map(_depth), errors="coerce")
    keep = (area > config.POTHOLE_MIN_AREA_SQM) & (depth > config.POTHOLE_MIN_DEPTH_MM)
    out = df[keep.fillna(False).values].reset_index(drop=True)
    return out, (f"Potholes {len(out):,} of {len(df):,} kept (area_sqm > {config.POTHOLE_MIN_AREA_SQM} AND "
                 f"max_depth_mm > {config.POTHOLE_MIN_DEPTH_MM}; --all-potholes pushes every row)")
