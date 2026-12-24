"""Two sources (wfm pushed, nsv S3 only), the DB id / delete plan, and the gold write-back (no AWS, no DB)."""
import pandas as pd
import pytest

from status_update import config, pipeline, push
from status_update import run as cli

U, S, SS = "U1", "SV1", "SRC1"


def view_rows(ids, statuses, counts, created="2026-11-27 01:30:00", survey=(U, S, SS)):
    n = len(ids)
    return pd.DataFrame({"id": ids, "upc": ["N/9"] * n, "phase": ["1"] * n, "cycle": ["1"] * n,
                         "upc_id": [survey[0]] * n, "survey_id": [survey[1]] * n, "survey_source_id": [survey[2]] * n,
                         "defect_detected_on": ["2026-01-05"] * n, "defect_type_id": ["dt-pot"] * n,
                         "status": statuses, "total_defects_ca": counts, "created_at": [created] * n,
                         "updated_at": [created] * n})


def test_plan_ids_keeps_db_ids_and_deletes_rows_no_longer_produced():
    db = view_rows(["db-open", "db-dup"], ["open", "open"], ["1", "1"], created="2026-11-20 10:00:00")
    db = pd.concat([db, view_rows(["db-other"], ["open"], ["5"], survey=("U2", "SV2", SS))])
    new = view_rows(["new-open", "new-close"], ["open", "close"], ["0", "1"])
    # the DB holds the open row twice (ambiguous): neither is matched -> both deleted, the rebuilt open row inserted
    out, stale, report = push.plan_ids(new, db[db["upc_id"] == U], "ris_view")
    assert out["id"].tolist() == ["new-open", "new-close"] and sorted(stale) == ["db-dup", "db-open"]
    single = db[db["id"] != "db-dup"]
    out, stale, report = push.plan_ids(new, single[single["upc_id"] == U], "ris_view")
    assert out["id"].tolist() == ["db-open", "new-close"] and stale == []
    assert out.loc[0, "created_at"] == "2026-11-20 10:00:00" and out.loc[0, "total_defects_ca"] == "0"
    assert report["matched"] == 1
    out, stale, _ = push.plan_ids(new, pd.DataFrame(), "ris_view")
    assert out["id"].tolist() == ["new-open", "new-close"] and stale == []


def test_scope_triples_and_mask():
    df = pd.concat([view_rows(["a"], ["open"], ["1"]), view_rows(["b"], ["open"], ["1"], survey=("u1 ", "sv1", "")),
                    view_rows(["c"], ["open"], ["1"], survey=("U3", "SV3", "SRC3"))])
    assert push.scope_triples(df) == [("u1", "sv1", "src1"), ("u3", "sv3", "src3")]
    mask = push.in_scope(df.reset_index(drop=True), [("u1", "sv1", "src1")])
    assert mask.tolist() == [True, False, False]


def test_write_back_replaces_the_pushed_surveys_in_latest_and_the_newest_dated_copy(tmp_path):
    gold = tmp_path / "Gold"
    other = view_rows(["keep"], ["open"], ["3"], survey=("U2", "SV2", SS))
    old = pd.concat([view_rows(["db-open"], ["open"], ["1"]), other]).assign(extra_col="x")
    for folder in ("Latest", "year=2026/month=11/day=26", "year=2026/month=11/day=20"):
        (gold / folder).mkdir(parents=True)
        old.to_csv(gold / folder / "ris_view_data.csv", index=False)
    pushed = view_rows(["db-open", "new-close"], ["open", "close"], ["0", "1"])
    push.write_back(gold / "Latest", {config.RIS_VIEW_NAME: pushed})
    for folder, changed in (("Latest", True), ("year=2026/month=11/day=26", True), ("year=2026/month=11/day=20", False)):
        df = pd.read_csv(gold / folder / "ris_view_data.csv", dtype=str, keep_default_na=False)
        if changed:
            assert sorted(df["id"]) == ["db-open", "keep", "new-close"]
            assert df.set_index("id").loc["db-open", "total_defects_ca"] == "0"
            assert df.set_index("id").loc["keep", "extra_col"] == "x" and list(df.columns) == list(old.columns)
        else:
            assert sorted(df["id"]) == ["db-open", "keep"]                   # older history untouched


@pytest.fixture
def two_sources(monkeypatch, tmp_path):
    for key in ["STATUS_SOURCES", "STATUS_PUSH", "S3_GOLD_OUTPUT_DIR", "UPC_FLOW_GOLD_DIR", "STATUS_WFM_GOLD_DIR",
                "STATUS_NSV_GOLD_DIR", "WFM_GOLD_SURVEY_ROOT", "UPC_FLOW_GOLD_ROOT"]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(config, "ENV_FILE", tmp_path / "none.env")
    monkeypatch.setenv("S3_GOLD_OUTPUT_DIR", "s3://b/Gold")
    calls = {"run": [], "push": [], "back": []}

    def fake_run(settings, latest, previous, dry_run=False, run_time=None):
        from ris_kpi import config as gold_config
        calls["run"].append((settings.source, str(settings.ris_input_dir), settings.survey_id_placeholder, dry_run))
        return {"changed": pd.DataFrame({"upc": ["N/9"]}),
                "surveys": pd.DataFrame({"result": ["recalculated"]}),
                "tables": {config.RIS_VIEW_NAME: view_rows(["n1"], ["open"], ["1"])}}

    monkeypatch.setattr(pipeline, "run", fake_run)
    monkeypatch.setattr(push, "push", lambda tables, dry_run=False, db_name=None:
                        calls["push"].append((sorted(tables), dry_run, db_name)) or tables)
    monkeypatch.setattr(push, "write_back", lambda gold_dir, pushed: calls["back"].append(str(gold_dir)))
    return calls


def test_both_sources_wfm_pushed_nsv_s3_only(two_sources):
    assert cli.main(["--db", "dhms_staging"]) == 0
    assert two_sources["run"] == [("wfm", config.WFM_GOLD_ROOT, False, False),
                                  ("nsv", config.NSV_GOLD_ROOT, True, False)]
    assert two_sources["push"] == [([config.RIS_VIEW_NAME], False, "dhms_staging")]
    assert two_sources["back"] == [config.WFM_GOLD_ROOT]


def test_dry_run_and_no_push(two_sources):
    assert cli.main(["--dry-run", "--source", "wfm"]) == 0
    assert two_sources["push"] == [([config.RIS_VIEW_NAME], True, None)] and two_sources["back"] == []
    assert cli.main(["--no-push"]) == 0
    assert len(two_sources["push"]) == 1


def test_a_failed_source_does_not_stop_the_other(two_sources, monkeypatch):
    def boom(tables, dry_run=False, db_name=None):
        raise RuntimeError("DB checks failed")
    monkeypatch.setattr(push, "push", boom)
    assert cli.main([]) == 1
    assert [r[0] for r in two_sources["run"]] == ["wfm", "nsv"]


def test_placeholder_switched_per_source_and_restored(monkeypatch):
    from ris_kpi import config as gold_config
    seen = []
    monkeypatch.setattr(pipeline, "run_source", lambda *a, **k: seen.append(gold_config.SURVEY_ID_PLACEHOLDER))
    before = gold_config.SURVEY_ID_PLACEHOLDER
    pipeline.run(config.Settings.from_env(source="nsv"))
    pipeline.run(config.Settings.from_env(source="wfm"))
    assert seen == [True, False] and gold_config.SURVEY_ID_PLACEHOLDER == before


def _survey_folder(root, zone, upc, survey, ids, latest=True):
    folder = root / f"Zone={zone}" / "Phase=1" / "Cycle=1" / f"UPC={upc}"
    df = view_rows(ids, ["open"] * len(ids), ["1"] * len(ids), survey=survey)
    paths = [folder / "Latest", folder / "year=2026/month=12/day=24"] if latest else [folder]
    for p in paths:
        p.mkdir(parents=True, exist_ok=True)
        df.to_csv(p / "ris_view_data.csv", index=False)
    return folder


def test_per_survey_root_read_and_written_back_per_survey(tmp_path):
    from status_update import surveys
    root = tmp_path / "Pipline_survey"
    a = _survey_folder(root, "A", "N_1", ("UA", "SA", SS), ["a-open"])
    b = _survey_folder(root, "B", "N_2", ("UB", "SB", SS), ["b-open"])
    (root / "status_update").mkdir()
    view_rows(["x"], ["open"], ["1"]).to_csv(root / "status_update" / "ris_view_data.csv", index=False)  # not a survey
    locs = surveys.gold_locations(root, "ris_view_data")
    assert [p.parent.parent.name for p in locs] == ["UPC=N_1", "UPC=N_2"]                # Latest/ of each survey
    assert len(surveys.ris_surveys(root)) == 1                                           # same upc/phase/cycle rows
    pushed = view_rows(["a-db", "a-close"], ["open", "close"], ["0", "1"], survey=("UA", "SA", SS))
    push.write_back(root, {config.RIS_VIEW_NAME: pushed})
    for folder in ("Latest", "year=2026/month=12/day=24"):
        got_a = pd.read_csv(a / folder / "ris_view_data.csv", dtype=str)
        got_b = pd.read_csv(b / folder / "ris_view_data.csv", dtype=str)
        assert sorted(got_a["id"]) == ["a-close", "a-db"]                               # survey A rebuilt
        assert got_b["id"].tolist() == ["b-open"]                                       # survey B untouched


def test_per_survey_root_without_latest_folder(tmp_path):
    from status_update import surveys
    root = tmp_path / "Processed_surveys"
    _survey_folder(root, "A", "N_1", ("UA", "SA", SS), ["a"], latest=False)
    locs = surveys.gold_locations(root, "ris_view_data")
    assert [p.parent.name for p in locs] == ["UPC=N_1"]
