"""
Run the NSV silver layer, table by table, in the correct order, then the DQ checks against D2.

ONE project (paths from config.py, or --project):
    python main.py
    python main.py --no-excel
    python main.py --tables master_rutting_child_10m,master_pothole

MANY projects (every UPC folder under --root that has d1..d4 sub-folders):
    python main.py --root "D:\\NSV\\New_Structure_Data" --no-excel
    python main.py --root "D:\\...\\bronze\\nsv" --upc RJ --no-excel        (only UPCs containing 'RJ')

Every UPC gets  <output>\\...\\<UPC>\\run.log  (everything printed, including errors)
A batch gets    <OUTPUT_ROOT>\\_batches\\batch=<time>.csv  (one row per UPC × table + DQ result)  ← start here
"""
import contextlib
import os
import sys
import time
import traceback
from datetime import datetime

import pandas as pd

import config
from common.output import parse_args, make_project
from tables import (master_rutting_child_10m, master_rutting_child_100m, master_rutting_parent,
                    master_roughness_child_10m, master_roughness_child_100m, master_roughness_parent,
                    master_cracking, master_cracking_child_100m, master_cracking_parent,
                    master_pothole, master_chainage,
                    # DLM LHS / RHS hierarchy tables (written to dlm_kpi_new)
                    master_roughness, child_roughness_as_per_ca, child_10m_roughness,
                    master_rutting, child_rutting_as_per_ca, child_10m_rutting,
                    master_cracking_ca, child_10m_cracking,
                    new_master_pothole,
                    geometry_parent, geometry_child)     # DLM geometry (from master_chainage)
from validation import dq_checks, rule_checks

# Order: 10 m → 100 m → 1 km per defect, then cracking, potholes, chainage spine.
PIPELINE = [
    master_rutting_child_10m, master_rutting_child_100m, master_rutting_parent,
    master_rutting, child_rutting_as_per_ca, child_10m_rutting,   # DLM hierarchy (dlm_kpi_new)
    master_roughness_child_10m, master_roughness_child_100m, master_roughness_parent,
    # DLM LHS / RHS hierarchy (new DLM table names), built from the finished master_roughness_* tables
    master_roughness, child_roughness_as_per_ca, child_10m_roughness,
    # ravelling: no tables (D2 has no ravelling threshold); ravelling still counts in PCI (D4 ravelling sq m)
    master_cracking, master_cracking_child_100m, master_cracking_parent,
    master_cracking_ca, child_10m_cracking,   # cracking silver tables (dlm_kpi_new)
    master_pothole,
    new_master_pothole,                                  # DLM master_pothole: one row per pothole (dlm_kpi_new)
    master_chainage,
    geometry_parent, geometry_child,                     # DLM geometry tables (dlm_kpi_new), after master_chainage
]


class _Tee:
    """Print to the console AND the UPC's run.log."""
    def __init__(self, *streams):
        self.streams = streams

    def write(self, s):
        for st in self.streams:
            st.write(s)

    def flush(self):
        for st in self.streams:
            st.flush()


def find_projects(root, upc_filter=None):
    """Every folder under root that has d1..d4 sub-folders (= one UPC)."""
    found = []
    for dirpath, dirnames, _ in os.walk(root):
        if os.path.basename(dirpath).lower() in ('silver', 'dlm_kpi', 'dlm_postgres', '_batches'):
            dirnames[:] = []
            continue
        if any(d.lower() in ('d2', 'd4') for d in dirnames):                # D1 optional, D3 not used
            if not upc_filter or upc_filter.lower() in os.path.basename(dirpath).lower():
                found.append(dirpath)
            dirnames[:] = []                      # do not go inside d1..d4
    return sorted(found)


def run_project(args, steps, project_dir=None):
    """Run every table + DQ for one UPC. Returns rows for the batch report."""
    if project_dir:
        args.project = project_dir
    prj = make_project(args)
    os.makedirs(prj.out_dir, exist_ok=True)
    report, t0 = [], time.time()
    with open(os.path.join(prj.out_dir, 'run.log'), 'w', encoding='utf-8') as log, \
            contextlib.redirect_stdout(_Tee(sys.__stdout__, log)):
        print(f"Run {datetime.now():%Y-%m-%d %H:%M:%S}")
        prj.describe()
        try:
            print("Loading deliverables:")
            if prj.d4_long.empty:
                raise ValueError("D4 defect report contains no usable rows")
            if prj.road.pavement.empty:
                raise ValueError("Pavement type missing: D4 Data Sheet 'Flexible/Rigid (LHS)' / '(RHS)' has no "
                                 "Flexible / Rigid value (D1 PavementType is not used)")
            prj.data_standards
            if not prj.tracker_ctx.get('survey_end_date'):
                # detected_on = survey end date: Gold identifies a survey by upc + phase + cycle + detected_on
                raise ValueError("Survey end date missing: it comes only from the WFM schedule "
                                 f"(NSV_SURVEY_END_DATE = wfm_survey_schedule.scheduled_date) - {prj.survey_date_range[2]}")
            print(f"  Survey dates: {prj.tracker_ctx['survey_start_date']} → {prj.tracker_ctx['survey_end_date']} "
                  f"({prj.survey_date_range[2]})")
            prj.print_thresholds()
            print(f"  Survey date: {prj.survey_ts} (defect_id date {prj.survey_date_str})")
            print(f"  NH number: {prj.nh_number[0]} (from {prj.nh_number[1]}); section code: "
                  f"{prj.road.section_source}; carriageway: {prj.road.carriageway_source}")
        except Exception as e:
            traceback.print_exc(file=sys.stdout)
            report.append({'upc': prj.upc, 'table': '(load)', 'status': 'FAILED', 'rows': 0, 'breach': 0,
                           'error': f"{type(e).__name__}: {e}"})
            return report

        results = {}
        for mod in steps:
            try:
                key = getattr(mod, 'KEY', mod.TABLE)
                # only config.OUTPUT_TABLES are written (to dlm_kpi_new); the others are built in memory only
                df = mod.run(prj, write=key in config.OUTPUT_TABLES)
                results[key] = df
                report.append({'upc': prj.upc, 'table': mod.TABLE, 'status': 'ok' if len(df) else 'empty',
                               'rows': len(df), 'breach': int(df['breach_flag'].sum()) if 'breach_flag' in df else None,
                               'error': ''})
            except Exception as e:
                print(f"  ✖ {mod.TABLE} FAILED")
                traceback.print_exc(file=sys.stdout)
                report.append({'upc': prj.upc, 'table': mod.TABLE, 'status': 'FAILED', 'rows': 0, 'breach': None,
                               'error': f"{type(e).__name__}: {e}"})

        # display_defect_id of the DLM LHS / RHS hierarchy tables (parent → children, own counter)
        try:
            from common.hierarchy import assign_hierarchy_display_ids, table_name
            from common.output import write_table
            for k, df in assign_hierarchy_display_ids(prj, results).items():
                if k in config.OUTPUT_TABLES:
                    write_table(df, table_name(k), prj, folder=config.HIERARCHY_FOLDER)
                results[k] = df
        except Exception as e:
            traceback.print_exc(file=sys.stdout)
            report.append({'upc': prj.upc, 'table': '(hierarchy display_defect_id)', 'status': 'FAILED', 'rows': 0,
                           'breach': None, 'error': f"{type(e).__name__}: {e}"})

        audit = getattr(prj, 'lane_correction_audit', None)
        if audit is not None and len(audit):
            os.makedirs(os.path.join(prj.out_dir, 'dq'), exist_ok=True)
            audit.assign(upc=prj.upc).to_csv(os.path.join(prj.out_dir, 'dq', 'lane_correction_audit.csv'), index=False)
        if getattr(config, 'LANE_CORRECTION', False) and audit is not None:
            # marker: this silver already has the lane correction (tools/patch_lane_correction_s3.py skips it)
            import json
            from datetime import datetime as _dt
            os.makedirs(prj.out_dir, exist_ok=True)
            with open(os.path.join(prj.out_dir, 'lane_correction.json'), 'w', encoding='utf-8') as fh:
                json.dump({'lane_correction': True, 'by': 'silver run', 'at': _dt.now().isoformat(timespec='seconds'),
                           'params': config.LANE_CORRECTION_PARAMS,
                           'rows_moved': int(audit['rows_moved'].fillna(0).sum())}, fh)

        print("\nSources used:")
        for k, v in prj.sources_used.items():
            print(f"  {k}: {v}")

        # DQ vs D2 is a WARNING, never a stop: the dq/ reports (dq_summary.csv, dq_mismatches.csv, <table>_vs_d2.csv)
        # are written and uploaded with the silver tables, and silver is saved even when checks fail
        try:
            dq = dq_checks.run_dq(prj, results)
            judged = dq[dq['status'].isin(['PASS', 'FAIL'])] if len(dq) else dq
            if len(judged):
                n_pass = int((judged['status'] == 'PASS').sum())
                report.append({'upc': prj.upc, 'table': '(DQ vs D2)',
                               'status': 'PASS' if n_pass == len(judged) else 'WARNING',
                               'rows': len(judged), 'breach': None, 'error': f"{n_pass}/{len(judged)} checks pass"})
        except Exception as e:
            traceback.print_exc(file=sys.stdout)
            report.append({'upc': prj.upc, 'table': '(DQ vs D2)', 'status': 'WARNING', 'rows': 0, 'breach': None,
                           'error': f"DQ check could not run - {type(e).__name__}: {e}"})
        try:
            rc = rule_checks.run_rule_checks(prj, results)
            if len(rc):
                n_ok = int((rc['status'] == 'PASS').sum())
                report.append({'upc': prj.upc, 'table': '(rule checks)', 'status': 'PASS' if n_ok == len(rc) else 'FAIL',
                               'rows': len(rc), 'breach': None, 'error': f"{n_ok}/{len(rc)} checks pass"})
        except Exception as e:
            traceback.print_exc(file=sys.stdout)
            report.append({'upc': prj.upc, 'table': '(rule checks)', 'status': 'FAILED', 'rows': 0, 'breach': None,
                           'error': f"{type(e).__name__}: {e}"})
        if set(config.OUTPUT_TABLES).issubset(results) and not any(
                r['status'] in ('FAILED', 'FAIL') for r in report):
            from common.output import write_table
            context = pd.DataFrame([{
                'upc': prj.upc_slash, 'zone': prj.zone, 'phase': prj.phase, 'cycle': prj.cycle,
                'source_system': config.SOURCE_SYSTEM, 'detected_on': prj.tracker_ctx['survey_end_date'],
                'roughness_empty': results['master_roughness_child_10m'].empty,
                'rutting_empty': results['master_rutting_child_10m'].empty,
            }])
            write_table(context, 'wfm_survey_context', prj, breach_copy=False, folder=config.HIERARCHY_FOLDER)
        print(f"\nDone {prj.upc} in {time.time() - t0:.0f}s → {prj.out_dir}")
    return report


def main():
    def extra(ap):
        ap.add_argument('--tables', help='Comma-separated table names to run (default: all)')
        ap.add_argument('--root', help='Run every UPC folder found under this folder')
        ap.add_argument('--upc', help='With --root: only UPC folders whose name contains this text')
    args = parse_args(extra)

    wanted = {t.strip() for t in args.tables.split(',')} if args.tables else None
    key = lambda m: getattr(m, 'KEY', m.TABLE)            # --tables takes keys (new_master_pothole for the DLM one)
    steps = [m for m in PIPELINE if not wanted or key(m) in wanted]
    if wanted and len(steps) != len(wanted):
        sys.exit(f"Unknown table(s): {', '.join(sorted(wanted - {key(m) for m in PIPELINE}))}")

    projects = find_projects(args.root, args.upc) if args.root else [None]
    if args.root:
        print(f"Found {len(projects)} UPC folder(s) under {args.root}")
        if not projects:
            sys.exit(2)

    report = []
    for i, pdir in enumerate(projects, 1):
        if args.root:
            print(f"\n{'═' * 80}\n[{i}/{len(projects)}] {pdir}\n{'═' * 80}")
        try:
            report += run_project(args, steps, pdir)
        except Exception as e:                       # never stop the batch
            traceback.print_exc()
            report.append({'upc': os.path.basename(pdir or config.PROJECT_DIR), 'table': '(run)',
                           'status': 'FAILED', 'rows': 0, 'breach': None, 'error': f"{type(e).__name__}: {e}"})

    rep = pd.DataFrame(report)
    out_root = args.out or config.OUTPUT_ROOT
    os.makedirs(os.path.join(out_root, '_batches'), exist_ok=True)
    path = os.path.join(out_root, '_batches', f"batch={datetime.now():%Y%m%d_%H%M%S}.csv")
    rep.to_csv(path, index=False)

    bad = rep[rep['status'].isin(['FAILED', 'FAIL'])]          # stops silver (table runs, rule checks)
    warn = rep[rep['status'] == 'WARNING']                       # DQ vs D2: reported, silver still saved
    print(f"\n{'═' * 80}\nBatch report: {path}")
    print(f"UPCs: {rep['upc'].nunique()} | table runs FAILED: {int((rep['status'] == 'FAILED').sum())} | "
          f"DQ WARNING: {len(warn)}")
    for r in warn.itertuples():
        print(f"DQ vs D2 WARNING {r.upc}: {r.error} (details: dq/dq_summary.csv, dq/dq_mismatches.csv)")
    if len(bad):
        print(bad.to_string(index=False))
        sys.exit(1)


if __name__ == '__main__':
    main()
