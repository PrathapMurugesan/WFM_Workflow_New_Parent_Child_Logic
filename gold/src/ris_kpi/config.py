"""All settings for the RIS KPI pipelines (new silver logic), in one place, grouped by pipeline step.

Run settings are read from the .env file in the repository root (committed; run settings only, no credentials).
An environment variable of the same name wins over the .env value; without .env the defaults below apply:
  RIS_KPI_STORAGE     s3 (default): inputs from S3, every output to S3 — the EC2 runs
                      (locations: S3_DB_TABLES_DIR, S3_SILVER_INPUT_DIR, S3_GOLD_OUTPUT_DIR)
                      local: input_data/ and output_data/ in the repository — development without AWS access
  CONSIDER_UPC_LIST   True (default): only the surveys of UPC_LIST_FILE; False: every silver folder
  UPC_LIST_FILE       the survey list, relative to the repository root (default upc_to_run.csv) or absolute
  DROP_ROWS_WITHOUT_IDS  True (default): ris_view_data / ris_trends_data rows with an empty upc_id / survey_id /
                      survey_source_id are dropped (logged); False: they are kept with the empty ids (logged)
  SURVEY_ID_FALLBACK  True (default): one upc + phase + cycle with several survey_schedule_ids in survey_data_map ->
                      the id picked by wfm_survey_schedule (same upc; current_status 'Survey Final Approved', else
                      'Validation in Progress'); False: survey_id left empty for it (common/db_ids.survey_id_lookup)

AWS credentials are not set here: boto3 finds them itself (the EC2 instance role, or `aws configure` locally).
"""
import os
from pathlib import Path

# gold/src/ris_kpi/config.py -> the pipeline repository root, whose .env holds every setting
# (RIS_KPI_ROOT overrides it, e.g. for a non-editable install)
ROOT_DIR = Path(os.getenv("RIS_KPI_ROOT") or Path(__file__).resolve().parents[3])
ENV_FILE = ROOT_DIR / ".env"


def load_env(path=ENV_FILE):
    """KEY=VALUE lines of the .env file into os.environ (variables already set win; # comments, quotes allowed).
    Returns True when the file exists."""
    path = Path(path)
    if not path.is_file():
        return False
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.split(" #", 1)[0].strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), value)
    return True


def env_bool(name, default):
    """True / False setting from the environment (.env): true/false, yes/no, 1/0 (any case)."""
    value = (os.getenv(name) or "").strip().lower()
    if not value:
        return default
    if value in ("1", "true", "yes", "y"):
        return True
    if value in ("0", "false", "no", "n"):
        return False
    raise ValueError(f"{name} must be True or False (in {ENV_FILE} or the environment), not {value!r}")


ENV_FILE_FOUND = load_env()

STORAGE = (os.getenv("RIS_KPI_STORAGE") or "s3").strip().lower()



def env_s3(name, default):
    """S3 location from the environment (.env), else default; no trailing '/'."""
    return ((os.getenv(name) or "").strip() or default).rstrip("/")


if STORAGE == "s3":
    # Locations, set in .env (an empty or missing key = the default here):
    #   S3_DB_TABLES_DIR     input: DB tables written by the DB export job (dlm_defect_case, udm_defect_reference,
    #                        master_upc_project, master_survey_system, survey_data_map, master_defect_type) - <table>.csv
    #   S3_SILVER_INPUT_DIR  input: silver tables, one folder per survey (common/silver.py):
    #                        <dir>/Zone=B/Phase=1/Cycle=1/UPC=N_01002_01001_GJ/dlm_kpi_new/<table>.parquet
    #   S3_GOLD_OUTPUT_DIR   output: every table (silver status tables, intermediate_10m_data, ris_view_data,
    #                        ris_trends_data), saved as <dir>/year=YYYY/month=MM/day=DD/<table>.csv (run date) +
    #                        <dir>/Latest/<table>.csv (common/storage.py); the newest copy is read back on the next run
    DB_TABLES_DIR = env_s3("S3_DB_TABLES_DIR", "s3://dhms-new-stgae/NSV/DHMS/DIC_Staging/Latest")
    SILVER_INPUT_DIR = env_s3("S3_SILVER_INPUT_DIR", "s3://dhms-new-stgae/DHMS/NSV/Silver")
    GOLD_OUTPUT_DIR = env_s3("S3_GOLD_OUTPUT_DIR", "s3://dhms-new-stgae/DHMS/NSV/Gold")
    SILVER_STATUS_ROOT = GOLD_OUTPUT_DIR     # silver tables (all UPCs stacked) + status columns
    INTERMEDIATE_ROOT = GOLD_OUTPUT_DIR      # intermediate_10m_data
    KPI_OUTPUT_ROOT = GOLD_OUTPUT_DIR        # ris_view_data, ris_trends_data
    LATEST_FOLDER = "Latest"
elif STORAGE == "local":
    # Development without AWS access: fixed folders in the repository (same layout as on S3)
    INPUT_DATA_DIR = ROOT_DIR / "input_data"
    OUTPUT_DATA_DIR = ROOT_DIR / "output_data"
    DB_TABLES_DIR = INPUT_DATA_DIR / "raw_db_tables"   # <table>.csv, or <table>/<YYYY>/<MM>/<DD>/<table>.csv
    SILVER_INPUT_DIR = INPUT_DATA_DIR / "silver_data"
    SILVER_STATUS_ROOT = OUTPUT_DATA_DIR / "silver_data_with_status"
    INTERMEDIATE_ROOT = OUTPUT_DATA_DIR / "output_kpi_data"
    KPI_OUTPUT_ROOT = OUTPUT_DATA_DIR / "output_kpi_data"
    LATEST_FOLDER = "latest"
else:
    raise ValueError(f"RIS_KPI_STORAGE must be 's3' or 'local', not {STORAGE!r}")
# RIS_KPI_LATEST_FOLDER (.env / environment): name of the copy-of-the-newest-run folder in every output root;
# set but empty = the files directly in the output root (upc_flow: <gold>/Latest_v2/<table>.csv)
if "RIS_KPI_LATEST_FOLDER" in os.environ:
    LATEST_FOLDER = os.environ["RIS_KPI_LATEST_FOLDER"].strip().strip("/")


# Which silver folders a run reads: <SILVER_INPUT_DIR>/Zone=<zone>/Phase=<phase>/Cycle=<cycle>/UPC=<upc>/...
# Set in .env (see the top of this file):
#   CONSIDER_UPC_LIST=True   only the surveys listed in UPC_LIST_FILE (one row per survey folder)
#   CONSIDER_UPC_LIST=False  every Zone / Phase / Cycle / UPC folder under SILVER_INPUT_DIR
# UPC_LIST_FILE: CSV with the columns upc, phase, cycle, zone (any order; upc in '/' or '_' form; an empty cell =
# every folder of that level). Rows of surveys not in the run are never changed in the gold tables.
# Command line overrides (common/silver.py, cli.py): --upc-list FILE, --all-upcs, --zone/--phase/--cycle/--upc
# (one survey).
CONSIDER_UPC_LIST = env_bool("CONSIDER_UPC_LIST", True)
UPC_LIST_FILE = ROOT_DIR / (os.getenv("UPC_LIST_FILE") or "upc_to_run.csv").strip()   # an absolute path stays as is
# ris_view_data and ris_trends_data: True = rows with an empty upc_id / survey_id / survey_source_id are dropped,
# False = kept with the empty ids (logged either way). Set in .env.
DROP_ROWS_WITHOUT_IDS = env_bool("DROP_ROWS_WITHOUT_IDS", True)
# survey_id (ris_view_data, ris_trends_data) when survey_data_map has several survey_schedule_ids for one
# upc + phase + cycle: True = pick one by wfm_survey_schedule (same upc; current_status 'Survey Final Approved', else
# 'Validation in Progress'; wfm_survey_schedule is then read from DB_TABLES_DIR), False = leave it empty. Set in .env.
SURVEY_ID_FALLBACK = env_bool("SURVEY_ID_FALLBACK", True)
# True = a row still without survey_id gets the placeholder '<UPC>_P<phase>_C<cycle>_<hash>' (the same on every run,
# so a re-run overwrites it; common/db_ids.fill_survey_id_placeholders). Only for runs not pushed to the DB (upc_flow).
SURVEY_ID_PLACEHOLDER = env_bool("SURVEY_ID_PLACEHOLDER", False)
# Set at run time from the settings above (list of {"Zone", "Phase", "Cycle", "UPC"}); None = not resolved yet
SILVER_SCOPE = None


# Silver tables (file names without extension; the same name in every UPC folder)
ROUGHNESS_TABLES = {"parent": "master_roughness_parent", "ca": "master_roughness_as_per_ca",
                    "child_10m": "master_roughness_child_10m"}
RUTTING_TABLES = {"parent": "master_rutting_parent", "ca": "master_rutting_as_per_ca",
                  "child_10m": "master_rutting_child_10m"}
CRACKING_TABLES = {"ca": "master_cracking_as_per_ca", "child_10m": "master_cracking_10m"}
POTHOLE_TABLE = "master_pothole"
RAVELLING_TABLE = "master_ravelling"
# Silver tables a run may lack completely, read as an empty table (logged) instead of failing the run:
#   master_ravelling           new-format surveys (deliverables D1-D4) have no ravelling
#   master_cracking_as_per_ca  silver writes no cracking table when the survey has no cracking data (D4 defect report
#   master_cracking_10m        'Cracking Lane Area (%)' empty and no NSV cracks sheet) -> the survey's cracking stays
#                              empty in gold; roughness / rutting / pothole of that survey are still calculated
# A survey without one of these tables in a run where other surveys have it was already only a warning.
OPTIONAL_SILVER_TABLES = [RAVELLING_TABLE, CRACKING_TABLES["ca"], CRACKING_TABLES["child_10m"]]
# Rows used for the CA values ('As per CA'); 10m rows with this threshold_name only are dropped ('As per IRC')
CA_THRESHOLD_NAME = "As per CA"
IRC_ONLY_THRESHOLD = "As per IRC"
# Pavement type spellings unified when the silver tables are read
PAVEMENT_TYPE_ALIASES = {"Cement concrete": "Cement Concrete"}


class RisView:
    """RIS view (ris_kpi.ris_view): silver status -> intermediate_10m_data -> ris_view_data (+ DB ids).
    ris_view/pipeline.py picks the scenario from the surveys in latest/ris_view_data.csv:
    scenario 1 (some silver surveys are new): INSERT for the new surveys, then UPDATE for all;
    scenario 2 (no new survey): UPDATE for all (ris_view/incremental.py)."""
    # UPCs in '/' form (e.g. ["N/08009/04001/GJ"]). Empty = all UPCs.
    KEEP_UPCS = []

    # --- Input ---
    SILVER_INPUT_DIR = SILVER_INPUT_DIR
    # DB tables, read from DB_TABLES_DIR on every run (kept up to date there by the DB export job):
    # STATUS_DB_TABLES (silver-status step, UPDATE only) and master_upc_project / master_survey_system /
    # survey_data_map / master_defect_type (view step: UPC filter, UPC lengths, DB id columns)
    DB_TABLES_DIR = DB_TABLES_DIR
    STATUS_DB_TABLES = ["dlm_defect_case", "udm_defect_reference"]
    # True = keep only UPCs present in master_upc_project (intermediate + view steps)
    FILTER_BY_PROJECT_MASTER = True

    # --- Status ---
    # Silver tables that get defect_reference_id / current_status / final_status, and their
    # udm_defect_reference.defect_collection (ris_view/status.py)
    STATUS_TABLES = {
        ROUGHNESS_TABLES["parent"]: "roughness_parent",
        RUTTING_TABLES["parent"]: "rutting_parent",
        RAVELLING_TABLE: "ravelling_parent",
        POTHOLE_TABLE: "pothole_child_ca",
        CRACKING_TABLES["ca"]: "cracking_child_ca",
    }
    # Silver column matched to udm_defect_reference.defect_id (every status table; within the table's defect_collection)
    STATUS_KEY = "display_defect_id"

    # --- ris_view_data ---
    # True = rows with an empty upc_id / survey_id / survey_source_id are dropped (logged); from .env
    DROP_ROWS_WITHOUT_IDS = DROP_ROWS_WITHOUT_IDS
    # Several survey_schedule_ids for one upc + phase + cycle: True = pick by wfm_survey_schedule; from .env
    SURVEY_ID_FALLBACK = SURVEY_ID_FALLBACK

    # --- Output (file names without .csv) ---
    # Every output table is saved twice (common/storage.py):
    #   <root>/year=YYYY/month=MM/day=DD/<name>.csv  one folder per run date (a second run on the same day overwrites)
    #   <root>/latest/<name>.csv                     the newest run, overwritten by every run
    # Each step reads the newest dated copy of its table, inserts / updates rows (ris_view/incremental.py) and saves
    # it under the run date.
    SILVER_STATUS_ROOT = SILVER_STATUS_ROOT          # <status table>.csv: all UPCs stacked + status columns
    INTERMEDIATE_ROOT = INTERMEDIATE_ROOT
    INTERMEDIATE_NAME = "intermediate_10m_data"
    KPI_OUTPUT_ROOT = KPI_OUTPUT_ROOT
    RIS_VIEW_DATA_NAME = "ris_view_data"


class RisTrends:
    """RIS trends (ris_kpi.ris_trends): ris_trends_data (+ DB ids), new surveys only (append). Does not use the status
    tables."""
    # UPCs in '/' form. Empty = all UPCs.
    KEEP_UPCS = []
    KEEP_PAVEMENT_TYPES = ["Asphalt", "Cement Concrete", "Hybrid"]

    # --- Input ---
    SILVER_INPUT_DIR = SILVER_INPUT_DIR
    # Roughness / rutting: one row per carriageway (LHS / RHS) per km, 'As per CA'; the threshold is the row's
    # threshold_value (no dlm_threshold_mapping)
    ROUGHNESS_TABLE = ROUGHNESS_TABLES["parent"]
    RUTTING_TABLE = RUTTING_TABLES["parent"]
    # pci_value = mean pci of this table (master_roughness_parent and master_rutting_parent carry the same pci)
    PCI_TABLE = ROUGHNESS_TABLES["parent"]
    # True = keep only UPCs present in master_upc_project
    FILTER_BY_PROJECT_MASTER = True
    # DB tables: master_upc_project (UPC filter + upc_id), master_survey_system / survey_data_map (DB id columns)
    DB_TABLES_DIR = DB_TABLES_DIR
    # True = rows with an empty upc_id / survey_id / survey_source_id are dropped (logged); from .env
    DROP_ROWS_WITHOUT_IDS = DROP_ROWS_WITHOUT_IDS
    # Several survey_schedule_ids for one upc + phase + cycle: True = pick by wfm_survey_schedule; from .env
    SURVEY_ID_FALLBACK = SURVEY_ID_FALLBACK
    # True = every survey of the run's silver scope is calculated again and replaces its saved rows (id / created_at
    # kept, updated_at = this run), so a re-run survey gets fresh values. False = only surveys not saved yet (append).
    # From .env RIS_TRENDS_REFRESH_SURVEYS
    REFRESH_SURVEYS = env_bool("RIS_TRENDS_REFRESH_SURVEYS", True)

    # --- Output ---
    # ris_trends_data, saved as OUTPUT_ROOT/year=YYYY/month=MM/day=DD/ris_trends_data.csv (run date) + latest/.
    # Also an input: only silver surveys (upc + phase + cycle + detected_on) not in the newest saved copy are
    # calculated and appended (ris_trends/append.py). Delete the saved copies (dated folders + latest) to rebuild it.
    OUTPUT_ROOT = KPI_OUTPUT_ROOT
    RIS_TRENDS_OUTPUT_NAME = "ris_trends_data"
