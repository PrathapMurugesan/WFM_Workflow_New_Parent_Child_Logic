"""Read-only check: are the project ids in the pushed tables the ids of the target database's project master?

For every survey of the list and every target table, the rows of the survey are grouped by their id columns
(project_id, region_id, piu_id, state_id, zone_id, contractor_id, ae_ie_id) and compared with the master row of
the UPC (master_upc_project, read from the SAME database). Also counts rows whose "id" carries the survey's
phase / cycle (…_P1C2_… or …_P1_C2_…). One scan per table for all surveys together. Nothing is written.

  python check_ids.py --surveys /root/silver_batch_48.txt [--out reports/check_ids_<time>]

Output: <out>/check_ids.csv (survey × table × column: expected, rows ok / wrong / null, wrong values) and
<out>/check_ids_summary.csv (one line per survey: OK or what is wrong). Exit code 1 if anything is wrong.
"""

import argparse
import os
import re
import sys
import time
from datetime import datetime

import pandas as pd
from sqlalchemy import text

from batch_push import read_surveys
from dhms_push import config
from dhms_push.project_ids import lookup_ids, upc_key
from dhms_push.survey import upc_underscore

HERE = os.path.dirname(os.path.abspath(__file__))


def table_columns(conn, schema, table):
    return [r[0] for r in conn.execute(text(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = :s AND table_name = :t"),
        {"s": schema, "t": table})]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--surveys", required=True, help="same file as batch_push.py (zone phase cycle upc per line)")
    ap.add_argument("--out", help="report folder (default reports/check_ids_<time>)")
    a = ap.parse_args()

    surveys = read_surveys(a.surveys)
    out = a.out or os.path.join(HERE, "reports", f"check_ids_{datetime.now():%Y%m%d_%H%M%S}")
    os.makedirs(out, exist_ok=True)
    db = config.load_db_settings()
    engine = config.get_engine(db)
    print(f"READ ONLY | {db.name} @ {db.host} | schema {db.schema} | master {db.master_table} | "
          f"{len(surveys)} surveys\n", flush=True)

    rows, t0 = [], time.time()
    with engine.connect() as conn:
        # expected ids per survey, from the master of THIS database
        expected = {}
        for s in surveys:
            m = lookup_ids(conn, db.schema, db.master_table, s["upc"])
            expected[(upc_key(s["upc"]), str(s["phase"]), str(s["cycle"]))] = m
            if not m["found"]:
                print(f"  !! {s['upc']}: {m['how']}")
        keys = sorted({k[0] for k in expected})

        for table, _, _ in config.TARGETS:
            cols = table_columns(conn, db.schema, table)
            if not cols:
                print(f"  {table:28s} not in the database")
                continue
            id_cols = [c for c in config.ID_COLUMNS if c in cols]
            ucol = next((c for c in config.UPC_COLUMNS if c in cols), None)
            has_pc = all(c in cols for c in config.SURVEY_COLUMNS)
            fq = f'"{db.schema}"."{table}"'
            pref = ("COUNT(*) FILTER (WHERE \"id\"::text ~ ('_P' || {p} || '_?C' || {c} || '(_|$)'))"
                    if "id" in cols else "NULL")
            t1 = time.time()
            if ucol:
                k = f"regexp_replace(lower(\"{ucol}\"::text), '[^0-9a-z]', '', 'g')"
                p = "regexp_replace(\"phase\"::text, '[^0-9]', '', 'g')" if has_pc else "NULL"
                c = "regexp_replace(\"cycle\"::text, '[^0-9]', '', 'g')" if has_pc else "NULL"
                pexpr = pref.format(p=p, c=c) if has_pc else (
                    "COUNT(*) FILTER (WHERE \"id\"::text ~ '_P[0-9]+_?C[0-9]+(_|$)')" if "id" in cols else "NULL")
                sel = ", ".join([f"{k} AS k", f"{p} AS p", f"{c} AS c"] + [f'"{x}"::text AS "{x}"' for x in id_cols])
                grp = ", ".join(["1", "2", "3"] + [str(i + 4) for i in range(len(id_cols))])
                q = f"SELECT {sel}, COUNT(*) AS n, {pexpr} AS prefixed FROM {fq} WHERE {k} = ANY(:keys) GROUP BY {grp}"
                res = pd.read_sql(text(q), conn, params={"keys": keys})
            elif table in config.SCOPE_BY_COLUMN and config.SCOPE_BY_COLUMN[table][0] in cols:
                scol = config.SCOPE_BY_COLUMN[table][0]
                sel = ", ".join([f'"{scol}"::text AS scope'] + [f'"{x}"::text AS "{x}"' for x in id_cols])
                grp = ", ".join(str(i + 1) for i in range(len(id_cols) + 1))
                pexpr = "COUNT(*) FILTER (WHERE \"id\"::text ~ '_P[0-9]+_?C[0-9]+(_|$)')" if "id" in cols else "NULL"
                q = (f"SELECT {sel}, COUNT(*) AS n, {pexpr} AS prefixed FROM {fq} "
                     f"WHERE \"{scol}\"::text ~ '_geometry_parent$' GROUP BY {grp}")
                res = pd.read_sql(text(q), conn)
                res["k"], res["p"], res["c"] = None, None, None
                for s in surveys:                     # map each parent_id back to its survey
                    rule = config.SCOPE_BY_COLUMN[table][1].format(
                        upc=upc_underscore(s["upc"]), phase=s["phase"], cycle=s["cycle"])
                    hit = res["scope"].str.match(rule) & res["k"].isna()
                    res.loc[hit, ["k", "p", "c"]] = [upc_key(s["upc"]), str(s["phase"]), str(s["cycle"])]
                res = res[res["k"].notna()]
            else:
                print(f"  {table:28s} no UPC column, skipped")
                continue
            print(f"  {table:28s} scanned in {time.time() - t1:5.1f}s | id columns: {', '.join(id_cols) or '-'}",
                  flush=True)

            for s in surveys:
                key = (upc_key(s["upc"]), str(s["phase"]), str(s["cycle"]))
                exp = expected[key]
                if ucol and not has_pc:                   # geometry_parent: one row per UPC, any cycle
                    sub = res[res["k"] == key[0]]
                else:
                    sub = res[(res["k"] == key[0]) & (res["p"] == key[1]) & (res["c"] == key[2])]
                n = int(sub["n"].sum())
                pre = int(pd.to_numeric(sub["prefixed"], errors="coerce").fillna(0).sum()) if "id" in cols else None
                base = {"upc": s["upc"], "phase": s["phase"], "cycle": s["cycle"], "table": table, "rows": n,
                        "id_with_phase_cycle": pre}
                if not id_cols:
                    rows.append({**base, "column": "-", "expected": "", "ok": "", "wrong": "", "null": "",
                                 "wrong_values": "", "result": "no id columns" if n else "no rows"})
                for col in id_cols:
                    want = exp["ids"].get(col)
                    keep = (table, col) in config.KEEP_SILVER_VALUE
                    vals = sub.groupby(col, dropna=False)["n"].sum()
                    null = int(vals[vals.index.isna()].sum())
                    if keep:                               # geometry_parent.project_id = the UPC text
                        good = [v for v in vals.index if isinstance(v, str) and upc_key(v) == key[0]]
                        want = f"(UPC text) {upc_underscore(s['upc'])}"
                    else:
                        good = [v for v in vals.index if isinstance(v, str) and want is not None and v == str(want)]
                    ok = int(vals[good].sum()) if good else 0
                    wrong_vals = {str(v): int(x) for v, x in vals.items() if isinstance(v, str) and v not in good}
                    wrong = sum(wrong_vals.values())
                    if n == 0:
                        result = "no rows"
                    elif want is None and not keep:
                        result = "NO MASTER ID"
                    elif wrong or null:
                        result = "WRONG"
                    else:
                        result = "ok"
                    rows.append({**base, "column": col, "expected": want, "ok": ok, "wrong": wrong, "null": null,
                                 "wrong_values": "; ".join(f"{v} ({x})" for v, x in wrong_vals.items()),
                                 "result": result})

    det = pd.DataFrame(rows)
    det.to_csv(os.path.join(out, "check_ids.csv"), index=False)

    summ = []
    for s in surveys:
        d = det[(det["upc"] == s["upc"]) & (det["phase"] == s["phase"]) & (det["cycle"] == s["cycle"])]
        exp = expected[(upc_key(s["upc"]), str(s["phase"]), str(s["cycle"]))]
        bad = d[d["result"].isin(["WRONG", "NO MASTER ID"])]
        rows_t = d.drop_duplicates("table")
        noprefix = rows_t[(rows_t["rows"] > 0) & rows_t["id_with_phase_cycle"].notna()
                          & (rows_t["id_with_phase_cycle"] < rows_t["rows"])]
        if not exp["found"]:
            res = "UPC NOT IN MASTER"
        elif int(rows_t["rows"].sum()) == 0:
            res = "NO ROWS"
        elif len(bad):
            res = "WRONG IDS: " + ", ".join(sorted({f"{t}.{c}" for t, c in zip(bad["table"], bad["column"])}))
        else:
            res = "OK"
        summ.append({"upc": s["upc"], "phase": s["phase"], "cycle": s["cycle"], "result": res,
                     "rows": int(rows_t["rows"].sum()),
                     "tables_id_without_phase_cycle": ", ".join(noprefix["table"]) or "",
                     "master_found_via": exp["how"],
                     **{f"master_{c}": exp["ids"].get(c) for c in config.ID_COLUMNS}})
    sm = pd.DataFrame(summ)
    sm.to_csv(os.path.join(out, "check_ids_summary.csv"), index=False)

    pd.set_option("display.width", 250)
    print("\n" + sm[["upc", "phase", "cycle", "result", "rows", "tables_id_without_phase_cycle"]].to_string(index=False))
    print(f"\nresults: {sm['result'].map(lambda r: r.split(':')[0]).value_counts().to_dict()} | "
          f"{time.time() - t0:.0f}s")
    print(f"detail:  {os.path.join(out, 'check_ids.csv')}\nsummary: {os.path.join(out, 'check_ids_summary.csv')}")
    return 0 if (sm["result"].isin(["OK", "NO ROWS"])).all() else 1


if __name__ == "__main__":
    sys.exit(main())
