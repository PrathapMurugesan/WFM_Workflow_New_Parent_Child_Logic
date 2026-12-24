"""GOLD_SURVEY_ROOT: gold, sync-db-ids and push_gold run once per survey, each into its own folder."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pipeline.settings import Settings  # noqa: E402
from pipeline.stages import steps_for  # noqa: E402
from pipeline.surveys import make_survey  # noqa: E402

SURVEYS = [make_survey("A", "1", "1", "N/02006/03001/JK"), make_survey("D", "2", "1", "N/04018/05002/AP")]


def test_off_by_default_one_shared_gold_run(tmp_path, monkeypatch):
    monkeypatch.delenv("GOLD_SURVEY_ROOT", raising=False)
    s = Settings({"S3_GOLD_OUTPUT_DIR": "s3://b/Gold"})
    steps = steps_for("gold", s, SURVEYS, tmp_path / "gold_surveys.csv")
    assert [x.label for x in steps] == ["gold run", "gold sync-db-ids"]
    assert all(x.env["S3_GOLD_OUTPUT_DIR"] == "s3://b/Gold" for x in steps)


def test_per_survey_gold_and_push_gold_folders(tmp_path, monkeypatch):
    monkeypatch.setenv("GOLD_SURVEY_ROOT", "s3://dhms-new-stgae/DHMS/NSV/Gold/Pipline_survey/")
    s = Settings({"S3_GOLD_OUTPUT_DIR": "s3://b/Gold"})
    want = ["s3://dhms-new-stgae/DHMS/NSV/Gold/Pipline_survey/Zone=A/Phase=1/Cycle=1/UPC=N_02006_03001_JK",
            "s3://dhms-new-stgae/DHMS/NSV/Gold/Pipline_survey/Zone=D/Phase=2/Cycle=1/UPC=N_04018_05002_AP"]
    gold = steps_for("gold", s, SURVEYS, tmp_path / "gold_surveys.csv")
    assert len(gold) == 4
    assert [x.env["S3_GOLD_OUTPUT_DIR"] for x in gold] == [want[0], want[0], want[1], want[1]]
    lists = [Path(x.cmd[x.cmd.index("--upc-list") + 1]) for x in gold if "--upc-list" in x.cmd]
    assert [p.read_text().splitlines()[1] for p in lists] == ["N/02006/03001/JK,1,1,A", "N/04018/05002/AP,2,1,D"]
    push = steps_for("push_gold", s, SURVEYS, tmp_path / "gold_surveys.csv")
    assert [(x.kind, x.env["S3_GOLD_OUTPUT_DIR"]) for x in push] == [
        ("check", want[0]), ("write", want[0]), ("check", want[1]), ("write", want[1])]
