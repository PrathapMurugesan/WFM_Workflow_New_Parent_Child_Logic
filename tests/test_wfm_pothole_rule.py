"""master_pothole: breach_flag = is_defect = area >= 0.1 sq m AND max depth >= 100 mm; depths kept as columns;
the condition is written in 'measures'. Avg depth is read from 'Average Depth (in mm)' (bronze: 'Average Depth')."""
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "silver")]
from tables.master_pothole import pothole_is_defect, POTHOLE_CONDITION  # noqa: E402
from common.defects import _potholes_from_nhai_one  # noqa: E402
from common.hierarchy import POTHOLE_COLUMNS  # noqa: E402


EXPECTED = """id collection_name defect_base level standard defect_id display_defect_id source_defect_id parent_id record_id
upc upc_code nh_number section_code zone phase cycle source_system sources defect_type type_of_defect category severity
pavement_type pci lane breach_flag metric_name metric_value threshold_name threshold_value total_children length_m
area_sqm start_chainage end_chainage defect_chainage start_lat start_long end_lat end_long defect_lat defect_long
datetime observed_at survey_start_date survey_end_date image_name image_url image_urls remarks is_duplicate nsv dams
dashcam dlm project_details created_at updated_at side carriageway direction parent_start_chainage
parent_end_chainage reporting_interval_m segment_count iri_condition rating_ca rating_irc defect_type_filter
has_standard_defect standard_flags thresholds measures run_date detected_on project_id region_id piu_id state_id
zone_id contractor_id ae_ie_id affected_length total_length affected_length_ca affected_length_irc road_condition
max_depth_mm avg_depth_mm is_defect""".split()


class PotholeRule(unittest.TestCase):
    def test_boundaries(self):
        area = [0.1, 0.2, 0.09, 0.5, None, 0.3]
        depth = [100, 99.9, 150, None, 200, 100.5]
        self.assertEqual(list(pothole_is_defect(area, depth)), [1, 0, 0, 0, 0, 1])

    def test_condition_text(self):
        self.assertEqual(POTHOLE_CONDITION, "area_sqm >= 0.1 and max_depth_mm >= 100")

    def test_columns_in_dlm_table(self):
        for c in ("max_depth_mm", "avg_depth_mm", "is_defect", "breach_flag", "measures"):
            self.assertIn(c, POTHOLE_COLUMNS)
        # the agreed list: 91 names in this order
        self.assertEqual(POTHOLE_COLUMNS, EXPECTED)

    def test_bronze_csv_depths(self):
        src = pd.DataFrame({"UPC": ["N/1"], "Datetime": ["2026-10-04"], "NH No.": ["NE0005"], "Chainage": [166404],
                            "FROM_CH_KM": [166], "FROM_CH_M": [404], "TO_CH_KM": [None], "TO_CH_M": [None],
                            "SIDE": ["LHS"], "TYPE OF DEFECT": ["Potholes"], "Lane No.": ["L1"], "Area": [0.023],
                            "Max Depth": [17.6], "Average Depth": [6.0], "Severity": ["Low"],
                            "Latitude": [30.08], "Longitude": [76.06]})
        rows = _potholes_from_nhai_one(SimpleNamespace(potholes_src=src))
        self.assertEqual((rows["start"][0], rows["area"][0], rows["max_depth"][0], rows["avg_depth"][0]),
                         (166404, 0.023, 17.6, 6.0))


if __name__ == "__main__":
    unittest.main(verbosity=2)
