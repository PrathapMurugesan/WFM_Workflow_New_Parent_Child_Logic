"""--prefix-ids: give the ids of silver built before the phase / cycle id prefix a survey-unique form.

Old silver ids carry only the UPC ({UPC}_LHS_36000_37000, {UPC}_master_rutting_parent_LHS_36000,
D/100125/N/{UPC}/36010/Rutting/3602), so cycle 1 and cycle 2 of one UPC have the SAME ids and the second push
hits the primary key / unique defect_id of the first. The UPC inside the id columns becomes {UPC}_P{phase}C{cycle}
(the form the current silver writes, silver/common/project.py id_prefix) wherever it is not followed by a phase
already (_P1C2 / _P1_C2 ids stay as they are). Every id column of every table is changed the same way, so the
parent / child links keep matching. upc / upc_code / project_id and every other column stay as they are.
"""

import re

import pandas as pd

ID_COLUMNS = ["id", "parent_id", "record_id", "source_defect_id", "defect_id"]


def prefix_ids(frames: dict, survey: dict) -> dict:
    """{table: rows changed}. Changes the frames in place."""
    upc = re.sub(r"[-/\s]+", "_", str(survey.get("upc") or "")).upper()
    phase, cycle = str(survey.get("phase") or ""), str(survey.get("cycle") or "")
    if not upc or not phase.isdigit() or not cycle.isdigit():
        return {}
    pat = re.compile(rf"(?<![A-Za-z0-9]){re.escape(upc)}(?!_P\d)(?![A-Za-z0-9])")
    new = f"{upc}_P{phase}C{cycle}"
    changed = {}
    for table, df in frames.items():
        if df is None or df.empty:
            continue
        n = 0
        for col in ID_COLUMNS:
            if col not in df.columns:
                continue
            s = df[col]
            is_str = s.map(lambda v: isinstance(v, str))
            if not is_str.any():
                continue
            out = s.copy()
            out[is_str] = s[is_str].map(lambda v: pat.sub(new, v))
            diff = int((out[is_str] != s[is_str]).sum())
            if diff:
                df[col] = out
                n = max(n, diff)
        if n:
            changed[table] = n
    return changed
