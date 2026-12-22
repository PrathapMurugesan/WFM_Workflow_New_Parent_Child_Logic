from pathlib import Path
import os, sys, tempfile
import pandas as pd
root=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(root/'silver'))
import config
from common.project import Project
from main import PIPELINE
from common.hierarchy import assign_hierarchy_display_ids
from validation.dq_checks import run_dq
from validation.rule_checks import run_rule_checks
from unittest.mock import patch
standard=os.environ.get("NSV_D2_STANDARD","CA").lower()
interval=int(os.environ.get("WFM_TEST_INTERVAL","100"))
scratch=tempfile.TemporaryDirectory()
d=Path(scratch.name)/'Zone=A/Phase=1/Cycle=1/UPC=N_00001_00001_HR'
for k in ("d2","d4"): (d/k).mkdir(parents=True)          # no D1: optional, pavement type from D4 Flexible/Rigid
pd.DataFrame({"Chainage | Start":[0],"Current Cycle | Roughness BI | Reporting Interval":[interval],"Current Cycle | Rut Depth | Reporting Interval":[interval],"Roughness limit":[2000],"Rutting limit":[10]}).to_csv(d/f'd2/d2_comparison_comparison_{standard}.csv',index=False)
pd.DataFrame({"Chainage | Start":range(0,100,10),"Roughness IRI @ 10 mtr | L1":[3]*10,"Rut Depth @ 10 mtr | L1":[12]*10,"Flexible/Rigid (LHS)":["Flexible"]*5+["Rigid"]*5,"Flexible/Rigid (RHS)":["Rigid"]*10}).to_csv(d/'d4/d4_defect_report_data_sheet.csv',index=False)
m=d.parent/'master.csv'; pd.DataFrame({"upc":["N/00001/00001/HR"],"id":["project-1"],"nh_number":["NH-1"],"survey_start_date":["2026-12-01"],"survey_end_date":["2026-12-02"]}).to_csv(m,index=False)
config.MASTER_PROJECT_PATH=str(m)
os.environ['NSV_SURVEY_START_DATE']='2026-12-01'; os.environ['NSV_SURVEY_END_DATE']='2026-12-02'   # WFM schedule dates
config.LANE_CORRECTION=False
config.WRITE_PARQUET=False; config.WRITE_CSV=False; config.WRITE_EXCEL=False
p=Project(str(d),output_root=str(d.parent/'out'))
print(p.tracker_ctx, p.d4_long.shape,p.road.pavement)
results={}; errors=[]
for mod in PIPELINE:
 try:
  results[getattr(mod,'KEY',mod.TABLE)]=mod.run(p,write=False)
 except Exception as e:
  import traceback; traceback.print_exc(); errors.append((mod.TABLE,str(e)))
print("TABLE_RESULTS", {k:len(v) for k,v in results.items()})
print("ERRORS",errors)
assert not errors, errors
for k in ['master_roughness','master_rutting']:
 assert not results[k].empty and results[k].pci.isna().all()
# pavement type from D4: L1 = LHS: Flexible -> Asphalt (0-50), Rigid -> Cement Concrete (50-100)
ch=results['master_roughness_child_10m'] if 'master_roughness_child_10m' in results else None
if ch is not None and 'pavement_type' in ch:
 got=dict(zip(ch.start_chainage.astype(float),ch.pavement_type))
 assert got[0.0]=="Asphalt" and got[40.0]=="Asphalt" and got[50.0]=="Cement Concrete" and got[90.0]=="Cement Concrete", got
 print("PAVEMENT_FROM_D4_OK")
# Execute both DQ and rule checks against the synthetic input, as the real runner does.
dq=run_dq(p, results)
rc=run_rule_checks(p, results)
assert not (dq.status == "FAIL").any(), dq[dq.status == "FAIL"]
assert not (rc.status == "FAIL").any(), rc[rc.status == "FAIL"]
print("SYNTHETIC_SILVER_PASS")
scratch.cleanup()
