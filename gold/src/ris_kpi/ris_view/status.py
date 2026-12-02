"""defect_reference_id / current_status / final_status for the silver status tables (RisView.STATUS_TABLES).

  1) defect_reference_id: the udm_defect_reference row of the silver row, within the table's defect_collection
     (+ COLLECTION_ALIASES) and the same UPC (when both sides have one: display ids repeat across UPCs). The silver
     columns are tried in this order, each step only for rows still without a reference:
        a. <STATUS_KEY> (display_defect_id)            = defect_id
        b. id, defect_id (FALLBACK_KEYS)                = defect_id     DHMS keys its references on the silver row
                                                                        ids (e.g. N_..._master_pothole_000034)
        c. a. and b. without the survey part (_P2_C1 / _P2C1) on both sides: references created before the ids
           got that part (N_01002_01001_GJ_master_pothole_001334 = N_01002_01001_GJ_P1_C1_master_pothole_001334)
     Keys are compared as trimmed text ('123.0' = '123'). Several references for one key (DHMS has one per id form
     for re-pushed surveys) -> the first in defect_id order is used (logged).
  2) current_status:      defect_reference_id = dlm_defect_case.defect_reference_id -> current_status
  3) final_status:        'Closed' if current_status is CLOSED / CANCELLED, 'Open' for any other status and when there
                          is no current_status (no DB case = not closed), so it is never null
No silver row is duplicated or lost (the case join must be unique on the DB side, else ValueError).

Rows of a new survey (INSERT, ris_view/incremental.py) get final_status 'Open' without a DB lookup (add_open_status).
"""
import logging

import pandas as pd

log = logging.getLogger(__name__)

STATUS_COLUMNS = ["defect_reference_id", "current_status", "final_status"]
CLOSED_STATUSES = {"CLOSED", "CANCELLED"}
FALLBACK_KEYS = ["id", "defect_id"]               # silver columns tried after STATUS_KEY
SURVEY_PART = r"_P\d+_?C\d+(?=_)"                 # '_P2_C1' / '_P2C1' inside a silver id
COLLECTION_ALIASES = {"ravelling_parent": ["ravelling_child_ca"]}     # DHMS files ravelling under both


def _unique(df, key, label):
    """Keys must be unique on the DB side, or the join would duplicate silver rows (raised, as before)."""
    dups = df[key].duplicated(keep=False)
    if dups.any():
        raise ValueError(f"{label}: {int(dups.sum())} rows share a {key} (duplicate) — the join would duplicate "
                         "silver rows")
    return df


def match_key(series):
    """Join key as trimmed text; a number read as float ('123.0') matches its text form ('123'); empty = null."""
    return (series.astype("string").str.strip().str.replace(r"^(-?\d+)\.0+$", r"\1", regex=True)
            .replace("", pd.NA))


def without_survey_part(series):
    """match_key without the _P<phase>_C<cycle> part of a silver id."""
    return match_key(series).str.replace(SURVEY_PART, "", regex=True)


def _upc(series):
    return series.astype("string").str.strip().str.replace("_", "/", regex=False).str.upper()


def reference_map(udm_defect_reference, defect_collection):
    """udm_defect_reference rows of one defect_collection (+ aliases): _key (defect_id), _stripped (without the
    survey part), _upc (when the export has upc) and defect_reference_id."""
    colls = [defect_collection] + COLLECTION_ALIASES.get(defect_collection, [])
    ref = udm_defect_reference.loc[udm_defect_reference["defect_collection"].isin(colls)]
    out = pd.DataFrame({"_key": match_key(ref["defect_id"]), "defect_reference_id": ref["id"].astype("string")})
    out["_stripped"] = without_survey_part(ref["defect_id"])
    out["_upc"] = _upc(ref["upc"]) if "upc" in ref.columns else pd.NA
    return out.dropna(subset=["_key"]).sort_values("_key", kind="mergesort").reset_index(drop=True)


def _lookup(ref, key, scoped, label):
    """{(upc, key) or key: defect_reference_id}; the first reference kept when several share a key (logged)."""
    cols = ["_upc", key] if scoped else [key]
    dups = ref.duplicated(cols, keep="first")
    if dups.any():
        log.info("  %s: %s reference(s) share a %s with another one - the first is used", label, int(dups.sum()),
                 "upc + " + key if scoped else key)
    kept = ref[~dups]
    index = pd.MultiIndex.from_frame(kept[cols]) if scoped else pd.Index(kept[key])
    return pd.Series(kept["defect_reference_id"].to_numpy(), index=index)


def case_status(dlm_defect_case):
    """defect_reference_id -> current_status."""
    cases = dlm_defect_case[["defect_reference_id", "current_status"]].dropna(subset=["defect_reference_id"])
    return _unique(cases, "defect_reference_id", "dlm_defect_case")


def final_status(current_status):
    """'Closed' for CLOSED / CANCELLED, else 'Open' (also when current_status is empty)."""
    status = current_status.astype("string").str.strip().str.upper()
    out = pd.Series("Open", index=current_status.index, dtype="string")
    out[status.isin(CLOSED_STATUSES).fillna(False).astype(bool)] = "Closed"
    return out


def _with_status(silver, status):
    """silver with the status columns placed right after id."""
    rest = [c for c in silver.columns if c not in ["id"] + STATUS_COLUMNS]
    return pd.concat([silver[["id"]].reset_index(drop=True), status[STATUS_COLUMNS].reset_index(drop=True),
                      silver[rest].reset_index(drop=True)], axis=1)


def add_status(silver, defect_collection, udm_defect_reference, cases, silver_key="id"):
    """silver + defect_reference_id / current_status / final_status.
    silver_key: the silver column tried first (RisView.STATUS_KEY = display_defect_id), then FALLBACK_KEYS, then both
    without the survey part (see the module docstring)."""
    if silver_key not in silver.columns:
        raise KeyError(f"{defect_collection}: the silver table has no {silver_key} column (RisView.STATUS_KEY), "
                       f"needed to match udm_defect_reference.defect_id")
    ref = reference_map(udm_defect_reference, defect_collection)
    scoped = "upc" in silver.columns and ref["_upc"].notna().any()
    silver_upc = _upc(silver["upc"]).reset_index(drop=True) if scoped else None
    columns = [silver_key] + [c for c in FALLBACK_KEYS if c != silver_key and c in silver.columns]
    steps = [(c, "_key") for c in columns] + [(c, "_stripped") for c in columns]
    found = pd.Series(pd.NA, index=range(len(silver)), dtype="string")
    by_step = []
    for col, ref_key in steps:
        todo = found.isna()
        if not todo.any() or ref.empty:
            break
        values = (match_key if ref_key == "_key" else without_survey_part)(silver[col]).reset_index(drop=True)
        lookup = _lookup(ref, ref_key, scoped, defect_collection)
        keys = pd.MultiIndex.from_arrays([silver_upc[todo], values[todo]]) if scoped else pd.Index(values[todo])
        hit = pd.Series(lookup.reindex(keys).to_numpy(), index=found.index[todo]).dropna()
        found[hit.index] = hit.astype("string")
        by_step.append(f"{col}{'' if ref_key == '_key' else ' (no survey part)'}={len(hit):,}")

    keys = pd.DataFrame({"defect_reference_id": found})
    keys = keys.merge(cases, on="defect_reference_id", how="left", validate="many_to_one")
    keys["final_status"] = final_status(keys["current_status"])
    if len(keys) != len(silver):
        raise AssertionError("Join changed the row count")

    out = _with_status(silver, keys)
    counts = out["final_status"].value_counts(dropna=False)
    log.info("  %-28s defect_reference_id: %s / %s (%s%s) | current_status: %s | final_status: %s",
             defect_collection, f"{int(out['defect_reference_id'].notna().sum()):,}", f"{len(out):,}",
             ", ".join(by_step) or "no reference", ", within the UPC" if scoped else "",
             f"{int(out['current_status'].notna().sum()):,}",
             ", ".join(f"{'null' if pd.isna(k) else k}={v:,}" for k, v in counts.items()))
    return out


def add_open_status(silver, label):
    """New survey (not in ris_view_data yet): no DB lookup — defect_reference_id / current_status empty,
    final_status 'Open' on every row. Same columns and order as add_status."""
    status = pd.DataFrame({"defect_reference_id": pd.NA, "current_status": pd.NA, "final_status": "Open"},
                          index=range(len(silver)))
    out = _with_status(silver, status)
    log.info("  %-28s new surveys: %s rows | final_status: Open (no DB lookup)", label, f"{len(out):,}")
    return out
