"""
trigger.py - process every WFM survey that is 'Survey Final Approved' and not processed yet (run by cron).

    python -m wfm_flow.trigger                       every new final-approved survey
    python -m wfm_flow.trigger --dry-run             only show what would be processed (and why the others are not)
    python -m wfm_flow.trigger --survey <id>         only this survey (still checked against the rules)
    python -m wfm_flow.trigger --survey <id> --force process it again / although not final-approved
    python -m wfm_flow.trigger --reprocess           every final-approved survey again (e.g. after a logic change)
    passed on to run.py:  --no-write  --from <stage>  --to <stage>  --db <database>

For each survey:
  1. Postgres: wfm_survey_schedule + its wfm_report rows; ready = current_status in WFM_FINAL_STATUSES (Final /
     Interim Approved), WFM_REQUIRED_REPORTS (D2,D4)
     REPORT_APPROVED, newest validation run not FAILED (WFM_VALIDATION) - metadata.py; zone (master_zone.zone_code),
     phase, cycle, UPC from the schedule row
  2. processed log (state.py): 'ok' is never processed again; 'stopped' only when the upload changed;
     'failed' is retried up to WFM_MAX_ATTEMPTS times
  3. S3: the upload must be there - <WFM_REPORTS_S3_ROOT>/<survey id>/ with D1..D4, else in a year folder next
     to it: .../wfm/reports/ -> .../wfm/2027/reports/<id>/, .../wfm/2026/reports/<id>/ (WFM_REPORTS_YEARS)
     the current files: wfm_report_version (is_latest, not archived, no discrepancy upload; WFM_FILES_FROM=versions)
     must all be in that folder, else the survey waits (files_missing); with WFM_VALIDATION=passed a verdict older
     than the current files (file_versions) waits too (stale_validation)
  4. MIGRATE (migrate.py): only the current files, unzipped, no videos ->
     <WFM_STAGE_S3>/Zone D/Phase 1/Cycle 2/<UPC>/Deliverable 1..4/
  5. run.py --scheduled --only <stage> --zone --phase --cycle --upc, one stage after another, RAW_S3_ROOT =
     <WFM_STAGE_S3>:  bronze -> silver -> images -> gold -> push_silver -> push_gold  (the database last)
     - a stage OK -> the next one
     - a WARNING of a stage in WFM_CONTINUE_ON_WARNING (default bronze, silver, images: data quality, e.g. a
       missing CRRI workbook or a silver DQ check vs D2) -> recorded, the next stage runs
     - any other WARNING, a FAILED step or a database check with blockers -> the survey stops there
     - the database stages write only after their own clean check (run.py)
  6. processed log updated (status, the warnings, the step it stopped at, the run log folders)
One survey after another, each in its own run.py (gold only changes the rows of the run's surveys).
Exit code: 0 nothing failed or stopped, 1 a survey failed / stopped or the trigger could not run.
"""
import argparse
import csv
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import metadata
from .migrate import migrate
from .report_storage import DELIVERABLE_FOLDER, select_current
from .settings import ROOT, WfmSettings
from .state import State

RUN_PY = Path(os.getenv("WFM_RUN_PY") or ROOT / "run.py")       # tests point this to a fake run.py
ZONES, PHASES, CYCLES = "ABCDE", ("1", "2", "3"), ("1", "2", "3")   # values bronze accepts (bronze/settings.py)
DONE = ("ok", "warnings")                    # processed: not picked again (--reprocess / --survey <id> --force)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log(text=""):
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}" if text else "", flush=True)


def _s3():
    import boto3
    return boto3.client("s3")


YEAR_FOLDER = re.compile(r"^(19|20)\d\d$")


def _year_folders(parent):
    """Names of the 4-digit (year) folders directly in parent (s3:// or local)."""
    if not parent.startswith("s3://"):
        p = Path(parent)
        return [x.name for x in p.iterdir() if x.is_dir() and YEAR_FOLDER.match(x.name)] if p.is_dir() else []
    bucket, _, prefix = parent[5:].partition("/")
    prefix = prefix.rstrip("/") + "/" if prefix.strip("/") else ""
    out = []
    for page in _s3().get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix, Delimiter="/"):
        for cp in page.get("CommonPrefixes", []):
            name = cp["Prefix"][len(prefix):].strip("/")
            if YEAR_FOLDER.match(name):
                out.append(name)
    return out


def upload_roots(cfg):
    """Where the uploads are looked for, in this order:
       1. WFM_REPORTS_S3_ROOT                                       (.../wfm/reports/)
       2. the same folder inside each year folder next to it, newest year first (.../wfm/2027/reports/,
          .../wfm/2026/reports/). WFM_REPORTS_YEARS: 'auto' (default) = every year folder found, or a list
          '2026,2027', or empty = only WFM_REPORTS_S3_ROOT."""
    root = cfg.get("WFM_REPORTS_S3_ROOT").rstrip("/\\")
    years_cfg = cfg.get("WFM_REPORTS_YEARS")
    if not years_cfg:
        return [root]
    if root.startswith("s3://"):
        parent, _, leaf = root.rpartition("/")
        join = lambda y: f"{parent}/{y}/{leaf}"                  # noqa: E731
    else:
        parent, leaf = str(Path(root).parent), Path(root).name
        join = lambda y: str(Path(parent) / y / leaf)            # noqa: E731
    if years_cfg.strip().lower() == "auto":
        try:
            years = _year_folders(parent if not root.startswith("s3://") else parent + "/")
        except Exception as e:                                   # noqa: BLE001
            log(f"cannot list the year folders of {parent}/ ({type(e).__name__}: {e}) - only {root}/ is used")
            years = []
    else:
        years = [y.strip() for y in years_cfg.split(",") if y.strip()]
    return [root] + [join(y) for y in sorted(set(years), reverse=True)]


def s3_upload(cfg, survey_id, roots=None):
    """{'location', 'deliverables', 'files', 'newest'} of the upload: the first of upload_roots() that has files for
    the survey (None when nothing is anywhere)."""
    for root in roots or upload_roots(cfg):
        found = _upload_at(f"{root.rstrip('/')}/{survey_id}/")
        if found:
            return found
    return None


def _upload_at(location):
    """The upload in one folder (None when it has no files)."""
    if not location.startswith("s3://"):                         # a local folder of uploads (tests)
        base = Path(location)
        files = [p for p in base.rglob("*") if p.is_file()] if base.is_dir() else []
        found = {f"d{DELIVERABLE_FOLDER.match(p.relative_to(base).parts[0]).group(1)}" for p in files
                 if DELIVERABLE_FOLDER.match(p.relative_to(base).parts[0])}
        newest = max((p.stat().st_mtime for p in files), default=None)
        keys = [p.relative_to(base).as_posix() for p in files]
        return {"location": location, "deliverables": sorted(found), "files": len(files), "newest": newest,
                "keys": keys} if files else None
    bucket, _, prefix = location[5:].partition("/")
    files, newest, found, keys = 0, None, set(), []
    for page in _s3().get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            if obj["Key"].endswith("/"):
                continue
            files += 1
            keys.append(obj["Key"][len(prefix):])
            stamp = obj["LastModified"].isoformat()
            newest = max(newest or stamp, stamp)
            m = DELIVERABLE_FOLDER.match(obj["Key"][len(prefix):].split("/")[0])
            if m:
                found.add(f"d{m.group(1)}")
    return {"location": location, "deliverables": sorted(found), "files": files, "newest": newest,
            "keys": keys} if files else None


def current_files_check(cfg, sid, upload, validation):
    """(skip action or None, why / summary, current file rows or None) - the doc's steps 2 (stale verdict) + 3.
    None rows = the whole upload folder is used (WFM_FILES_FROM=folder, no wfm_report_version table / rows)."""
    if cfg.files_from != "versions":
        return None, "files: whole upload folder (WFM_FILES_FROM=folder)", None
    rows = metadata.current_files(cfg, sid)
    if rows is None:
        return None, "files: no wfm_report_version table - whole upload folder", None
    if not rows:
        return None, "files: no current wfm_report_version row - whole upload folder", None
    keys = [r["file_storage_path"] for r in rows if r.get("file_storage_path")]
    kept, left_out, missing = select_current(upload.get("keys", []), keys, sid)
    from .report_storage import optional_wfm_file
    optional_missing = {key for key in missing if optional_wfm_file(key, sid)}
    if optional_missing:
        rows = [row for row in rows if row.get("file_storage_path") not in optional_missing]
        missing = [key for key in missing if key not in optional_missing]
        keys = [key for key in keys if key not in optional_missing]
        log(f"  optional WFM files missing (skipped): {sorted(optional_missing)}")
    if missing:
        return "files_missing", (f"{len(missing)} of {len(keys)} current file(s) (wfm_report_version) not in "
                                 f"{upload['location']}: {missing[:3]}"), rows
    stale = metadata.validation_staleness(validation, rows)
    summary = f"files {len(keys)} current (wfm_report_version), {len(left_out)} other upload(s) left out" + (
        f"; validation verdict {stale}" if stale else "")
    if stale and stale.startswith("stale") and cfg.validation_mode == "passed":
        return "stale_validation", f"validation verdict {stale} - waits for a new validation run", rows
    return None, summary, rows


def run_log_result(log_dir: Path, before: set):
    """(run log folder, the reason run.py stopped or None) of the run.py run that just finished."""
    new = sorted(p for p in log_dir.glob("run_*") if p.is_dir() and p.name not in before)
    if not new:
        return None, None
    folder, reason = new[-1], None
    f = folder / "pipeline.log"
    if f.is_file():
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            if "STOPPED:" in line:
                reason = line.split("STOPPED:", 1)[1].strip()
    if reason is None and (folder / "summary.csv").is_file():
        with open(folder / "summary.csv", encoding="utf-8") as fh:
            bad = [r for r in csv.DictReader(fh) if r.get("result") in ("FAILED", "WARNING")]
        reason = f"{bad[-1]['step']}: {bad[-1]['result']}" if bad else None
    return folder, reason


def stages_to_run(cfg, o):
    """The stages of the run, in pipeline order (pipeline/settings.py ALL_STAGES, STAGES of .env, --from / --to)."""
    from pipeline.settings import ALL_STAGES
    start, end = o.start or ALL_STAGES[0], o.end or ALL_STAGES[-1]
    return [x for x in ALL_STAGES[ALL_STAGES.index(start):ALL_STAGES.index(end) + 1] if x in cfg.s.stages]


def run_survey(cfg, d, o):
    """The stages for one survey, each its own 'run.py --scheduled --only <stage>'.
    Returns (exit code, [log folders], reason it stopped or None, [warnings that were passed])."""
    go_on = {x.strip() for x in cfg.get("WFM_CONTINUE_ON_WARNING").split(",") if x.strip()}
    log_dir = cfg.s.path("LOG_DIR", "logs")
    # SURVEY_ID_OVERRIDE: gold takes this survey's id from here (the live wfm_survey_schedule row the trigger read)
    # instead of looking it up in the DB export copy (DHMS/DIC/PROD), which can be older than the survey (gold common/db_ids.py)
    env = {**os.environ, "RAW_S3_ROOT": cfg.stage_root(), "PYTHONIOENCODING": "utf-8",
           "SURVEY_ID_OVERRIDE": f"{d['upc']}|{d['phase']}|{d['cycle']}={d['survey_id']}"}
    if cfg.get("WFM_GOLD_SURVEY_ROOT"):          # gold / push_gold of this survey in its own folder (pipeline/stages.py)
        env["GOLD_SURVEY_ROOT"] = cfg.get("WFM_GOLD_SURVEY_ROOT").rstrip("/")
    for key, field in (("NSV_SURVEY_START_DATE", "survey_start_date"), ("NSV_SURVEY_END_DATE", "survey_end_date")):
        if d.get(field):
            env[key] = str(d[field])
    folders, warnings = [], []
    for stage in stages_to_run(cfg, o):
        cmd = [sys.executable, str(RUN_PY), "--scheduled", "--only", stage, "--zone", d["zone"], "--phase", d["phase"],
               "--cycle", d["cycle"], "--upc", d["upc"]]
        cmd += (["--no-write"] if o.no_write else []) + (["--db", o.db] if o.db else [])
        before = {p.name for p in log_dir.glob("run_*")} if log_dir.is_dir() else set()
        log(f"  RUN  RAW_S3_ROOT={cfg.stage_root()} {' '.join(cmd[1:])}")
        code = subprocess.call(cmd, cwd=str(ROOT), env=env)
        folder, why = run_log_result(log_dir, before)
        folders += [str(folder)] if folder else []
        if code == 0:
            continue
        warning = code == 1 and why and "warning (exit" in why
        if warning and stage in go_on:
            warnings.append(why)
            log(f"  WARNING passed ({stage} in WFM_CONTINUE_ON_WARNING): {why}")
            continue
        return code, folders, why or f"{stage}: exit code {code}", warnings
    return 0, folders, None, warnings


def pick(item, state, cfg, o):
    """(action, details or reason): action = run / skip-<why>."""
    sched, reports = item["schedule"], item["reports"]
    sid = str(sched.get("id"))
    ok, why = metadata.eligibility(sched, reports, cfg.final_statuses, cfg.required_reports, item.get("validation"),
                                   cfg.validation_mode)
    if not ok and not o.force:
        if why and all(str(r).endswith(": no report") for r in why):
            # final approved, but not one wfm_report row (older surveys, before the reports were kept in WFM)
            return "no_reports", "; ".join(why)
        return "not_ready", "; ".join(why)
    last = state.get(sid)
    fp = metadata.fingerprint(sched, reports)
    if not o.force and not o.reprocess:
        if last.get("status") in DONE:
            return "already_processed", last.get("status")
        if last.get("status") == "stopped" and last.get("fingerprint") == fp:
            return "stopped_before", f"stopped at '{last.get('stopped_at')}' - same upload, not run again " \
                                     f"(fix it, then: --survey {sid} --force)"
        if last.get("status") == "failed" and last.get("fingerprint") == fp and \
                int(last.get("attempts", 0)) >= int(cfg.get("WFM_MAX_ATTEMPTS")):
            return "gave_up", f"failed {last['attempts']} times (rerun: --survey {sid} --force)"
    d = metadata.survey_details(sched)
    missing = [k for k in ("upc", "zone", "phase", "cycle") if not d.get(k)]
    if missing:
        return "no_details", f"{missing} not found in wfm_survey_schedule / master_zone"
    bad = [f"{k}={d[k]}" for k, allowed in (("zone", ZONES), ("phase", PHASES), ("cycle", CYCLES)) if d[k] not in allowed]
    if bad:
        return "no_details", f"{bad} not accepted by bronze (bronze/settings.py ZONES / PHASES / CYCLES)"
    return "run", d


def main(args=None):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1], formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="\n".join(__doc__.split("\n")[2:]))
    ap.add_argument("--survey", help="only this survey id")
    ap.add_argument("--dry-run", action="store_true", help="show what would run, run nothing")
    ap.add_argument("--force", action="store_true", help="with --survey: process again / although not final-approved")
    ap.add_argument("--reprocess", action="store_true", help="every final-approved survey again (processed log ignored)")
    ap.add_argument("--no-write", action="store_true", help="run.py --no-write: database checks run, nothing written")
    ap.add_argument("--from", dest="start", help="run.py --from <stage>")
    ap.add_argument("--to", dest="end", help="run.py --to <stage>")
    ap.add_argument("--db", help="run.py --db <database> (the database of both pushes)")
    o = ap.parse_args(args)
    if o.force and not o.survey:
        ap.error("--force only together with --survey")
    from pipeline.settings import ALL_STAGES
    for flag in ("start", "end"):
        if getattr(o, flag) and getattr(o, flag) not in ALL_STAGES:
            ap.error(f"--{'from' if flag == 'start' else 'to'}: one of {ALL_STAGES}")

    cfg = WfmSettings(o.db)
    work = cfg.work_dir
    log(f"WFM trigger: {'DRY RUN' if o.dry_run else 'processing'} | WFM tables in {cfg.wfm_db} | "
        f"uploads {cfg.get('WFM_REPORTS_S3_ROOT')} | stage {cfg.stage_root()} | push database {cfg.s.db_name}"
        + (" | NO WRITE" if o.no_write else ""))
    try:
        surveys = metadata.list_surveys(cfg, o.survey)
    except Exception as e:                                       # noqa: BLE001
        log(f"cannot read the surveys from Postgres: {type(e).__name__}: {e}")
        return 1
    if o.survey and not surveys:
        log(f"survey {o.survey} not found in wfm_survey_schedule")
        return 1
    state = State(work / "state", cfg.get("WFM_STATE_S3"))
    log(f"{len(surveys)} survey(s) in Postgres")
    roots = upload_roots(cfg)
    log("uploads looked for in: " + " | ".join(f"{r}/" for r in roots))

    counts, bad = {}, 0
    for item in surveys:
        sid = str(item["schedule"].get("id"))
        action, info = pick(item, state, cfg, o)
        if action != "run":
            counts[action] = counts.get(action, 0) + 1
            # not_ready because of the survey status, and no_reports (final approved, no wfm_report row at all):
            # counted, not logged (hundreds); final approved but a report / the validation not ready yet: logged,
            # so it is visible why an approved survey waits
            quiet = action == "no_reports" or (action == "not_ready" and str(info).startswith("status '"))
            if not quiet or o.survey or o.dry_run:
                log(f"  skip {sid}: {action} - {info}")
            continue
        d = info
        try:
            upload = s3_upload(cfg, sid, roots)
        except Exception as e:                                   # noqa: BLE001
            counts["s3_error"] = counts.get("s3_error", 0) + 1
            log(f"  skip {sid}: cannot list the upload ({type(e).__name__}: {e})")
            continue
        if not upload:
            counts["not_in_s3"] = counts.get("not_in_s3", 0) + 1
            log(f"  skip {sid}: final approved, but nothing in {roots[0]}/{sid}/"
                + (f" or the year folders ({len(roots) - 1})" if len(roots) > 1 else "") + " yet")
            continue
        try:
            skip, files_info, current = current_files_check(cfg, sid, upload, item.get("validation"))
        except Exception as e:                                   # noqa: BLE001
            counts["db_error"] = counts.get("db_error", 0) + 1
            log(f"  skip {sid}: cannot read wfm_report_version ({type(e).__name__}: {e})")
            continue
        if skip and not o.force:
            counts[skip] = counts.get(skip, 0) + 1
            log(f"  skip {sid}: {skip} - {files_info}")
            continue
        if skip == "files_missing":                              # --force: what the folder has
            current, files_info = None, f"FORCED although {files_info} - whole upload folder"
        last = state.get(sid)
        fp = metadata.fingerprint(item["schedule"], item["reports"])
        reason = "forced" if o.force else "again" if last.get("status") in DONE else \
            "retry" if last.get("status") in ("failed", "stopped", "running") else "new"
        log(f"  {reason.upper():7} {sid}  UPC {d['upc']}  zone {d['zone']}  phase {d['phase']}  cycle {d['cycle']}  "
            f"upload {upload['files']} file(s) {upload['deliverables']}"
            + ("" if upload["location"].startswith(roots[0].rstrip("/") + "/") else f" from {upload['location']}")
            + (f"  validation {metadata.validation_text(item.get('validation'))}"
               if cfg.validation_mode != "off" else ""))
        log(f"          {files_info}")
        if o.dry_run:
            counts["would_run"] = counts.get("would_run", 0) + 1
            continue

        meta = work / "metadata" / f"{sid}.json"                 # the Postgres rows this run used
        meta.parent.mkdir(parents=True, exist_ok=True)
        meta.write_text(json.dumps({**item, "details": d}, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
        same = last.get("fingerprint") == fp and last.get("status") == "failed"
        attempts = int(last.get("attempts", 0)) + 1 if same and not (o.force or o.reprocess) else 1
        state.put(sid, status="running", started_at=now(), finished_at=None, fingerprint=fp, attempts=attempts,
                  upc=d["upc"], zone=d["zone"], phase=d["phase"], cycle=d["cycle"], project_name=d.get("project_name"),
                  ro=d.get("ro"), state=d.get("state"), piu=d.get("piu"), note=None, stopped_at=None, exit_code=None)
        started = datetime.now()
        try:
            manifest = migrate(upload["location"], sid, d["zone"], d["phase"], d["cycle"], d["upc"], cfg.stage_root(),
                               log=log, current_files=current)
            (work / "manifests").mkdir(parents=True, exist_ok=True)
            (work / "manifests" / f"{sid}.json").write_text(json.dumps(manifest, indent=2, default=str), encoding="utf-8")
        except Exception as e:                                   # noqa: BLE001
            state.put(sid, status="failed", finished_at=now(), note=f"migrate: {type(e).__name__}: {e}")
            counts["failed"] = counts.get("failed", 0) + 1
            bad += 1
            log(f"  FAILED {sid}: migrate: {type(e).__name__}: {e}")
            continue
        code, folders, why, warnings = run_survey(cfg, d, o)
        minutes = round((datetime.now() - started).total_seconds() / 60, 1)
        if code == 2:                                            # settings problem: same for every survey
            state.put(sid, status="failed", exit_code=code, finished_at=now(), minutes=minutes,
                      note="run.py: settings problem (see the output above)")
            log("  run.py reported a settings problem - trigger stopped (fix .env, then run again)")
            return 1
        status = ("warnings" if warnings else "ok") if code == 0 else \
            "stopped" if code == 1 and why and "exit code" not in why else "failed"
        note = "; ".join(([f"{manifest['unreadable_count']} file(s) of the upload could not be copied"]
                          if manifest["unreadable_count"] else []) + [f"warning passed: {w}" for w in warnings]) or None
        state.put(sid, status=status, exit_code=code, finished_at=now(), minutes=minutes, stopped_at=why,
                  run_log=", ".join(folders) or None, note=note)
        counts[status] = counts.get(status, 0) + 1
        bad += status not in DONE
        log(f"  DONE {sid}: {status.upper()} (exit {code})" + (f" - {why}" if why else "")
            + (f" | {len(warnings)} warning(s) passed" if warnings else ""))

    log(f"trigger finished: {counts}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
