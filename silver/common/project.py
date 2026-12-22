"""
Everything about ONE project (UPC): where its files are, reading D1–D4, the tracker,
the D2 threshold JSON, thresholds, survey date and reporting interval.
Loaded once and shared by all tables.

Sections
  1. D4 defect report reader     (wide sheet, one column per lane → one row per lane per 10 m)
  2. Tracker reader              (NSV Activity Tracker row of this UPC)
  3. D2 threshold JSON reader    (bronze meta: Inputs (Thresholds) + data dictionary)
  4. Threshold resolution        (D2 json → D2 data dictionary → D2 limit column → defect_rules.json)
  5. Project class               (file discovery by name, then by content; cached data)
"""
import copy
import json
import os
import re
from datetime import datetime
from functools import cached_property

import numpy as np
import pandas as pd

import config
from common.utils import pick, num, parse_chainage, clean_text, norm_name, standardize_nh


# ═════════════════════════════════════════════════════════════════════════════
# 1. D4 defect report reader
# ═════════════════════════════════════════════════════════════════════════════
_LANE_AT_END = re.compile(r'(?:^|[^a-z0-9])([lr][1-8])\s*$')
_LANE_AT_START = re.compile(r'^([lr][1-8])(?:[^a-z0-9]|$)')

# Checked in order; first match wins (visual-condition rules come first)
METRIC_RULES = [
    ('vc_rough_ca',  lambda n: 'visual' in n and 'rough' in n and '(ca)' in n),
    ('vc_rough_irc', lambda n: 'visual' in n and 'rough' in n and '(irc)' in n),
    ('vc_rut_ca',    lambda n: 'visual' in n and 'rut' in n and '(ca)' in n),
    ('vc_rut_irc',   lambda n: 'visual' in n and 'rut' in n and '(irc)' in n),
    ('vc_pot_ca',    lambda n: 'visual' in n and 'pothole' in n and '(ca)' in n),
    ('vc_pot_irc',   lambda n: 'visual' in n and 'pothole' in n and '(irc)' in n),
    ('vc_crack_ca',  lambda n: 'visual' in n and 'crack' in n and '(ca)' in n),
    ('vc_crack_irc', lambda n: 'visual' in n and 'crack' in n and '(irc)' in n),
    ('vc_rav_ca',    lambda n: 'visual' in n and 'ravel' in n and '(ca)' in n),
    ('vc_rav_irc',   lambda n: 'visual' in n and 'ravel' in n and '(irc)' in n),
    # D4 bronze names (one column per lane, text values → numbers via num()):
    #   'Roughness BI @ 10 mtr | L1' … '| R4'  → bi   (used only when IRI is blank)
    #   'Roughness IRI @ 10 mtr | L1' … '| R4' → iri  (BI = 630 × IRI^1.12)
    ('bi',           lambda n: 'roughness bi' in n),
    ('iri',          lambda n: 'roughness iri' in n),
    ('rut',          lambda n: 'rut depth' in n),
    ('crack_pct',    lambda n: 'crack' in n and '%' in n),
    ('crack_sqm',    lambda n: 'crack' in n and 'sq' in n),
    ('rav_area',     lambda n: 'ravel' in n and 'visual' not in n),      # never a Visual Condition column
    ('patch_area',   lambda n: 'patch' in n and 'visual' not in n),
    ('pothole_area', lambda n: 'pothole' in n and 'area' in n),
]
TEXT_METRICS = {k for k, _ in METRIC_RULES if k.startswith('vc_')}
GEO_RULES = [('start_lat',  lambda n: 'start' in n and 'lat' in n),
             ('start_long', lambda n: 'start' in n and 'lon' in n),
             ('end_lat',    lambda n: 'end' in n and 'lat' in n),
             ('end_long',   lambda n: 'end' in n and 'lon' in n)]


def vc_label(s):
    """D4 Visual Condition text; a whole number 1–5 becomes its label (config.D4_VC_NUMBER_LABELS).
       Returns (labels, number of cells converted)."""
    t = clean_text(s)
    n = 0

    def one(v):
        nonlocal n
        if v is None:
            return None
        try:
            k = float(v)
        except (TypeError, ValueError):
            return v
        if np.isfinite(k) and k == int(k) and int(k) in config.D4_VC_NUMBER_LABELS:
            n += 1
            return config.D4_VC_NUMBER_LABELS[int(k)]
        return v
    return t.map(one), n


# D4 Data Sheet 'Flexible/Rigid (LHS / RHS)' -> the pavement names used everywhere (gold KEEP_PAVEMENT_TYPES).
# Field description of the NHAI One format: '1 for Flexible, 2 for Rigid'. Other text goes through
# road.PAVEMENT_STANDARD (Asphalt / CC spellings); anything else (UC, blank, ...) -> None.
D4_PAVEMENT_TYPES = {'flexible': 'Asphalt', 'rigid': 'Cement Concrete', '1': 'Asphalt', '2': 'Cement Concrete',
                     '1.0': 'Asphalt', '2.0': 'Cement Concrete'}


def map_d4_pavement(s):
    from common.road import PAVEMENT_STANDARD
    def one(v):
        if v is None or (isinstance(v, float) and np.isnan(v)):
            return None
        k = str(v).strip().lower()
        return D4_PAVEMENT_TYPES.get(k) or PAVEMENT_STANDARD.get(k)
    return pd.Series(s, dtype='object').map(one)


def d4_to_long(raw):
    cols = list(raw.columns)
    start_c = pick(cols, 'chainage', 'start')
    nh_c = pick(cols, 'nh', 'number')

    lane_cols = {}
    for c in cols:
        n = norm_name(c)
        m = _LANE_AT_START.match(n)
        if m:
            f = next((f for f, rule in GEO_RULES if rule(n)), None)
            if f:
                lane_cols.setdefault(m.group(1).upper(), {})[f] = c
            continue
        m = _LANE_AT_END.search(n)
        if m:
            f = next((f for f, rule in METRIC_RULES if rule(n)), None)
            if f:
                lane_cols.setdefault(m.group(1).upper(), {})[f] = c

    start = parse_chainage(raw[start_c])
    # end chainage = start + 10 on every row (decided rule; D4 'Chainage | End' is not used)
    end = start + 10
    frames = []
    n_vc_num = 0
    for lane, fmap in sorted(lane_cols.items()):
        values = [f for f in fmap if f not in dict(GEO_RULES)]
        if not any(raw[fmap[f]].notna().any() for f in values):
            continue
        filled = pd.concat([raw[fmap[f]].notna() for f in values], axis=1).any(axis=1)
        share = float(filled.mean()) if len(filled) else 0.0
        if share < config.MIN_LANE_FILL:          # a few stray cells, not a surveyed lane
            print(f"  WARNING: D4 lane {lane} skipped — only {int(filled.sum()):,} of {len(filled):,} rows have a value "
                  f"({share:.2%} < {config.MIN_LANE_FILL:.0%})")
            continue
        part = {'lane': lane, 'start_chainage': start, 'end_chainage': end,
                'nh_number': raw[nh_c] if nh_c else None}
        for f, _ in GEO_RULES:
            part[f] = num(raw[fmap[f]]) if f in fmap else np.nan
        for f, _ in METRIC_RULES:
            if f in fmap:
                if f in TEXT_METRICS:
                    part[f], k = vc_label(raw[fmap[f]])
                    n_vc_num += k
                else:
                    part[f] = num(raw[fmap[f]])
            else:
                part[f] = None if f in TEXT_METRICS else np.nan
        frames.append(pd.DataFrame(part))
    if not frames:
        # All defect measurements may legitimately be absent. A real D4
        # lane + chainage + GPS pair still identifies the surveyed segments.
        for lane, fmap in sorted(lane_cols.items()):
            if not all(f in fmap for f in ('start_lat', 'start_long')):
                continue
            valid = start.notna() & num(raw[fmap['start_lat']]).notna() & num(raw[fmap['start_long']]).notna()
            if not valid.any() or float(valid.mean()) < config.MIN_LANE_FILL:
                continue
            part = {'lane': lane, 'start_chainage': start, 'end_chainage': end,
                    'nh_number': raw[nh_c] if nh_c else None}
            for f, _ in GEO_RULES:
                part[f] = num(raw[fmap[f]]) if f in fmap else np.nan
            for f, _ in METRIC_RULES:
                part[f] = None if f in TEXT_METRICS else np.nan
            frames.append(pd.DataFrame(part).loc[valid])
        if frames:
            print("  D4 has valid surveyed GPS/chainage but no defect measurements")
        else:
            return pd.DataFrame()
    if n_vc_num:
        print(f"  D4 Visual Condition given as numbers on {n_vc_num:,} cells → labels "
              f"({', '.join(f'{k} = {v}' for k, v in sorted(config.D4_VC_NUMBER_LABELS.items(), reverse=True))})")
    long = pd.concat(frames, ignore_index=True).dropna(subset=['start_chainage'])
    return long.sort_values(['lane', 'start_chainage'], kind='mergesort').reset_index(drop=True)


# ═════════════════════════════════════════════════════════════════════════════
# 2. Tracker reader
# ═════════════════════════════════════════════════════════════════════════════
def _parse_std(val):
    s = str(val).strip().upper() if pd.notna(val) else ""
    return 'IRC' if 'IRC' in s else ('CA' if 'CA' in s else None)


# Tracker columns are found by their HEADER NAME (row 2 of the 'Zone <zone>' sheet), never by position.
TRACKER_COLS = {
    'upc': 'UPC code as per O&M master', 'upc_survey': 'UPC as per survey conducted',
    'phase': 'Phase', 'cycle': 'Cycle', 'state': 'State', 'piu': 'PIU', 'contractor': 'Contractor/ Concessionaire',
    'ae_ie': 'AE/ IE', 'total_length_km': 'Total Length (km)', 'number_of_lanes': 'Number of lanes',
    'lane_length_km': 'Lane Length (km)', 'survey_start': 'Actual Survey Start Date',
    'survey_end': 'Actual Survey End Date', 'pavement_type': 'Type of pavement', 'pci': 'PCI',
}
# defect → its tracker interval column; the standard (CA / IRC) is the 'Reporting as per CA/IRC' column just before
TRACKER_DEFECT_COLS = {'ravelling': 'Ravelling', 'rutting': 'Rutting', 'cracking': 'Cracks', 'roughness': 'Roughness'}


def _upc_key(v):
    return re.sub(r'[^0-9a-z]', '', str(v).lower())


def load_master_project(prj):
    """{output column: value} of the UPC's row in the project master (config.MASTER_PROJECT_COLUMNS).
       Row: 'upc' equal to the UPC (any of / - _ spaces), else the UPC listed in 'alternate_upcs'.
       Missing file / UPC → every value None (the columns stay NULL), with a warning."""
    out = {c: None for c in getattr(config, 'MASTER_PROJECT_COLUMNS', {})}
    path = getattr(config, 'MASTER_PROJECT_PATH', '')
    if not path or not os.path.exists(path):
        print(f"  WARNING: project master not found ({path or 'not configured'}) — "
              f"{', '.join(out)} stay NULL")
        return out
    try:
        df = pd.read_csv(path, dtype=str, keep_default_na=False)
    except Exception as e:
        print(f"  WARNING: project master not loaded ({e}) — {', '.join(out)} stay NULL")
        return out
    want = _upc_key(prj.upc)
    row = None
    if 'upc' in df:
        hit = df[df['upc'].map(_upc_key) == want]
        if len(hit) > 1:
            distinct = hit.drop_duplicates()
            if len(distinct) > 1:
                raise ValueError(f'Project master has ambiguous UPC {prj.upc}; correct mapping before processing')
        row = hit.iloc[0] if len(hit) else None
    if row is None and 'alternate_upcs' in df:
        alt = df['alternate_upcs'].map(lambda s: {_upc_key(x) for x in re.split(r'[\n,;|]+', s) if x.strip()})
        hit = df[alt.map(lambda s: want in s)]
        if len(hit) > 1:
            distinct = hit.drop_duplicates()
            if len(distinct) > 1:
                raise ValueError(f'Project master has ambiguous UPC {prj.upc}; correct mapping before processing')
        row = hit.iloc[0] if len(hit) else None
    if row is None:
        print(f"  WARNING: UPC {prj.upc} not in project master — {', '.join(out)} stay NULL")
        return out
    for col, src in config.MASTER_PROJECT_COLUMNS.items():
        v = str(row.get(src, '')).strip() if src in row else ''
        out[col] = v or None
    missing = [c for c, v in out.items() if v is None]
    print(f"  project master: {prj.upc} found" + (f" (empty in master: {', '.join(missing)})" if missing else ""))
    return out


DATE_YEARS = (1900, 2100)        # a date outside these years is a typo in the delivery (e.g. '202-07-14') -> NaT


def _plausible(parsed):
    """Parsed dates -> datetime64[ns]; NaT for years outside DATE_YEARS (also those pandas cannot hold in ns)."""
    vals = [x if (x is not None and x is not pd.NaT and not pd.isna(x) and DATE_YEARS[0] <= x.year <= DATE_YEARS[1])
            else pd.NaT for x in pd.Series(parsed, dtype=object)]
    return pd.Series(pd.to_datetime(pd.Series(vals, dtype=object), errors="coerce"), dtype="datetime64[ns]")


def read_dates(values):
    """Dates from text: ISO (2026-01-10, 2026-01-10 10:00:00) read as ISO, anything else day first
       (08-01-2026, 08/01/2026 = 8 January). Unreadable or impossible (year outside DATE_YEARS, e.g. '202-07-14')
       → NaT, logged once per call."""
    s = pd.Series(values).astype("string").str.strip()
    iso = s.str.match(r"^\d{4}-\d{1,2}-\d{1,2}").fillna(False).astype(bool)
    out = pd.Series(pd.NaT, index=s.index, dtype="datetime64[ns]")
    for part, kw in ((iso, {"format": "ISO8601"}), (~iso, {"dayfirst": True, "format": "mixed"})):
        if part.any():
            parsed = pd.to_datetime(s[part], errors="coerce", **kw)
            good = _plausible(parsed)
            good.index = s[part].index
            out[part] = good
    bad = s.notna() & (s != "") & out.isna()
    if bad.any():
        print(f"  WARNING: {int(bad.sum())} date value(s) unreadable or out of {DATE_YEARS[0]}-{DATE_YEARS[1]} "
              f"→ empty, e.g. {sorted(set(s[bad].astype(str)))[:3]}")
    return out


def load_tracker_context(prj):
    """Project row of the NSV Activity Tracker (sheet 'Zone <zone>', header row 2), columns found by name.
       Row: UPC equal to 'UPC code as per O&M master' (else 'UPC as per survey conducted'; a cell may hold several
       UPCs on separate lines), same Phase + Cycle preferred. Reporting intervals are NOT taken from the tracker
       (they come from D2, see Project.d2_interval)."""
    defs = {d: {'standard': 'CA'} for d in ['ravelling', 'rutting', 'cracking', 'roughness', 'pothole']}
    ctx = {'survey_start_date': None, 'survey_end_date': None, 'piu': None, 'ae_ie': None,
           'contractor': None, 'state': None, 'pavement_type': None, 'pci': None,
           'total_length_km': None, 'number_of_lanes': None, 'lane_length_km': None,
           'defect_standards': defs, 'found': False}
    if not prj.tracker_path:
        return ctx                     # new format: no tracker — dates / standards from the data (Project.tracker_ctx)
    try:
        df = pd.read_excel(prj.tracker_path, sheet_name=f"Zone {prj.zone}", header=1)
    except Exception as e:
        print(f"  WARNING: tracker not loaded ({e}) — standard CA and survey dates from the data")
        return ctx
    cols = {str(c).strip().lower(): c for c in df.columns}

    def col(name):
        return cols.get(name.strip().lower())

    want = _upc_key(prj.upc)
    best = None
    for key in ['upc', 'upc_survey']:
        c = col(TRACKER_COLS[key])
        if c is None:
            continue
        for _, row in df.iterrows():
            cell = row[c]
            if pd.isna(cell) or want not in {_upc_key(x) for x in re.split(r'[\n,;]+', str(cell)) if x.strip()}:
                continue
            ph = str(row[col('Phase')]).lower().replace('phase', '').strip() if col('Phase') else ''
            cy = str(row[col('Cycle')]).lower().replace('cycle', '').strip() if col('Cycle') else ''
            if ph == str(prj.phase) and cy == str(prj.cycle):
                best = row
                break
            if best is None:
                best = row
        if best is not None:
            break
    if best is None:
        print(f"  WARNING: UPC {prj.upc} not in tracker — standard CA for every defect, survey dates from the data")
        return ctx

    def val(name):
        c = col(TRACKER_COLS[name])
        return None if c is None or pd.isna(best[c]) else best[c]

    def txt(name):
        v = val(name)
        return None if v is None else str(v).strip()

    names = list(df.columns)
    ds = {}
    for d, header in TRACKER_DEFECT_COLS.items():
        c = col(header)
        i = names.index(c) if c is not None else None
        std_col = names[i - 1] if i and str(names[i - 1]).strip().lower().startswith('reporting as per') else None
        ds[d] = {'standard': (_parse_std(best[std_col]) if std_col is not None else None) or 'CA'}
    ds['pothole'] = dict(ds['cracking'])
    s0, s1 = pd.to_datetime(val('survey_start'), errors='coerce'), pd.to_datetime(val('survey_end'), errors='coerce')
    n = lambda k: (float(num(pd.Series([val(k)])).iloc[0]) if pd.notna(num(pd.Series([val(k)])).iloc[0]) else None)
    # Survey dates are NOT taken from the tracker (WFM schedule / project master / D2 / D1 only, see
    # Project.survey_date_range); the tracker row is still used for standards and road attributes.
    if pd.notnull(s0) or pd.notnull(s1):
        print(f"  tracker: survey dates {s0} → {s1} ignored (survey dates never come from the tracker)")
    ctx.update({
        'piu': txt('piu'), 'contractor': txt('contractor'), 'ae_ie': txt('ae_ie'), 'state': txt('state'),
        'pavement_type': txt('pavement_type'), 'pci': n('pci'),
        'total_length_km': n('total_length_km'), 'lane_length_km': n('lane_length_km'),
        'number_of_lanes': int(n('number_of_lanes')) if n('number_of_lanes') is not None else None,
        'defect_standards': ds, 'found': True,
    })
    print(f"  tracker: found {prj.upc} ({txt('phase')}, {txt('cycle')}) | standards "
          + ", ".join(f"{d} {v['standard']}" for d, v in ds.items() if d != 'pothole'))
    return ctx


# ═════════════════════════════════════════════════════════════════════════════
# 3. D2 threshold JSON reader (bronze meta)
# ═════════════════════════════════════════════════════════════════════════════
DEFECT_WORDS = [('rough', 'roughness'), ('rut', 'rutting'), ('crack', 'cracking'), ('ravel', 'ravelling')]
_OPERATORS = {'>', '>=', '≥', '<', '<=', '≤'}


def _defect(text):
    t = str(text).strip().lower()
    return next((d for k, d in DEFECT_WORDS if k in t), None)


def _num(v):
    try:
        return float(str(v).replace(',', '').strip())
    except (TypeError, ValueError):
        return None


def _split_cell(ref):
    m = re.match(r'^([A-Z]+)(\d+)$', str(ref).strip().upper())
    if not m:
        return None, None
    col = 0
    for ch in m.group(1):
        col = col * 26 + (ord(ch) - 64)
    return int(m.group(2)), col


def find_meta(prj, *must):
    """Newest JSON in d2/<run>/meta whose name contains all words."""
    d = prj.d_dirs.get('d2')
    if not d:
        return None
    meta = os.path.join(d, 'meta')
    if not os.path.isdir(meta):
        return None
    hits = sorted(f for f in os.listdir(meta) if f.endswith('.json') and all(m in f.lower() for m in must))
    return os.path.join(meta, hits[-1]) if hits else None


def read_inputs_thresholds(prj):
    path = find_meta(prj, 'threshold', 'cells')
    if not path:
        return {}, None
    with open(path, encoding='utf-8') as f:
        data = json.load(f)
    grid = {}
    for c in data.get('cells', []):
        r, col = _split_cell(c.get('cell'))
        if r is not None and c.get('value') not in (None, ''):
            grid[(r, col)] = c['value']
    rows = sorted({r for r, _ in grid})

    out = {}
    for r in rows:
        label = grid.get((r, 1))                     # column A = defect name
        defect = _defect(label) if label is not None else None
        if not defect:
            continue
        # header row of this block = nearest row above that has a 'Unit' cell
        hdr = max((h for h in rows if h < r and any(str(v).strip().lower() == 'unit'
                                                     for (hr, _), v in grid.items() if hr == h)), default=None)
        if hdr is None:
            continue
        hcells = sorted((c, str(v).strip()) for (hr, c), v in grid.items() if hr == hdr)
        unit_col = next(c for c, v in hcells if v.lower() == 'unit')           # first = current cycle
        val_col = max((c for c, v in hcells if c < unit_col), default=unit_col - 1)
        int_col = next((c for c, v in hcells if c > unit_col and 'interval' in v.lower()), None)
        std_txt = grid.get((hdr, val_col), '')
        std = 'irc' if 'irc' in str(std_txt).lower() else 'ca'
        op = next((str(grid[(r, c)]).strip() for c in range(2, val_col)
                   if (r, c) in grid and str(grid[(r, c)]).strip() in _OPERATORS), None)
        value = _num(grid.get((r, val_col)))
        if value is None:
            continue
        out[(std, defect)] = {'value': value,
                              'operator': {'≥': '>=', '≤': '<='}.get(op, op),
                              'unit': grid.get((r, unit_col)),
                              'interval_m': _num(grid.get((r, int_col))) if int_col else None}
    return out, path


def read_header_thresholds(prj):
    path = find_meta(prj, 'data_dictionary')
    if not path:
        return {}, None
    with open(path, encoding='utf-8') as f:
        data = json.load(f)
    out = {}
    for sheet_key, sheet in data.items():
        std = 'irc' if 'irc' in sheet_key.lower() else 'ca' if 'ca' in sheet_key.lower() else None
        if not std:
            continue
        for col, info in (sheet.get('columns') or {}).items():
            if not str(col).lower().startswith('current cycle'):
                continue
            defect = _defect(col.split('|')[1] if '|' in col else col)
            v = next((_num(x) for x in (info or {}).values() if _num(x) is not None), None)
            if defect and v is not None and (std, defect) not in out:
                out[(std, defect)] = {'value': v}
    return out, path


# ═════════════════════════════════════════════════════════════════════════════
# 4. Threshold resolution
#    1) D2 Inputs (Thresholds) JSON  2) D2 data dictionary JSON  3) D2 limit column
#    (roughness from D2 given as IRI m/km → converted to BI mm/km)
#    No defaults: not in D2 → None (threshold_value / breach_flag / road_condition NULL; DQ flags it).
#    Operator from 1) ('>' = strictly greater), else '>='.
# ═════════════════════════════════════════════════════════════════════════════
DEFECTS = list(config.THRESHOLD_DEFECTS)


def breach(values, threshold, operator='>='):
    """1 when the value crosses the threshold, else 0 (blank value → 0).
       No threshold (not in D2) → NaN on every row: a breach cannot be judged."""
    v = num(values)
    if threshold is None or threshold != threshold:
        return pd.Series(np.nan, index=v.index)
    hit = v > threshold if operator == '>' else v >= threshold
    return hit.fillna(False).astype(int)


def resolve_thresholds(prj):
    thr = {'ca': {d: None for d in DEFECTS}, 'irc': {d: None for d in DEFECTS}}
    src, ops, units, intervals = {}, {}, {}, {}

    def put(std, d, value, source):
        if d in thr[std] and thr[std][d] is None and value is not None:
            thr[std][d] = float(value)
            src[(std, d)] = source

    # 1) Inputs (Thresholds) JSON
    inp, path = read_inputs_thresholds(prj)
    for (std, d), info in inp.items():
        put(std, d, info['value'], 'D2 Inputs (Thresholds) json')
        if info.get('operator'):
            ops[(std, d)] = info['operator']
        if info.get('unit'):
            units[(std, d)] = str(info['unit']).strip()
        if info.get('interval_m'):
            intervals[(std, d)] = int(info['interval_m'])

    # 2) data dictionary JSON (header row 2)
    hdr, _ = read_header_thresholds(prj)
    for (std, d), info in hdr.items():
        put(std, d, info['value'], 'D2 header row json')

    # 3) D2 limit columns
    for df, std in [(prj.d2_ca, 'ca'), (prj.d2_irc, 'irc')]:
        if df.empty:
            continue
        for c in df.columns:
            n = norm_name(c)
            if 'limit' not in n or '>' in n:
                continue
            v = num(df[c]).dropna()
            if v.empty:
                continue
            d = ('rutting' if 'rut' in n else 'cracking' if 'crack' in n else 'ravelling' if 'ravel' in n
                 else 'roughness' if ('rough' in n or 'bi' in n or 'iri' in n) else None)
            if d:
                put(std, d, v.iloc[0], 'D2 limit column')

    # 3b) roughness must be BI mm/km (metric_value is BI). A D2 roughness value given as IRI — unit m/km,
    #     or a value below 100 (BI limits are in the thousands, IRI limits are ~2–5) — is converted with the
    #     same formula: BI = 630 × IRI^1.12. The D2 value is still the source; only the unit changes.
    for std in ['ca', 'irc']:
        v = thr[std].get('roughness')
        if v is None:
            continue
        u = str(units.get((std, 'roughness')) or '').lower().replace(' ', '')
        is_iri = 'iri' in u or ('m/km' in u and 'mm/km' not in u) or v < 100
        if is_iri:
            bi = round(630.0 * v ** 1.12, 2)
            print(f"  WARNING: {std.upper()} roughness threshold from D2 = {v:g} looks like IRI (m/km) "
                  f"→ converted to BI {bi:g} mm/km")
            thr[std]['roughness'] = bi
            src[(std, 'roughness')] = f"{src.get((std, 'roughness'), 'D2')} (IRI {v:g} m/km → BI)"
            units[(std, 'roughness')] = 'mm/km'

    # 4) IRC only: no D2 IRC threshold → standard IRC threshold (D-3 SOP, config.IRC_STANDARD_THRESHOLDS).
    #    IRC breach operator = '>' unless D2 gives the operator of its own IRC threshold.
    for d in DEFECTS:
        if thr['irc'][d] is None and d in config.IRC_STANDARD_THRESHOLDS:
            thr['irc'][d] = float(config.IRC_STANDARD_THRESHOLDS[d])
            src[('irc', d)] = 'IRC standard (D-3 SOP) — not in D2'
            ops[('irc', d)] = config.IRC_DEFAULT_OPERATOR
        if thr['irc'][d] is not None and ('irc', d) not in ops:
            ops[('irc', d)] = config.IRC_DEFAULT_OPERATOR
    # 5) CA: NO defaults — a defect with no D2 CA threshold stays None (DQ 'threshold' check flags it)
    for std in ['ca', 'irc']:
        for d in DEFECTS:
            if thr[std][d] is None:
                src[(std, d)] = 'NOT IN D2'

    return {'thr': thr, 'src': src, 'ops': ops, 'units': units, 'intervals': intervals, 'json': path}


# ═════════════════════════════════════════════════════════════════════════════
# 5. Project
# ═════════════════════════════════════════════════════════════════════════════
_EXT_RANK = {'.parquet': 0, '.csv': 1, '.xlsx': 2}


class Project:
    def __init__(self, project_dir=None, tracker_path=None, output_root=None, schema_workbook=None):
        self.project_dir = project_dir or config.PROJECT_DIR
        self.tracker_path = tracker_path or config.TRACKER_PATH
        self.output_root = output_root or config.OUTPUT_ROOT
        self.schema_workbook = schema_workbook if schema_workbook is not None else config.SCHEMA_WORKBOOK

        # Folder layout (bronze input = silver output): .../Zone=A/Phase=1/Cycle=1/UPC=N_01005_01009_HR
        # (the old .../zone=A/phase=1/cycle=1/N-01005-01009-HR is read too)
        p = self.project_dir.replace('\\', '/').rstrip('/')
        self.zone = (re.findall(r'zone=([A-Za-z0-9]+)', p, re.I) or ['NA'])[-1]
        self.phase = (re.findall(r'phase=(\d+)', p, re.I) or ['0'])[-1]
        self.cycle = (re.findall(r'cycle=(\d+)', p, re.I) or ['0'])[-1]
        base = re.sub(r'^upc=', '', os.path.basename(p), flags=re.I).strip().upper()
        self.upc = re.sub(r'[-/\s]+', '_', base)              # N_02017_03001_RJ
        self.upc_folder = self.upc.replace('_', '-')          # N-02017-03001-RJ (defect_rules.json keys)
        self.upc_slash = self.upc.replace('_', '/')           # N/02017/03001/RJ
        # every row id / parent link of the silver tables starts with this: the UPC + phase + cycle, so the ids of
        # two surveys of one road (another phase / cycle) never collide:  N_04018_05002_AP_P1C2_master_..._LHS_365000
        self.id_prefix = f"{self.upc}_P{self.phase}C{self.cycle}"

        self.run_date = datetime.today().date()
        self.run_ts = pd.Timestamp(self.run_date)
        self.now_ts = pd.Timestamp.now()
        self.out_dir = os.path.join(self.output_root, f"Zone={self.zone}", f"Phase={self.phase}",
                                    f"Cycle={self.cycle}", f"UPC={self.upc}")          # same layout as bronze
        # d1: optional, only for section_code / carriageway when master_upc_project has none. D3 is not used.
        self.d_dirs = {k: self._latest_run(os.path.join(self.project_dir, k)) for k in ['d1', 'd2', 'd4']}
        self.sources_used = {}          # label → file actually used (printed + written to the run log)

    def describe(self):
        print(f"UPC {self.upc} | Zone={self.zone} Phase={self.phase} Cycle={self.cycle}")
        for k, v in self.d_dirs.items():
            print(f"  {k}: {v or 'MISSING'}")
        print(f"  output: {self.out_dir}")

    # ── file discovery ──────────────────────────────────────────────────────
    @staticmethod
    def _latest_run(dpath):
        if not os.path.isdir(dpath):
            return None
        runs = sorted(d for d in os.listdir(dpath) if d.startswith('run=') and os.path.isdir(os.path.join(dpath, d)))
        return os.path.join(dpath, runs[-1]) if runs else dpath

    def find_files(self, dkey, *must, exclude=()):
        """Files in d1..d4 whose name contains all `must` words; parquet preferred over csv/xlsx."""
        d = self.d_dirs.get(dkey)
        if not d or not os.path.isdir(d):
            return []
        best = {}
        for f in sorted(os.listdir(d)):
            stem, ext = os.path.splitext(f)
            fl = f.lower()
            if ext.lower() not in _EXT_RANK:
                continue
            if not all(m in fl for m in must) or any(x in fl for x in exclude):
                continue
            if stem not in best or _EXT_RANK[ext.lower()] < _EXT_RANK[os.path.splitext(best[stem])[1].lower()]:
                best[stem] = f
        return [os.path.join(d, f) for f in sorted(best.values())]

    @staticmethod
    def read_any(path):
        ext = os.path.splitext(path)[1].lower()
        df = (pd.read_parquet(path) if ext == '.parquet'
              else pd.read_csv(path, low_memory=False) if ext == '.csv'
              else pd.read_excel(path))
        return df.drop(columns=[c for c in df.columns if str(c).lower() == 'source_row'])

    def read_first(self, dkey, *must, exclude=()):
        files = self.find_files(dkey, *must, exclude=exclude)
        if not files:
            print(f"  WARNING: no {dkey} file matching {must}")
            return pd.DataFrame()
        return self.read_any(files[0])

    @staticmethod
    def _columns_of(path):
        ext = os.path.splitext(path)[1].lower()
        try:
            if ext == '.parquet':
                import pyarrow.parquet as pq
                return [str(c) for c in pq.read_schema(path).names]
            if ext == '.csv':
                return [str(c) for c in pd.read_csv(path, nrows=0).columns]
            return [str(c) for c in pd.read_excel(path, nrows=0).columns]
        except Exception:
            return []

    def find_by_content(self, dkey, signature, exclude=()):
        """Files whose COLUMNS match `signature` (list of keyword groups; every group must hit one column).
        Used when the file name is not the expected one."""
        hits = []
        for f in self.find_files(dkey, exclude=exclude):
            cols = [norm_name(c) for c in self._columns_of(f)]
            if all(any(all(k in c for k in group) for c in cols) for group in signature):
                hits.append(f)
        return hits

    def locate(self, dkey, label, name_words, signature, exclude=()):
        """1) by file name words  2) by column content. Logs how the file was found."""
        files = self.find_files(dkey, *name_words, exclude=exclude)
        how = 'name'
        if not files:
            files = self.find_by_content(dkey, signature, exclude=exclude)
            how = 'content'
        if files:
            self.sources_used[label] = f"{os.path.basename(files[0])} (by {how})"
        else:
            self.sources_used[label] = 'not found'
        return files

    # ── deliverables (loaded once, on first use) ───────────────────────────
    @cached_property
    def d4_pavement(self):
        """Pavement type per D4 10 m row and side, from the D4 Data Sheet 'Flexible/Rigid (LHS)' / '(RHS)' columns
           (D1 PavementType is not used): Flexible -> Asphalt, Rigid -> Cement Concrete (also 1 / 2, see
           D4_PAVEMENT_TYPES). LHS = L lanes (Increasing), RHS = R lanes (Decreasing).
           Columns: start, end (= start + 10), nh_number, section_code, direction, pavement_type."""
        files = (self.find_files('d4', 'defect', 'report') or
                 self.locate('d4', 'D4 defect report', ('data_sheet',),
                             [('rut depth',), ('roughness',), ('@ 10 mtr',)]))
        cols_out = ['start', 'end', 'nh_number', 'section_code', 'direction', 'pavement_type']
        parts = []
        for f in files:
            raw = self.read_any(f)
            cols = list(raw.columns)
            start_c = pick(cols, 'chainage', 'start')
            nh_c = pick(cols, 'nh', 'number')
            if start_c is None:
                continue
            start = parse_chainage(raw[start_c])
            for side, direction in (('lhs', 'Increasing'), ('rhs', 'Decreasing')):
                c = pick(cols, 'flexible', 'rigid', side)
                if c is None:
                    continue
                parts.append(pd.DataFrame({
                    'start': start, 'end': start + 10,
                    'nh_number': raw[nh_c].map(standardize_nh) if nh_c else None,
                    'section_code': None, 'direction': direction,
                    'pavement_type': map_d4_pavement(raw[c])}))
        if not parts:
            print("  WARNING: D4 Data Sheet has no 'Flexible/Rigid (LHS)' / '(RHS)' column - no pavement type")
            return pd.DataFrame(columns=cols_out)
        out = pd.concat(parts, ignore_index=True).dropna(subset=['start', 'pavement_type'])
        out = out.drop_duplicates(['direction', 'start'], keep='first').sort_values(['direction', 'start'])
        counts = out.groupby(['direction', 'pavement_type']).size().to_dict()
        print(f"  D4 pavement type (Flexible/Rigid): {counts}")
        return out[cols_out].reset_index(drop=True)

    @cached_property
    def d4_long(self):
        files = (self.find_files('d4', 'defect', 'report') or
                 self.locate('d4', 'D4 defect report', ('data_sheet',),
                             [('rut depth',), ('roughness',), ('@ 10 mtr',)]))
        if files:
            self.sources_used.setdefault('D4 defect report', f"{os.path.basename(files[0])} (by name)")
        if not files:
            raise FileNotFoundError("D4 10m defect report not found")
        df = pd.concat([d4_to_long(self.read_any(f)) for f in files], ignore_index=True)
        if 'lane' not in df.columns or df.empty:
            raise ValueError("D4 Data Sheet has no lane-wise columns (L1 / R1 ... chainage, GPS or measurements): "
                             "lane + chainage information is required even when no defect was measured")
        print(f"  D4 10m report: {[os.path.basename(f) for f in files]} → lanes {sorted(df['lane'].unique())}, {len(df):,} lane-rows")
        self.lane_correction_audit = None
        if getattr(config, 'LANE_CORRECTION', False):
            from common.lane_fix import correct_d4_long, summary
            df, self.lane_correction_audit = correct_d4_long(df, self.id_prefix, config.LANE_CORRECTION_PARAMS)
            print(f"  {summary(self.lane_correction_audit)}")
        return df

    @cached_property
    def potholes_src(self):
        """NHAI One pothole sheet (one row per pothole). Never the pothole IMAGE list."""
        files = self.locate('d4', 'D4 NHAI One potholes', ('nhai_one', 'pothole'),
                            [('from_ch_km',), ('area',)], exclude=('image', 'defect_report', 'data_sheet'))
        if not files:
            files = self.find_files('d4', 'pothole', exclude=('defect_report', 'data_sheet', 'image'))
        return self.read_any(files[0]) if files else pd.DataFrame()

    @cached_property
    def nsv_cracks_src(self):
        """Standalone NSV cracks sheet (one row per lane per 10 m, crack area %)."""
        files = self.locate('d4', 'D4 NSV cracks', ('nsv_cracks',), [('crack area',), ('lane',), ('chainage',)],
                            exclude=('image', 'defect_report', 'data_sheet'))
        return self.read_any(files[0]) if files else pd.DataFrame()

    @cached_property
    def crack_images_src(self):
        """D4 crack image list (one row per image: file_name, image_path, chainage, latitude, longitude)."""
        files = self.locate('d4', 'D4 crack images', ('images', 'crack'), [('file_name',), ('image_path',)],
                            exclude=('pothole',))
        return self.read_any(files[0]) if files else pd.DataFrame()

    @cached_property
    def d2_ca(self):
        files = self.find_files('d2', 'comparison_ca', exclude=('comparison_irc',)) or self.find_files('d2', 'comparison_as_per_ca')
        return self.read_any(files[0]) if files else pd.DataFrame()

    @cached_property
    def d2_irc(self):
        files = self.find_files('d2', 'comparison_irc') or self.find_files('d2', 'comparison_as_per_irc')
        return self.read_any(files[0]) if files else pd.DataFrame()

    # ── optional D1 (only section_code / carriageway fallback; empty when D1 was not delivered) ──
    @cached_property
    def d1_lrp(self):
        return self.read_first('d1', 'lrpmaster')

    @cached_property
    def d1_carriageway(self):
        return self.read_first('d1', 'carriagewaytype')

    @staticmethod
    def _main_nh(df, label):
        """Most frequent standardised 'NH Number' of a table (None when it has no such column / value)."""
        c = pick(list(df.columns), 'nh', 'number') if not df.empty else None
        if c is None:
            return None
        v = df[c].map(standardize_nh).dropna()
        v = v[v.astype(str).str.strip() != '']
        if v.empty:
            return None
        nh = v.mode().iloc[0]
        if v.nunique() > 1:
            print(f"  WARNING: {label} NH Number has {v.nunique()} values {sorted(v.unique())[:5]} - most frequent: {nh}")
        return nh

    @cached_property
    def nh_number(self):
        """(value, source) of the survey's NH number: master_upc_project nh_number, else the D4 Defect Report
           'NH Number', else the D2 Comparison (CA, then IRC) 'NH Number'. D1 is never used."""
        m = standardize_nh(self.master_project.get('nh_number')) if self.master_project.get('nh_number') else None
        if m:
            return m, 'master_upc_project'
        d4 = self._main_nh(self.d4_long, 'D4 Defect Report') if not self.d4_long.empty and 'nh_number' in self.d4_long else None
        if d4:
            return d4, 'D4 Defect Report NH Number'
        for label, df in (('D2 CA', self.d2_ca), ('D2 IRC', self.d2_irc)):
            d2 = self._main_nh(df, label)
            if d2:
                return d2, f'{label} NH Number'
        return None, 'none (master / D4 / D2 have no NH number)'

    @cached_property
    def road(self):
        from common.road import RoadContext
        return RoadContext(self)

    @cached_property
    def pci_sheet_available(self):
        files = [path for path in self.find_files('d4', 'crri', 'pci')
                 if any(name in os.path.basename(path).lower()
                        for name in ('highways', 'rural_roads', 'urban_roads', '_mdr'))]
        for path in files:
            try:
                if not self.read_any(path).dropna(how='all').empty:
                    self.sources_used['PCI reference'] = os.path.basename(path)
                    return True
            except (OSError, ValueError) as exc:
                print(f"  WARNING: PCI reference unreadable: {path}: {exc}")
        self.sources_used['PCI reference'] = 'not available; PCI skipped'
        return False

    @cached_property
    def pci_lookup(self):
        from common.finalize import build_pci
        return build_pci(self)

    # ── tracker / survey date ───────────────────────────────────────────────
    @cached_property
    def _tracker_raw(self):
        return load_tracker_context(self)

    @cached_property
    def tracker_ctx(self):
        """Survey context. Survey start / end = survey_date_range ONLY (never the tracker, never D4);
           CA / IRC standard per defect from D2 (data_standards) unless a tracker row gives it."""
        ctx = copy.deepcopy(self._tracker_raw)
        start, end, how = self.survey_date_range
        ctx['survey_start_date'] = start
        ctx['survey_end_date'] = end                 # WFM schedule only (no fallback to the start date)
        if not ctx.get('found') or os.environ.get('NSV_D2_STANDARD', '').strip():
            ctx['defect_standards'] = self.data_standards
        print(f"  survey dates: {ctx['survey_start_date']} → {ctx['survey_end_date']} ({how}) | standards: "
              + ", ".join(f"{d} {v['standard']}" for d, v in ctx['defect_standards'].items()))
        return ctx

    @cached_property
    def inputs_survey_date(self):
        """(date, cell) of 'Date of Survey' in the D2 'Inputs (Thresholds)' sheet (inputs_thresholds_cells.json):
           the first filled cell right of the label in the same row. (None, None) when absent / unreadable."""
        path = find_meta(self, 'threshold', 'cells')
        if not path:
            return None, None
        with open(path, encoding='utf-8') as f:
            cells = json.load(f).get('cells', [])
        grid = {}
        for c in cells:
            r, col = _split_cell(c.get('cell'))
            if r is not None and c.get('value') not in (None, ''):
                grid[(r, col)] = (c['value'], c.get('cell'))
        for (r, col), (v, _) in sorted(grid.items()):
            if 'date of survey' in str(v).strip().lower() or 'survey date' in str(v).strip().lower():
                right = sorted((cc, vv) for (rr, cc), vv in grid.items() if rr == r and cc > col)
                if right:
                    value, cell = right[0][1]
                    d = read_dates([value]).iloc[0]
                    if pd.notna(d):
                        return d.date(), cell
                return None, None
        return None, None

    @cached_property
    def survey_date_range(self):
        """(start, end, source) of the survey:
           start = NSV_SURVEY_START_DATE (WFM schedule actual_survey_start_date, else actual_start_date), else the D2
                   'Inputs (Thresholds)' 'Date of Survey'
           end   = NSV_SURVEY_END_DATE (WFM schedule actual_survey_end_date, else actual_end_date) ONLY
           Never master_upc_project, the D2 comparison sheets, the tracker, D4 or D1.
           No end date -> detected_on missing -> Silver stops (Gold identifies a survey by its detected_on)."""
        env_start = read_dates([os.environ.get('NSV_SURVEY_START_DATE') or None]).iloc[0]
        env_end = read_dates([os.environ.get('NSV_SURVEY_END_DATE') or None]).iloc[0]
        start, how = (env_start.date(), "WFM schedule") if pd.notna(env_start) else (None, None)
        if start is None:
            d, cell = self.inputs_survey_date
            if d:
                start, how = d, f"D2 Inputs (Thresholds) Date of Survey ({cell})"
        end = env_end.date() if pd.notna(env_end) else None
        src = f"start: {how or 'none'}; end: {'WFM schedule' if end else 'none (end date only from the WFM schedule)'}"
        return start, end, src

    @cached_property
    def data_standards(self):
        """CA / IRC standard per defect from D2: CA when D2 has the 'Comparison as per CA' sheet, IRC when it has
           only the IRC one, else CA."""
        std = os.environ.get('NSV_D2_STANDARD', '').strip().upper()
        if std not in ('', 'CA', 'IRC'):
            raise ValueError('NSV_D2_STANDARD must be CA or IRC')
        if std and (self.d2_ca if std == 'CA' else self.d2_irc).empty:
            raise ValueError(f'Mapped D2 {std} comparison missing or empty')
        if self.d2_ca.empty and self.d2_irc.empty:
            raise ValueError('No usable D2 CA/IRC comparison')
        std = std or ('CA' if not self.d2_ca.empty else 'IRC')
        return {d: {'standard': std} for d in ['ravelling', 'rutting', 'cracking', 'roughness', 'pothole']}

    @cached_property
    def survey_ts(self):
        """Survey date of the rows ('survey_date' column): the survey END date (= detected_on), else the start.
           Never D4 / tracker."""
        raw = self.tracker_ctx.get('survey_end_date') or self.tracker_ctx.get('survey_start_date')
        return pd.Timestamp(raw) if raw else None

    @property
    def survey_date_str(self):
        """ddmmyy used in defect_id: the survey end date (survey_ts), else the run date. Not the D4 pothole Datetime."""
        return (self.survey_ts or self.run_ts).strftime('%d%m%y')

    @property
    def display_id_date_str(self):
        """ddmmyy used in display_defect_id: the survey end date, same as defect_id."""
        return self.survey_date_str

    def threshold_name_for(self, defect):
        std = self.tracker_ctx['defect_standards'].get(defect, {}).get('standard')
        return 'As per IRC' if std == 'IRC' else 'As per CA'

    # ── thresholds / reporting interval ─────────────────────────────────────
    @cached_property
    def rules(self):
        """defect_rules.json with project_overrides[<UPC folder or UPC>] merged on top."""
        def merge(a, b):
            out = copy.deepcopy(a)
            for k, v in (b or {}).items():
                out[k] = merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else copy.deepcopy(v)
            return out
        ov = config.DEFECT_RULES.get('project_overrides', {})
        o = ov.get(self.upc_folder) or ov.get(self.upc)
        if o:
            print(f"  defect_rules.json: project override applied for {self.upc_folder}")
        return merge(config.DEFECT_RULES, o)

    @cached_property
    def _thr_info(self):
        return resolve_thresholds(self)

    @property
    def thr(self):
        """{'ca': {defect: value}, 'irc': {...}} — see common/thresholds.py for the source order."""
        return self._thr_info['thr']

    @property
    def thr_src(self):
        return self._thr_info['src']

    def thr_op(self, std, defect):
        """'>' or '>=' for the breach check (default '>=')."""
        return self._thr_info['ops'].get((std, defect), '>=')

    def thr_unit(self, std, defect):
        return self._thr_info['units'].get((std, defect))

    def print_thresholds(self):
        if self._thr_info['json']:
            print(f"  thresholds json: {os.path.basename(self._thr_info['json'])}")
        for std in ['ca', 'irc']:
            print(f"  {std.upper():3s} thresholds: " + ", ".join(
                (f"{d} {self.thr_op(std, d)} {v}"
                 + (f" {self.thr_unit(std, d)}" if self.thr_unit(std, d) else "")
                 + f" ({self.thr_src.get((std, d), 'D2')})") if v is not None
                else f"{d} NOT IN D2 → threshold_value / breach_flag / road_condition NULL"
                for d, v in self.thr[std].items()))

    # D2 comparison column words per defect ('overall' = 'Overall Reporting Interval'); pothole has none in D2
    D2_INTERVAL_WORDS = {'roughness': ('roughness',), 'rutting': ('rut',), 'cracking': ('crack',),
                         'ravelling': ('ravel',)}

    @property
    def master_project(self):
        """{project_id, region_id, piu_id, state_id, zone_id, contractor_id, ae_ie_id} from the project master."""
        if '_master_project' not in self.__dict__:
            self.__dict__['_master_project'] = load_master_project(self)
        return self.__dict__['_master_project']

    def d2_interval(self, std, defect):
        """Reporting interval (m) from D2, CURRENT CYCLE only — the one place every interval comes from:
           sheet 'Comparison as per CA' (std CA) or 'as per IRC' (std IRC), column
           'Current Cycle | <defect> … | Reporting Interval' (defect 'overall': 'Overall Reporting Interval');
           the most common value of the column (D2's last, shorter block is ignored). No sheet / column / value
           → None. The tracker interval is never used."""
        key = (str(std).upper(), defect)
        cache = self.__dict__.setdefault('_d2_interval_cache', {})
        if key in cache:
            return cache[key]
        d2 = self.d2_irc if key[0] == 'IRC' else self.d2_ca
        out = None
        if d2 is not None and not d2.empty:
            for c in d2.columns:
                n = norm_name(c)
                if 'previous' in n or 'reporting interval' not in n:
                    continue
                hit = ('overall reporting interval' in n) if defect == 'overall' else (
                    'current cycle' in n and defect in self.D2_INTERVAL_WORDS
                    and all(w in n for w in self.D2_INTERVAL_WORDS[defect]))
                if hit:
                    v = num(d2[c]).dropna()
                    out = float(v.mode().iloc[0]) if len(v) else None
                    break
        if out is None and defect != 'overall':
            # newer D2 template: no 'Reporting Interval' columns on the comparison sheets (per-lane 'Length'
            # columns instead) -> the interval of the defect in D2 'Inputs (Thresholds)' (as bronze intervals.py)
            try:
                inp, _ = read_inputs_thresholds(self)
                iv = (inp.get((key[0].lower(), defect)) or {}).get('interval_m')
                out = float(iv) if iv else None
            except Exception:                       # noqa: BLE001 - no / unreadable sheet: stays None
                out = None
        cache[key] = out
        return out

    def reporting_interval(self, defect, std=None):
        """D2 reporting interval of the defect for a standard (default: the tracker standard of the defect)."""
        std = std or self.tracker_ctx['defect_standards'].get(defect, {}).get('standard') or 'CA'
        return self.d2_interval(std, defect)
