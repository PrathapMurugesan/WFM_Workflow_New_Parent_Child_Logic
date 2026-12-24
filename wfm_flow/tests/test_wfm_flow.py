"""WFM flow rules with local folders instead of S3 and a fake run.py instead of the pipeline (no AWS, no DB).

    python -m pytest -q wfm_flow/tests
"""
import io
import json
import os
import sys
import textwrap
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

SID = "57d89b35-0ceb-4bcc-b35a-fb947c0f8268"
STAGES = ["bronze", "silver", "images", "gold", "push_silver", "push_gold"]
UPC = "N/04018/05002/AP"


def schedule(sid=SID, status="Survey Final Approved", updated="2026-11-20T10:00:00", reports=None, validation=None):
    reports = {t: "REPORT_APPROVED" for t in ("D1", "D2", "D3", "D4")} if reports is None else reports
    return {"schedule": {"id": sid, "upc": UPC, "_zone_code": "D", "survey_phase": 1, "survey_cycle": "Cycle 2",
                         "current_status": status, "updated_at": updated, "project_name": "test",
                         "scheduled_date": "2026-11-18", "actual_survey_end_date": "2026-01-01"},
            "reports": [{"report_type": t, "current_status": s, "updated_at": updated} for t, s in reports.items()],
            "validation": validation}


def make_upload(base: Path, sid=SID):
    """A WFM upload: D1..D4/<timestamp>-<name>, an older + newer upload of the same file, a zip, a video."""
    up = base / sid
    (up / "D1").mkdir(parents=True)
    (up / "D1" / "1793260589326-LRMS_DataTemplate.xlsx").write_bytes(b"new")
    (up / "D1" / "1693260589326-LRMS_DataTemplate.xlsx").write_bytes(b"old")       # superseded
    (up / "D2").mkdir()
    (up / "D2" / "1793260589400-D2 Comparison File.xlsm").write_bytes(b"d2")
    (up / "D3" / "GIS Mapping -As Per CA" / "GIS Shape Files" / "Cracking").mkdir(parents=True)
    (up / "D3" / "GIS Mapping -As Per CA" / "GIS Shape Files" / "Cracking" / "1793260591234-Cracking.shp").write_bytes(b"shp")
    (up / "D4").mkdir()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("Crack Images_DHMS/L1/a.jpg", b"jpg")
        z.writestr("__MACOSX/._a.jpg", b"x")
    (up / "D4" / "1794207928512-Crack_Images_DHMS.zip").write_bytes(buf.getvalue())
    (up / "D4" / "1794207928600-drive.mp4").write_bytes(b"video")
    return up


FAKE_RUN = textwrap.dedent("""
    import json, os, sys
    from datetime import datetime
    from pathlib import Path
    log_dir = Path(os.environ["LOG_DIR"])
    run = log_dir / f"run_{datetime.now():%Y%m%d_%H%M%S_%f}"
    run.mkdir(parents=True)
    stage = sys.argv[sys.argv.index("--only") + 1]
    codes = dict(x.split("=") for x in os.environ.get("FAKE_RUN_CODES", "").split(",") if x)
    code = int(codes.get(stage, os.environ.get("FAKE_RUN_CODE", "0")))
    text = f"!! STOPPED: {stage} N/04018/05002/AP: warning (exit 2)\\n" if code == 1 else "Every step OK\\n"
    (run / "pipeline.log").write_text(text)
    rec = Path(os.environ["FAKE_RUN_RECORD"])
    calls = json.loads(rec.read_text()) if rec.exists() else []
    calls.append({"argv": sys.argv[1:], "raw": os.environ.get("RAW_S3_ROOT"),
                  "survey_id": os.environ.get("SURVEY_ID_OVERRIDE"), "gold_root": os.environ.get("GOLD_SURVEY_ROOT"),
                  "end": os.environ.get("NSV_SURVEY_END_DATE")})
    rec.write_text(json.dumps(calls))
    sys.exit(code)
""")


@pytest.fixture
def env(tmp_path, monkeypatch):
    (tmp_path / "repo.env").write_text("DB_NAME=test_db\nDB_HOST=h\nDB_USER=u\nDB_PASSWORD=p\n")
    uploads, stage = tmp_path / "uploads", tmp_path / "stage"
    monkeypatch.setenv("PIPELINE_ENV", str(tmp_path / "repo.env"))
    monkeypatch.setenv("WFM_ENV", str(tmp_path / "none.env"))
    monkeypatch.setenv("WFM_REPORTS_S3_ROOT", str(uploads))
    monkeypatch.setenv("WFM_STAGE_S3", str(stage))
    monkeypatch.setenv("WFM_STATE_S3", "")
    monkeypatch.setenv("WFM_WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("FAKE_RUN_RECORD", str(tmp_path / "calls.json"))
    for m in [m for m in sys.modules if m.startswith(("wfm_flow", "pipeline"))]:
        del sys.modules[m]
    from wfm_flow import metadata, trigger
    fake = tmp_path / "fake_run.py"
    fake.write_text(FAKE_RUN)
    monkeypatch.setattr(trigger, "RUN_PY", fake)
    items = [schedule()]
    monkeypatch.setattr(metadata, "list_surveys", lambda cfg, sid=None: [i for i in items if not sid or i["schedule"]["id"] == sid])
    files = {"rows": None}                                     # wfm_report_version rows (None: no table)
    monkeypatch.setattr(metadata, "current_files", lambda cfg, sid: files["rows"])
    make_upload(uploads)
    return {"tmp": tmp_path, "trigger": trigger, "items": items, "stage": stage, "files": files,
            "calls": lambda: json.loads((tmp_path / "calls.json").read_text()) if (tmp_path / "calls.json").exists() else [],
            "state": lambda: json.loads((tmp_path / "work" / "state" / "wfm_trigger_state.json").read_text())}


def test_migrate_layout(env):
    from wfm_flow.migrate import migrate
    stale = env["stage"] / "Zone D/Phase 1/Cycle 2/N_04018_05002_AP/Deliverable 1 - RAMS Data/old_file.xlsx"
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"from an earlier upload")
    m = migrate(str(env["tmp"] / "uploads" / SID), SID, "D", "1", "2", UPC, str(env["stage"]), log=lambda *_: None)
    upc = env["stage"] / "Zone D/Phase 1/Cycle 2/N_04018_05002_AP"
    files = sorted(p.relative_to(upc).as_posix() for p in upc.rglob("*") if p.is_file())
    assert files == ["Deliverable 1 - RAMS Data/LRMS_DataTemplate.xlsx",
                     "Deliverable 2 - Comparison/D2 Comparison File.xlsm",
                     "Deliverable 4 - NHAI One & Inspection Sathi Format/Crack_Images_DHMS/L1/a.jpg"]
    assert (upc / "Deliverable 1 - RAMS Data/LRMS_DataTemplate.xlsx").read_bytes() == b"new"     # newest upload
    assert m["earlier_files_removed"] == 1 and m["videos_skipped"] == 1 and m["unreadable_count"] == 0
    assert m["deliverables"] == ["d1", "d2", "d4"]                  # D3 (GIS) is not copied
    assert [p.rsplit("/", 1)[-1] for p in m["skipped_d3"]] == ["Cracking.shp"]
    assert (env["stage"] / "_manifests" / f"{SID}.json").is_file()


def test_bronze_finds_the_stage_layout(env):
    """bronze/run_download.py (unchanged) maps the stage folders to d1..d4 of the right survey."""
    from wfm_flow.migrate import migrate
    migrate(str(env["tmp"] / "uploads" / SID), SID, "D", "1", "2", UPC, str(env["stage"]), log=lambda *_: None)
    sys.path.insert(0, str(ROOT / "bronze"))
    import run_download
    folders, rows, missing = run_download.find_deliverables(env["stage"], [UPC])
    assert not missing
    assert sorted(folders) == [f"nsv/zone=D/phase=1/cycle=2/N-04018-05002-AP/d{i}" for i in (1, 2, 4)]   # no D3


def test_trigger_runs_new_survey_once(env):
    t = env["trigger"]
    assert t.main([]) == 0
    calls = env["calls"]()
    assert [c["argv"][2] for c in calls] == STAGES                         # one run.py per stage, the DB last
    assert calls[0]["argv"] == ["--scheduled", "--only", "bronze", "--zone", "D", "--phase", "1", "--cycle", "2",
                                "--upc", UPC]
    assert calls[0]["raw"].rstrip("/") == str(env["stage"]).replace("\\", "/").rstrip("/") or \
        calls[0]["raw"].rstrip("/") == str(env["stage"]).rstrip("/")
    assert {c["survey_id"] for c in calls} == {f"{UPC}|1|2={SID}"}     # gold takes the trigger's survey id
    # gold / push_gold of the survey in its own folder under WFM_GOLD_SURVEY_ROOT (default Gold/Pipline_survey)
    assert {c["gold_root"] for c in calls} == {"s3://dhms-new-stgae/DHMS/NSV/Gold/Pipline_survey"}
    assert {c["end"] for c in calls} == {"2026-11-18"}     # end date = wfm_survey_schedule.scheduled_date only
    s = env["state"]()[SID]
    assert s["status"] == "ok" and s["upc"] == UPC and s["run_log"]
    assert t.main([]) == 0                       # processed: not again
    assert len(env["calls"]()) == 6
    assert t.main(["--survey", SID, "--force"]) == 0
    assert len(env["calls"]()) == 12


def test_not_ready_is_skipped(env):
    env["items"][0] = schedule(status="Survey Submitted")
    assert env["trigger"].main([]) == 0
    assert env["calls"]() == []


def test_stopped_runs_again_only_after_a_new_upload(env, monkeypatch):
    t = env["trigger"]
    monkeypatch.setenv("WFM_CONTINUE_ON_WARNING", "")                  # strict: every warning stops
    monkeypatch.setenv("FAKE_RUN_CODE", "1")
    assert t.main([]) == 1
    s = env["state"]()[SID]
    assert s["status"] == "stopped" and s["stopped_at"].startswith("bronze")
    assert t.main([]) == 0                       # same upload: left alone
    assert len(env["calls"]()) == 1
    env["items"][0] = schedule(updated="2026-11-22T09:00:00")      # vendor uploaded again
    monkeypatch.setenv("FAKE_RUN_CODE", "0")
    assert t.main([]) == 0
    assert len(env["calls"]()) == 7 and env["state"]()[SID]["status"] == "ok"


def test_failed_is_retried_up_to_max_attempts(env, monkeypatch):
    t = env["trigger"]
    monkeypatch.setenv("FAKE_RUN_CODE", "3")     # crash, no STOPPED line
    for _ in range(4):
        t.main([])
    assert len(env["calls"]()) == 3              # WFM_MAX_ATTEMPTS = 3
    assert env["state"]()[SID]["status"] == "failed"


def test_data_warnings_are_passed_and_recorded(env, monkeypatch):
    """bronze / silver warnings (missing CRRI workbook, DQ vs D2) do not stop the survey; the DB stages still run."""
    monkeypatch.setenv("FAKE_RUN_CODES", "bronze=1,silver=1")
    assert env["trigger"].main([]) == 0
    assert [c["argv"][2] for c in env["calls"]()] == STAGES
    s = env["state"]()[SID]
    assert s["status"] == "warnings" and s["note"].count("warning passed") == 2
    assert env["trigger"].main([]) == 0 and len(env["calls"]()) == 6       # processed: not again


def test_warning_outside_the_list_stops(env, monkeypatch):
    monkeypatch.setenv("FAKE_RUN_CODES", "gold=1")
    assert env["trigger"].main([]) == 1
    assert [c["argv"][2] for c in env["calls"]()] == ["bronze", "silver", "images", "gold"]   # no DB push
    s = env["state"]()[SID]
    assert s["status"] == "stopped" and s["stopped_at"].startswith("gold")


def test_dry_run_runs_nothing(env):
    assert env["trigger"].main(["--dry-run"]) == 0
    assert env["calls"]() == [] and not (env["tmp"] / "work" / "state" / "wfm_trigger_state.json").exists()


def test_details_from_schedule():
    from wfm_flow.metadata import eligibility, survey_details
    d = survey_details(schedule()["schedule"])
    assert (d["upc"], d["zone"], d["phase"], d["cycle"]) == (UPC, "D", "1", "2")
    ok, why = eligibility({"current_status": "survey  final approved"}, [], ["Survey Final Approved"])
    assert ok and not why
    ok, why = eligibility({"current_status": "Draft", "deleted_at": "x"}, [], ["Survey Final Approved"])
    assert not ok and len(why) == 2


def test_reports_must_all_be_report_approved():
    from wfm_flow.metadata import eligibility
    final, d14 = ["Survey Final Approved"], ["D1", "D2", "D3", "D4"]
    item = schedule()
    assert eligibility(item["schedule"], item["reports"], final, d14) == (True, [])
    item = schedule(reports={"D1": "REPORT_APPROVED", "D2": "REPORT_VALIDATED", "D4": "REPORT_APPROVED"})
    ok, why = eligibility(item["schedule"], item["reports"], final, d14)
    assert not ok and why == ["D2: REPORT_VALIDATED (needs REPORT_APPROVED)", "D3: no report"]
    # approved_at alone is not enough; the newest row of a type decides
    rows = [{"report_type": t, "current_status": "REPORT_APPROVED", "updated_at": "2026-11-20"} for t in d14]
    rows += [{"report_type": "D1", "current_status": "REPORT_SUBMITTED", "approved_at": "2026-11-21",
              "updated_at": "2026-11-22"}]
    ok, why = eligibility(item["schedule"], rows, final, d14)
    assert not ok and why == ["D1: REPORT_SUBMITTED (needs REPORT_APPROVED)"]
    assert eligibility(item["schedule"], [], final, []) == (True, [])        # WFM_REQUIRED_REPORTS= : status only


def test_validation_modes():
    from wfm_flow.metadata import eligibility, validation_text
    item, final = schedule(), ["Survey Final Approved"]
    failed = {"status": "FAILED", "error_count": 12, "created_at": "2026-12-01T10:00:00"}
    assert validation_text(failed) == "FAILED (12 errors, 2026-12-01 10:00)"
    assert validation_text(None) == "no validation run" and validation_text({"status": "PASSED"}) == "PASSED"
    assert eligibility(item["schedule"], item["reports"], final, [], failed, "warn")[0]
    ok, why = eligibility(item["schedule"], item["reports"], final, [], failed, "passed")
    assert not ok and why == ["validation: FAILED (12 errors, 2026-12-01 10:00) (needs PASSED)"]
    assert not eligibility(item["schedule"], item["reports"], final, [], None, "passed")[0]
    assert eligibility(item["schedule"], item["reports"], final, [], {"status": "passed"}, "passed")[0]
    ok, why = eligibility(item["schedule"], item["reports"], final, [], failed, "not_failed")
    assert not ok and why[0].startswith("validation: FAILED (12 errors")
    assert not eligibility(item["schedule"], item["reports"], final, [], {"status": "ERRORED"}, "not_failed")[0]
    assert eligibility(item["schedule"], item["reports"], final, [], None, "not_failed")[0]
    assert eligibility(item["schedule"], item["reports"], final, [], {"status": "PASSED"}, "not_failed")[0]


def test_trigger_waits_for_the_reports_and_logs_why(env, capsys):
    # required = D2,D4: D2 not approved -> waits; D1 / D3 status never matters
    env["items"][0] = schedule(reports={"D1": "REPORT_SUBMITTED", "D2": "REPORT_SUBMITTED", "D3": "REPORT_SUBMITTED",
                                        "D4": "REPORT_APPROVED"})
    assert env["trigger"].main([]) == 0
    assert env["calls"]() == []
    out = capsys.readouterr().out
    assert "D2: REPORT_SUBMITTED (needs REPORT_APPROVED)" in out and "D1:" not in out and "D3:" not in out
    env["items"][0] = schedule(validation={"status": "FAILED", "error_count": 3})       # default not_failed: waits
    assert env["trigger"].main([]) == 0
    assert env["calls"]() == [] and "not_ready - validation: FAILED (3 errors)" in capsys.readouterr().out
    env["items"][0] = schedule(validation={"status": "PASSED"})
    assert env["trigger"].main([]) == 0
    assert len(env["calls"]()) == 6 and "validation PASSED" in capsys.readouterr().out


def test_final_approved_without_any_report_is_counted_quietly(env, capsys):
    env["items"][0] = schedule(reports={})
    assert env["trigger"].main([]) == 0
    assert env["calls"]() == []
    out = capsys.readouterr().out
    assert "'no_reports': 1" in out and "skip " not in out
    assert env["trigger"].main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    # default WFM_REQUIRED_REPORTS = D2,D4: D1 is optional (pavement type comes from D4)
    assert "no_reports - D2: no report; D4: no report" in out and "D1: no report" not in out


def test_default_required_reports_are_d2_d4():
    from wfm_flow.settings import DEFAULTS
    assert DEFAULTS["WFM_REQUIRED_REPORTS"] == "D2,D4"
    assert set(s.strip() for s in DEFAULTS["WFM_FINAL_STATUSES"].split(",")) == {
        "Survey Final Approved", "Survey Interim Approved"}


def test_upload_found_in_a_year_folder(env):
    """Not in WFM_REPORTS_S3_ROOT (<tmp>/uploads) -> <tmp>/2026/uploads/<id>/ is used; newest year first."""
    import shutil
    from wfm_flow.settings import WfmSettings
    trigger = env["trigger"]
    shutil.rmtree(env["tmp"] / "uploads" / SID)
    make_upload(env["tmp"] / "2026" / "uploads")
    (env["tmp"] / "2027" / "uploads").mkdir(parents=True)
    (env["tmp"] / "not_a_year").mkdir()
    roots = trigger.upload_roots(WfmSettings())
    assert [Path(r).relative_to(env["tmp"]).as_posix() for r in roots] == ["uploads", "2027/uploads", "2026/uploads"]
    up = trigger.s3_upload(WfmSettings(), SID)
    assert Path(up["location"]).parent == env["tmp"] / "2026" / "uploads" and up["deliverables"] == ["d1", "d2", "d3", "d4"]
    assert trigger.main([]) == 0
    assert [c["argv"][c["argv"].index("--only") + 1] for c in env["calls"]()] == STAGES
    assert env["state"]()[SID]["status"] == "ok"


def test_root_wins_and_years_can_be_switched_off(env, monkeypatch):
    from wfm_flow.settings import WfmSettings
    trigger = env["trigger"]
    make_upload(env["tmp"] / "2026" / "uploads")
    assert Path(trigger.s3_upload(WfmSettings(), SID)["location"]).parent == env["tmp"] / "uploads"
    monkeypatch.setenv("WFM_REPORTS_YEARS", "")
    assert len(trigger.upload_roots(WfmSettings())) == 1
    monkeypatch.setenv("WFM_REPORTS_YEARS", "2026")
    assert [Path(r).name for r in trigger.upload_roots(WfmSettings())] == ["uploads", "uploads"]


def test_s3_year_folder_names():
    from wfm_flow import trigger

    class Cfg:
        def get(self, k):
            return {"WFM_REPORTS_S3_ROOT": "s3://b/wfm_reports/staging/wfm/reports/", "WFM_REPORTS_YEARS": "2026,2027"}[k]
    assert trigger.upload_roots(Cfg()) == ["s3://b/wfm_reports/staging/wfm/reports",
                                           "s3://b/wfm_reports/staging/wfm/2027/reports",
                                           "s3://b/wfm_reports/staging/wfm/2026/reports"]


def version_rows(*paths, ids=None):
    """wfm_report_version rows; file_storage_path = the S3 key with the WFM root in front."""
    return [{"report_type": p.split("/")[0], "id": (ids or [f"v{i}" for i in range(len(paths))])[i],
             "file_storage_path": f"wfm_reports/staging/wfm/reports/{SID}/{p}"} for i, p in enumerate(paths)]


CURRENT = ["D1/1793260589326-LRMS_DataTemplate.xlsx", "D2/1793260589400-D2 Comparison File.xlsm",
           "D3/GIS Mapping -As Per CA/GIS Shape Files/Cracking/1793260591234-Cracking.shp",
           "D4/1794207928512-Crack_Images_DHMS.zip"]


def test_select_current_files():
    from wfm_flow.report_storage import select_current
    raw = ["D1/1793260589326-LRMS.xlsx", "D1/1693260589326-LRMS.xlsx", "D1/1793260589999-Discrepancy.xlsx",
           "D3/S/1793260591234-Cracking.shp", "D3/S/1793260591240-Cracking.dbf", "D3/S/1793260591241-Cracking.shx"]
    keys = [f"s3://bucket/wfm/reports/{SID}/D1/1793260589326-LRMS.xlsx", f"wfm/reports/{SID}/D3/S/1793260591234-Cracking.shp",
            f"wfm/reports/{SID}/D2/1799999999999-gone.xlsx"]
    kept, out, missing = select_current(raw, keys, SID)
    assert kept == ["D1/1793260589326-LRMS.xlsx", "D3/S/1793260591234-Cracking.shp", "D3/S/1793260591240-Cracking.dbf",
                    "D3/S/1793260591241-Cracking.shx"]                    # + the side files of the shapefile
    assert out == ["D1/1693260589326-LRMS.xlsx", "D1/1793260589999-Discrepancy.xlsx"]
    assert missing == [keys[2]]
    kept, _, missing = select_current(raw, ["other/prefix/1793260589326-LRMS.xlsx"], SID)    # no survey id: by name
    assert kept == ["D1/1793260589326-LRMS.xlsx"] and not missing


def run(status, when, *slots, errors=0):
    """A vendor_submission_validation row; slots = (group_code, slot_key, version_no)."""
    return {"status": status, "created_at": f"2026-12-0{when}", "error_count": errors,
            "file_versions": json.dumps([{"slot_key": k, "report_id": f"r{g}", "group_code": g, "version_no": v}
                                         for g, k, v in slots])}


D1 = [("D1", "LRMS_DATA_TEMPLATE", 1), ("D1", "RIS_DATA_TEMPLATE", 1)]
D2D4 = [("D2", "COMPARISON", 1), ("D4", "NSV_CRACKS_DHMS", 1)]


def test_combine_validation_takes_the_newest_run_per_slot():
    from wfm_flow.metadata import combine_validation, validation_text
    # 00e09266: D1 FAILED, later D1 PASSED; D2+D4 FAILED, later PASSED -> PASSED
    v = combine_validation([run("FAILED", "1T10:00", *D1, errors=3), run("FAILED", "1T10:05", *D2D4, errors=5),
                            run("PASSED", "1T10:10", *D1), run("PASSED", "1T10:20", *D2D4)])
    assert v["status"] == "PASSED" and not v["bad_slots"] and len(v["slots"]) == 4
    # 14a4e9cf: newest run (D2+D4) FAILED, D1 PASSED before -> FAILED on the D2/D4 slots only
    v = combine_validation([run("PASSED", "1T09:00", *D1), run("FAILED", "1T11:00", *D2D4, errors=7)])
    assert v["status"] == "FAILED" and v["bad_slots"] == ["COMPARISON", "NSV_CRACKS_DHMS"] and v["error_count"] == 7
    assert validation_text(v).startswith("FAILED (2 of 4 slots: D2 COMPARISON, D4 NSV_CRACKS_DHMS; 7 errors")
    # a newer D1-only PASSED run does not hide the D2+D4 failure (the 'newest row' rule would)
    v = combine_validation([run("FAILED", "1T11:00", *D2D4, errors=7), run("PASSED", "2T09:00", *D1)])
    assert v["status"] == "FAILED"
    assert combine_validation([run("ERRORED", "1T09:00", *D1), run("PASSED", "1T09:10", *D2D4)])["status"] == "ERRORED"
    assert combine_validation([{"status": "RUNNING", "created_at": "2026-12-01"}]) is None
    assert combine_validation([{"status": "FAILED", "created_at": "2026-12-01", "error_count": 2}])["status"] == "FAILED"


def version_rows_slots(*slots):
    return [{"report_type": g, "id": f"v{k}", "report_id": f"r{g}", "slot_key": k, "version_no": v,
             "file_storage_path": f"x/{SID}/{p}"} for (g, k, v), p in zip(slots, CURRENT)]


def test_validation_staleness():
    from wfm_flow.metadata import combine_validation, validation_staleness
    verdict = combine_validation([run("PASSED", "1T10:00", *D1), run("PASSED", "1T10:10", *D2D4)])
    same = version_rows_slots(*D1, *D2D4)
    assert validation_staleness(verdict, same) == "current"
    newer = version_rows_slots(*D1, ("D2", "COMPARISON", 2), D2D4[1])
    assert validation_staleness(verdict, newer) == "stale (D2 COMPARISON v1 validated, v2 current)"
    assert validation_staleness(verdict, [{"slot_key": "OTHER", "version_no": 3}]) is None     # nothing to compare
    assert validation_staleness(None, same) is None and validation_staleness({"status": "PASSED"}, same) is None


def test_trigger_copies_only_the_current_files(env, capsys):
    up = env["tmp"] / "uploads" / SID
    (up / "D2" / "1799999999999-Discrepancy Sheet.xlsx").write_bytes(b"discrepancy")    # not in the version rows
    env["files"]["rows"] = version_rows(*CURRENT)
    assert env["trigger"].main([]) == 0
    assert len(env["calls"]()) == 6
    assert "files 4 current (wfm_report_version), 3 other upload(s) left out" in capsys.readouterr().out
    upc = env["stage"] / "Zone D/Phase 1/Cycle 2/N_04018_05002_AP"
    names = sorted(p.name for p in upc.rglob("*") if p.is_file())
    assert names == ["D2 Comparison File.xlsm", "LRMS_DataTemplate.xlsx", "a.jpg"]          # D3 .shp not copied
    assert (upc / "Deliverable 1 - RAMS Data/LRMS_DataTemplate.xlsx").read_bytes() == b"new"
    m = json.loads((env["stage"] / "_manifests" / f"{SID}.json").read_text())
    assert m["selected_by"] == "wfm_report_version" and len(m["not_current_left_out"]) == 3


def test_trigger_waits_when_a_current_file_is_not_in_s3(env, capsys):
    env["files"]["rows"] = version_rows(*CURRENT, "D2/1800000000000-new upload.xlsx")
    assert env["trigger"].main([]) == 0
    assert env["calls"]() == [] and SID not in (env["state"]() if (env["tmp"] / "work/state/wfm_trigger_state.json").exists() else {})
    out = capsys.readouterr().out
    assert "files_missing - 1 of 5 current file(s)" in out and "'files_missing': 1" in out


def test_stale_passed_verdict_waits_only_in_passed_mode(env, monkeypatch, capsys):
    from wfm_flow.metadata import combine_validation
    env["files"]["rows"] = version_rows_slots(*D1, ("D2", "COMPARISON", 2), D2D4[1])
    env["items"][0] = schedule(validation=combine_validation([run("PASSED", "1T10:00", *D1, *D2D4)]))
    monkeypatch.setenv("WFM_VALIDATION", "passed")
    assert env["trigger"].main([]) == 0
    assert env["calls"]() == [] and "stale_validation" in capsys.readouterr().out
    monkeypatch.setenv("WFM_VALIDATION", "not_failed")
    assert env["trigger"].main([]) == 0
    assert len(env["calls"]()) == 6 and "validation verdict stale (D2 COMPARISON v1 validated, v2 current)" in         capsys.readouterr().out


def test_staleness_matches_real_wfm_slot_names():
    """00e09266: wfm_report_version.slot_key is the file name, file_versions has the slot key."""
    from wfm_flow.metadata import combine_validation, validation_staleness

    def f(rep, name, v):
        return {"report_id": rep, "slot_key": name, "file_name": name, "version_no": v}
    files = [f("r1", "1796237162525_LRMS_DataTemplate.xlsx", 2), f("r1", "1796237162525_RIS_DataTemplate.xlsx", 2),
             f("r1", "1796236185675_NSV_Report.pdf", 1), f("r4", "1796236516464-Crack_Images_-_DHMS.zip", 1),
             f("r4", "1796237142066-Defect_Report_DHMS.xlsx", 2),
             f("r3", "1796236502486-GIS_Shape_Files_-_As_per_CA.zip", 1)]
    entries = [{"slot_key": "LRMS_DATA_TEMPLATE", "report_id": "r1", "group_code": "D1", "version_no": 2},
               {"slot_key": "RIS_DATA_TEMPLATE", "report_id": "r1", "group_code": "D1", "version_no": 2},
               {"slot_key": "CRACK_IMAGES_DHMS", "report_id": "r4", "group_code": "D4", "version_no": 1},
               {"slot_key": "DEFECT_REPORT_DHMS", "report_id": "r4", "group_code": "D4", "version_no": 1},
               {"slot_key": "GIS_SHAPE_FILES", "report_id": "r3", "group_code": "D3", "version_no": 1},
               {"slot_key": "COMPARISON_MULTIPLE_PAVEMENT", "report_id": "r2", "group_code": "D2", "version_no": 1}]

    def verdict():
        return combine_validation([{"status": "PASSED", "created_at": "2026-12-02", "file_versions": json.dumps(entries)}])
    assert validation_staleness(verdict(), files) == \
        "stale (D4 DEFECT_REPORT_DHMS v1 validated, v2 current) (5 of 6 validated slots compared)"
    entries[3]["version_no"] = 2
    assert validation_staleness(verdict(), files) == "current (5 of 6 validated slots compared)"


def test_survey_end_date_is_scheduled_date():
    from wfm_flow.metadata import survey_details
    d = survey_details({"id": "x", "upc": "N/1/1/XX", "survey_phase": 1, "survey_cycle": 2,
                        "scheduled_date": "2026-11-18", "actual_survey_end_date": "2026-01-01",
                        "actual_end_date": "2026-01-02"})
    assert d["survey_end_date"] == "2026-11-18"
    assert survey_details({"id": "y", "actual_survey_end_date": "2026-01-01"})["survey_end_date"] is None
