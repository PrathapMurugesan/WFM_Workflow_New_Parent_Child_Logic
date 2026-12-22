"""
master_pothole
  Source: ONLY the D4 NHAI One pothole sheet → one row per pothole (chainage = FROM_CH_KM × 1000 + FROM_CH_M).
  No defect-report fallback. threshold_value NULL (no pothole threshold in D2).
  rating_ca / rating_irc: D4 defect report 'Visual Condition - Pothole (CA)' / '(IRC)', same lane + 10 m segment.
  No CA/IRC twin. parent_* = its 1 km block (DLM notebook).
  max_depth_mm / avg_depth_mm = NHAI One 'Max Depth (in mm)' / 'Average Depth (in mm)'.
  breach_flag = is_defect = 1 when area_sqm >= 0.1 AND max_depth_mm >= 100 (config.POTHOLE_MIN_AREA_SQM /
  POTHOLE_MIN_DEPTH_MM), else 0; the condition is written in 'measures' too.
  road_condition = Bad / Good from breach_flag only (set in finalize).
  affected_length(_ca/_irc) and total_length = the pothole area as read (not tied to breach_flag).
Run alone:  python tables/master_pothole.py [--no-excel]
"""
import os
import sys
import json

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
import pandas as pd


import config
from common.utils import standardize_nh, join_image_names
from common.defects import pothole_rows
from common.segments import common_cols, parent_cols
from common.output import run_table, standalone

TABLE = 'master_pothole'
LEVEL = 'child_10m'
POTHOLE_CONDITION = f"area_sqm >= {config.POTHOLE_MIN_AREA_SQM:g} and max_depth_mm >= {config.POTHOLE_MIN_DEPTH_MM:g}"


def pothole_is_defect(area, max_depth):
    """1 / 0 per pothole: area (sq m) >= POTHOLE_MIN_AREA_SQM AND max depth (mm) >= POTHOLE_MIN_DEPTH_MM.
       A blank area or depth -> 0. Used for both breach_flag and is_defect."""
    a = pd.to_numeric(pd.Series(area), errors='coerce')
    d = pd.to_numeric(pd.Series(max_depth), errors='coerce')
    return ((a >= config.POTHOLE_MIN_AREA_SQM) & (d >= config.POTHOLE_MIN_DEPTH_MM)).fillna(False).astype(int).values


def build(prj):
    p = pothole_rows(prj)
    if p.empty:
        print("  pothole: no D4 NHAI One pothole sheet / rows → master_pothole empty")
        return pd.DataFrame()
    print(f"  pothole source: {p['source'].iloc[0]}")
    seq = np.arange(1, len(p) + 1)
    start, end, lane, area = p['start'], p['end'], p['lane'], p['area']
    ctx = prj.road.lookup(start.values, lane.values)
    std_def = prj.tracker_ctx['defect_standards']['pothole']['standard']
    raw_start = prj.tracker_ctx['survey_start_date']
    fallback_ts = pd.Timestamp(raw_start) if raw_start else None
    a0 = area.fillna(0.0)
    md, ad = p['max_depth'], p['avg_depth']
    # breach_flag = is_defect: area >= 0.1 sq m AND max depth >= 100 mm (a blank value never breaches)
    condition = POTHOLE_CONDITION
    bf = pothole_is_defect(area, md)

    o = pd.DataFrame({'id': [f"{prj.id_prefix}_{TABLE}_{q:06d}" for q in seq]})
    o['defect_id'] = [f"D/{prj.survey_date_str}/N/{prj.upc}/{int(s)}/Pothole/{q:04d}" for s, q in zip(start, seq)]
    o['display_defect_id'] = o['defect_id']
    o['source_defect_id'] = o['record_id'] = [f"pothole_{q:06d}" for q in seq]
    parent_cols(o, prj, lane, start, LEVEL)
    o['nh_number'] = ctx['nh_number'].map(standardize_nh).values
    o['defect_type'] = 'Pothole'
    o['type_of_defect'] = p['type'].values
    o['defect_type_filter'] = 'Pothole'
    o['category'] = 'POINT'
    o['severity'] = p['severity'].values
    o['lane'] = lane.values
    o['breach_flag'] = bf
    o['is_defect'] = bf
    o['metric_name'] = 'area_sq_m'
    o['metric_value'] = area.values
    o['area_sqm'] = area.values
    o['max_depth_mm'] = md.values
    o['avg_depth_mm'] = ad.values
    o['threshold_name'] = prj.threshold_name_for('pothole')
    o['threshold_value'] = None              # no pothole threshold in D2 (breach: area + depth, see measures)
    o['total_children'] = 1
    o['segment_count'] = 1
    o['length_m'] = np.maximum(end - start, 0).values
    o['start_chainage'] = start.values
    o['end_chainage'] = end.values
    o['defect_chainage'] = start.values
    for k in ['start', 'defect']:
        o[f'{k}_lat'] = p['lat'].values
        o[f'{k}_long'] = p['lon'].values
    o['end_lat'] = p['end_lat'].values
    o['end_long'] = p['end_lon'].values
    sdt = p['datetime']
    o['datetime'] = sdt.where(sdt.notna(), fallback_ts).values
    o['observed_at'] = o['datetime']
    # all distinct images of the potholes on the same lane + chainage (metre), comma separated
    key = pd.Series(list(zip(p['lane'], p['start'].astype('int64'))))
    imgs = pd.Series(p['image'].values, dtype=object)
    joined = {}
    for k, im in zip(key, imgs):
        if im is not None and im == im:
            lst = joined.setdefault(k, [])
            if im not in lst:
                lst.append(im)
    o['image_name'] = [join_image_names(joined.get(k)) for k in key]
    o['image_urls'] = [list(joined[k]) if k in joined else None for k in key]
    o['nsv'] = [json.dumps({"area_sqm": a, "max_depth_mm": m, "avg_depth_mm": v})
                for a, m, v in zip(area.where(area.notna(), None), md.where(md.notna(), None),
                                   ad.where(ad.notna(), None))]
    o['side'] = p['side'].values
    o['direction'] = ctx['direction'].values
    o['reporting_interval_m'] = prj.reporting_interval('pothole')
    o['rating_ca'] = None                    # filled in finalize from D4 'Visual Condition - Pothole (CA)'
    o['rating_irc'] = None                   # filled in finalize from D4 'Visual Condition - Pothole (IRC)'
    o['measures'] = [json.dumps({"area_sqm": a, "max_depth_mm": m, "avg_depth_mm": v, "condition": condition,
                                 "is_defect": int(b)})
                     for a, m, v, b in zip(area.where(area.notna(), None), md.where(md.notna(), None),
                                           ad.where(ad.notna(), None), bf)]
    for k in ['affected_length', 'total_length', 'affected_length_ca', 'affected_length_irc']:
        o[k] = a0.values                                   # pothole area as read, whatever breach_flag is
    common_cols(o, prj, TABLE, 'pothole', LEVEL, ctx)
    # the survey's dates, the same on every table of the survey (gold groups a survey by upc + phase + cycle +
    # detected_on). Never the pothole's own Datetime (D4 is not a survey date source).
    trk = prj.tracker_ctx
    o['survey_start_date'] = trk['survey_start_date']
    o['survey_end_date'] = trk['survey_end_date']
    o['detected_on'] = o['survey_end_date']
    return o


def run(prj, write=True):
    return run_table(TABLE, build, prj, write)


if __name__ == '__main__':
    standalone(run)
