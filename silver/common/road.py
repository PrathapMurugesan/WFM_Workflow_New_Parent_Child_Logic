"""
Road info for any (chainage, lane) - D1 is not used:
  nh_number               → master_upc_project, else D4 Defect Report 'NH Number', else D2 Comparison
                            'NH Number' (Project.nh_number: one value for the survey)
  section_code            → master_upc_project, else optional D1: LRMS LRPMaster 'Section Code' of the nearest
                            LRP (same direction), else RIS CarriagewayType 'SectionCode' of the interval; else NULL
  pavement_type           → D4 Data Sheet 'Flexible/Rigid (LHS / RHS)' of the 10 m containing the chainage
                            (LHS = Increasing / L lanes, RHS = Decreasing / R lanes; nearest 10 m if none
                            contains it). Flexible -> Asphalt, Rigid -> Cement Concrete. D1 is not used.
  carriageway             → master_upc_project, else optional D1 RIS CarriagewayType interval containing the
                            chainage (narrowest); else NULL
"""
from functools import cached_property

import numpy as np
import pandas as pd

from common.utils import pick, parse_chainage, clean_text, lane_dir

_JUNK = {'lcms issue', 'uc', 'na', 'n/a', '', 'nan', 'none'}


# Pavement type spelling variants -> the two standard names (lower-case, trimmed key); D4 Flexible/Rigid uses it too.
# Other values (Under Maintenance, Descope, Road Block, ...) are kept as they are. tools/standardize_pavement_type.py
# applies the same map to rows already in the database.
PAVEMENT_STANDARD = {
    'ashpalt': 'Asphalt', 'aphalt': 'Asphalt', 'asphlat': 'Asphalt', 'asphalt': 'Asphalt',
    'concrete': 'Cement Concrete', 'rigid': 'Cement Concrete', 'cememt concrete': 'Cement Concrete',
    'cement concrete': 'Cement Concrete', 'cc': 'Cement Concrete', 'cemente concrete': 'Cement Concrete',
}


def standardize_pavement(s):
    """Known spelling variants -> 'Asphalt' / 'Cement Concrete'; anything else unchanged."""
    return pd.Series(s, dtype='object').map(
        lambda v: PAVEMENT_STANDARD.get(str(v).strip().lower(), v) if v is not None else None)


def dir_mask(lk, direction):
    if not direction or lk.empty or 'direction' not in lk:
        return np.ones(len(lk), bool)
    m = (lk['direction'].fillna('').str.lower() == direction.lower()).values
    return m if m.any() else np.ones(len(lk), bool)


def _sorted_interval_idx(lk, ch, direction):
    """Index into lk of the interval [start, end) containing each chainage, same direction; the nearest interval
       (by midpoint) when none contains it. For non-overlapping intervals (D4 10 m rows): searchsorted, so it
       stays fast and small for long roads."""
    ch = np.asarray(ch, float)
    if lk.empty:
        return np.full(len(ch), -1)
    sub = np.flatnonzero(dir_mask(lk, direction))
    S = lk['start'].values[sub].astype(float)
    E = lk['end'].values[sub].astype(float)
    order = np.argsort(S, kind='stable')
    S, E, sub = S[order], E[order], sub[order]
    i = np.searchsorted(S, ch, side='right') - 1
    ic = np.clip(i, 0, len(S) - 1)
    inside = (i >= 0) & (ch < E[ic])
    M = (S + E) / 2
    j = np.clip(np.searchsorted(M, ch), 1, max(len(M) - 1, 1))
    lo = np.clip(j - 1, 0, len(M) - 1)
    hi = np.clip(j, 0, len(M) - 1)
    near = np.where(np.abs(M[lo] - ch) <= np.abs(M[hi] - ch), lo, hi)
    out = sub[np.where(inside, ic, near)]
    return np.where(np.isnan(ch), -1, out)


def _prep_interval(df, value_col_kw, out_name):
    """D1 interval sheet -> start, end, section_code, direction, <out_name> (junk values dropped)."""
    cols = ['start', 'end', 'section_code', 'direction', out_name]
    if df.empty:
        return pd.DataFrame(columns=cols)
    c = list(df.columns)
    vc, sc, ec = pick(c, *value_col_kw), pick(c, 'start', 'chainage'), pick(c, 'end', 'chainage')
    if sc is None or ec is None:
        return pd.DataFrame(columns=cols)
    out = pd.DataFrame({
        'start': parse_chainage(df[sc]), 'end': parse_chainage(df[ec]),
        'section_code': clean_text(df[pick(c, 'section')]) if pick(c, 'section') else None,
        'direction': clean_text(df[pick(c, 'direction')]) if pick(c, 'direction') else None,
        out_name: clean_text(df[vc]) if vc else None})
    sw = out['end'] < out['start']
    out.loc[sw, ['start', 'end']] = out.loc[sw, ['end', 'start']].values
    out = out.dropna(subset=['start', 'end'])
    return out[cols].reset_index(drop=True)


def _containing_idx(lk, ch, direction, col):
    """Index into lk of the narrowest interval [start, end] that contains the chainage and has a usable `col`
       value (same direction when lk has directions); -1 when none."""
    ch = np.asarray(ch, float)
    out = np.full(len(ch), -1)
    if lk.empty or not len(ch):
        return out
    ok = lk[col].notna() & ~lk[col].astype(str).str.strip().str.lower().isin(_JUNK)
    sub = np.flatnonzero(dir_mask(lk, direction) & ok.values)
    if not len(sub):
        return out
    S, E = lk['start'].values[sub].astype(float), lk['end'].values[sub].astype(float)
    W = E - S
    for i in range(0, len(ch), 5000):
        c = ch[i:i + 5000][:, None]
        inside = (S <= c) & (c <= E)
        j = np.where(inside, W, np.inf).argmin(1)
        out[i:i + 5000] = np.where(inside.any(1), sub[j], -1)
    return out


def _nearest_point_idx(lk, ch, direction):
    """Index into lk (sorted by chainage) of the nearest point, same direction when lk has directions."""
    ch = np.asarray(ch, float)
    if lk.empty or not len(ch):
        return np.full(len(ch), -1)
    sub = np.flatnonzero(dir_mask(lk, direction))
    P = lk['chainage'].values[sub].astype(float)
    j = np.clip(np.searchsorted(P, ch), 1, max(len(P) - 1, 1))
    lo, hi = np.clip(j - 1, 0, len(P) - 1), np.clip(j, 0, len(P) - 1)
    return sub[np.where(np.abs(P[lo] - ch) <= np.abs(P[hi] - ch), lo, hi)]


def _take(lk, idx, col):
    if lk.empty or col not in lk:
        return np.full(len(idx), None, dtype=object)
    v = lk[col].values.astype(object)
    return np.where(idx >= 0, v[np.clip(idx, 0, None)], None)


class RoadContext:
    def __init__(self, prj):
        self.prj = prj

    @cached_property
    def pavement(self):
        # D4 Data Sheet Flexible/Rigid (LHS / RHS), already mapped to Asphalt / Cement Concrete (D1 not used)
        return self.prj.d4_pavement

    # ── optional D1: section_code / carriageway only when master_upc_project has none ──
    @cached_property
    def d1_carriageway(self):
        return _prep_interval(self.prj.d1_carriageway, ('carriageway',), 'carriageway')

    @cached_property
    def d1_lrp(self):
        df = self.prj.d1_lrp
        c = list(df.columns) if not df.empty else []
        if not c or pick(c, 'chainage') is None or pick(c, 'section') is None:
            return pd.DataFrame(columns=['chainage', 'section_code', 'direction'])
        out = pd.DataFrame({
            'chainage': parse_chainage(df[pick(c, 'chainage')]),
            'section_code': clean_text(df[pick(c, 'section')]),
            'direction': clean_text(df[pick(c, 'direction')]) if pick(c, 'direction') else None})
        out = out.dropna(subset=['chainage', 'section_code'])
        out = out[~out['section_code'].astype(str).str.strip().str.lower().isin(_JUNK)]
        return out.sort_values('chainage').reset_index(drop=True)

    @property
    def section_source(self):
        m = self.prj.master_project.get('section_code')
        if m:
            return f"{m} (master_upc_project)"
        if not self.d1_lrp.empty:
            return "D1 LRMS LRPMaster (nearest LRP)"
        if self.d1_carriageway['section_code'].notna().any():
            return "D1 RIS CarriagewayType SectionCode"
        return "NULL (not in master_upc_project, no D1)"

    @property
    def carriageway_source(self):
        m = self.prj.master_project.get('carriageway')
        if m:
            return f"{m} (master_upc_project)"
        if self.d1_carriageway['carriageway'].notna().any():
            return "D1 RIS CarriagewayType"
        return "NULL (not in master_upc_project, no D1)"

    def _d1_section(self, ch, d):
        """D1 section code per chainage: nearest LRPMaster point, else the CarriagewayType SectionCode interval."""
        out = _take(self.d1_lrp, _nearest_point_idx(self.d1_lrp, ch, d), 'section_code')
        cw = self.d1_carriageway
        if not cw.empty and cw['section_code'].notna().any():
            alt = _take(cw, _containing_idx(cw, ch, d, 'section_code'), 'section_code')
            out = np.where(pd.isna(out), alt, out)
        return out

    def lookup(self, start_ch, lanes):
        """DataFrame aligned to inputs: nh_number, section_code, direction, pavement_type, carriageway."""
        q = pd.DataFrame({'ch': np.asarray(start_ch, float), 'dir': [lane_dir(l) for l in lanes]})
        u = q.drop_duplicates().reset_index(drop=True)
        parts = []
        P = self.pavement
        master = self.prj.master_project
        nh = self.prj.nh_number[0]                 # master -> D4 -> D2, one value for the survey
        if u.empty:
            return pd.DataFrame(columns=['nh_number', 'section_code', 'direction', 'pavement_type', 'carriageway'])
        for d, g in u.groupby(u['dir'].fillna(''), sort=False):
            ip = _sorted_interval_idx(P, g['ch'].values, d)
            r = g.copy()
            r['nh_number'] = nh
            ch = g['ch'].values
            # section_code / carriageway: master_upc_project, else optional D1, else NULL
            r['section_code'] = master.get('section_code') or self._d1_section(ch, d)
            cw = self.d1_carriageway
            r['carriageway'] = master.get('carriageway') or _take(cw, _containing_idx(cw, ch, d, 'carriageway'),
                                                                  'carriageway')
            r['ctx_direction'] = _take(P, ip, 'direction')
            r['pavement_type'] = _take(P, ip, 'pavement_type')
            parts.append(r)
        u = pd.concat(parts)
        out = q.merge(u, on=['ch', 'dir'], how='left')
        out['direction'] = out['dir'].where(out['dir'].notna(), out['ctx_direction'])
        return out[['nh_number', 'section_code', 'direction', 'pavement_type', 'carriageway']].replace({np.nan: None})

