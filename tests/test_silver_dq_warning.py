"""DQ vs D2 is a warning: silver main exits 0 (silver is saved) when only the D2 checks fail; a failed table still
stops it (exit 1). Run in a separate python (silver's module names - main, config, common - clash with bronze's)."""
import json
import subprocess
import sys
from pathlib import Path

SILVER = Path(__file__).resolve().parents[1] / "silver"

RUNNER = """
import json, sys
sys.path.insert(0, '.')
import main
report = json.loads(sys.argv[1])
main.run_project = lambda args, steps, pdir=None: report
sys.argv = ['main.py', '--out', sys.argv[2]]
main.main()
"""


def run_main(report, tmp_path):
    return subprocess.run([sys.executable, "-c", RUNNER, json.dumps(report), str(tmp_path)], cwd=SILVER,
                          capture_output=True, text=True)


def test_dq_fail_is_only_a_warning(tmp_path):
    p = run_main([{"upc": "N_1", "table": "x", "status": "OK", "rows": 5, "breach": 0, "error": ""},
                  {"upc": "N_1", "table": "(DQ vs D2)", "status": "WARNING", "rows": 58, "breach": None,
                   "error": "39/58 checks pass"}], tmp_path)
    assert p.returncode == 0, p.stdout + p.stderr                       # silver saved
    assert "DQ WARNING: 1" in p.stdout and "DQ vs D2 WARNING N_1: 39/58 checks pass" in p.stdout


def test_failed_table_still_stops(tmp_path):
    p = run_main([{"upc": "N_1", "table": "x", "status": "FAILED", "rows": 0, "breach": 0, "error": "boom"}],
                 tmp_path)
    assert p.returncode == 1


def test_dq_status_written_as_warning():
    text = (SILVER / "main.py").read_text(encoding="utf-8")
    assert "'PASS' if n_pass == len(judged) else 'WARNING'" in text
