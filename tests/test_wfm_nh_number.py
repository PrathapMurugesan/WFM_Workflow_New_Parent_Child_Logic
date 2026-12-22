"""NH number: master_upc_project -> D4 Defect Report 'NH Number' -> D2 Comparison 'NH Number' (CA, then IRC).
NH number never comes from D1 (D1 is only an optional section code / carriageway fallback)."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "silver")]
from common.project import Project  # noqa: E402

E = pd.DataFrame()


def nh(master=None, d4=E, ca=E, irc=E):
    obj = SimpleNamespace(master_project=master or {}, d4_long=d4, d2_ca=ca, d2_irc=irc, _main_nh=Project._main_nh)
    return Project.nh_number.func(obj)


class NhNumber(unittest.TestCase):
    D4 = pd.DataFrame({"lane": ["L1", "L1"], "nh_number": ["NH0052", "NH0052"]})
    CA = pd.DataFrame({"NH Number": ["NH-152", "NH-152"]})

    def test_master_first(self):
        value, src = nh({"nh_number": "NH-44"}, self.D4, self.CA)
        self.assertEqual(src, "master_upc_project")
        self.assertIn("44", value)

    def test_d4_when_master_has_none(self):
        value, src = nh({"nh_number": None}, self.D4, self.CA)
        self.assertEqual(src, "D4 Defect Report NH Number")
        self.assertIn("52", value)

    def test_d2_when_master_and_d4_have_none(self):
        d4 = pd.DataFrame({"lane": ["L1"], "nh_number": [None]})
        value, src = nh({}, d4, self.CA)
        self.assertEqual(src, "D2 CA NH Number")
        self.assertIn("152", value)
        value, src = nh({}, d4, E, pd.DataFrame({"NH Number": ["NH-8"]}))
        self.assertEqual(src, "D2 IRC NH Number")

    def test_none_anywhere(self):
        value, src = nh({}, pd.DataFrame({"lane": ["L1"]}), E)
        self.assertIsNone(value)

    def test_silver_reads_d1_only_for_section_and_carriageway(self):
        # D1 readers: LRPMaster (section code) and CarriagewayType only - no pavement, no NH, no survey date
        self.assertEqual(sorted(n for n in vars(Project) if n.startswith("d1_")), ["d1_carriageway", "d1_lrp"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
