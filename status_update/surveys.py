"""Which surveys to recalculate, and where their silver tables are.

1. ris_surveys: every upc + phase + cycle in <RIS_INPUT_DIR>/ris_view_data.csv and ris_trends_data.csv - or, for a
   root of one gold folder per survey, in every survey's files (gold_locations); only those three columns are read; a
   missing table is logged, both missing stops the run.
2. matched_surveys: the ones whose upc had a DB change (changes.changed_upcs).
3. find_silver_folders: the zone is not known, so every <SILVER_ROOT>/Zone=*/ is tried:
       <SILVER_ROOT>/Zone=<z>/Phase=<phase>/Cycle=<cycle>/UPC=<upc with _>/<SILVER_SUBFOLDER>/
   a survey found in no zone is logged and skipped; found in several zones, every folder is used (logged).
"""
import logging

import pandas as pd

from status_update import config
from ris_kpi.common.keys import to_str_id, upc_slash
from status_update.storage import exists, join, list_dirs, list_files, read_text_table

log = logging.getLogger(__name__)

KEYS = ["upc", "phase", "cycle"]


def _keys(df):
    return pd.DataFrame({"upc": upc_slash(df["upc"].astype("string").str.strip()),
                         "phase": to_str_id(df["phase"].astype("string").str.strip()),
                         "cycle": to_str_id(df["cycle"].astype("string").str.strip())}).replace("", pd.NA)


def gold_locations(gold_dir, name):
    """The <name>.csv files of a gold folder: [<gold_dir>/<name>.csv] when it is there, else (a root of one folder
    per survey) <root>/Zone=*/Phase=*/Cycle=*/UPC=*/Latest/<name>.csv, or <...>/UPC=*/<name>.csv when the survey
    folder has no Latest/ (upc_flow). The dated history (year=/month=/day=) and status_update/ are not read."""
    direct = join(gold_dir, f"{name}.csv")
    if exists(direct):
        return [direct]
    found = {}
    for f in list_files(gold_dir):
        parts = str(f).replace("\\", "/").split("/")
        if parts[-1] != f"{name}.csv":
            continue
        if len(parts) >= 3 and parts[-2] == "Latest" and parts[-3].startswith("UPC="):
            survey = "/".join(parts[:-2])
        elif len(parts) >= 2 and parts[-2].startswith("UPC="):
            survey = "/".join(parts[:-1])
        else:
            continue
        if survey not in found or parts[-2] == "Latest":               # Latest/ preferred over the folder itself
            found[survey] = f
    return sorted(found.values(), key=str)


def ris_surveys(ris_input_dir):
    """upc + phase + cycle of the RIS tables, with the tables each one is in (column 'in_tables'). ris_input_dir is
    one gold folder or a root of one folder per survey (gold_locations)."""
    frames = []
    for name in config.RIS_INPUT_TABLES:
        locations = gold_locations(ris_input_dir, name)
        if not locations:
            log.warning("No %s.csv in %s — its surveys are not considered", name, ris_input_dir)
            continue
        keys = pd.concat([_keys(read_text_table(loc, columns=KEYS)) for loc in locations],
                         ignore_index=True).dropna().drop_duplicates()
        log.info("%s: %s upc + phase + cycle combinations (%s file(s) in %s)", name, len(keys), len(locations),
                 ris_input_dir)
        frames.append(keys.assign(in_tables=name))
    if not frames:
        raise FileNotFoundError(f"Neither {' nor '.join(config.RIS_INPUT_TABLES)}.csv in {ris_input_dir}")
    surveys = pd.concat(frames, ignore_index=True)
    return (surveys.groupby(KEYS, as_index=False)["in_tables"].agg(lambda s: ", ".join(sorted(set(s))))
            .sort_values(KEYS).reset_index(drop=True))


def matched_surveys(surveys, changed):
    """Surveys of the RIS tables whose upc is in changed (changes.changed_upcs); changed gets 'in_ris_data'."""
    upcs = set(changed["upc"])
    matched = surveys[surveys["upc"].isin(upcs)].reset_index(drop=True)
    changed["in_ris_data"] = changed["upc"].isin(set(surveys["upc"]))
    not_in = changed.loc[~changed["in_ris_data"], "upc"].tolist()
    if not_in:
        log.info("UPCs with a DB change but not in the RIS tables (skipped): %s", not_in)
    log.info("Surveys to recalculate: %s\n%s", len(matched), matched.to_string(index=False) if len(matched) else "")
    return matched


def survey_folder(silver_root, zone, upc, phase, cycle, subfolder):
    return join(silver_root, zone, f"Phase={phase}", f"Cycle={cycle}", f"UPC={upc.replace('/', '_')}", subfolder)


def find_silver_folders(silver_root, surveys, subfolder):
    """surveys + zone / folder / files (one row per folder found; surveys found nowhere get zone = None)."""
    zones = [z for z in list_dirs(silver_root) if z.startswith("Zone=")]
    log.info("Silver zones under %s: %s", silver_root, zones)
    rows = []
    for s in surveys.itertuples(index=False):
        found = []
        for zone in zones:
            folder = survey_folder(silver_root, zone, s.upc, s.phase, s.cycle, subfolder)
            files = list_files(folder)
            if files:
                found.append({"upc": s.upc, "phase": s.phase, "cycle": s.cycle, "zone": zone.split("=", 1)[1],
                              "folder": folder, "files": files})
        if not found:
            log.warning("No silver folder for upc %s phase %s cycle %s in any zone (%s) — skipped", s.upc, s.phase,
                        s.cycle, survey_folder(silver_root, "Zone=*", s.upc, s.phase, s.cycle, subfolder))
            rows.append({"upc": s.upc, "phase": s.phase, "cycle": s.cycle, "zone": None, "folder": None,
                         "files": []})
        elif len(found) > 1:
            log.warning("upc %s phase %s cycle %s is in %s zones — every folder is used: %s", s.upc, s.phase,
                        s.cycle, len(found), [f["zone"] for f in found])
        rows.extend(found)
    return pd.DataFrame(rows, columns=KEYS + ["zone", "folder", "files"])
