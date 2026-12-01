"""Column schema of every output table (silver/output_schema.json), used to write a table that has no rows.

A survey without data of a defect (e.g. no cracking in D4) still gets the file - 0 rows, every column with its
type - so gold and everything else that reads silver finds the table and its columns (values NULL / 0 there).

The schema is taken from a full silver run with data in every table. Refresh it after a change of the columns:
    cd silver && python -m common.schema <a UPC output folder>/dlm_kpi_new
"""
import json
import os
import sys

import pyarrow as pa

SCHEMA_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'output_schema.json')
_cache = {}


def _arrow_type(name):
    if name.startswith('list<'):
        return pa.list_(pa.string())
    if name == 'null':                       # all-NULL column in the run the schema came from → text
        return pa.string()
    return pa.type_for_alias(name)


def load_schema():
    if 'all' not in _cache:
        try:
            with open(SCHEMA_FILE, encoding='utf-8') as fh:
                _cache['all'] = json.load(fh)
        except FileNotFoundError:
            _cache['all'] = {}
    return _cache['all']


def has_schema(table):
    return table in load_schema()


def empty_arrow(table):
    """0-row arrow table with the columns and types of `table` (None when the table has no schema)."""
    cols = load_schema().get(table)
    if not cols:
        return None
    return pa.schema([(c, _arrow_type(t)) for c, t in cols]).empty_table()


def column_names(table):
    return [c for c, _ in load_schema().get(table, [])]


def write_schema(folder):
    """output_schema.json from the .parquet tables in `folder` (a dlm_kpi_new folder of a full run)."""
    import pyarrow.parquet as pq
    out = {}
    for f in sorted(os.listdir(folder)):
        if f.endswith('.parquet'):
            s = pq.read_schema(os.path.join(folder, f))
            out[f[:-len('.parquet')]] = [[n, str(t)] for n, t in zip(s.names, s.types)]
    with open(SCHEMA_FILE, 'w', encoding='utf-8') as fh:
        json.dump(out, fh, indent=1)
    print(f"{SCHEMA_FILE}: {len(out)} tables ({', '.join(out)})")


if __name__ == '__main__':
    if len(sys.argv) != 2 or not os.path.isdir(sys.argv[1]):
        sys.exit("usage: python -m common.schema <UPC output folder>/dlm_kpi_new")
    write_schema(sys.argv[1])
