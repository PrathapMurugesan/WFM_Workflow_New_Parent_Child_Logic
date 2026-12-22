"""section_code / carriageway: master_upc_project, else optional D1 (LRPMaster nearest LRP / CarriagewayType
interval), else NULL. Pavement type and NH number never come from D1."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "silver")]
from common.road import RoadContext  # noqa: E402

PAV = pd.DataFrame({"start": [0.0, 10.0, 0.0, 10.0], "end": [10.0, 20.0, 10.0, 20.0], "nh_number": None,
                    "section_code": None, "direction": ["Increasing", "Increasing", "Decreasing", "Decreasing"],
                    "pavement_type": ["Asphalt", "Asphalt", "Cement Concrete", "Cement Concrete"]})
LRP = pd.DataFrame({"NH Number": ["NH52"] * 2, "Chainage": [0, 15], "Direction": ["Increasing"] * 2,
                    "Section Code": ["SEC-A", "SEC-B"]})
CW = pd.DataFrame({"NHNumber": ["NH52"], "SectionCode": ["SEC-CW"], "StartChainage": [0], "EndChainage": [20],
                   "CarriagewayType": ["4 Lane Divided"]})
E = pd.DataFrame()


def road(master=None, lrp=E, cw=E):
    prj = SimpleNamespace(master_project=master or {}, d1_lrp=lrp, d1_carriageway=cw, d4_pavement=PAV,
                          nh_number=("NH-52", "D4"))
    return RoadContext(prj)


class SectionCarriageway(unittest.TestCase):
    def test_master_first(self):
        r = road({"section_code": "M-SEC", "carriageway": "M-CW"}, LRP, CW).lookup([0, 12], ["L1", "R1"])
        self.assertEqual(r.section_code.tolist(), ["M-SEC", "M-SEC"])
        self.assertEqual(r.carriageway.tolist(), ["M-CW", "M-CW"])

    def test_d1_when_master_has_none(self):
        r = road({}, LRP, CW).lookup([0, 12], ["L1", "L1"])
        self.assertEqual(r.section_code.tolist(), ["SEC-A", "SEC-B"])          # nearest LRP
        self.assertEqual(r.carriageway.tolist(), ["4 Lane Divided"] * 2)
        self.assertEqual(r.pavement_type.tolist(), ["Asphalt", "Asphalt"])     # pavement still D4
        self.assertEqual(r.nh_number.tolist(), ["NH-52", "NH-52"])             # NH never D1

    def test_carriageway_section_when_no_lrp(self):
        r = road({}, E, CW).lookup([5], ["R1"])
        self.assertEqual(r.section_code.tolist(), ["SEC-CW"])

    def test_null_without_master_and_d1(self):
        r = road({}, E, E).lookup([5, 15], ["L1", "R1"])
        self.assertTrue(r.section_code.isna().all())
        self.assertTrue(r.carriageway.isna().all())
        self.assertEqual(r.pavement_type.tolist(), ["Asphalt", "Cement Concrete"])

    def test_outside_d1_carriageway_is_null(self):
        r = road({}, E, CW).lookup([500], ["L1"])
        self.assertIsNone(r.carriageway.iloc[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
