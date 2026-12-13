"""One CSV, one line per survey: push result + check_silver_ids verdict + check_ids result.

    python merge_checks.py --surveys surveys/all_prod_763.txt --check-dir reports/check_all_<date> --out <csv>

Reads (nothing in the database):
  reports/*/results.csv and tables.csv   every batch_push run; the newest PUSHED run per survey wins
  <check-dir>/check_silver_ids.log       the SUMMARY block (verdict per survey)
  <check-dir>/check_ids_summary.csv      result per survey (project ids vs master_upc_project, id tag)
  <check-dir>/check_ids.csv              rows per survey and table now in prod
Row counts compare the push-time db rows with the rows now in prod, both without geometry_parent
(geometry_parent is one row set per UPC, shared by every cycle).
"""
import argparse, csv, glob, os, re, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from batch_push import read_surveys, key_of  # noqa: E402


def key(upc, phase, cycle):
    return key_of(upc, str(phase).strip(), str(cycle).strip())


def to_int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--surveys", required=True)
    ap.add_argument("--check-dir", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    surveys = read_surveys(a.surveys)

    # push results: newest PUSHED run per survey (else the newest run of any status)
    push, push_tab = {}, {}
    for f in sorted(glob.glob(os.path.join(HERE, "reports", "*", "results.csv"))):
        batch = os.path.basename(os.path.dirname(f))
        for r in csv.DictReader(open(f, encoding="utf-8")):
            k = key(r.get("upc"), r.get("phase"), r.get("cycle"))
            r["batch"] = batch
            old = push.get(k)
            better = old is None or (r.get("status") == "PUSHED") > (old.get("status") == "PUSHED") or (
                (r.get("status") == "PUSHED") == (old.get("status") == "PUSHED") and r.get("end", "") >= old.get("end", ""))
            if better:
                push[k] = r
    for k, r in push.items():
        f = os.path.join(HERE, "reports", r["batch"], "tables.csv")
        if not os.path.exists(f):
            continue
        n = 0
        for t in csv.DictReader(open(f, encoding="utf-8")):
            if key(t.get("upc"), t.get("phase"), t.get("cycle")) == k and t.get("table") != "geometry_parent":
                n += to_int(t.get("db_rows")) or 0
        push_tab[k] = n

    # check_silver_ids verdicts from the SUMMARY block of the log
    ver = {}
    log = os.path.join(a.check_dir, "check_silver_ids.log")
    in_summary = False
    for line in open(log, encoding="utf-8", errors="replace") if os.path.exists(log) else []:
        if line.startswith("SUMMARY"):
            in_summary = True
            continue
        m = re.match(r"^  (\S+)\s+P(\S+?)C(\S+)\s+(.*)$", line.rstrip("\n")) if in_summary else None
        if m:
            ver[key(m.group(1), m.group(2), m.group(3))] = m.group(4).strip()

    # check_ids
    ids, rows_now = {}, {}
    f = os.path.join(a.check_dir, "check_ids_summary.csv")
    for r in csv.DictReader(open(f, encoding="utf-8")) if os.path.exists(f) else []:
        ids[key(r["upc"], r["phase"], r["cycle"])] = r
    f = os.path.join(a.check_dir, "check_ids.csv")
    seen = set()
    for r in csv.DictReader(open(f, encoding="utf-8")) if os.path.exists(f) else []:
        k = key(r["upc"], r["phase"], r["cycle"])
        if r["table"] == "geometry_parent" or (k, r["table"]) in seen:
            continue
        seen.add((k, r["table"]))
        rows_now[k] = rows_now.get(k, 0) + (to_int(r["rows"]) or 0)

    out_rows = []
    for s in surveys:
        k = key(s["upc"], s["phase"], s["cycle"])
        p, v, i = push.get(k, {}), ver.get(k, "NOT CHECKED"), ids.get(k, {})
        pushed_ok = p.get("status") == "PUSHED" and p.get("verified") == "yes"
        r_push, r_now = push_tab.get(k), rows_now.get(k)
        rows_ok = "" if r_push is None or r_now is None else ("yes" if r_push == r_now else "NO")
        ids_res = i.get("result", "NOT CHECKED")
        problems = []
        if not pushed_ok:
            problems.append(f"push {p.get('status', 'NOT FOUND')}/{p.get('verified', '')}")
        if rows_ok == "NO":
            problems.append(f"rows changed {r_push} -> {r_now}")
        if ids_res != "OK":
            problems.append(f"ids {ids_res}")
        if not v.startswith("OK"):
            problems.append(f"defect ids {v.split(' (')[0]}")
        elif "REFS_MISSING" in v:
            problems.append("defect refs missing")
        out_rows.append({
            "zone": s.get("zone", ""), "phase": s["phase"], "cycle": s["cycle"], "upc": s["upc"],
            "survey_upc": s.get("survey_upc", ""),
            "push_status": p.get("status", "NOT FOUND"), "push_verified": p.get("verified", ""),
            "push_batch": p.get("batch", ""), "pushed_at": p.get("end", ""),
            "rows_at_push": "" if r_push is None else r_push, "rows_now": "" if r_now is None else r_now,
            "rows_match": rows_ok,
            "defect_ids": v, "project_ids": ids_res,
            "tables_id_without_phase_cycle": i.get("tables_id_without_phase_cycle", ""),
            "master_found_via": i.get("master_found_via", ""),
            "overall": "OK" if not problems else "CHECK: " + "; ".join(problems),
        })

    with open(a.out, "w", newline="", encoding="utf-8") as fo:
        w = csv.DictWriter(fo, list(out_rows[0]))
        w.writeheader()
        w.writerows(out_rows)

    from collections import Counter
    print(f"surveys {len(out_rows)} -> {a.out}")
    print("overall OK:", sum(r["overall"] == "OK" for r in out_rows), "| to check:", sum(r["overall"] != "OK" for r in out_rows))
    for name, col in (("push", "push_status"), ("rows_match", "rows_match"), ("project_ids", "project_ids"),
                      ("defect_ids", "defect_ids")):
        c = Counter(re.sub(r" \(.*", "", str(r[col])) if col == "defect_ids" else r[col] for r in out_rows)
        print(f"  {name:12s}", dict(c.most_common()))


if __name__ == "__main__":
    main()
