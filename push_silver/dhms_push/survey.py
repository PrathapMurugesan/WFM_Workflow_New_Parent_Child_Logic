"""Which survey (UPC + phase + cycle) the silver files belong to, and how its rows are found in a table."""

import re

import pandas as pd

from . import config
from .project_ids import upc_key


def survey_of(frames: dict, folder: str) -> dict:
    """{'upc', 'phase', 'cycle', 'problems'} from the silver data (upc_code / upc, phase, cycle columns),
       with the folder path (Zone=… /Phase=… /Cycle=… /UPC=…) as a fallback. Every table must agree."""
    seen = {"upc": set(), "phase": set(), "cycle": set()}
    for df in frames.values():
        if df is None or df.empty:
            continue
        for col in config.UPC_COLUMNS:
            if col in df:
                seen["upc"] |= {str(v) for v in df[col].dropna().unique()}
                break
        for col in config.SURVEY_COLUMNS:
            if col in df:
                seen[col] |= {str(v).strip() for v in df[col].dropna().unique()}
    path = folder.replace("\\", "/")
    from_path = {"upc": (re.findall(r"UPC=([^/]+)", path) or [None])[-1],
                 "phase": (re.findall(r"Phase=(\d+)", path, re.I) or [None])[-1],
                 "cycle": (re.findall(r"Cycle=(\d+)", path, re.I) or [None])[-1]}
    out, problems = {}, []
    for k in ["upc", "phase", "cycle"]:
        vals = {v for v in seen[k] if v}
        keys = {upc_key(v) for v in vals} if k == "upc" else {re.sub(r"\D", "", v) or v for v in vals}
        if len(keys) > 1:
            problems.append(f"silver tables hold more than one {k}: {sorted(vals)}")
        out[k] = sorted(vals)[0] if vals else from_path[k]
        if out[k] is None:
            problems.append(f"{k} not found in the silver data or the folder path")
    if out["phase"] is not None:
        out["phase"] = re.sub(r"\D", "", str(out["phase"])) or out["phase"]
    if out["cycle"] is not None:
        out["cycle"] = re.sub(r"\D", "", str(out["cycle"])) or out["cycle"]
    out["problems"] = problems
    return out


def upc_underscore(upc) -> str:
    return re.sub(r"[-/\s]+", "_", str(upc).strip()).upper()


def scope_column(table: str, db_columns: list):
    """The column scope_sql finds the survey's rows by: the UPC column, or the SCOPE_BY_COLUMN column, or None."""
    ucol = next((c for c in config.UPC_COLUMNS if c in db_columns), None)
    if ucol:
        return ucol
    rule = config.SCOPE_BY_COLUMN.get(table)
    return rule[0] if rule and rule[0] in db_columns else None


def scope_values(conn, schema: str, table: str, db_columns: list, frame=None):
    """Every distinct value of the scope column in the table (+ the values of `frame`, the rows about to be
       inserted), read with a loose index scan: one index probe per distinct value, so it costs milliseconds
       even on tables of millions of rows. None when the column has no plain btree index (scope_sql then
       falls back to the regex condition, which reads the whole table)."""
    from sqlalchemy import text

    col = scope_column(table, db_columns)
    if col is None:
        return None
    fq = f'"{schema}"."{table}"'
    has_index = conn.execute(text("""
        SELECT 1 FROM pg_index i
        JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0]
        JOIN pg_class ic ON ic.oid = i.indexrelid JOIN pg_am am ON am.oid = ic.relam
        WHERE i.indrelid = CAST(:t AS regclass) AND a.attname = :c AND am.amname = 'btree'
          AND i.indpred IS NULL AND i.indisvalid LIMIT 1"""), {"t": fq, "c": col}).scalar()
    if not has_index:
        return None
    vals = {r[0] for r in conn.execute(text(f"""
        WITH RECURSIVE u(v) AS (
            (SELECT "{col}" FROM {fq} WHERE "{col}" IS NOT NULL ORDER BY "{col}" LIMIT 1)
            UNION ALL
            SELECT (SELECT "{col}" FROM {fq} WHERE "{col}" > u.v ORDER BY "{col}" LIMIT 1) FROM u WHERE u.v IS NOT NULL)
        SELECT v::text FROM u WHERE v IS NOT NULL"""))}
    if frame is not None and col in frame:
        vals |= {str(v) for v in frame[col].dropna().unique()}
    return sorted(vals)


def scope_sql(table: str, db_columns: list, survey: dict, style: str = "sqlalchemy", values=None):
    """(SQL condition, params) matching this survey's rows in a table, or None when the table has no UPC column.
       UPC compared without case / separators; phase and cycle as numbers in text, when the table has them.
       values = scope_values(...): the matching values are picked here and the condition becomes
       column = ANY(values), which uses the index (same rows as the regex condition, which reads the whole table).
       style 'sqlalchemy' → :name placeholders, 'psycopg2' → %(name)s."""
    ph = (lambda n: f":{n}") if style == "sqlalchemy" else (lambda n: f"%({n})s")
    ucol = next((c for c in config.UPC_COLUMNS if c in db_columns), None)
    if ucol is None:
        rule = config.SCOPE_BY_COLUMN.get(table)
        if rule and rule[0] in db_columns:
            def n(v):                                    # 1 / '1' / 1.0 -> '1'; unknown -> any number
                try:
                    return str(int(float(v)))
                except (TypeError, ValueError):
                    return "[0-9]+"
            value = rule[1].format(upc=upc_underscore(survey["upc"]), phase=n(survey.get("phase")),
                                   cycle=n(survey.get("cycle")))
            if values is not None:
                hit = [v for v in values if re.search(value, v)]
                return f'"{rule[0]}" = ANY({ph("scope_values")})', {"scope_values": hit}
            return f'"{rule[0]}"::text ~ {ph("scope_value")}', {"scope_value": value}
        return None
    if values is not None:
        key = upc_key(survey["upc"])
        parts = [f'"{ucol}" = ANY({ph("scope_values")})']
        params = {"scope_values": [v for v in values if upc_key(v) == key]}
    else:
        parts = [f"regexp_replace(lower(\"{ucol}\"::text), '[^0-9a-z]', '', 'g') = {ph('upc_key')}"]
        params = {"upc_key": upc_key(survey["upc"])}
    for c in config.SURVEY_COLUMNS:
        if c in db_columns and survey.get(c) is not None:
            parts.append(f"regexp_replace(\"{c}\"::text, '[^0-9]', '', 'g') = {ph(c)}")
            params[c] = str(survey[c])
    return " AND ".join(parts), params


def scope_note(table: str, db_columns: list) -> str:
    if not any(c in db_columns for c in config.UPC_COLUMNS) and table in config.SCOPE_BY_COLUMN:
        col, val = config.SCOPE_BY_COLUMN[table]
        return f"{col} matches {val} (this survey, + rows written before the phase / cycle id prefix)"
    used = [c for c in config.UPC_COLUMNS if c in db_columns][:1] + [c for c in config.SURVEY_COLUMNS if c in db_columns]
    missing = [c for c in config.SURVEY_COLUMNS if c not in db_columns]
    return ", ".join(used) + (f" (no {', '.join(missing)} column: ALL rows of the UPC)" if missing else "")
