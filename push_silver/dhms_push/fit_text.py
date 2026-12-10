"""--fit-text COL[,COL]: make list-like text values (e.g. image_name 'a.jpg, b.jpg, …') fit the database column.

Only values LONGER than the column's character varying(n) are changed: the names are split on , or ; and
repeated names dropped (nothing lost); if the value is still too long, whole names are kept up to n characters
and the rest dropped (never a name cut in half). Each changed row is reported as a WARNING with the count.
"""

import re

import numpy as np

from . import config

_SPLIT = re.compile(r"\s*[,;]\s*")


def _names(v):
    items = list(v) if isinstance(v, (list, tuple, np.ndarray)) else _SPLIT.split(str(v))
    seen, out = set(), []
    for x in (str(i).strip() for i in items):
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out


def fit(v, n: int, sep: str = config.LIST_SEPARATOR):
    """(new value, 'dedup' | 'cut' | None)."""
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return v, None
    text = sep.join(str(x) for x in v) if isinstance(v, (list, tuple, np.ndarray)) else str(v)
    if len(text) <= n:
        return v, None
    names = _names(v)
    joined = sep.join(names)
    if len(joined) <= n:
        return joined, "dedup"
    keep = []
    for x in names:
        if len(sep.join(keep + [x])) > n:
            break
        keep.append(x)
    return sep.join(keep), "cut"


def fit_frame(table: str, df, tdef, columns: list) -> tuple:
    """(frame, issues). Changes only the given columns that are character varying(n) in the database."""
    issues = []
    if df is None or not tdef.exists:
        return df, issues
    by_name = {c["name"]: c for c in tdef.columns}
    for col in columns:
        c = by_name.get(col)
        if col not in df.columns or c is None or not c.get("max_length"):
            continue
        n = int(c["max_length"])
        res = df[col].map(lambda v: fit(v, n))
        kinds = res.map(lambda r: r[1])
        if kinds.notna().any():
            df = df.copy()
            df[col] = res.map(lambda r: r[0])
            for kind, k in kinds.value_counts().items():
                what = ("repeated names removed, now fits" if kind == "dedup"
                        else f"still too long after removing repeats: whole names kept up to {n} characters, the rest dropped")
                issues.append({"table": table, "severity": "WARNING", "column": col,
                               "issue": f"--fit-text: value longer than {c['type']}: {what}", "rows": int(k)})
    return df, issues
