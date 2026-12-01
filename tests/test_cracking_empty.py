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
