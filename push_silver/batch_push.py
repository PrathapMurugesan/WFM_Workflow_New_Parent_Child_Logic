"""Push the silver tables of MANY surveys, one after another (push.py per survey), and check every push.

    python batch_push.py --surveys surveys.txt                  # dry run of every survey (nothing written)
    python batch_push.py --surveys surveys.txt --jobs 4         # dry run, 4 surveys at a time (dry run only)
    python batch_push.py --surveys surveys.txt --apply          # push
    python batch_push.py --surveys surveys.txt --apply --skip-done reports/batch_*/results.csv

surveys.txt: one survey per line, "zone phase cycle upc" separated by tabs, commas or spaces
(e.g. "B	1	1	N/01001/06001/GJ"); columns before them are ignored (e.g. a row number: "15	B	1	1	N/…"),
so are a header line and lines starting with #.

Per survey:
  0. with --prefix-ids: the survey's OWN S3 silver folder gets the tagged ids first ({UPC}_P<p>C<c>, the ids the
     database gets; backup in Silver/_backup_cycle_tag/, dry run only counts; tools/fix_cycle_tag_ids_s3.py), so S3
     silver = database = DHMS references. A combined / survey-UPC folder is not changed. Rewrite failed -> not pushed.
  1. push.py --silver s3://…/Silver/Zone=<z>/Phase=<p>/Cycle=<c>/UPC=<UPC_>/dlm_kpi_new [--apply]
     (push.py takes the project ids from the database pushed to and pushes nothing while there is a BLOCKER;
      one transaction per survey, any error rolls the survey back)
  2. its output is shown live, prefixed [n/N UPC Pp Cc], and saved to <batch>/<UPC>_P<p>_C<c>.log
  3. after a push, a NEW connection counts the survey's rows in every table and compares them with the silver
     rows (summary.csv of push.py) and the inserted rows (push_log.csv)

Batch folder reports/batch_<time>[_dry]/:
  results.csv  one row per survey: status, verified, seconds, blockers, warnings, silver / inserted / db rows, report
  tables.csv   one row per survey and table: silver_rows, inserted, db_rows, match
  <survey>.log the full push.py output; <survey>/ the push.py report folder (report.md, summary.csv, issues.csv …)
Statuses: PUSHED (verified yes / NO), DRY_OK, BLOCKED, FAILED (rolled back), NO_SILVER, NO_CONNECTION, ERROR.
Exit code 0 when every survey is PUSHED + verified (or DRY_OK), else 1.
"""

import argparse
import csv
import glob
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pandas as pd
from sqlalchemy import text

from dhms_push import config
from dhms_push.survey import parent_ids_in_db, scope_sql, scope_values

SILVER_ROOT = os.getenv("SILVER_ROOT", "s3://dhms-new-stgae/DHMS/NSV/Silver")
HERE = os.path.dirname(os.path.abspath(__file__))
RESULT_COLS = ["n", "zone", "phase", "cycle", "upc", "status", "verified", "start", "end", "seconds",
               "blockers", "warnings", "silver_rows", "inserted", "db_rows", "mismatch_tables", "message",
               "report", "log", "survey_upc"]   # survey_upc last: status stays column 6


def read_surveys(path):
    out = []
    for line in open(path, encoding="utf-8"):
        parts = [p for p in re.split(r"[\t,; ]+", line.strip()) if p]
        at = next((i for i, x in enumerate(parts) if "/" in x or x.upper().startswith("N_")), None)
        if line.lstrip().startswith("#") or at is None or at < 3:
            continue                                       # header / comment / no zone phase cycle before a UPC
        z, p, c, u = parts[at - 3:at + 1]                  # columns before them (e.g. a row number) are ignored
        rest = [x for x in parts[at + 1:] if "/" in x or x.upper().startswith("N_")]
        su = ";".join(x for x in rest if key_of(x, 0, 0) != key_of(u, 0, 0))
        out.append({"zone": z.upper(), "phase": re.sub(r"\D", "", p), "cycle": re.sub(r"\D", "", c),
                    "upc": u.strip(), "survey_upc": su})    # survey_upc: the silver is under another UPC
    seen, uniq = set(), []
    for s in out:                                          # same survey twice → once
        k = (s["upc"].upper(), s["phase"], s["cycle"])
        if k not in seen:
            seen.add(k)
            uniq.append(s)
    return uniq


def key_of(upc, phase, cycle):
    return (re.sub(r"[^0-9a-z]", "", str(upc).lower()), str(phase), str(cycle))


def done_keys(patterns):
    keys = set()
    for pat in patterns or []:
        for f in glob.glob(pat):
            for r in csv.DictReader(open(f, encoding="utf-8")):
                if r.get("status") == "PUSHED" and r.get("verified") == "yes":
                    keys.add(key_of(r["upc"], r["phase"], r["cycle"]))
    return keys


def _s3_folders(prefix):
    """UPC=… folder names directly under an s3:// prefix (empty list when not on S3 or nothing there)."""
    if not prefix.startswith("s3://"):
        return []
    import boto3
    bucket, key = prefix[len("s3://"):].split("/", 1)
    names, pg = [], boto3.client("s3").get_paginator("list_objects_v2")
    for page in pg.paginate(Bucket=bucket, Prefix=key.rstrip("/") + "/", Delimiter="/"):
        names += [c["Prefix"].rstrip("/").rsplit("/", 1)[-1] for c in page.get("CommonPrefixes", [])]
    return names


def silver_of(s):
    """(silver dlm_kpi_new folder, notes). Folder names are matched ignoring case and - / _ . The UPC folder is
       tried first, then the survey UPC folder(s) (Survey_UPC column of the status list: the survey whose data is
       used for the UPC, e.g. N/01007/01001/DL-RCW, or several separated by ; for a multi-stretch survey)."""
    cyc = f"{SILVER_ROOT}/Zone={s['zone']}/Phase={s['phase']}/Cycle={s['cycle']}"
    cands = [s["upc"]] + [u.strip() for u in re.split(r"[;|]", s.get("survey_upc") or "") if u.strip()]
    default = "UPC=" + re.sub(r"[-/\s]+", "_", cands[0]).upper()
    notes = []
    try:
        names = _s3_folders(cyc)
    except Exception as e:                                  # listing is only a help: fall back to the default
        names, notes = [], [f"could not list {cyc}: {e}"]
    hit = None
    for c in cands:
        want = key_of(c, 0, 0)[0]
        hit = next((n for n in names if key_of(n[4:], 0, 0)[0] == want), None)
        if hit:
            if c != cands[0]:
                notes.append(f"no folder for {cands[0]}: using the survey UPC folder {hit}")
            break
    if names and not hit:
        near = sorted({n for c in cands for n in names if key_of(c, 0, 0)[0][:11] in key_of(n, 0, 0)[0]})
        notes.append(f"no folder {default}" + (f" or for {', '.join(cands[1:])}" if len(cands) > 1 else "")
                     + f" under {cyc}" + (f"; folders with this UPC: {', '.join(near)}" if near else ""))
    return f"{cyc}/{hit or default}/dlm_kpi_new", notes


def tag_silver_ids(s, silver, apply, prefix_ids):
    """--prefix-ids: write the tagged ids ({UPC}_P<p>C<c>, the ones the database gets) into the survey's OWN S3
    silver folder before the push (backup first; dry run only counts), so S3 silver, the database and the DHMS
    references (udm_defect_reference) keep the same ids. A folder of another UPC (survey UPC / combined folder,
    shared with other surveys) is never changed: push.py maps its ids in memory as before.
    Returns (notes, ok); ok False = the rewrite failed, the survey is not pushed."""
    if not prefix_ids:
        return [], True
    folder = silver.rsplit("/", 1)[0] if silver.rstrip("/").endswith("dlm_kpi_new") else silver
    own = "UPC=" + re.sub(r"[-/\s]+", "_", s["upc"]).upper()
    if folder.rstrip("/").rsplit("/", 1)[-1].upper() != own:
        return [f"Silver ids: folder {folder.rsplit('/', 1)[-1]} is not this UPC's own folder - not changed "
                f"(ids mapped by push.py only)"], True
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))
        from fix_cycle_tag_ids_s3 import fix_survey_folder
        notes = []
        fix_survey_folder(folder, s["upc"], s["phase"], s["cycle"], SILVER_ROOT, apply, log=notes.append)
        return notes, True
    except Exception as e:
        return [f"Silver ids: rewrite FAILED ({type(e).__name__}: {e}) - survey not pushed"], False


def run_push(s, apply, out_dir, log_path, tag, extra=()):
    silver, notes = silver_of(s)
    id_notes, ok = tag_silver_ids(s, silver, apply, "--prefix-ids" in extra)
    if not ok:
        for n in id_notes:
            print(f"{tag} {n}", flush=True)
        with open(log_path, "w", encoding="utf-8") as log:
            log.write("\n".join(id_notes) + "\n")
        return 1, id_notes
    notes = notes + id_notes
    cmd = [sys.executable, "-u", os.path.join(HERE, "push.py"), "--silver", silver, "--out", out_dir]
    if s.get("survey_upc"):
        cmd += ["--upc", s["upc"]]                         # silver of the survey UPC, pushed under the master UPC
    if apply:
        cmd.append("--apply")
    cmd += list(extra)
    lines = [f"NOTE {n}" for n in notes]
    for ln in lines:
        print(f"{tag} {ln}", flush=True)
    with open(log_path, "w", encoding="utf-8") as log:
        log.write("$ " + " ".join(cmd) + "\n")
        for ln in lines:
            log.write(ln + "\n")
        p = subprocess.Popen(cmd, cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        for line in p.stdout:
            line = line.rstrip("\n")
            lines.append(line)
            log.write(line + "\n")
            log.flush()
            print(f"{tag} {line}", flush=True)
        rc = p.wait()
        log.write(f"exit code {rc}\n")
    return rc, lines


def status_of(rc, lines, apply):
    txt = "\n".join(lines)
    m = re.search(r"blockers (\d+), warnings (\d+)", txt)
    b, w = (int(m.group(1)), int(m.group(2))) if m else (None, None)
    pick = lambda pat: next((ln.strip() for ln in lines if re.search(pat, ln)), "")
    if "No silver files found" in txt:
        return "NO_SILVER", b, w, pick(r"^NOTE no folder") or pick("No silver files found")
    if "Could not connect" in txt:
        return "NO_CONNECTION", b, w, pick("Could not connect")
    if re.search(r"^PUSHED to ", txt, re.M):
        return "PUSHED", b, w, pick(r"^PUSHED to ")
    if "FAILED and ROLLED BACK" in txt:
        return "FAILED", b, w, pick("FAILED and ROLLED BACK")
    if b:
        return "BLOCKED", b, w, pick("NOT PUSHED") or f"{b} blocker(s), see the report"  # run() adds the text
    if not apply and rc == 0 and m:
        return "DRY_OK", b, w, "dry run, no blockers"
    return "ERROR", b, w, (lines[-1].strip() if lines else f"exit code {rc}")


def verify(engine, schema, s, out_dir):
    """Rows of the survey per table, counted on a fresh connection, vs silver rows and inserted rows."""
    summ = pd.read_csv(os.path.join(out_dir, "summary.csv"))
    plog_f = os.path.join(out_dir, "push_log.csv")
    plog = pd.read_csv(plog_f).set_index("table") if os.path.exists(plog_f) else pd.DataFrame()
    survey = {"upc": s["upc"], "phase": s["phase"], "cycle": s["cycle"]}
    rows = []
    with engine.connect() as conn:
        survey["parent_ids"] = {t: parent_ids_in_db(conn, schema, t, survey) for t in config.SCOPE_PARENT}
        for _, r in summ.iterrows():
            t = r["table"]
            silver = None if pd.isna(r["silver_rows"]) else int(r["silver_rows"])
            if silver is None:
                continue                                   # no silver file for this table: nothing pushed
            ins = int(plog.loc[t, "inserted"]) if t in plog.index else None
            cols = [c for (c,) in conn.execute(text(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = :s AND table_name = :t"),
                {"s": schema, "t": t})]
            sc = scope_sql(t, cols, survey, values=scope_values(conn, schema, t, cols)) if cols else None
            db = conn.execute(text(f'SELECT count(*) FROM "{schema}"."{t}" WHERE {sc[0]}'), sc[1]).scalar() \
                if sc else None
            note = "" if any(c in cols for c in config.SURVEY_COLUMNS) or t in config.SCOPE_BY_COLUMN \
                else "table has no phase/cycle: counts every row of the UPC"
            match = silver == ins and (db is None or db == silver)
            rows.append({"table": t, "silver_rows": silver, "inserted": ins, "db_rows": db,
                         "match": "yes" if match else "NO", "note": note})
    return rows


def main():
    ap = argparse.ArgumentParser(description="Push the silver tables of many surveys (push.py per survey)")
    ap.add_argument("--surveys", required=True, help="file: zone phase cycle upc per line")
    ap.add_argument("--apply", action="store_true", help="really push (default: dry run of every survey)")
    ap.add_argument("--skip-done", nargs="*", help="results.csv file(s) of earlier batches: skip surveys "
                                                   "already PUSHED + verified there")
    ap.add_argument("--stop-on-fail", action="store_true", help="stop at the first survey that is not ok")
    ap.add_argument("--out", help="batch folder (default reports/batch_<time>)")
    ap.add_argument("--prefix-ids", action="store_true", help="pass --prefix-ids to push.py (old silver ids without "
                                                               "phase/cycle: both cycles of a UPC can be pushed)")
    ap.add_argument("--copy", action="store_true", help="pass --copy to push.py (Postgres COPY, faster writes)")
    ap.add_argument("--fit-text", default="", help="pass --fit-text COLS to push.py (e.g. image_name)")
    ap.add_argument("--jobs", type=int, default=1, help="dry run only: run this many surveys at the same time "
                                                       "(read-only, so they do not affect each other)")
    a = ap.parse_args()
    if a.jobs > 1 and a.apply:
        print("--jobs is for dry runs only: pushes run one after another (geometry_parent: the last push of a UPC "
              "wins, so the order matters)")
        return 2

    surveys = read_surveys(a.surveys)
    skip = done_keys(a.skip_done)
    todo = [s for s in surveys if key_of(s["upc"], s["phase"], s["cycle"]) not in skip]
    batch = a.out or os.path.join(HERE, "reports", f"batch_{datetime.now():%Y%m%d_%H%M%S}{'' if a.apply else '_dry'}")
    os.makedirs(batch, exist_ok=True)
    db = config.load_db_settings()
    print(f"{'APPLY' if a.apply else 'DRY RUN'}{f' | {a.jobs} at a time' if a.jobs > 1 else ''} | {db.name} @ {db.host} | schema {db.schema}\n"
          f"surveys in file {len(surveys)} | skipped (already done) {len(surveys) - len(todo)} | to run {len(todo)}\n"
          f"batch folder {batch}\n", flush=True)

    res_f, tab_f = os.path.join(batch, "results.csv"), os.path.join(batch, "tables.csv")
    with open(res_f, "w", newline="", encoding="utf-8") as f:
        csv.DictWriter(f, RESULT_COLS).writeheader()
    tab_cols = ["upc", "phase", "cycle", "table", "silver_rows", "inserted", "db_rows", "match", "note"]
    with open(tab_f, "w", newline="", encoding="utf-8") as f:
        csv.DictWriter(f, tab_cols).writeheader()

    t_all, results = time.time(), []
    lock, state = threading.Lock(), {"engine": None, "stop": False}

    def one(i, s):
        if state["stop"]:
            return
        upc_ = re.sub(r"[-/\s]+", "_", s["upc"]).upper()
        name = f"{upc_}_P{s['phase']}_C{s['cycle']}"
        tag = f"[{i}/{len(todo)} {s['upc']} P{s['phase']} C{s['cycle']}]"
        out_dir, log_path = os.path.join(batch, name), os.path.join(batch, name + ".log")
        print(f"\n{'=' * 100}\n{tag} START {datetime.now():%H:%M:%S}", flush=True)
        t0, start = time.time(), datetime.now()
        try:
            extra = ((["--prefix-ids"] if a.prefix_ids else []) + (["--copy"] if a.copy else [])
                     + (["--fit-text", a.fit_text] if a.fit_text else []))
            rc, lines = run_push(s, a.apply, out_dir, log_path, tag, extra)
            status, b, w, msg = status_of(rc, lines, a.apply)
        except Exception as e:
            status, b, w, msg = "ERROR", None, None, f"{type(e).__name__}: {e}"
        if status == "BLOCKED":                            # the blocker text from push.py issues.csv
            try:
                isu = pd.read_csv(os.path.join(out_dir, "issues.csv"))
                isu = isu[isu["severity"] == "BLOCKER"]
                msg = " || ".join(f"{r['table']}: {r['issue']}" for _, r in isu.head(3).iterrows()) or msg
            except Exception:
                pass
        tabs, verified = [], ""
        if status == "PUSHED":
            try:
                with lock:
                    state["engine"] = state["engine"] or config.get_engine(db)
                tabs = verify(state["engine"], db.schema, s, out_dir)
                verified = "yes" if tabs and all(r["match"] == "yes" for r in tabs) else "NO"
            except Exception as e:
                verified, msg = "NO", f"{msg} | verify failed: {type(e).__name__}: {e}"
        sec = round(time.time() - t0)
        r = {"n": i, **s, "status": status, "verified": verified, "start": f"{start:%Y-%m-%d %H:%M:%S}",
             "end": f"{datetime.now():%Y-%m-%d %H:%M:%S}", "seconds": sec, "blockers": b, "warnings": w,
             "silver_rows": sum(t["silver_rows"] or 0 for t in tabs) if tabs else "",
             "inserted": sum(t["inserted"] or 0 for t in tabs) if tabs else "",
             "db_rows": sum(t["db_rows"] or 0 for t in tabs) if tabs else "",
             "mismatch_tables": ";".join(t["table"] for t in tabs if t["match"] != "yes"),
             "message": msg, "report": os.path.join(out_dir, "report.md"), "log": log_path}
        with lock:
            results.append(r)
            with open(res_f, "a", newline="", encoding="utf-8") as f:
                csv.DictWriter(f, RESULT_COLS).writerow(r)
            with open(tab_f, "a", newline="", encoding="utf-8") as f:
                w_ = csv.DictWriter(f, tab_cols)
                for t in tabs:
                    w_.writerow({"upc": s["upc"], "phase": s["phase"], "cycle": s["cycle"], **t})
            for t in tabs:
                print(f"{tag} CHECK {t['table']:28s} silver {t['silver_rows']:>8,} | inserted "
                      f"{(t['inserted'] if t['inserted'] is not None else 0):>8,} | in db "
                      f"{(t['db_rows'] if t['db_rows'] is not None else 0):>8,} | {t['match']}"
                      + (f"  ({t['note']})" if t["note"] else ""), flush=True)
            print(f"{tag} END {status}{' verified ' + verified if verified else ''} | {sec}s | {msg} "
                  f"| done {len(results)}/{len(todo)}", flush=True)
            ok = status == "DRY_OK" or (status == "PUSHED" and verified == "yes")
            if a.stop_on_fail and not ok and not state["stop"]:
                print(f"\nstopping: {tag} is {status}", flush=True)
                state["stop"] = True

    if a.jobs > 1:
        with ThreadPoolExecutor(max_workers=a.jobs) as ex:
            list(ex.map(lambda t: one(*t), enumerate(todo, 1)))
        results.sort(key=lambda r: r["n"])                  # results.csv in list order, not finish order
        with open(res_f, "w", newline="", encoding="utf-8") as f:
            wr = csv.DictWriter(f, RESULT_COLS)
            wr.writeheader()
            wr.writerows(results)
    else:
        for i, s in enumerate(todo, 1):
            one(i, s)
            if state["stop"]:
                break
    engine = state["engine"]
    if engine is not None:
        engine.dispose()

    print(f"\n{'=' * 100}\nBATCH DONE in {round(time.time() - t_all)}s | {batch}")
    df = pd.DataFrame(results)
    if len(df):
        print(df.groupby(["status", "verified"], dropna=False).size().to_string())
        print()
        print(df[["n", "upc", "phase", "cycle", "status", "verified", "seconds", "blockers", "silver_rows",
                  "db_rows", "mismatch_tables"]].to_string(index=False))
    bad = [r for r in results if not (r["status"] == "DRY_OK" or (r["status"] == "PUSHED" and r["verified"] == "yes"))]
    print(f"\nnot ok: {len(bad)}" + "".join(f"\n  {r['upc']} P{r['phase']} C{r['cycle']}: {r['status']} {r['message']}"
                                          for r in bad))
    print(f"results: {res_f}\ntables:  {tab_f}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
