"""silver: bronze saves sheets that are not in its config as '<file>_extra_<sheet>'. They match the name words of
the D4 deliverables ('defect_report', 'pothole') but are never read as one (they lack the columns: KeyError: None)."""
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "silver"))

from common.defects import _potholes_from_nhai_one  # noqa: E402
from common.project import Project  # noqa: E402

LANES = ["L1", "R1"]


def data_sheet(n=3):
    d = {"NH Number": ["NH1"] * n, "Chainage | Start": [1000 + 10 * i for i in range(n)],
         "Chainage | End": [1010 + 10 * i for i in range(n)]}
    for lane in LANES:
        d[f"Roughness IRI @ 10 mtr | {lane}"] = [2.0] * n
        d[f"Rut Depth @ 10 mtr | {lane}"] = [3.0] * n
        d[f"Cracking Lane Area (%) @ 10 mtr | {lane}"] = [1.0] * n
    return pd.DataFrame(d)


def potholes():
    return pd.DataFrame({"UPC": ["N/1"] * 2, "Datetime": ["2026-10-18"] * 2, "Chainage": [1005, 1015],
                         "FROM_CH_KM": [1, 1], "FROM_CH_M": [5, 15], "Lane No.": ["L1", "R1"],
                         "Area (in Sq m)": [0.5, 1.0], "Severity": ["High", "Low"]})


def extra_potholes():
    return potholes().drop(columns=["Chainage", "FROM_CH_KM", "FROM_CH_M"])


def project(tmp_path, files):
    root = tmp_path / "UPC=N_1"
    for sub in ("d1", "d2", "d4"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    for name, df in files.items():
        df.to_csv(root / "d4" / name, index=False)
    return Project(str(root))


def test_extra_defect_report_sheet_is_not_read(tmp_path):
    prj = project(tmp_path, {"d4_defect_report_data_sheet.csv": data_sheet(),
                             "d4_defect_report_extra_summary.csv": pd.DataFrame({"Parameter": ["Roughness"]})})
    long = prj.d4_long                                         # before: KeyError: None
    assert sorted(long["lane"].unique()) == LANES and len(long) == 6


def test_extra_pothole_sheet_is_not_read(tmp_path):
    prj = project(tmp_path, {"d4_defect_report_data_sheet.csv": data_sheet(),
                             "d4_extra_nsv_nhai_one_format_l1_extra_potholes.csv": extra_potholes(),
                             "d4_nhai_one_potholes.csv": potholes()})
    assert len(prj.potholes_src) == 2
    assert prj.sources_used["D4 NHAI One potholes"].startswith("d4_nhai_one_potholes.csv")


def test_only_an_extra_pothole_sheet_means_no_potholes(tmp_path):
    prj = project(tmp_path, {"d4_defect_report_data_sheet.csv": data_sheet(),
                             "d4_extra_nsv_nhai_one_format_l1_extra_potholes.csv": extra_potholes()})
    assert prj.potholes_src.empty
    assert _potholes_from_nhai_one(prj).empty                  # before: KeyError: None
