"""DB id columns of ris_view_data / ris_trends_data, and the UPC lengths from master_upc_project."""
import uuid

import pandas as pd

from ris_kpi.ris_trends import db_ids as trends_ids
from ris_kpi.ris_view import db_ids as view_ids
from ris_kpi.ris_view.project_master import load_project_master

DB = {
    "master_upc_project": pd.DataFrame({"id": ["11", "12"], "upc": ["N/1", "N_2"],
                                        "length_km": ["10.5", "x"], "lane_length_km": ["42", None]}),
    "master_survey_system": pd.DataFrame({"id": ["9"], "system_code": ["NSV"]}),
    # survey_id: wfm_survey_schedule.id, same upc + survey_phase + survey_cycle, 'Survey Final Approved' only
    "wfm_survey_schedule": pd.DataFrame({"id": ["s1", "s1-old"], "upc": ["N/1", "N/1"],
                                         "survey_phase": ["Phase 1", "1"], "survey_cycle": ["Cycle 2", "2"],
                                         "current_status": ["Survey Final Approved", "Survey Interim Approved"]}),
    "master_defect_type": pd.DataFrame({
        "id": ["d-pot", "d-crack-rigid", "d-rut-flex"],
        "survey_system": ["NSV"] * 3,
        "asset_type": ["Flexible Pavement", "Rigid Pavements", "Flexible Pavement"],
        "defect_name": ["Pothole", "Crack on Rigid Pavement", "Rutting"]}),
}


def test_defect_type_keys():
    asset, name = view_ids.defect_type_keys(pd.Series(["Cracking", "Cracking", "Pothole", "Rutting", "Total"]),
                                            pd.Series(["Cement Concrete", "", None, "", ""]))
    assert asset.tolist()[:4] == ["Rigid Pavements", "Flexible Pavement", "Flexible Pavement", "Flexible Pavement"]
    assert name.tolist()[:4] == ["Crack on Rigid Pavement", "Cracking", "Pothole", "Rutting"]
    assert pd.isna(asset.iloc[4]) and pd.isna(name.iloc[4])


def view_rows(*rows):
    return pd.DataFrame([{"source_system": "NSV", "upc": u, "zone": "B", "phase": "1", "cycle": "2",
                          "defect_detected_on": "2026-01-05", "defect_type": d, "pavement_type": p, "status": "open",
                          "upc_length_km": 1.0, "upc_lane_length_km": 4.0, "total_defects_ca": 1,
                          "affected_length_ca_m": 10.0, "affected_length_ca_km": 0.01} for u, d, p in rows])


def test_view_ids_fallback_and_dropped_rows():
    out = view_ids.add_db_ids(view_rows(("N/1", "Pothole", None), ("N/1", "Cracking", "Cement Concrete"),
                                        ("N/1", "Rutting", None), ("N/1", "Total", None),
                                        ("N/2", "Pothole", None)), DB)
    out = view_ids.drop_rows_without_ids(out)                              # N/2: no wfm_survey_schedule row
    assert out["upc"].tolist() == ["N/1"] * 4
    assert out["upc_id"].unique().tolist() == ["11"] and out["survey_source_id"].unique().tolist() == ["9"]
    assert out["survey_id"].unique().tolist() == ["s1"]                    # same id on two rows: one survey
    assert out["defect_type_id"].tolist()[:3] == ["d-pot", "d-crack-rigid", "d-rut-flex"]
    assert pd.isna(out["defect_type_id"].iloc[3])                          # Total: no defect type id
    assert out["id"].is_unique and str(uuid.UUID(out["id"].iloc[0])) == out["id"].iloc[0]
    final = view_ids.finalize(out.assign(created_at="t", updated_at="t"))
    assert final.columns.tolist() == view_ids.FINAL_COLUMNS and "zone" not in final.columns


def test_trends_ids_and_dropped_rows():
    rows = pd.DataFrame({"upc": ["N/1", "N/2"], "phase": ["1", "1"], "cycle": ["2", "2"],
                         "source_system": ["NSV"] * 2, "defect_detected_on": ["2026-01-05"] * 2})
    out = trends_ids.drop_rows_without_ids(trends_ids.add_db_ids(rows, DB))
    assert out["upc"].tolist() == ["N/1"]                                  # N/2: no survey id -> dropped
    assert out[["upc_id", "survey_id", "survey_source_id"]].iloc[0].tolist() == ["11", "s1", "9"]
    assert "created_at" not in out.columns                                 # set when appended
    kept = trends_ids.drop_rows_without_ids(trends_ids.add_db_ids(rows, DB), drop=False)
    assert kept["upc"].tolist() == ["N/1", "N/2"] and pd.isna(kept["survey_id"].iloc[1])   # DROP_ROWS_WITHOUT_IDS=False


def test_view_rows_without_ids_kept_when_not_dropping():
    out = view_ids.add_db_ids(view_rows(("N/1", "Pothole", None), ("N/2", "Pothole", None)), DB)
    assert view_ids.drop_rows_without_ids(out)["upc"].tolist() == ["N/1"]
    kept = view_ids.drop_rows_without_ids(out, drop=False)
    assert kept["upc"].tolist() == ["N/1", "N/2"] and pd.isna(kept["survey_id"].iloc[1])


def test_drop_rows_setting_from_env(monkeypatch):
    from ris_kpi import config
    for value, expected in (("False", False), ("no", False), ("TRUE", True), ("", True)):
        monkeypatch.setenv("DROP_ROWS_WITHOUT_IDS", value)
        assert config.env_bool("DROP_ROWS_WITHOUT_IDS", True) is expected
    assert config.RisView.DROP_ROWS_WITHOUT_IDS is config.RisTrends.DROP_ROWS_WITHOUT_IDS   # one setting, both tables


def test_upc_lengths_from_master_upc_project():
    info = load_project_master(DB["master_upc_project"]).set_index("upc")
    assert info.loc["N/1", "upc_length_km"] == 10.5 and info.loc["N/1", "upc_lane_length_km"] == 42
    assert pd.isna(info.loc["N/2", "upc_length_km"])                       # '_' form read as '/', invalid -> NaN


def test_survey_id_matched_on_upc_phase_cycle_only():
    """survey_id: upc + survey_phase + survey_cycle; the survey date (defect_detected_on) is not part of the key."""
    db = dict(DB, wfm_survey_schedule=pd.DataFrame({
        "id": ["s1", "s2"], "upc": ["N_1", "N/2"], "survey_phase": ["1.0", "Phase 1"],
        "survey_cycle": ["Cycle 2", "2"], "current_status": ["Survey Final Approved"] * 2}))
    rows = pd.DataFrame({"upc": ["N_1", "N/1", "N/2", "N/1"], "phase": ["1", "1", "1", "1"],
                         "cycle": ["2", "2", "2", "3"], "source_system": ["NSV"] * 4,
                         "defect_detected_on": ["2026-01-05", "2026-03-09", None, "2026-01-05"]})
    out = trends_ids.add_db_ids(rows, db)
    assert out["survey_id"].tolist()[:3] == ["s1", "s1", "s2"]
    assert pd.isna(out["survey_id"].iloc[3])                               # cycle 3: no wfm_survey_schedule row
    view = view_ids.add_db_ids(view_rows(("N/1", "Pothole", None)).assign(defect_detected_on="2026-07-07"), db)
    assert view["survey_id"].tolist() == ["s1"]


# --- survey_id from wfm_survey_schedule -----------------------------------------------------------------------------

WFM = pd.DataFrame({
    "id": ["a1", "a2", "b1", "c1", "c2", "d1", "e1", "f1"],
    "upc": ["N/A", "N/A", "N_B", "N/C", "N/C", "N/D", "N/E", "N/F"],
    "survey_phase": ["1", "1", "Phase 1", "1", "1", "1", "1", "1"],
    "survey_cycle": ["1", "1", "Cycle 1", "1", "1", "1", "2", "1"],
    "current_status": ["Survey Final Approved", "Survey Interim Approved",      # A: final wins over interim
                       " survey final approved ",                                # B: case / spaces / 'Phase 1'
                       "Survey Final Approved", "Survey Final Approved",         # C: two final ids -> none
                       "Validation in Progress",                                 # D: other status -> none
                       "Survey Final Approved",                                  # E: cycle 2
                       "Survey Interim Approved"]})                              # F: interim only


def lookup(wfm=WFM):
    from ris_kpi.common.db_ids import survey_id_lookup
    out = survey_id_lookup(None, wfm)
    return {(u, p, c): s for u, p, c, s in zip(out["_upc"], out["_phase"], out["_cycle"], out["survey_id"])}


def test_survey_id_final_or_interim_approved_by_default(monkeypatch):
    monkeypatch.delenv("SURVEY_ID_STATUSES", raising=False)
    assert lookup() == {("N/A", "1", "1"): "a1", ("N/B", "1", "1"): "b1", ("N/E", "1", "2"): "e1",
                        ("N/F", "1", "1"): "f1"}


def test_survey_id_final_approved_only_when_set(monkeypatch):
    monkeypatch.setenv("SURVEY_ID_STATUSES", "Survey Final Approved")             # the NSV runs (upc_flow)
    assert lookup() == {("N/A", "1", "1"): "a1", ("N/B", "1", "1"): "b1", ("N/E", "1", "2"): "e1"}


def test_no_wfm_table_or_columns_no_survey_id():
    assert lookup(None) == {}
    assert lookup(WFM.drop(columns=["survey_cycle"])) == {}


def test_survey_data_map_no_longer_used():
    db = dict(DB, survey_data_map=pd.DataFrame({"survey_schedule_id": ["map-id"], "upc": ["N/1"], "phase": ["1"],
                                                "cycle": ["2"]}))
    rows = pd.DataFrame({"upc": ["N/1"], "phase": ["1"], "cycle": ["2"], "source_system": ["NSV"],
                         "defect_detected_on": ["2026-01-05"]})
    assert trends_ids.add_db_ids(rows, db)["survey_id"].tolist() == ["s1"]


def test_survey_id_override_wins_and_adds_surveys_missing_from_the_db_copy(monkeypatch):
    monkeypatch.delenv("SURVEY_ID_STATUSES", raising=False)
    # the WFM trigger's survey (its live wfm_survey_schedule row): N/B -> override; N/NEW not in the DB copy at all
    monkeypatch.setenv("SURVEY_ID_OVERRIDE", "N_B|1.0|1=live-b ; N/NEW|2|1=live-new; broken")
    assert lookup() == {("N/A", "1", "1"): "a1", ("N/B", "1", "1"): "live-b", ("N/E", "1", "2"): "e1",
                        ("N/F", "1", "1"): "f1", ("N/NEW", "2", "1"): "live-new"}
    db = dict(DB, wfm_survey_schedule=WFM,
              master_upc_project=pd.DataFrame({"id": ["u"], "upc": ["N/NEW"], "length_km": ["1"], "lane_length_km": ["4"]}))
    rows = pd.DataFrame({"upc": ["N_NEW"], "phase": ["2"], "cycle": ["1.0"], "source_system": ["NSV"],
                         "defect_detected_on": ["2026-01-05"]})
    assert trends_ids.add_db_ids(rows, db)["survey_id"].tolist() == ["live-new"]
    view = view_ids.add_db_ids(view_rows(("N/NEW", "Pothole", None)).assign(phase="2", cycle="1"), db)
    assert view["survey_id"].tolist() == ["live-new"]
    monkeypatch.delenv("SURVEY_ID_OVERRIDE")
    assert lookup()[("N/B", "1", "1")] == "b1"                             # unset: the lookup as before


def test_wfm_table_always_loaded():
    for f in (view_ids.id_db_tables, trends_ids.id_db_tables):
        assert "wfm_survey_schedule" in f(True) and "wfm_survey_schedule" in f(False)
        assert "survey_data_map" not in f(True)


def test_survey_id_fallback_setting_from_env(monkeypatch):
    import subprocess, sys, os
    for value, expected in (("False", "False"), ("True", "True"), ("", "True")):
        env = dict(os.environ, SURVEY_ID_FALLBACK=value)
        out = subprocess.run([sys.executable, "-c", "from ris_kpi import config as c; "
                              "print(c.SURVEY_ID_FALLBACK, c.RisView.SURVEY_ID_FALLBACK, c.RisTrends.SURVEY_ID_FALLBACK)"],
                             env=env, capture_output=True, text=True, check=True).stdout.split()
        assert out == [expected] * 3


def test_old_names_used_as_fallback():
    db = dict(DB, master_defect_type=pd.DataFrame({
        "id": ["old-rough", "old-rut"], "survey_system": ["NSV"] * 2,
        "asset_type": ["Pavement (NSV)", "PAVEMENT"], "defect_name": ["Roughness", "Rutting"]}))
    out = view_ids.add_db_ids(view_rows(("N/1", "Roughness", None), ("N/1", "Rutting", None)), db)
    assert out["defect_type_id"].tolist() == ["old-rough", "old-rut"]


def test_refresh_replaces_stale_ids_on_saved_rows():
    db = dict(DB, master_defect_type=pd.DataFrame({
        "id": ["new-rough", "new-rav", "d-pot"], "survey_system": ["NSV"] * 3,
        "asset_type": ["Flexible Pavement"] * 3, "defect_name": ["Roughness", "Ravelling/ Stripping", "Pothole"]}))
    saved = pd.DataFrame({"survey_source_id": ["9", "9", "9", "9", "unknown"],
                          "defect_type": ["Roughness", "Ravelling", "Pothole", "Total", "Pothole"],
                          "pavement_type": ["", "", "", "", ""],
                          "defect_type_id": ["stale-1", "stale-2", "d-pot", None, "keep-me"],
                          "updated_at": ["t0"] * 5})
    out = view_ids.refresh_defect_type_ids(saved, db, touch=("updated_at", "t1"))
    assert out["defect_type_id"].tolist()[:3] == ["new-rough", "new-rav", "d-pot"]
    assert out["defect_type_id"].iloc[3] is None                         # Total: none
    assert out["defect_type_id"].iloc[4] == "keep-me"                    # unknown survey system: left as saved
    assert out["updated_at"].tolist() == ["t1", "t1", "t0", "t0", "t0"]  # touched only where the id changed
