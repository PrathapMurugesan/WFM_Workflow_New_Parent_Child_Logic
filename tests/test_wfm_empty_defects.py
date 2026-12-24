"""Local end-to-end regression: header-only Silver outputs + zero RIS KPI rows.
Uses synthetic Bronze CSVs and non-production DB fixtures; no AWS or database writes.
"""
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
UPC = "N/00001/00001/HR"
DATE = "2026-12-02"


def csv(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(data).to_csv(path, index=False)


def run(cmd, cwd, env):
    r = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)
    if r.returncode:
        print(r.stdout, r.stderr, sep="\n")
        raise AssertionError(f"run failed ({r.returncode}): {cmd}")
    return r.stdout


def fixture(home):
    bronze = home / "bronze/Zone=A/Phase=1/Cycle=1/UPC=N_00001_00001_HR"
    # no D1 at all: D1 is optional, pavement type comes from the D4 Data Sheet Flexible/Rigid columns
    csv(bronze / "d2/d2_comparison_comparison_ca.csv", {"Chainage | Start":[0],
        "Current Cycle | Roughness BI | Reporting Interval":[100],
        "Current Cycle | Rut Depth | Reporting Interval":[100],
        "Roughness limit":[2000],"Rutting limit":[10]})
    csv(bronze / "d4/d4_crri_pci_highways.csv", {"PCI":[80]})
    db = home / "input_data/raw_db_tables"
    csv(db/"master_upc_project.csv", {"upc":[UPC],"id":["project-1"],"length_km":[0.1],"lane_length_km":[0.1],
                                      "survey_start_date":[DATE],"survey_end_date":[DATE]})
    csv(db/"master_survey_system.csv", {"id":["system-1"],"system_code":["NSV"]})
    csv(db/"survey_data_map.csv", {"survey_schedule_id":["survey-1"],"upc":[UPC],"phase":[1],"cycle":[1],"survey_date":[DATE]})
    csv(db/"wfm_survey_schedule.csv", {"id":["survey-1"],"upc":[UPC],"survey_phase":[1],"survey_cycle":[1],
                                       "current_status":["Survey Final Approved"]})
    csv(db/"master_defect_type.csv", {"id":["rough","rut","rav"],"survey_system":["NSV"]*3,
            "asset_type":["Flexible Pavement"]*3,"defect_name":["Roughness","Rutting","Ravelling/ Stripping"]})
    csv(db/"udm_defect_reference.csv", {"id":[],"defect_collection":[],"defect_id":[],"upc":[]})
    csv(db/"dlm_defect_case.csv", {"defect_reference_id":[],"current_status":[],"defect_type":[],"record_level":[]})
    return bronze, db


def scenario(home, bronze, db, rough, rut):
    # GPS columns ensure a valid lane/chainage report even if measurements are both absent.
    cols = {"Chainage | Start": list(range(0,100,10)),
            "L1 | Start Latitude": [28.0]*10, "L1 | Start Longitude":[77.0]*10,
            "Flexible/Rigid (LHS)": ["Flexible"]*10, "Flexible/Rigid (RHS)": ["Rigid"]*10}
    if rough is not None: cols["Roughness IRI @ 10 mtr | L1"] = [rough]*10
    if rut is not None: cols["Rut Depth @ 10 mtr | L1"] = [rut]*10
    csv(bronze/"d4/d4_defect_report_data_sheet.csv",cols)
    output = home/"input_data/silver_data"
    env = {**os.environ, "NSV_LANE_CORRECTION":"0", "NSV_D2_STANDARD":"CA",
           "NSV_SURVEY_END_DATE":DATE,"NSV_SURVEY_START_DATE":DATE,
           "RIS_KPI_STORAGE":"local","RIS_KPI_ROOT":str(home),
           "CONSIDER_UPC_LIST":"False","RIS_TRENDS_REFRESH_SURVEYS":"True"}
    run([sys.executable,"-c","import config; config.WRITE_PARQUET=False; config.WRITE_EXCEL=False; config.WRITE_CSV=True; import main; main.main()",
         "--project",str(bronze),"--out",str(output),"--no-excel","--csv","--master-project",str(db/"master_upc_project.csv")],ROOT/"silver",env)
    dlm = output/"Zone=A/Phase=1/Cycle=1/UPC=N_00001_00001_HR/dlm_kpi_new"
    for defect, val in [("roughness",rough),("rutting",rut)]:
        for level in ("parent","as_per_ca","child_10m"):
            f=dlm/f"master_{defect}_{level}.csv"
            table=pd.read_csv(f)
            assert {"id","metric_value","breach_flag","pci","detected_on"}.issubset(table.columns), f
            assert table.empty == (val is None), (f,len(table),val)
    for name in ("master_cracking_as_per_ca","master_cracking_10m","master_pothole"):
        assert pd.read_csv(dlm/f"{name}.csv").empty
    assert len(pd.read_csv(dlm/"wfm_survey_context.csv")) == 1
    env["PYTHONPATH"]=str(ROOT/"gold/src")
    run([sys.executable,"-m","ris_kpi","run","--all-upcs","--keep-going"],ROOT,env)
    latest=home/"output_data/output_kpi_data/latest"
    view=pd.read_csv(latest/"ris_view_data.csv")
    for defect,val in [("Roughness",rough),("Rutting",rut)]:
        rows=view[view.defect_type==defect]
        assert len(rows)==2, (defect, rows)
        if val is None or val == 0:
            assert rows.total_defects_ca.eq(0).all() and rows.affected_length_ca_m.eq(0).all(), rows
        else:
            assert rows.total_defects_ca.sum() == 1 and rows.affected_length_ca_m.sum() == 100, rows
    total = view[view.defect_type == "Total"]
    expected_count = int(rough == 3) + int(rut == 12)
    assert total.total_defects_ca.sum() == expected_count
    assert total.affected_length_ca_m.sum() == (100 if expected_count else 0)
    assert not view.defect_type.isin(["Cracking","Pothole"]).any()
    for defect,val in [("roughness",rough),("rutting",rut)]:
        status=pd.read_csv(home/f"output_data/silver_data_with_status/latest/master_{defect}_parent.csv")
        if val is None:
            assert status.empty, f"stale {defect} status rows"
    intermediate=pd.read_csv(latest/"intermediate_10m_data.csv")
    if rough is None and rut is None:
        assert intermediate.empty
        assert pd.read_csv(latest/"ris_trends_data.csv").empty
    if rough is None and rut is not None:
        trends=pd.read_csv(latest/"ris_trends_data.csv")
        assert trends.roughness_average_mm_km.isna().all()
        assert trends.pci_value.notna().all(), trends
    print(f"PASS roughness={rough}, rutting={rut}: {len(view)} RIS rows; {len(intermediate)} intermediate rows",flush=True)


if __name__=="__main__":
    with tempfile.TemporaryDirectory() as tmp:
        home=Path(tmp)
        bronze,db=fixture(home)
        # Same survey reruns test replacement of stale non-empty tables with empty ones.
        for rough,rut in [(3,12),(None,12),(3,None),(None,None),(0,0)]:
            scenario(home,bronze,db,rough,rut)
    # First-ever run of a survey with no roughness / rutting / ravelling defect data at all (no earlier Gold
    # output): Gold used to crash in the empty roughness x rutting merge (pyarrow ArrowInvalid).
    with tempfile.TemporaryDirectory() as tmp:
        home=Path(tmp)
        bronze,db=fixture(home)
        scenario(home,bronze,db,None,None)
