"""Bulk load with Postgres COPY instead of INSERT ... VALUES (push.py --copy).

Takes the same rows rows_for_insert builds (same columns, same converted values) and streams them as
COPY text format, so the database parses every value with the column's own input function, exactly as it
does for the quoted literals INSERT sends. A table that needs the DEFAULT keyword in some row (NULL in a
NOT NULL column with a default) cannot be COPYed and goes through INSERT ... VALUES as before.
"""

import io
import json
from datetime import date, datetime, time

from psycopg2.extensions import AsIs
from psycopg2.extras import Json, execute_values

CHUNK_ROWS = 50_000          # rows per COPY call: keeps the text buffer small


def _esc(s: str) -> str:
    return (s.replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n").replace("\r", "\\r"))


def _array_item(x) -> str:
    if x is None:
        return "NULL"
    if isinstance(x, list):
        return _array(x)
    if isinstance(x, bool):
        return "t" if x else "f"
    s = x.isoformat() if isinstance(x, (date, datetime, time)) else str(x)
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _array(v: list) -> str:
    return "{" + ",".join(_array_item(x) for x in v) + "}"


def _field(v) -> str:
    if v is None:
        return "\\N"
    if isinstance(v, bool):
        return "t" if v else "f"
    if isinstance(v, Json):
        return _esc(json.dumps(v.adapted))
    if isinstance(v, list):
        return _esc(_array(v))
    if isinstance(v, datetime):
        return v.isoformat(sep=" ")
    if isinstance(v, (date, time)):
        return v.isoformat()
    if isinstance(v, float):
        return repr(v)
    return _esc(str(v))


def needs_insert(data: list) -> bool:
    return any(isinstance(x, AsIs) for row in data for x in row)


def load(cur, schema: str, table: str, cols: list, data: list, page_size: int) -> str:
    """Write the rows; returns 'copy' or 'insert' (the method used)."""
    col_sql = ", ".join(f'"{c}"' for c in cols)
    if needs_insert(data):
        execute_values(cur, f'INSERT INTO "{schema}"."{table}" ({col_sql}) VALUES %s', data, page_size=page_size)
        return "insert"
    sql = f'COPY "{schema}"."{table}" ({col_sql}) FROM STDIN'
    for i in range(0, len(data), CHUNK_ROWS):
        buf = io.StringIO()
        for row in data[i:i + CHUNK_ROWS]:
            buf.write("\t".join(_field(x) for x in row))
            buf.write("\n")
        buf.seek(0)
        cur.copy_expert(sql, buf)
    return "copy"
