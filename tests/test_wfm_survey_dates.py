"""Survey dates: start = WFM schedule (NSV_SURVEY_START_DATE), else D2 'Inputs (Thresholds)' 'Date of Survey';
end = WFM schedule (NSV_SURVEY_END_DATE) ONLY. Never master_upc_project, the D2 comparison sheets, the tracker, D4
or D1. detected_on / defect_id / display_id use the end date. No end date -> Silver stops."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "silver")]
from common.project import Project  # noqa: E402

EMPTY = pd.DataFrame()
CELLS = {"sheet_name": "Inputs (Thresholds)", "cells": [
    {"cell": "A2", "value": "Name of Survey Agency"}, {"cell": "C2", "value": "M/s X"},
    {"cell": "E3", "value": "Date of Survey"}, {"cell": "G3", "value": "2026-10-04 00:00:00"},
    {"cell": "A7", "value": "Roughness"}, {"cell": "C7", "value": 2400}]}


def fake(cells=None, master=None, d2_ca=EMPTY):
    tmp = tempfile.mkdtemp()
    if cells is not None:
        Path(tmp, "meta").mkdir()                    # Bronze writes it to d2/meta/
        Path(tmp, "meta", "d2_comparison_inputs_thresholds_cells.json").write_text(json.dumps(cells))
    obj = SimpleNamespace(master_project=master or {}, d2_ca=d2_ca, d2_irc=EMPTY, potholes_src=EMPTY, d1_lrp=EMPTY,
                          d_dirs={"d2": tmp}, find_files=lambda *a, **k: [])
    obj.inputs_survey_date = Project.inputs_survey_date.func(obj)
    return obj


def date_range(obj):
    return Project.survey_date_range.func(obj)


class SurveyDates(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {}, clear=False)
        self.env.start()
        for k in ("NSV_SURVEY_START_DATE", "NSV_SURVEY_END_DATE"):
            os.environ.pop(k, None)

    def tearDown(self):
        self.env.stop()

    def test_wfm_schedule_first(self):
        os.environ.update(NSV_SURVEY_START_DATE="2026-11-01", NSV_SURVEY_END_DATE="2026-11-05")
        s, e, how = date_range(fake(CELLS))
        self.assertEqual((str(s), str(e)), ("2026-11-01", "2026-11-05"))

    def test_inputs_thresholds_gives_start_only(self):
        s, e, how = date_range(fake(CELLS))
        self.assertEqual(str(s), "2026-10-04")
        self.assertIsNone(e)                                  # end date only from the WFM schedule
        self.assertIn("G3", how)

    def test_wfm_end_with_inputs_start(self):
        os.environ["NSV_SURVEY_END_DATE"] = "2026-10-09"
        s, e, how = date_range(fake(CELLS))
        self.assertEqual((str(s), str(e)), ("2026-10-04", "2026-10-09"))

    def test_master_and_comparison_sheet_never_used(self):
        d2 = pd.DataFrame({"Survey Date": ["2026-04-01"]})
        s, e, how = date_range(fake(None, {"survey_start_date": "2026-01-01", "survey_end_date": "2026-01-02"}, d2))
        self.assertIsNone(s)
        self.assertIsNone(e)

    def test_tracker_dates_ignored(self):
        obj = SimpleNamespace(
            _tracker_raw={"survey_start_date": pd.Timestamp("2020-01-01").date(),
                          "survey_end_date": pd.Timestamp("2020-01-02").date(),
                          "defect_standards": {"roughness": {"standard": "CA"}}, "found": True},
            survey_date_range=(pd.Timestamp("2026-06-01").date(), pd.Timestamp("2026-06-04").date(), "x"),
            data_standards={"roughness": {"standard": "CA"}})
        ctx = Project.tracker_ctx.func(obj)
        self.assertEqual((str(ctx["survey_start_date"]), str(ctx["survey_end_date"])), ("2026-06-01", "2026-06-04"))
        obj.survey_date_range = (pd.Timestamp("2026-06-01").date(), None, "none")
        ctx = Project.tracker_ctx.func(obj)
        self.assertEqual(str(ctx["survey_start_date"]), "2026-06-01")
        self.assertIsNone(ctx["survey_end_date"])             # never filled from the start date

    def test_defect_id_and_display_id_use_survey_end_date(self):
        obj = SimpleNamespace(tracker_ctx={"survey_start_date": pd.Timestamp("2026-06-01").date(),
                                           "survey_end_date": pd.Timestamp("2026-06-04").date()},
                              run_ts=pd.Timestamp("2030-01-01"))
        obj.survey_ts = Project.survey_ts.func(obj)
        self.assertEqual(Project.survey_date_str.fget(obj), "040626")
        obj.survey_date_str = Project.survey_date_str.fget(obj)
        self.assertEqual(Project.display_id_date_str.fget(obj), "040626")


if __name__ == "__main__":
    unittest.main(verbosity=2)
