"""
metadata.py - the WFM surveys in Postgres: which are ready, and their zone / phase / cycle / UPC.

    python -m wfm_flow.metadata <survey id>        the schedule row, its reports, the pipeline values, ready or not

The S3 folder of an upload is the survey id:
    <WFM_REPORTS_S3_ROOT>/<survey id>/D1..D4     <survey id> = wfm_survey_schedule.id (+ its wfm_report rows)

Values the pipeline needs (survey_details):
    upc    wfm_survey_schedule.upc                     -> N/04018/05002/AP
    zone   nsv_zone_id -> master_zone.zone_code        (no nsv_zone_id: upc_project_zone.project_id -> nsv_zone_id)
    phase  wfm_survey_schedule.survey_phase            -> '1'
    cycle  wfm_survey_schedule.survey_cycle            -> '2'
    end    wfm_survey_schedule.scheduled_date          -> NSV_SURVEY_END_DATE of the run (silver: detected_on)
Ready (eligibility) - both must hold, else the survey is not fetched (files may be incomplete or still change):
    1. wfm_survey_schedule.current_status is one of WFM_FINAL_STATUSES (default 'Survey Final Approved,
       Survey Interim Approved'),
       active, not deleted
    2. every report of WFM_REQUIRED_REPORTS (default D2,D4; D1 optional) has a wfm_report row (the newest per type) with
       current_status = 'REPORT_APPROVED' - only that status counts (not REPORT_VALIDATED, not approved_at alone)
    3. vendor_submission_validation: a run validates a group of slots (file_versions), so each slot's verdict is the
       newest run that covered it, and the survey is FAILED when any slot is (combine_validation).
       WFM_VALIDATION=not_failed (default) - not FAILED / ERRORED (no validation run is accepted); passed - must be
       PASSED; warn - only shown; off - not read.
       Stale verdict: a slot's current wfm_report_version (slot_key) has a higher version_no than the one validated
       (a re-upload after the run) -> with 'passed' the survey waits for a new run; otherwise it is only shown.
Files (current_files, WFM_FILES_FROM=versions): wfm_report_version rows of the survey's reports with is_latest = true,
    is_archived = false, upload_kind not DISCREPANCY_SHEET / DISCREPANCY_RESPONSE; only these are copied (migrate.py).
The lock checks below are off.
Connection: the repository .env (DB_HOST, DB_PORT, DB_USER, DB_PASSWORD / DB_SECRET_NAME), database WFM_DB_NAME.
"""
import json
import re
import sys
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from .settings import WfmSettings

SCHEDULE_TABLE, REPORT_TABLE, VERSION_TABLE = "wfm_survey_schedule", "wfm_report", "wfm_report_version"
DISCREPANCY_KINDS = ("DISCREPANCY_SHEET", "DISCREPANCY_RESPONSE")     # wfm_report_version.upload_kind not copied
VALIDATION_TABLE = "vendor_submission_validation"
VALIDATION_FAILED = {"FAILED", "ERRORED", "ERROR"}       # WFM_VALIDATION=not_failed: these block the survey

# names behind the schedule's ids
LOOKUPS = {
    "zone": ("master_zone", "id", ("zone_code", "zone_name")),
    "ro": ("master_region_zone", "id", ("region_name",)),
    "state": ("master_state", "id", ("state_name",)),
    "piu": ("master_piu", "id", ("piu_name",)),
    "project_zone": ("upc_project_zone", "project_id", ("nsv_zone_id",)),
}

APPROVED_STATUSES = {"REPORT_APPROVED"}                 # the only wfm_report.current_status meaning ready
# lock checks, OFF; switch on if needed
CHECK_SCHEDULE_LOCK = False                             # True = wfm_survey_schedule.is_locked must be false
CHECK_REPORT_LOCK = False                               # True = wfm_report.is_locked must be false

UPC = re.compile(r"\b([A-Z])[/_\- ]?(\d{5})[/_\- ]?(\d{5})[/_\- ]?([A-Z]{2})\b", re.IGNORECASE)


# =============================================================================
# Connection + queries
# =============================================================================
def connect(cfg: WfmSettings):
    import psycopg2
    return psycopg2.connect(host=cfg.get("DB_HOST"), port=int(cfg.get("DB_PORT", "5432") or 5432),
                            user=cfg.get("DB_USER"), password=cfg.db_password(), dbname=cfg.wfm_db,
                            connect_timeout=15)


def _jsonable(v):
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, (Decimal, UUID)):
        return str(v)
    if isinstance(v, (bytes, memoryview)):
        return f"<{len(bytes(v))} bytes>"
    return v


def _rows(cur):
    cols = [d[0] for d in cur.description]
    return [{c: _jsonable(v) for c, v in zip(cols, r)} for r in cur.fetchall()]


def find_table(cur, table, schema):
    """(schema, [column names]) of the table: the configured schema first, then any schema; (None, []) if absent."""
    cur.execute("""SELECT table_schema, column_name FROM information_schema.columns WHERE table_name = %s
                   ORDER BY (table_schema = %s) DESC, table_schema, ordinal_position""", (table, schema))
    found = cur.fetchall()
    if not found:
        return None, []
    first = found[0][0]
    return first, [c for s, c in found if s == first]


def load_lookups(cur, schema):
    """{name: {key: {column: value}}} of the small master tables in LOOKUPS (a missing table -> {})."""
    from psycopg2 import sql
    out = {}
    for name, (table, key, cols) in LOOKUPS.items():
        try:
            cur.execute(sql.SQL("SELECT {}, {} FROM {}.{}").format(
                sql.Identifier(key), sql.SQL(", ").join(map(sql.Identifier, cols)),
                sql.Identifier(schema), sql.Identifier(table)))
            out[name] = {str(r[0]): dict(zip(cols, r[1:])) for r in cur.fetchall()}
        except Exception:
            cur.connection.rollback()
            out[name] = {}
    return out


def enrich(schedule, lookups):
    """Adds _zone_code / _zone_name / _zone_source / _ro_name / _state_name / _piu_name to a schedule row."""
    zid = schedule.get("nsv_zone_id")
    if not zid and schedule.get("project_id"):
        zid = (lookups.get("project_zone", {}).get(str(schedule["project_id"])) or {}).get("nsv_zone_id")
    zone = lookups.get("zone", {}).get(str(zid)) if zid else None
    schedule["_zone_code"] = zone.get("zone_code") if zone else None
    schedule["_zone_name"] = zone.get("zone_name") if zone else None
    schedule["_zone_source"] = ("nsv_zone_id" if schedule.get("nsv_zone_id") else "upc_project_zone") if zone else None
    for name, col, idcol in (("ro", "region_name", "ro_id"), ("state", "state_name", "state_id"),
                             ("piu", "piu_name", "piu_id")):
        row = lookups.get(name, {}).get(str(schedule.get(idcol))) if schedule.get(idcol) else None
        schedule[f"_{name}_name"] = row.get(col) if row else None
    return schedule


def list_surveys(cfg: WfmSettings, survey_id=None):
    """Every survey (or one) with its wfm_report rows: [{'schedule': row, 'reports': [rows]}]."""
    from psycopg2 import sql
    with connect(cfg) as conn, conn.cursor() as cur:
        s_schema, s_cols = find_table(cur, SCHEDULE_TABLE, cfg.wfm_schema)
        r_schema, r_cols = find_table(cur, REPORT_TABLE, cfg.wfm_schema)
        if not s_schema or not r_schema:
            raise RuntimeError(f"{SCHEDULE_TABLE} / {REPORT_TABLE} not found in database {cfg.wfm_db} "
                               f"(set WFM_DB_NAME in wfm_flow/.env)")
        where = [sql.SQL("TRUE")]
        source = cfg.get("WFM_SOURCE_SYSTEM")
        if "source_system" in s_cols and source and not survey_id:
            where.append(sql.SQL("source_system = {}").format(sql.Literal(source)))
        if "deleted_at" in s_cols and not survey_id:
            where.append(sql.SQL("deleted_at IS NULL"))
        if survey_id:
            where.append(sql.SQL("id::text = {}").format(sql.Literal(survey_id)))
        cur.execute(sql.SQL("SELECT * FROM {}.{} WHERE ").format(sql.Identifier(s_schema), sql.Identifier(SCHEDULE_TABLE))
                    + sql.SQL(" AND ").join(where))
        schedules = _rows(cur)
        lookups = load_lookups(cur, s_schema)
        for row in schedules:
            enrich(row, lookups)
        link = "survey_schedule_id" if "survey_schedule_id" in r_cols else None
        reports = {}
        if link:
            q = sql.SQL("SELECT * FROM {}.{} WHERE {} IS NOT NULL").format(
                sql.Identifier(r_schema), sql.Identifier(REPORT_TABLE), sql.Identifier(link))
            if survey_id:
                q += sql.SQL(" AND {}::text = {}").format(sql.Identifier(link), sql.Literal(survey_id))
            cur.execute(q)
            for r in _rows(cur):
                reports.setdefault(str(r[link]), []).append(r)
        validation = latest_validation(cur, cfg, survey_id)
    return [{"schedule": s, "reports": reports.get(str(s["id"]), []), "validation": validation.get(str(s["id"]))}
            for s in schedules]


def latest_validation(cur, cfg, survey_id=None):
    """{survey id: combined verdict (combine_validation)} from every vendor_submission_validation row of the survey;
    {} when WFM_VALIDATION=off or the table is missing."""
    from psycopg2 import sql
    if cfg.validation_mode == "off":
        return {}
    v_schema, v_cols = find_table(cur, VALIDATION_TABLE, cfg.wfm_schema)
    if not v_schema or "survey_schedule_id" not in v_cols:
        return {}
    cols = [c for c in ("survey_schedule_id", "status", "error_count", "created_at", "finished_at", "report_key",
                        "file_versions") if c in v_cols]
    q = sql.SQL("SELECT {} FROM {}.{} WHERE survey_schedule_id IS NOT NULL").format(
        sql.SQL(", ").join(map(sql.Identifier, cols)), sql.Identifier(v_schema), sql.Identifier(VALIDATION_TABLE))
    if survey_id:
        q += sql.SQL(" AND survey_schedule_id::text = {}").format(sql.Literal(survey_id))
    cur.execute(q)
    runs = {}
    for r in _rows(cur):
        runs.setdefault(str(r["survey_schedule_id"]), []).append(r)
    return {sid: combine_validation(rows) for sid, rows in runs.items()}


def _json(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _run_time(row):
    return str(row.get("created_at") or row.get("finished_at") or "")


def combine_validation(rows):
    """The survey's verdict from all its validation runs. A run validates a group of slots (file_versions:
    [{slot_key, report_id, group_code, version_no}], e.g. D1 only, or D2 + D4), so the verdict of a slot is its
    NEWEST run that covered it (RUNNING runs have no verdict yet and are skipped). The survey is FAILED if any slot's
    verdict is FAILED, else ERRORED if any is ERRORED, else PASSED.
    Returns {status, error_count, created_at, slots: {slot_key: {status, version_no, report_id, group_code,
    created_at, error_count}}, bad_slots: [slot_key]}; runs without file_versions: the newest run decides (as one
    slot '*'). None when there is no finished run."""
    done = sorted((r for r in rows if str(r.get("status") or "").strip().upper() not in ("", "RUNNING", "PENDING")),
                  key=_run_time)
    if not done:
        return None
    slots = {}
    for r in done:                                        # oldest first: a newer run overwrites the slot
        status = str(r.get("status")).strip().upper()
        entries = _json(r.get("file_versions"))
        entries = [e for e in entries if isinstance(e, dict) and e.get("slot_key")] if isinstance(entries, list) else []
        for e in entries or [{"slot_key": "*"}]:
            slots[str(e["slot_key"])] = {"status": status, "version_no": e.get("version_no"),
                                         "report_id": e.get("report_id"), "group_code": e.get("group_code"),
                                         "created_at": _run_time(r), "error_count": r.get("error_count")}
    statuses = {s["status"] for s in slots.values()}
    status = next((x for x in ("FAILED", "ERRORED", "ERROR") if x in statuses), None) or (
        "PASSED" if statuses <= {"PASSED"} else sorted(statuses)[0])
    bad = sorted(k for k, s in slots.items() if s["status"] != "PASSED")
    bad_runs = {(s["created_at"], s["error_count"]) for k, s in slots.items() if k in bad}
    errors = sum(int(e or 0) for _, e in bad_runs) if bad else 0
    return {"status": status, "error_count": errors, "created_at": max(s["created_at"] for s in slots.values()),
            "slots": slots, "bad_slots": bad}


def current_files(cfg: WfmSettings, survey_id):
    """The current files of the survey: [{report_type, id, slot_path, file_name, file_storage_path, version_no,
    file_checksum, upload_kind}] from wfm_report_version (is_latest, not archived, not a discrepancy upload).
    None when the table is not there (the whole upload folder is used then)."""
    from psycopg2 import sql
    with connect(cfg) as conn, conn.cursor() as cur:
        r_schema, r_cols = find_table(cur, REPORT_TABLE, cfg.wfm_schema)
        v_schema, v_cols = find_table(cur, VERSION_TABLE, cfg.wfm_schema)
        if not v_schema or not r_schema or "report_id" not in v_cols or "file_storage_path" not in v_cols:
            return None
        cols = [sql.SQL("r.report_type")] + [sql.SQL("v.{}").format(sql.Identifier(c)) for c in
                ("id", "report_id", "slot_key", "slot_path", "slot_label", "file_name", "file_storage_path",
                 "version_no", "file_checksum", "upload_kind")
                if c in v_cols]
        where = [sql.SQL("r.survey_schedule_id::text = {}").format(sql.Literal(str(survey_id)))]
        if "is_latest" in v_cols:
            where.append(sql.SQL("v.is_latest IS TRUE"))
        if "is_archived" in v_cols:
            where.append(sql.SQL("v.is_archived IS NOT TRUE"))
        if "upload_kind" in v_cols:
            where.append(sql.SQL("(v.upload_kind IS NULL OR v.upload_kind NOT IN ({}))").format(
                sql.SQL(", ").join(map(sql.Literal, DISCREPANCY_KINDS))))
        cur.execute(sql.SQL("SELECT {} FROM {}.{} r JOIN {}.{} v ON v.report_id = r.id WHERE ").format(
            sql.SQL(", ").join(cols), sql.Identifier(r_schema), sql.Identifier(REPORT_TABLE),
            sql.Identifier(v_schema), sql.Identifier(VERSION_TABLE)) + sql.SQL(" AND ").join(where)
            + sql.SQL(" ORDER BY r.report_type"))
        return _rows(cur)


def _slot_words(text):
    """'1796237162525_LRMS_DataTemplate.xlsx' / 'LRMS_DATA_TEMPLATE' -> 'LRMSDATATEMPLATE' (folder, upload
    timestamp, extension and punctuation removed)."""
    name = str(text or "").replace("\\", "/").rstrip("/").split("/")[-1]
    name = re.sub(r"^\d{10,13}[-_ ]", "", name)
    name = re.sub(r"\.[A-Za-z0-9]{1,5}$", "", name)
    return re.sub(r"[^A-Z0-9]", "", name.upper())


def _slot_rows(key, report_id, files):
    """The current file rows of a validated slot: same report, and the slot key equal to (else contained in) the
    file's slot_key / slot_path / slot_label / file_name. wfm_report_version.slot_key holds the file name
    ('1796237162525_LRMS_DataTemplate.xlsx'), file_versions the slot ('LRMS_DATA_TEMPLATE')."""
    k = _slot_words(key)
    if not k:
        return []
    rows = [f for f in files if f.get("version_no") is not None
            and (not report_id or not f.get("report_id") or str(f["report_id"]) == str(report_id))]
    names = [(f, {_slot_words(f.get(c)) for c in ("slot_key", "slot_path", "slot_label", "file_name")} - {""})
             for f in rows]
    exact = [f for f, ws in names if k in ws]
    return exact or [f for f, ws in names if any(k in w for w in ws)]


def validation_staleness(validation, files):
    """'current' / 'stale (D2 COMPARISON v1 validated, v2 current; ...)' / None (no validated slot found among the
    current files). Per validated slot: the verdict's version_no vs the current wfm_report_version row(s) of that
    slot; a higher current version = uploaded again after the validation run."""
    slots = (validation or {}).get("slots") or {}
    compared, newer = 0, []
    for key, s in slots.items():
        rows = _slot_rows(key, s.get("report_id"), files or [])
        if not rows or s.get("version_no") is None:
            continue
        compared += 1
        now = max(int(f["version_no"]) for f in rows)
        if now > int(s["version_no"]):
            newer.append(f"{s.get('group_code') or ''} {key} v{s['version_no']} validated, v{now} current".strip())
    if not compared:
        return None
    text = "current" if not newer else f"stale ({'; '.join(newer[:3])}{' ...' if len(newer) > 3 else ''})"
    return text + (f" ({compared} of {len(slots)} validated slots compared)" if compared < len(slots) else "")


def validation_text(row):
    """'PASSED (12 slots, 2026-12-01 10:00)' / 'FAILED (2 of 9 slots: D4 NSV_CRACKS_DHMS, ...; 12 errors, ...)' /
    'no validation run'."""
    if not row:
        return "no validation run"
    when = str(row.get("created_at") or row.get("finished_at") or "")[:16].replace("T", " ")
    slots, bad = row.get("slots") or {}, row.get("bad_slots") or []
    head, parts = "", []
    if bad and slots and "*" not in slots:
        names = [f"{slots[k].get('group_code') or ''} {k}".strip() for k in bad[:3]]
        head = f"{len(bad)} of {len(slots)} slots: {', '.join(names)}{' ...' if len(bad) > 3 else ''}"
    elif slots and "*" not in slots:
        parts.append(f"{len(slots)} slots")
    if row.get("error_count") is not None and (bad or not slots):
        parts.append(f"{row['error_count']} errors")
    if when:
        parts.append(when)
    text = "; ".join(x for x in (head, ", ".join(parts)) if x)
    return f"{row.get('status')}" + (f" ({text})" if text else "")


# =============================================================================
# Ready to process?
# =============================================================================
def _norm(text):
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def _true(v):
    return v is True or str(v).strip().lower() in ("true", "t", "1", "yes")


def report_approved(row):
    return str(row.get("current_status") or "").strip().upper() in APPROVED_STATUSES


def eligibility(schedule, reports, final_statuses, required_reports=(), validation=None, validation_mode="off"):
    """(ok, [reasons it is not]) for one survey: final status, each required report REPORT_APPROVED (newest row
    per type), and the newest validation run: not FAILED / ERRORED (validation_mode 'not_failed') or PASSED
    ('passed')."""
    why = []
    if not schedule:
        return False, ["no wfm_survey_schedule row"]
    if _norm(schedule.get("current_status")) not in {_norm(s) for s in final_statuses}:
        why.append(f"status '{schedule.get('current_status')}' (needs {final_statuses})")
    if CHECK_SCHEDULE_LOCK and _true(schedule.get("is_locked")):
        why.append("survey is locked")
    if "is_active" in schedule and schedule.get("is_active") is not None and not _true(schedule.get("is_active")):
        why.append("survey is not active")
    if schedule.get("deleted_at"):
        why.append("survey is deleted")
    by_type = {}
    for r in reports:                                    # newest row per report type
        t = str(r.get("report_type") or "").upper()
        if t not in by_type or str(r.get("updated_at") or "") > str(by_type[t].get("updated_at") or ""):
            by_type[t] = r
    for t in required_reports:
        r = by_type.get(str(t).upper())
        if r is None:
            why.append(f"{t}: no report")
        elif not report_approved(r):
            why.append(f"{t}: {r.get('current_status')} (needs REPORT_APPROVED)")
        elif CHECK_REPORT_LOCK and _true(r.get("is_locked")):
            why.append(f"{t}: report is locked")
    v_status = str((validation or {}).get("status") or "").strip().upper()
    if validation_mode == "passed" and v_status != "PASSED":
        why.append(f"validation: {validation_text(validation)} (needs PASSED)")
    elif validation_mode == "not_failed" and v_status in VALIDATION_FAILED:
        why.append(f"validation: {validation_text(validation)} (needs a new validation run that is not failed)")
    return not why, why


def fingerprint(schedule, reports):
    """Changes when the survey or one of its reports changes (a new upload / version)."""
    parts = [str(schedule.get("updated_at"))] + sorted(
        f"{r.get('report_type')}:{r.get('latest_version_id')}:{r.get('updated_at')}:{r.get('current_status')}"
        for r in reports)
    return "|".join(parts)


def _clean(field, value):
    text = str(value).strip() if value is not None else ""
    if not text:
        return None
    if field == "upc":
        m = UPC.search(text)
        return f"{m.group(1).upper()}/{m.group(2)}/{m.group(3)}/{m.group(4).upper()}" if m else None
    if field == "zone":
        m = re.search(r"\b(?:zone[\s_\-]*)?([A-Z])\b", text, re.I)      # 'Zone A', 'A', 'zone-a'
        return m.group(1).upper() if m else None
    m = re.search(r"(\d+)", text)                     # 'Phase 2', 'Cycle-2', 2 -> '2'
    return str(int(m.group(1))) if m else None


def survey_details(schedule):
    """The values the pipeline needs, from the (enriched) schedule row. A value not found is None."""
    return {"survey_id": str(schedule.get("id")), "upc": _clean("upc", schedule.get("upc")),
            "zone": _clean("zone", schedule.get("_zone_code")), "zone_name": schedule.get("_zone_name"),
            "zone_from": schedule.get("_zone_source"),
            "phase": _clean("phase", schedule.get("survey_phase")), "cycle": _clean("cycle", schedule.get("survey_cycle")),
            "project_name": schedule.get("project_name"), "schedule_name": schedule.get("schedule_name"),
            "ro": schedule.get("_ro_name"), "state": schedule.get("_state_name"), "piu": schedule.get("_piu_name"),
            "current_status": schedule.get("current_status"),
            "survey_start_date": schedule.get("actual_survey_start_date") or schedule.get("actual_start_date"),
            # end date = detected_on of silver / gold: wfm_survey_schedule.scheduled_date only (as the NSV pipeline)
            "survey_end_date": schedule.get("scheduled_date")}


# =============================================================================
def main(args):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if not args:
        print(__doc__)
        return 1
    cfg = WfmSettings()
    sid = args[0].strip().strip("/").split("/")[-1]
    found = list_surveys(cfg, sid)
    if not found:
        print(f"{sid}: no {SCHEDULE_TABLE} row (database {cfg.wfm_db})")
        return 2
    item = found[0]
    print(f"{SCHEDULE_TABLE} (database {cfg.wfm_db}):")
    print(json.dumps(item["schedule"], indent=2, ensure_ascii=False, default=str))
    print(f"\n{REPORT_TABLE}: {len(item['reports'])} row(s)")
    for r in sorted(item["reports"], key=lambda r: str(r.get("report_type"))):
        print(f"  {r.get('report_type')}  {r.get('current_status')}  locked={r.get('is_locked')}  "
              f"approved_at={r.get('approved_at')}")
    print(f"\n{VALIDATION_TABLE} (newest): {validation_text(item.get('validation'))}")
    ok, why = eligibility(item["schedule"], item["reports"], cfg.final_statuses, cfg.required_reports,
                          item.get("validation"), cfg.validation_mode)
    print(f"\npipeline values: {survey_details(item['schedule'])}")
    print("ready to process: " + ("YES" if ok else "NO - " + "; ".join(why)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
