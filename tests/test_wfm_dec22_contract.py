"""Offline regression checks. Run: python tests/test_wfm_dec22_contract.py"""
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from types import SimpleNamespace
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT/'gold/src'), str(ROOT/'silver'), str(ROOT/'bronze')]
from nsv.required import required_errors
from common.project import Project
from common.finalize import build_pci, apply_pci
from ris_kpi.config import RisView
from ris_kpi.ris_view.incremental import replace_calculated_surveys, preserve_view_timestamps, TABLE_SURVEY, RIS_VIEW_KEY, RIS_VIEW_UPDATE
from ris_kpi.ris_trends.kpi_metrics import average_pci
from wfm_flow.report_storage import optional_wfm_file
import importlib.util

def manifest(d, workbook, sheet, name="", has_data=True):
    return {"deliverable":d, "workbooks":{workbook:{"sheets":{sheet:{
        "status":"saved", "sheet_name":name, "empty_check":{"has_data":has_data}}}}}}

class WfmContract(unittest.TestCase):
    def test_d1_optional(self):
        # D1 is optional: pavement type comes from the D4 Data Sheet (Flexible/Rigid)
        self.assertEqual(required_errors(manifest("d1","ris","pavementtype")), [])
        self.assertEqual(required_errors(manifest("d1","ris","pavementtype",has_data=False)), [])
        self.assertEqual(required_errors({"deliverable":"d1","workbooks":{}}), [])
    def test_d4_only_defect_report(self):
        self.assertEqual(required_errors(manifest("d4","defect_report","data_sheet")), [])
        self.assertTrue(required_errors(manifest("d4","crri_pci","highways")))
    def test_d2_applicable_standard(self):
        ca = manifest("d2","comparison","comparison_ca","Comparison as per CA")
        irc = manifest("d2","comparison","comparison_irc","Comparison as per IRC")
        with patch.dict(os.environ, {"NSV_D2_STANDARD":"IRC"}):
            self.assertTrue(required_errors(ca))
            self.assertEqual(required_errors(irc), [])
        with patch.dict(os.environ, {"NSV_D2_STANDARD":""}):
            self.assertEqual(required_errors(ca), [])
            self.assertEqual(required_errors(irc), [])
        with patch.dict(os.environ, {"NSV_D2_STANDARD":"CA"}):
            self.assertTrue(required_errors(manifest("d2","comparison","comparison_ca","Comparison as per IRC")))
    def test_optional_file_reference(self):
        self.assertTrue(optional_wfm_file("D3/1234567890-GIS.zip"))
        self.assertTrue(optional_wfm_file("D4/1234567890-CRRI_PCI.xlsm"))
        self.assertTrue(optional_wfm_file("D4/1234567890-Crack_images.zip"))
        self.assertFalse(optional_wfm_file("D4/Defect Report_DHMS.xlsx"))
        # D1 is optional (pavement type from D4): a missing D1 file never holds the survey back
        self.assertTrue(optional_wfm_file("D1/RIS template.xlsx"))
        self.assertTrue(optional_wfm_file("D1/1234567890-LRMS_DataTemplate.xlsx"))
        self.assertFalse(optional_wfm_file("D2/1234567890-Comparison as per CA.xlsm"))
    def test_pci_skipped_and_null(self):
        p=SimpleNamespace(pci_sheet_available=False)
        lookup=build_pci(p)
        self.assertTrue(all(x.empty for x in lookup.values()))
        p.pci_lookup=lookup
        rows=apply_pci(pd.DataFrame({"lane":["L1"],"start_chainage":[0]}),"master_roughness_parent",p)
        self.assertTrue(rows.pci.isna().all())
    def test_pci_reference_gate(self):
        with TemporaryDirectory() as d:
            path=Path(d); (path/"d4").mkdir()
            pd.DataFrame({"value":[1]}).to_csv(path/"d4/d4_defect_report_data_sheet.csv",index=False)
            self.assertFalse(Project(str(path)).pci_sheet_available)
            pd.DataFrame({"value":[1]}).to_csv(path/"d4/d4_crri_pci_highways.csv",index=False)
            self.assertTrue(Project(str(path)).pci_sheet_available)
    def test_pci_formula_kept_when_reference_present(self):
        p=SimpleNamespace(pci_sheet_available=True, d4_long=pd.DataFrame({"lane":["L1"],"start_chainage":[0],"rav_area":[0.0],"patch_area":[0.0]}))
        crack=pd.DataFrame({"lane":["L1"],"start":[0],"crack_pct":[10.]})
        pot=pd.DataFrame({"lane":["L1"],"start":[0],"area":[1.]})
        with patch("common.finalize.cracking_rows",return_value=crack), patch("common.finalize.pothole_rows",return_value=pot), patch("common.finalize.linear_rows",return_value=pd.DataFrame()):
            lookup=build_pci(p)
        from config import PCI_WEIGHTS
        self.assertAlmostEqual(lookup[10].iloc[0],100-100*(PCI_WEIGHTS["cracking_pct"]+PCI_WEIGHTS["pothole_area"]),places=4)
    def test_status_table_policy(self):
        # Cracking: no status table (not a KPI defect); Pothole: status table, counted on breach_flag == 1
        self.assertTrue(all("crack" not in k for k in RisView.STATUS_TABLES))
        self.assertIn("master_pothole", RisView.STATUS_TABLES)
    def test_replace_scoped_legacy_rows(self):
        base=pd.DataFrame({"upc":["N/1","N/1","N/2"],"phase":["1"]*3,"cycle":["1"]*3,"defect_detected_on":["2026-12-01"]*3,"defect_type":["Cracking","Total","Pothole"],"total_defects_ca":[6,10,7]})
        fresh=base.iloc[[1]].assign(total_defects_ca=4)
        out=replace_calculated_surveys(base,fresh,TABLE_SURVEY,"RIS")
        self.assertEqual(out.total_defects_ca.tolist(),[7,4])
        self.assertEqual(out.defect_type.tolist(),["Pothole","Total"])
        self.assertEqual(len(replace_calculated_surveys(out,fresh,TABLE_SURVEY,"RIS")),2)
    def test_preserve_ids(self):
        old=pd.DataFrame({**{key:["1"] for key in RIS_VIEW_KEY},**{v:["5"] for v in RIS_VIEW_UPDATE},"id":["old"],"created_at":["old-date"],"updated_at":["old-date"]})
        fresh=old.assign(id="new",created_at="new-date",updated_at="new-date")
        out=preserve_view_timestamps(old,fresh,RIS_VIEW_KEY,RIS_VIEW_UPDATE)
        self.assertEqual(out.id.iloc[0],"old")
        self.assertEqual(out.updated_at.iloc[0],"old-date")
        out=preserve_view_timestamps(old,fresh.assign(total_defects_ca="4"),RIS_VIEW_KEY,RIS_VIEW_UPDATE)
        self.assertEqual(out.updated_at.iloc[0],"new-date")
    def test_pci_gold_null(self):
        from ris_kpi.ris_trends.kpi_metrics import PCI_KEYS
        inp=pd.DataFrame({key:["x"] for key in PCI_KEYS}).assign(pci=None)
        self.assertTrue(average_pci(inp).pci_value.isna().all())

# Exercise actual existing Gold tests (the test functions do not require pytest fixtures).
spec=importlib.util.spec_from_file_location("new_logic", ROOT/"gold/tests/test_new_logic.py")
mod=importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
for name in dir(mod):
    if name.startswith("test_"):
        setattr(WfmContract,name,staticmethod(getattr(mod,name)))

if __name__=="__main__":
    unittest.main(verbosity=2)
