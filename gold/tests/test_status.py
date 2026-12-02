"""The status rule the KPI depends on: Closed only for CLOSED / CANCELLED, Open otherwise (also with no case)."""
import pandas as pd
import pytest

from ris_kpi.ris_view.status import add_status, case_status, final_status


def test_final_status():
    s = pd.Series(["CLOSED", " cancelled ", "ASSIGNED", None])
    assert final_status(s).tolist() == ["Closed", "Closed", "Open", "Open"]


def test_add_status_joins_without_changing_rows():
    silver = pd.DataFrame({"id": ["1", "2", "3"], "metric": ["a", "b", "c"]})
    ref = pd.DataFrame({"defect_collection": ["rutting_parent"] * 2 + ["other"],
                        "defect_id": ["1", "2", "3"], "id": ["r1", "r2", "r3"]})
    cases = case_status(pd.DataFrame({"defect_reference_id": ["r1", "r2"], "current_status": ["CLOSED", "OPEN"]}))

    out = add_status(silver, "rutting_parent", ref, cases)

    assert list(out.columns) == ["id", "defect_reference_id", "current_status", "final_status", "metric"]
    assert out["final_status"].tolist() == ["Closed", "Open", "Open"]  # id 3 has no reference -> Open
    assert out["metric"].tolist() == ["a", "b", "c"]


def test_match_column_per_table():
    """roughness / rutting parent: silver defect_id; cracking / pothole / ravelling: silver id."""
    from ris_kpi.config import RisView
    assert RisView.STATUS_KEY == {"master_roughness_parent": "defect_id", "master_rutting_parent": "defect_id",
                                  "master_ravelling": "id", "master_pothole": "id", "master_cracking_as_per_ca": "id"}
    assert set(RisView.STATUS_KEY) == set(RisView.STATUS_TABLES)


def test_parent_matched_on_the_silver_defect_id():
    """Roughness / rutting parent: silver defect_id = defect_id; not the row id; empty defect_id -> Open."""
    from ris_kpi.config import RisView
    silver = pd.DataFrame({"id": ["N_1_master_roughness_parent_L1_0", "N_1_master_roughness_parent_L1_1",
                                  "N_1_master_roughness_parent_L1_2"],
                           "defect_id": ["N_1_L1_0_1", None, "N_1_L1_2_3"]})
    ref = pd.DataFrame({"defect_collection": ["roughness_parent"] * 3,
                        "defect_id": ["N_1_L1_0_1", "N_1_master_roughness_parent_L1_1", "other"],
                        "id": ["r1", "r-rowid", "r3"]})
    cases = case_status(pd.DataFrame({"defect_reference_id": ["r1", "r-rowid", "r3"],
                                      "current_status": ["CLOSED"] * 3}))
    out = add_status(silver, "roughness_parent", ref, cases,
                     silver_key=RisView.STATUS_KEY["master_roughness_parent"])
    assert out["defect_reference_id"].iloc[0] == "r1"
    assert out["defect_reference_id"].iloc[1:].isna().all()      # row id not matched; empty defect_id matches nothing
    assert out["final_status"].tolist() == ["Closed", "Open", "Open"]


def test_status_matched_on_the_silver_id_only():
    """Pothole (cracking, ravelling): only the silver id is matched to defect_id, not display_defect_id, not the id
    without the _P2_C1 part."""
    from ris_kpi.config import RisView
    silver = pd.DataFrame({
        "id": ["N_1_P2_C1_master_pothole_000001", " N_1_P2_C1_master_pothole_000002 ", "101.0",
               "N_1_P2_C1_master_pothole_000004", "N_1_P2_C1_master_pothole_000005"],
        "display_defect_id": ["D/1", "D/2", "D/3", "D/4", "D/5"]})
    ref = pd.DataFrame({"defect_collection": ["pothole_child_ca"] * 4 + ["other"],
                        "defect_id": ["N_1_P2_C1_master_pothole_000001", "N_1_P2_C1_master_pothole_000002", "101",
                                      "N_1_master_pothole_000004", "N_1_P2_C1_master_pothole_000005"],
                        "id": ["r1", "r2", "r3", "r4", "r5"]})
    ref = pd.concat([ref, pd.DataFrame({"defect_collection": ["pothole_child_ca"], "defect_id": ["D/4"],
                                        "id": ["r-display"]})], ignore_index=True)
    cases = case_status(pd.DataFrame({"defect_reference_id": ["r1", "r2", "r3", "r4", "r5", "r-display"],
                                      "current_status": ["CLOSED"] * 6}))
    out = add_status(silver, "pothole_child_ca", ref, cases, silver_key=RisView.STATUS_KEY["master_pothole"])
    assert out["defect_reference_id"].tolist()[:3] == ["r1", "r2", "r3"]      # exact id; spaces / '101.0' trimmed
    assert out["defect_reference_id"].iloc[3:].isna().all()   # no survey-part / display-id match; r5 other collection
    assert out["final_status"].tolist() == ["Closed", "Closed", "Closed", "Open", "Open"]
    assert out["id"].tolist() == silver["id"].tolist()            # silver id kept as it is


def test_silver_id_matched_within_the_upc_and_first_of_several_references():
    silver = pd.DataFrame({"upc": ["N/08009/04002/GJ", "N/08009/05001/GJ"],
                           "id": ["X_master_roughness_parent_RHS_228000", "X_master_roughness_parent_RHS_228000"]})
    ref = pd.DataFrame({"defect_collection": ["roughness_parent"] * 3,
                        "upc": ["N_08009_04002_GJ", "N/08009/04002/GJ", "N/08009/09999/GJ"],    # '_' = '/'
                        "defect_id": ["X_master_roughness_parent_RHS_228000"] * 3, "id": ["a", "b", "c"]})
    cases = case_status(pd.DataFrame({"defect_reference_id": ["a", "b", "c"],
                                      "current_status": ["CLOSED", "OPEN", "CLOSED"]}))
    out = add_status(silver, "roughness_parent", ref, cases)
    assert out["defect_reference_id"].iloc[0] == "a"              # own UPC: the first of its two references
    assert pd.isna(out["defect_reference_id"].iloc[1])            # same id, but no reference of its UPC
    assert out["final_status"].iloc[1] == "Open" and len(out) == 2


def test_ravelling_references_of_the_child_collection():
    silver = pd.DataFrame({"upc": ["N/1"], "id": ["N_1_P1_C1_master_ravelling_000737"]})
    ref = pd.DataFrame({"defect_collection": ["ravelling_child_ca"], "upc": ["N/1"],
                        "defect_id": ["N_1_P1_C1_master_ravelling_000737"], "id": ["rv"]})
    cases = case_status(pd.DataFrame({"defect_reference_id": ["rv"], "current_status": ["CLOSED"]}))
    out = add_status(silver, "ravelling_parent", ref, cases)
    assert out["defect_reference_id"].tolist() == ["rv"] and out["final_status"].tolist() == ["Closed"]


def test_missing_status_key_column_is_reported():
    ref = pd.DataFrame({"defect_collection": ["c"], "defect_id": ["1"], "id": ["r1"]})
    cases = case_status(pd.DataFrame({"defect_reference_id": ["r1"], "current_status": ["CLOSED"]}))
    with pytest.raises(KeyError, match="display_defect_id"):
        add_status(pd.DataFrame({"id": ["1"]}), "c", ref, cases, silver_key="display_defect_id")


def test_duplicate_case_rows_are_rejected():
    with pytest.raises(ValueError, match="duplicate"):
        case_status(pd.DataFrame({"defect_reference_id": ["r1", "r1"], "current_status": ["OPEN", "CLOSED"]}))
