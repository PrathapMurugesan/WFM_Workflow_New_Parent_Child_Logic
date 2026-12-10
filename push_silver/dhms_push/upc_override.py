"""--upc: push silver under another UPC than the one written in it.

Some surveys were processed as one combined UPC (folder UPC=N_02017_04002_RJ_N_02017_04003_GJ, upc_code
N_02017_04002_RJ_N_02017_04003_GJ, upc N/02017/04002/RJ/N/02017/04003/GJ) that the project master does not
know. --upc N/02017/04002/RJ replaces the silver UPC, in its underscore and slash forms, in the UPC columns,
project_id and every id column, so the master lookup, the replace scope and --prefix-ids all use the new UPC.
"""

import re

import pandas as pd

from .id_prefix import ID_COLUMNS
from .survey import upc_underscore

COLUMNS = ["upc_code", "upc", "project_id"] + ID_COLUMNS


def slash(upc: str) -> str:
    return upc_underscore(upc).replace("_", "/")


def override_upc(frames: dict, old: str, new: str) -> dict:
    """{table: cells changed}. Changes the frames in place."""
    raw = str(old).strip()
    forms = {upc_underscore(old), slash(old), raw, raw.replace("/", "_"), raw.replace("_", "/")}
    pairs = sorted(((o, slash(new) if "/" in o else upc_underscore(new)) for o in forms if o),
                   key=lambda t: -len(t[0]))               # longest first: the full survey UPC before parts of it
    pats = [(re.compile(rf"(?<![A-Za-z0-9]){re.escape(o)}(?![A-Za-z0-9-])"), n) for o, n in pairs]
    changed = {}
    for table, df in frames.items():
        if df is None or df.empty:
            continue
        n = 0
        for col in COLUMNS:
            if col not in df.columns:
                continue
            s = df[col]
            is_str = s.map(lambda v: isinstance(v, str))
            if not is_str.any():
                continue

            def sub(v):
                for p, rep in pats:
                    v = p.sub(rep, v)
                return v

            out = s.copy()
            out[is_str] = s[is_str].map(sub)
            n += int((out[is_str] != s[is_str]).sum())
            df[col] = out
        if n:
            changed[table] = n
    return changed
