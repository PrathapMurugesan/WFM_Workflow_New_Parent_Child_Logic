"""RIS step 2: roughness/rutting 10m segments and status.
Replace recalculated survey segments in INSERT and UPDATE so old cracking-only
segments and legacy combined flags cannot inflate their totals.
"""
import logging
from datetime import datetime

from ris_kpi import config
from ris_kpi.common.db_tables import load_db_tables
from ris_kpi.common.silver import load_silver
from ris_kpi.common.storage import as_text, load_latest, save_run
from ris_kpi.config import RisView as cfg
from ris_kpi.ris_view.incremental import (INSERT, INTERMEDIATE_KEY, INTERMEDIATE_UPDATE, SILVER_SURVEY, TABLE_SURVEY,
                                          UPDATE, keep_surveys, replace_calculated_surveys)
from ris_kpi.ris_view.intermediate_10m import build_intermediate_10m, ca_only, line_defect_10m
from ris_kpi.ris_view.loaders import load_status_table
from ris_kpi.ris_view.project_master import filter_project_upcs, load_project_master

log = logging.getLogger("intermediate_10m")


def run(mode=UPDATE, surveys=None, run_time=None):
    """mode INSERT / UPDATE; surveys: survey keys to calculate (None = all); run_time: time of the run.
    Returns the saved intermediate_10m_data."""
    run_time = run_time or datetime.now()  # one time per run (pipeline.py): run date folder
    run_date = run_time.date()

    # --- 1. Sources: silver status (roughness/rutting parents), silver as_per_ca / child_10m ---
    rough, rut = config.ROUGHNESS_TABLES, config.RUTTING_TABLES
    tables = {name: load_status_table(cfg.SILVER_STATUS_ROOT, name)
              for name in (rough["parent"], rut["parent"])}
    for name in (rough["ca"], rough["child_10m"], rut["ca"], rut["child_10m"]):
        tables[name] = load_silver(cfg.SILVER_INPUT_DIR, name, keep_upcs=cfg.KEEP_UPCS)
    tables = {name: keep_surveys(df, surveys, SILVER_SURVEY) for name, df in tables.items()}
    project = load_project_master(load_db_tables(cfg.DB_TABLES_DIR, ["master_upc_project"])["master_upc_project"])
    tables = filter_project_upcs(tables, project, cfg.FILTER_BY_PROJECT_MASTER)

    # --- 2. 10m rows + as_per_ca row + parent (roughness / rutting) ---
    child = lambda name: ca_only(tables[name], config.IRC_ONLY_THRESHOLD, name)
    rough_10m = line_defect_10m(tables[rough["parent"]], tables[rough["ca"]], child(rough["child_10m"]), "roughness")
    rut_10m = line_defect_10m(tables[rut["parent"]], tables[rut["ca"]], child(rut["child_10m"]), "rutting")
    fresh = as_text(build_intermediate_10m(rough_10m, rut_10m)
                    .rename(columns={"detected_on": "defect_detected_on"}))

    # --- 3. Into the newest saved intermediate_10m_data -> run date + latest ---
    base, _ = load_latest(cfg.INTERMEDIATE_ROOT, cfg.INTERMEDIATE_NAME)
    # UPDATE must replace the scoped survey's whole intermediate, not only statuses:
    # old cracking-only segments and previously combined flags must disappear.
    from ris_kpi.ris_view.incremental import surveys_of
    context = keep_surveys(load_silver(cfg.SILVER_INPUT_DIR, config.SURVEY_CONTEXT_TABLE,
                                      columns=SILVER_SURVEY, keep_upcs=cfg.KEEP_UPCS), surveys, SILVER_SURVEY)
    context = filter_project_upcs({"context": context}, project, cfg.FILTER_BY_PROJECT_MASTER)["context"]
    out = replace_calculated_surveys(base, fresh, TABLE_SURVEY, cfg.INTERMEDIATE_NAME,
                                     surveys_of(context, SILVER_SURVEY))
    save_run(out, cfg.INTERMEDIATE_ROOT, cfg.INTERMEDIATE_NAME, run_date)
    return out
