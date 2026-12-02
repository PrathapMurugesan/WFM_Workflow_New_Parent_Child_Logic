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


def test_status_matched_on_display_defect_id_first_then_the_silver_ids():
    """display_defect_id first; a row it does not match is matched on its id (DHMS keys references on silver ids)."""
    from ris_kpi.config import RisView
    assert RisView.STATUS_KEY == "display_defect_id"
    silver = pd.DataFrame({"id": ["uuid-a", "uuid-b", "uuid-c", "uuid-d"],
                           "display_defect_id": [101.0, " 102 ", None, "103"]})          # float / spaces / empty
    ref = pd.DataFrame({"defect_collection": ["pothole_child_ca"] * 3 + ["other"],
                        "defect_id": ["101", "102", "uuid-c", "103"], "id": ["r1", "r2", "r3", "r9"]})
    cases = case_status(pd.DataFrame({"defect_reference_id": ["r1", "r2", "r3"],
                                      "current_status": ["CLOSED", "ASSIGNED", "CLOSED"]}))
    out = add_status(silver, "pothole_child_ca", ref, cases, silver_key=RisView.STATUS_KEY)
    assert out["defect_reference_id"].tolist()[:3] == ["r1", "r2", "r3"]     # uuid-c: no display id -> its id
    assert pd.isna(out["defect_reference_id"].iloc[3])            # 103 is in another defect_collection
    assert out["final_status"].tolist() == ["Closed", "Open", "Closed", "Open"]
    assert out["id"].tolist() == silver["id"].tolist()            # silver id kept as it is


def test_dhms_references_on_silver_ids_within_the_upc_and_without_the_survey_part():
    """The DHMS forms seen in dhms_staging: display ids repeat across UPCs; references on the silver id / defect_id,
    old ones without the _P2_C1 part, and two references (old + new form) for one re-pushed defect."""
    silver = pd.DataFrame({
        "upc": ["N/08009/04002/GJ", "N/08009/05001/GJ", "N/01002/01001/GJ", "N/01002/01001/GJ"],
        "id": ["N_08009_04002_GJ_P2_C1_master_roughness_parent_RHS_228000",
               "N_08009_05001_GJ_P2_C1_master_roughness_parent_LHS_221000",
               "N_01002_01001_GJ_P1_C1_master_pothole_001334", "N_01002_01001_GJ_P1_C1_master_pothole_000009"],
        "defect_id": ["N_08009_04002_GJ_P2_C1_RHS_228000_229000", "N_08009_05001_GJ_P2_C1_LHS_221000_222000",
                      None, None],
        "display_defect_id": ["D/060426/N/00015", "D/060426/N/00015", "D/301225/N/00001", None]})
    ref = pd.DataFrame({
        "defect_collection": ["roughness_parent"] * 3 + ["pothole_child_ca"] * 2,
        "upc": ["N/08009/04002/GJ", "N/08009/04002/GJ", "N/08009/05001/GJ", "N/01002/01001/GJ", "N/01002/01001/GJ"],
        "defect_id": ["N_08009_04002_GJ_RHS_228000_229000", "N_08009_04002_GJ_P2_C1_RHS_228000_229000",
                      "N_08009_05001_GJ_LHS_221000_222000", "N_01002_01001_GJ_master_pothole_001334",
                      "N_01002_01001_GJ_master_pothole_000777"],
        "id": ["old-04002", "new-04002", "old-05001", "pot-1334", "pot-777"]})
    cases = case_status(pd.DataFrame({"defect_reference_id": ["new-04002", "old-04002", "old-05001", "pot-1334"],
                                      "current_status": ["DEFECT_ASSIGNED", "CLOSED", "CLOSED", "CLOSED"]}))
    rough = add_status(silver.iloc[:2], "roughness_parent", ref, cases, silver_key="display_defect_id")
    assert rough["defect_reference_id"].tolist() == ["new-04002", "old-05001"]   # exact form first; own UPC only
    assert rough["final_status"].tolist() == ["Open", "Closed"]
    pot = add_status(silver.iloc[2:], "pothole_child_ca", ref, cases, silver_key="display_defect_id")
    assert pot["defect_reference_id"].tolist()[0] == "pot-1334" and pd.isna(pot["defect_reference_id"].iloc[1])
    assert pot["final_status"].tolist() == ["Closed", "Open"] and len(pot) == 2


def test_ravelling_references_of_the_child_collection():
    silver = pd.DataFrame({"upc": ["N/1"], "id": ["N_1_P1_C1_master_ravelling_000737"], "display_defect_id": [None]})
    ref = pd.DataFrame({"defect_collection": ["ravelling_child_ca"], "upc": ["N/1"],
                        "defect_id": ["N_1_master_ravelling_000737"], "id": ["rv"]})
    cases = case_status(pd.DataFrame({"defect_reference_id": ["rv"], "current_status": ["CLOSED"]}))
    out = add_status(silver, "ravelling_parent", ref, cases, silver_key="display_defect_id")
    assert out["defect_reference_id"].tolist() == ["rv"] and out["final_status"].tolist() == ["Closed"]


def test_missing_status_key_column_is_reported():
    ref = pd.DataFrame({"defect_collection": ["c"], "defect_id": ["1"], "id": ["r1"]})
    cases = case_status(pd.DataFrame({"defect_reference_id": ["r1"], "current_status": ["CLOSED"]}))
    with pytest.raises(KeyError, match="display_defect_id"):
        add_status(pd.DataFrame({"id": ["1"]}), "c", ref, cases, silver_key="display_defect_id")


def test_duplicate_case_rows_are_rejected():
    with pytest.raises(ValueError, match="duplicate"):
        case_status(pd.DataFrame({"defect_reference_id": ["r1", "r1"], "current_status": ["OPEN", "CLOSED"]}))
