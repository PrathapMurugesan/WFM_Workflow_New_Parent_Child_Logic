"""silver: a survey without cracking data (D4 'Cracking Lane Area (%)' empty, no NSV cracks sheet) whose D2 CA cracking
interval is not 100 m (e.g. 1000 m) gives an empty master_cracking_as_per_ca, not KeyError: 'lane'."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "silver"))

import tables.master_cracking_ca as mca  # noqa: E402
from test_d4_file_names import data_sheet, project  # noqa: E402


def test_no_cracking_data_at_a_1000m_ca_interval_gives_an_empty_table(tmp_path, monkeypatch):
    ds = data_sheet()
    ds[[c for c in ds.columns if "Cracking" in c]] = None
    prj = project(tmp_path, {"d4_defect_report_data_sheet.csv": ds})
    monkeypatch.setattr(mca, "cracking_ca_interval", lambda prj: (1000, "D2 CA interval"))
    out = mca.build(prj)                                       # before: KeyError: 'lane' in _rows_at_interval
    assert out is None or out.empty


def test_every_output_table_has_a_schema():
    import config
    from common.schema import has_schema
    names = [config.OUTPUT_NAMES.get(k, k) for k in config.OUTPUT_TABLES]
    assert [n for n in names if not has_schema(n)] == []


def test_a_table_without_rows_is_still_written_with_all_its_columns(tmp_path):
    """No cracking (or any other defect) in a survey: the file is written, 0 rows, every column -> gold reads it."""
    import pandas as pd
    import pyarrow.parquet as pq
    import config
    from common.output import run_table
    from common.schema import column_names

    class Prj:
        out_dir = str(tmp_path)

    for table in ("master_cracking_as_per_ca", "master_cracking_10m", "master_pothole"):
        run_table(table, lambda prj: pd.DataFrame(), Prj(), write=True, apply_finalize=False,
                  folder=config.HIERARCHY_FOLDER)
        base = tmp_path / config.HIERARCHY_FOLDER / table
        if config.WRITE_PARQUET:
            pf = pq.ParquetFile(f"{base}.parquet")
            assert pf.metadata.num_rows == 0 and pf.schema_arrow.names == column_names(table)
            assert {"id", "lane", "display_defect_id", "upc"} <= set(pf.schema_arrow.names)
        if config.WRITE_CSV:
            assert list(pd.read_csv(f"{base}.csv").columns) == column_names(table)
