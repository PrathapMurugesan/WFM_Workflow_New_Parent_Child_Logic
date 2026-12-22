"""Move pushed surveys (or single stretches of multi-stretch surveys) to their Correct_FinalUPC in prod.

Map: tools/finalupc_stretch_map.csv  (old_upc, phase, cycle, stretch S1/S2/S3 or * = whole survey, new_upc).
A row belongs to a map line when its id starts with <OLD_UPC>_P<p>[_]C<c> and its stretch tag (_S1_ in the id, else
in parent_id) matches. Phase and cycle stay; only the UPC changes:
  NSV DLM tables   id-like columns (id, parent_id, defect_id, record_id, source_defect_id, child_id, ca_id): the
                   leading OLD_UPC_ becomes NEW_UPC_ (stretch tag kept); upc / upc_code / project_id / upc_id get the
                   new UPC (same style: slash or underscore) or the new master id
  udm_defect_reference  defect_id, upc, ro_id, piu_id updated IN PLACE (same uuid -> cases, assignments and work
                   orders stay linked). If the new defect_id already exists (09011: 01001 references still there) the
                   old reference is soft-deleted (is_deleted) instead, and its case too.
  dlm_defect_case  upc, region_id, piu_id, nsv/dams/das zone ids from the target master; contractor_id / ae_ie_id
                   only with --reassign-contractor
Nothing else (ris_view_kpi / ris_trends_kpi: re-run gold afterwards; S3 silver: separate step).

Dry run (default, read only): per table and map line the rows that move, rows of mapped surveys that match no line
(e.g. stretches that stay), STOPs (target rows already there, rows without a stretch tag), foreign keys.
--apply: backup of every row that changes (full rows) to s3://<bucket>/DHMS/NSV/Backup/finalupc/<stamp>/, then ONE
transaction; every table must change exactly the dry-run count, else ROLLBACK of everything.
Tables referenced by a foreign key from another NSV table are moved as insert-copy + delete (children re-pointed in
between), so non-deferrable foreign keys hold.

  python tools/apply_finalupc.py                         # dry run, all map lines
  python tools/apply_finalupc.py --only N/04007/11001/MH # one pushed UPC
  python tools/apply_finalupc.py --only N/04007/11001/MH --apply
"""

import argparse
import io
import json
import re
import sys
import time
from pathlib import Path

import boto3
import pandas as pd
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "push_silver"))
from dhms_push import config  # noqa: E402

BUCKET = "dhms-new-stgae"
BACKUP = "DHMS/NSV/Backup/finalupc"
NSV_TABLE = re.compile(r"^(geometry_parent|geometry_child|master_(roughness|rutting|cracking|ravelling|pothole)\w*)$")
ID_COLS = ["id", "parent_id", "defect_id", "record_id", "source_defect_id", "child_id", "ca_id"]
UPC_COLS = ["upc", "upc_code", "project_id", "upc_id"]
SCOPE = ["region_id", "piu_id", "nsv_zone_id", "dams_zone_id", "das_zone_id"]
TEXT_TYPES = {"text", "character varying", "character"}


def save_csv(df, path):
    """CSV to s3://bucket/key (no local file) or to a local path."""
    if path.startswith("s3://"):
        b, k = path[5:].split("/", 1)
        boto3.client("s3").put_object(Bucket=b, Key=k, Body=df.to_csv(index=False).encode())
    else:
        df.to_csv(path, index=False)


def us(u):
    return re.sub(r"[-/\s]+", "_", u.strip()).upper()


def key(u):
    return re.sub(r"[^A-Z0-9]", "", str(u).upper())


def k_pre(col):
    """N_04007_11001_MH_P1_C3_S1_x -> N_04007_11001_MH_P1C3 (survey part of an id, phase/cycle normalized)."""
    return (f"regexp_replace(substring({col}::text from '^(.+?_P[0-9]_?C[0-9])(_|$)'), "
            f"'_P([0-9])_?C([0-9])$', '_P\\1C\\2')")


def k_s(cols, alias="t"):
    parts = [f"substring({alias}.{c}::text from '_P[0-9]_?C[0-9]_(S[0-9]+)(_|/|$)')" for c in ("id", "parent_id") if c in cols]
    return f"coalesce({', '.join(parts)})" if len(parts) > 1 else parts[0]


def load_map(path, only):
    m = pd.read_csv(path, dtype=str).fillna("")
    if only:
        m = m[m["old_upc"].map(key) == key(only)]
    m["pre"] = m.apply(lambda r: f"{us(r.old_upc)}_P{r.phase}C{r.cycle}", axis=1)
    m["new_pre"] = m.apply(lambda r: f"{us(r.new_upc)}_P{r.phase}C{r.cycle}", axis=1)
    m["old_us"], m["new_us"] = m["old_upc"].map(us), m["new_upc"].map(us)
    m["old_key"], m["s"] = m["old_upc"].map(key), m["stretch"].str.strip()
    return m.reset_index(drop=True)


SUFFIX = "~fuold"


def set_expr(col, dtype, a="t", src=None):
    """new value of one column for a mapped row (m = fu_map). The old UPC is replaced wherever it stands followed by
    _P (ids start with it: N_04007_11001_MH_P1_C3_...; parent defect_ids carry it inside:
    D/130525/N/N_04007_11001_MH_P1_C2_S2/345100/Ravelling/1565). src: expression to read instead of the column."""
    v = src or f"{a}.{col}"
    if col == "updated_at":                  # DHMS sync is incremental on updated_at: the copies must be seen
        return "now()"
    if col in ID_COLS and dtype in TEXT_TYPES:
        return f"replace({v}, m.old_us || '_P', m.new_us || '_P')"
    if col in UPC_COLS:
        if dtype == "uuid":
            return f"CASE WHEN {v}::text = m.old_mid THEN m.new_mid::uuid ELSE {v} END"
        if dtype in TEXT_TYPES:
            return (f"CASE WHEN upper(regexp_replace({v}, '[^A-Za-z0-9]', '', 'g')) = m.old_key "
                    f"THEN CASE WHEN {v} LIKE '%/%' THEN m.new_upc ELSE m.new_us END "
                    f"WHEN {v} = m.old_mid THEN m.new_mid ELSE {v} END")
    return v


LIKES_SQL = None          # ARRAY['N\_04007\_11001\_MH\_P%', ...] of the old UPCs, set in main(): cheap pre-filter


def join_cond(cols, a="t"):
    pre = f"{a}.id::text LIKE ANY({LIKES_SQL}) AND " if LIKES_SQL else ""
    return pre + f"m.pre = {k_pre(a + '.id')} AND (m.s = '*' OR m.s = {k_s(cols, a)})"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--map", default=str(ROOT / "tools" / "finalupc_stretch_map.csv"))
    ap.add_argument("--only", help="old (pushed) UPC")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--reassign-contractor", action="store_true", help="also set contractor_id / ae_ie_id of the cases")
    ap.add_argument("--dlm", choices=["move", "keep-deleted"], default="move",
                    help="move: rows moved to the new UPC (parents copied + old deleted, others updated in place). "
                         "keep-deleted: every row is copied to the new UPC and the old rows stay with is_deleted = true "
                         "(tables without is_deleted: old rows deleted)")
    ap.add_argument("--dhms", choices=["rename", "deactivate"], default="rename",
                    help="rename: references / cases follow the rows in place (history kept). deactivate: the old "
                         "references and their cases get is_deleted = true; DHMS creates new ones for the new ids")
    ap.add_argument("--db-name", default="dhms_production")
    ap.add_argument("--out", default=f"s3://{BUCKET}/DHMS/NSV/push_reports/finalupc_check/finalupc_apply",
                    help="prefix of the output CSVs: s3://bucket/key-prefix (default, nothing on local disk) or a local path")
    a = ap.parse_args()
    pd.set_option("display.width", 250); pd.set_option("display.max_rows", 500); pd.set_option("display.max_columns", 20)
    M = load_map(a.map, a.only)
    if M.empty:
        sys.exit("no map line")
    dbs = config.load_db_settings(); sch = dbs.schema
    print(f"DB {dbs.name} schema {sch}   map lines {len(M)}")
    if dbs.name != a.db_name:
        sys.exit(f"STOP: .env points to {dbs.name}, expected {a.db_name}")
    engine = config.get_engine(dbs)

    with engine.connect() as c:
        c.execute(text("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY"))
        c.execute(text("SET statement_timeout = '3600s'"))
        cols = pd.read_sql(text("SELECT table_name, column_name, data_type FROM information_schema.columns "
                                "WHERE table_schema = :s"), c, params={"s": sch})
        mp = pd.read_sql(text(f"SELECT id::text AS mid, upc, contractor_id::text AS contractor_id, ae_ie_id::text AS ae_ie_id, "
                              f"{', '.join(x + '::text AS ' + x for x in SCOPE)} FROM {sch}.master_upc_project"), c)
        fks = pd.read_sql(text("""
            SELECT cl.relname AS child, a1.attname AS child_col, pl.relname AS parent, a2.attname AS parent_col,
                   con.condeferrable AS deferrable
            FROM pg_constraint con JOIN pg_class cl ON cl.oid = con.conrelid JOIN pg_class pl ON pl.oid = con.confrelid
            JOIN pg_namespace n ON n.oid = cl.relnamespace
            JOIN pg_attribute a1 ON a1.attrelid = con.conrelid AND a1.attnum = con.conkey[1]
            JOIN pg_attribute a2 ON a2.attrelid = con.confrelid AND a2.attnum = con.confkey[1]
            WHERE con.contype = 'f' AND n.nspname = :s"""), c, params={"s": sch})
        uq = pd.read_sql(text("""
            SELECT t.relname AS tbl, a.attname AS col, i.indnatts AS ncols, ix.relname AS idx
            FROM pg_index i JOIN pg_class t ON t.oid = i.indrelid JOIN pg_class ix ON ix.oid = i.indexrelid
            JOIN pg_namespace n ON n.oid = t.relnamespace
            JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = i.indkey[0]
            WHERE i.indisunique AND NOT i.indisprimary AND n.nspname = :s"""), c, params={"s": sch})
    T = {t: dict(zip(g.column_name, g.data_type)) for t, g in cols.groupby("table_name")}
    tables = sorted(t for t in T if NSV_TABLE.match(t) and T[t].get("id") in TEXT_TYPES)
    ext = fks[fks.parent.isin(tables) & ~fks.child.isin(tables)]
    fks = fks[fks.child.isin(tables) & fks.parent.isin(tables) & (fks.child != fks.parent)]
    referenced = set(fks.parent)
    fk_cols = {(r.parent, r.parent_col) for r in fks.itertuples()}
    # unique columns of the copied (referenced) tables that are not FK targets: the old rows get a suffix before the
    # copy and the copy reads the value without it, so copy and original never collide
    uqs = {t: sorted({r.col for r in uq[uq.tbl == t].itertuples() if r.ncols == 1 and (t, r.col) not in fk_cols
                      and r.col != "id" and T[t].get(r.col) in TEXT_TYPES})
           for t in (tables if a.dlm == "keep-deleted" else referenced)}
    multi_uq = uq[uq.tbl.isin(referenced) & (uq.ncols > 1)]
    if len(uqs) and any(uqs.values()):
        print("   unique columns suffixed during the copy: " + "; ".join(f"{t}: {', '.join(c_)}" for t, c_ in uqs.items() if c_))
    if len(multi_uq):
        print("   multi-column unique indexes on copied tables (check): " + ", ".join(multi_uq.idx))
    mp["k"] = mp["upc"].map(key)
    mi = mp.drop_duplicates("k").set_index("k")
    stop = [f"foreign key from a non-NSV table: {r.child}.{r.child_col} -> {r.parent}.{r.parent_col}" for r in ext.itertuples()]
    for side in ("old_upc", "new_upc"):
        miss = sorted({u for u in M[side] if key(u) not in mi.index})
        if miss:
            stop.append(f"{side} not in master_upc_project: {', '.join(miss)}")
    M["old_mid"] = M["old_upc"].map(lambda u: mi["mid"].get(key(u), ""))
    M["new_mid"] = M["new_upc"].map(lambda u: mi["mid"].get(key(u), ""))
    for x in SCOPE + ["contractor_id", "ae_ie_id"]:
        M["new_" + x] = M["new_upc"].map(lambda u: mi[x].get(key(u)))
    print(f"NSV tables: {len(tables)}   foreign keys between them: {len(fks)}"
          + ("" if fks.empty else "\n" + fks.to_string(index=False)))
    if not fks.empty and not fks.deferrable.all():
        print(f"   non-deferrable -> referenced tables moved by insert-copy + delete: {', '.join(sorted(referenced))}")

    map_cols = ["pre", "s", "old_us", "new_us", "new_upc", "old_key", "old_mid", "new_mid"] + ["new_" + x for x in SCOPE + ["contractor_id", "ae_ie_id"]]
    olds, news = sorted(set(M.pre)), sorted(set(M.new_pre))
    global LIKES_SQL
    LIKES_SQL = "ARRAY[" + ", ".join("'" + u.replace("_", "\\_") + "\\_P%'" for u in sorted(set(M.old_us))) + "]"

    def make_map(c):
        c.execute(text(f"CREATE TEMP TABLE fu_map ({', '.join(x + ' text' for x in map_cols)}) ON COMMIT DROP"))
        c.execute(text(f"INSERT INTO fu_map VALUES ({', '.join(':' + x for x in map_cols)})"),
                  [{x: (None if pd.isna(r[x]) else str(r[x])) for x in map_cols} for _, r in M.iterrows()])

    if a.apply:
        if stop:
            print("STOP:\n  " + "\n  ".join(stop)); sys.exit(1)
        return fast_apply(a, engine, sch, T, tables, fks, referenced, fk_cols, uqs, M, olds, news, make_map)

    # ---------------- dry run: one scan per table
    rows, plan = [], {}
    likes = sorted({p.rsplit("_P", 1)[0].replace("_", "\\_") + "\\_P%" for p in olds + news})
    with engine.connect() as c:                                    # never committed: temp map dropped on rollback
        c.execute(text("SET LOCAL statement_timeout = '3600s'"))
        make_map(c)
        for t in tables:
            t0 = time.time()
            ks = k_s(T[t])
            d = pd.read_sql(text(f"SELECT {k_pre('t.id')} AS pre, {ks} AS s, count(*) AS n FROM {sch}.\"{t}\" t "
                                 f"WHERE t.id::text LIKE ANY(CAST(:l AS text[])) GROUP BY 1, 2"), c, params={"l": likes})
            d = d[d.pre.isin(olds + news)]
            for _, r in d.iterrows():
                line = M[(M.pre == r.pre) & ((M.s == "*") | (M.s == (r.s or "")))]
                if r.pre in news:
                    rows.append({"table": t, "survey": r.pre, "stretch": r.s, "rows": int(r.n), "to": "TARGET ALREADY HAS ROWS"})
                    stop.append(f"{t}: {r.n} rows already under target {r.pre}")
                elif len(line):
                    rows.append({"table": t, "survey": r.pre, "stretch": r.s, "rows": int(r.n), "to": line.iloc[0].new_upc})
                    plan[t] = plan.get(t, 0) + int(r.n)
                else:
                    multi = (M[M.pre == r.pre].s != "*").all()
                    rows.append({"table": t, "survey": r.pre, "stretch": r.s, "rows": int(r.n),
                                 "to": "stays (no map line)" if r.s else "NO STRETCH TAG"})
                    if multi and not r.s:
                        stop.append(f"{t}: {r.n} rows of {r.pre} without a stretch tag (id or parent_id)")
            for (pt, pc) in sorted(fk_cols):
                if pt == t and plan.get(t):
                    bad = c.execute(text(f"SELECT count(*) FROM {sch}.\"{t}\" t JOIN fu_map m ON {join_cond(T[t])} "
                                         f"WHERE t.{pc} IS NOT NULL AND position(m.old_us || '_P' in t.{pc}) = 0")).scalar()
                    if bad:
                        stop.append(f"{t}.{pc}: {bad} rows without the old UPC in the value (copy would collide)")
            print(f"   {t:<32} {plan.get(t, 0):>10,} rows move   ({time.time() - t0:.0f}s)", flush=True)
        # DHMS references / cases
        ref = pd.read_sql(text(f"""
            SELECT m.pre, coalesce(m.s, '') AS s, m.new_upc, count(*) AS refs, count(c.id) AS cases,
                   count(*) FILTER (WHERE EXISTS (SELECT 1 FROM {sch}.udm_defect_reference x WHERE x.defect_collection = r.defect_collection
                        AND x.defect_id = replace(r.defect_id, m.old_us || '_P', m.new_us || '_P'))) AS new_id_exists
            FROM {sch}.udm_defect_reference r JOIN fu_map m ON m.pre = {k_pre('r.defect_id')}
                 AND (m.s = '*' OR m.s = substring(r.defect_id from '_P[0-9]_?C[0-9]_(S[0-9]+)(_|/|$)'))
            LEFT JOIN {sch}.dlm_defect_case c ON c.defect_reference_id = r.id
            WHERE r.is_deleted = false GROUP BY 1, 2, 3 ORDER BY 1, 2"""), c)
        c.rollback()
    R = pd.DataFrame(rows)
    save_csv(R, f"{a.out}_dlm.csv"); save_csv(ref, f"{a.out}_dhms.csv")
    print("\nDLM rows per table / survey / stretch:\n" + (R.to_string(index=False) if len(R) else "none"))
    print("\nDHMS references / cases (new_id_exists = old reference is soft-deleted instead of renamed):\n" + ref.to_string(index=False))
    print(f"\nDLM rows to move: {sum(plan.values()):,}   references: {int(ref.refs.sum()):,} "
          f"(rename {int(ref.refs.sum() - ref.new_id_exists.sum()):,}, soft-delete {int(ref.new_id_exists.sum()):,})")
    nodel = [t for t in tables if plan.get(t) and "is_deleted" not in T[t]]
    print(f"DLM mode {a.dlm}: " + ("rows copied to the new UPC, old rows kept with is_deleted = true"
                                   + (f" (no is_deleted column -> old rows deleted: {', '.join(nodel)})" if nodel else "")
                                   if a.dlm == "keep-deleted" else "rows moved to the new UPC (nothing kept under the old UPC)"))
    if a.dhms == "deactivate":
        print(f"DHMS mode deactivate: all {int(ref.refs.sum()):,} references and their cases -> is_deleted = true "
              f"(DHMS creates new ones; case status / assignment history does not carry over)")
    else:
        print(f"contractor / AE-IE of the cases: {'set from the target master' if a.reassign_contractor else 'NOT changed (--reassign-contractor)'}")
    if stop:
        print("STOP:\n  " + "\n  ".join(stop)); sys.exit(1)
    if not a.apply:
        print(f"DRY RUN - nothing changed. files {a.out}_dlm.csv, {a.out}_dhms.csv. Re-run with --apply."); return

    # ---------------- backup (full rows) to S3
    s3 = boto3.client("s3"); stamp = time.strftime("%Y%m%d_%H%M%S"); bk = f"{BACKUP}/{stamp}"
    with engine.connect() as c:
        c.execute(text("SET LOCAL statement_timeout = '3600s'"))
        make_map(c)
        for t in [t for t in tables if plan.get(t)] + ["udm_defect_reference", "dlm_defect_case"]:
            if t == "udm_defect_reference":
                sql = (f"SELECT r.* FROM {sch}.udm_defect_reference r JOIN fu_map m ON m.pre = {k_pre('r.defect_id')} "
                       f"AND (m.s = '*' OR m.s = substring(r.defect_id from '_P[0-9]_?C[0-9]_(S[0-9]+)(_|/|$)')) WHERE r.is_deleted = false")
            elif t == "dlm_defect_case":
                sql = (f"SELECT cs.* FROM {sch}.dlm_defect_case cs JOIN {sch}.udm_defect_reference r ON r.id = cs.defect_reference_id "
                       f"JOIN fu_map m ON m.pre = {k_pre('r.defect_id')} AND (m.s = '*' OR m.s = substring(r.defect_id from "
                       f"'_P[0-9]_?C[0-9]_(S[0-9]+)(_|/|$)')) WHERE r.is_deleted = false")
            else:
                sql = f"SELECT t.* FROM {sch}.\"{t}\" t JOIN fu_map m ON {join_cond(T[t])}"
            n = 0
            for i, d in enumerate(pd.read_sql(text(sql), c, chunksize=200000)):
                for x in d.columns:
                    if d[x].dtype == object and d[x].map(lambda v: isinstance(v, (dict, list))).any():
                        d[x] = d[x].map(lambda v: json.dumps(v, default=str) if isinstance(v, (dict, list)) else v)
                for x in d.columns:
                    if d[x].dtype == object:
                        d[x] = d[x].astype("string")
                buf = io.BytesIO(); d.to_parquet(buf, index=False)
                s3.put_object(Bucket=BUCKET, Key=f"{bk}/{t}/part{i:04d}.parquet", Body=buf.getvalue()); n += len(d)
            print(f"   backup {t:<32} {n:>10,}", flush=True)
        c.rollback()
    s3.put_object(Bucket=BUCKET, Key=f"{bk}/map.csv", Body=M.to_csv(index=False).encode())
    print(f"backup: s3://{BUCKET}/{bk}/", flush=True)

    # ---------------- one transaction
    order = [t for t in tables if t in referenced]                 # parents before children (simple topo sort)
    while True:
        moved = False
        for _, f in fks.iterrows():
            if f.child in order and f.parent in order and order.index(f.child) < order.index(f.parent):
                order.remove(f.parent); order.insert(order.index(f.child), f.parent); moved = True
        if not moved:
            break
    with engine.begin() as c:
        c.execute(text("SET LOCAL statement_timeout = '7200s'"))
        make_map(c)
        done = {}
        copy_tabs = order + ([t for t in tables if t not in order] if a.dlm == "keep-deleted" else [])
        for t in copy_tabs:                                        # insert copies with the new values (parents first)
            if not plan.get(t):
                continue
            cl = list(T[t])
            for u in uqs.get(t, []):
                c.execute(text(f"UPDATE {sch}.\"{t}\" t SET \"{u}\" = t.\"{u}\" || '{SUFFIX}' FROM fu_map m "
                               f"WHERE {join_cond(cl)} AND t.\"{u}\" IS NOT NULL"))
            sel = [set_expr(x, T[t][x], src=(f"regexp_replace(t.\"{x}\", '{SUFFIX}$', '')" if x in uqs.get(t, []) else None))
                   for x in cl]
            n = c.execute(text(f"INSERT INTO {sch}.\"{t}\" ({', '.join(chr(34) + x + chr(34) for x in cl)}) "
                               f"SELECT {', '.join(sel)} FROM {sch}.\"{t}\" t "
                               f"JOIN fu_map m ON {join_cond(cl)}")).rowcount
            print(f"   copied   {t:<32} {n:>10,}", flush=True); done[t] = n
        for t in tables:                                           # move mode: the others are updated in place
            if not plan.get(t) or t in copy_tabs:
                continue
            cl = list(T[t]); sets = [x for x in cl if x in ID_COLS + UPC_COLS]
            n = c.execute(text(f"UPDATE {sch}.\"{t}\" t SET {', '.join(chr(34) + x + chr(34) + ' = ' + set_expr(x, T[t][x]) for x in sets)} "
                               f"FROM fu_map m WHERE {join_cond(cl)}")).rowcount
            print(f"   updated  {t:<32} {n:>10,}", flush=True); done[t] = n
        for t in reversed(copy_tabs):                              # old rows: deleted, or kept with is_deleted
            if not plan.get(t):
                continue
            if a.dlm == "keep-deleted" and "is_deleted" in T[t]:
                sets_ = ("is_deleted = true" + (", deleted_at = now()" if "deleted_at" in T[t] else "")
                         + (", updated_at = now()" if "updated_at" in T[t] else ""))
                n = c.execute(text(f"UPDATE {sch}.\"{t}\" t SET {sets_} FROM fu_map m WHERE {join_cond(list(T[t]))}")).rowcount
                print(f"   old rows is_deleted {t:<24} {n:>10,}", flush=True)
            else:
                n = c.execute(text(f"DELETE FROM {sch}.\"{t}\" t USING fu_map m WHERE {join_cond(list(T[t]))}")).rowcount
                print(f"   deleted  {t:<32} {n:>10,}", flush=True)
            if n != plan[t]:
                raise SystemExit(f"STOP: {t} deleted {n} != {plan[t]} -> ROLLBACK")
        for t, n in done.items():
            if n != plan[t]:
                raise SystemExit(f"STOP: {t} changed {n} != dry run {plan[t]} -> ROLLBACK")
        # DHMS: cases first (they are found through the old defect_id), then references
        rk = (f"r.defect_id LIKE ANY({LIKES_SQL}) AND m.pre = {k_pre('r.defect_id')} AND (m.s = '*' OR m.s = substring(r.defect_id from '_P[0-9]_?C[0-9]_(S[0-9]+)(_|/|$)')) "
              f"AND r.is_deleted = false")
        newid = "replace(r.defect_id, m.old_us || '_P', m.new_us || '_P')"
        exists = (f"EXISTS (SELECT 1 FROM {sch}.udm_defect_reference x WHERE x.defect_collection = r.defect_collection "
                  f"AND x.defect_id = {newid})")
        if a.dhms == "deactivate":                                 # every old reference / case is deactivated
            exists = "TRUE"
        n_sd = c.execute(text(f"UPDATE {sch}.dlm_defect_case cs SET is_deleted = true, deleted_at = now() FROM {sch}.udm_defect_reference r, "
                              f"fu_map m WHERE cs.defect_reference_id = r.id AND {rk} AND {exists}")).rowcount
        sets = ["upc = m.new_upc"] + [f"{x} = coalesce(m.new_{x}::uuid, cs.{x})" for x in SCOPE]
        if a.reassign_contractor:
            sets += ["contractor_id = m.new_contractor_id::uuid", "ae_ie_id = m.new_ae_ie_id::uuid"]
        n_cs = c.execute(text(f"UPDATE {sch}.dlm_defect_case cs SET {', '.join(sets)} FROM {sch}.udm_defect_reference r, fu_map m "
                              f"WHERE cs.defect_reference_id = r.id AND {rk} AND NOT {exists}")).rowcount
        n_rd = c.execute(text(f"UPDATE {sch}.udm_defect_reference r SET is_deleted = true, deleted_at = now() FROM fu_map m "
                              f"WHERE {rk} AND {exists}")).rowcount
        n_rr = c.execute(text(f"UPDATE {sch}.udm_defect_reference r SET defect_id = {newid}, upc = m.new_upc, "
                              f"ro_id = coalesce(m.new_region_id::uuid, r.ro_id), piu_id = coalesce(m.new_piu_id::uuid, r.piu_id) "
                              f"FROM fu_map m WHERE {rk}")).rowcount
        print(f"   DHMS: cases updated {n_cs:,}, cases soft-deleted {n_sd:,}, references renamed {n_rr:,}, soft-deleted {n_rd:,}")
        want_r, want_sd = int(ref.refs.sum() - ref.new_id_exists.sum()), int(ref.new_id_exists.sum())
        if a.dhms == "deactivate":
            want_r, want_sd = 0, int(ref.refs.sum())
        if (n_rr, n_rd) != (want_r, want_sd):
            raise SystemExit(f"STOP: references renamed/soft-deleted {n_rr}/{n_rd} != dry run {want_r}/{want_sd} -> ROLLBACK")
    print(f"DONE: committed. Backup s3://{BUCKET}/{bk}/   Next: S3 silver for these surveys, then re-run gold.")


def backup_sql(c, sql, s3, key_prefix):
    """stream a query to S3 parquet parts (no local disk). Returns rows."""
    n = 0
    for i, d in enumerate(pd.read_sql(text(sql), c, chunksize=200000)):
        for x in d.columns:
            if d[x].dtype == object:
                if d[x].map(lambda v: isinstance(v, (dict, list))).any():
                    d[x] = d[x].map(lambda v: json.dumps(v, default=str) if isinstance(v, (dict, list)) else v)
                d[x] = d[x].astype("string")
        buf = io.BytesIO(); d.to_parquet(buf, index=False)
        s3.put_object(Bucket=BUCKET, Key=f"{key_prefix}/part{i:04d}.parquet", Body=buf.getvalue()); n += len(d)
    return n


def fast_apply(a, engine, sch, T, tables, fks, referenced, fk_cols, uqs, M, olds, news, make_map):
    """One transaction. Each table is scanned ONCE (cheap LIKE pre-filter, regex only on the survey rows) into a temp
    id list; checks, backup, copy / update / mark / delete then go through that list by primary key."""
    s3 = boto3.client("s3"); stamp = time.strftime("%Y%m%d_%H%M%S"); bk = f"{BACKUP}/{stamp}"
    s3.put_object(Bucket=BUCKET, Key=f"{bk}/map.csv", Body=M.to_csv(index=False).encode())
    likes_all = "ARRAY[" + ", ".join(sorted({"'" + p.rsplit("_P", 1)[0].replace("_", "\\_") + "\\_P%'" for p in olds + news})) + "]"
    multi = set(M[M.s != "*"].pre) - set(M[M.s == "*"].pre)
    t_start = time.time()
    with engine.begin() as c:
        c.execute(text("SET LOCAL statement_timeout = '7200s'"))
        make_map(c)
        plan, stop = {}, []
        for i, t in enumerate(tables):                             # ---- the one scan per table
            t0 = time.time(); cl = T[t]
            c.execute(text(f"CREATE TEMP TABLE fx_{i} ON COMMIT DROP AS SELECT t.id::text AS rid, {k_pre('t.id')} AS pre, "
                           f"{k_s(cl)} AS s FROM {sch}.\"{t}\" t WHERE t.id::text LIKE ANY({likes_all})"
                           + (" AND NOT coalesce(t.is_deleted, false)" if "is_deleted" in cl else "")))   # re-run safe
            c.execute(text(f"CREATE TEMP TABLE fi_{i} ON COMMIT DROP AS SELECT x.rid, m.* FROM fx_{i} x JOIN fu_map m "
                           f"ON m.pre = x.pre AND (m.s = '*' OR m.s = x.s)"))
            c.execute(text(f"CREATE INDEX ON fi_{i} (rid)")); c.execute(text(f"ANALYZE fi_{i}"))
            n = c.execute(text(f"SELECT count(*) FROM fi_{i}")).scalar(); plan[t] = n
            tgt = c.execute(text(f"SELECT count(*) FROM fx_{i} WHERE pre = ANY(CAST(:n AS text[]))"), {"n": news}).scalar()
            if tgt:
                stop.append(f"{t}: {tgt} rows already under a target UPC/phase/cycle")
            nos = c.execute(text(f"SELECT count(*) FROM fx_{i} WHERE pre = ANY(CAST(:m AS text[])) AND s IS NULL"),
                            {"m": sorted(multi)}).scalar() if multi else 0
            if nos:
                stop.append(f"{t}: {nos} rows of a multi-stretch survey without a stretch tag")
            print(f"   scan {t:<32} {n:>10,} rows move   ({time.time() - t0:.0f}s)", flush=True)
        # index joins from here on: the big tables are only touched by primary key
        c.execute(text("SET LOCAL enable_seqscan = off")); c.execute(text("SET LOCAL enable_hashjoin = off"))
        c.execute(text("SET LOCAL enable_mergejoin = off"))
        idx = {t: i for i, t in enumerate(tables)}
        for (pt, pc) in sorted(fk_cols):
            if plan.get(pt):
                bad = c.execute(text(f"SELECT count(*) FROM fi_{idx[pt]} m JOIN {sch}.\"{pt}\" t ON t.id::text = m.rid "
                                     f"WHERE t.{pc} IS NOT NULL AND position(m.old_us || '_P' in t.{pc}) = 0")).scalar()
                if bad:
                    stop.append(f"{pt}.{pc}: {bad} rows without the old UPC in the value (copy would collide)")
        # DHMS references of the moved rows (trigram index on defect_id)
        c.execute(text("SET LOCAL enable_seqscan = on"))
        rk = (f"r.defect_id LIKE ANY({LIKES_SQL}) AND m.pre = {k_pre('r.defect_id')} AND (m.s = '*' OR m.s = "
              f"substring(r.defect_id from '_P[0-9]_?C[0-9]_(S[0-9]+)(_|/|$)')) AND r.is_deleted = false")
        newid = "replace(r.defect_id, m.old_us || '_P', m.new_us || '_P')"
        c.execute(text(f"CREATE TEMP TABLE fr ON COMMIT DROP AS SELECT r.id AS ref_id, r.defect_collection, r.defect_id, m.*, "
                       f"EXISTS (SELECT 1 FROM {sch}.udm_defect_reference x WHERE x.defect_collection = r.defect_collection "
                       f"AND x.defect_id = {newid}) AS new_exists FROM {sch}.udm_defect_reference r JOIN fu_map m ON {rk}"))
        c.execute(text("CREATE INDEX ON fr (ref_id)")); c.execute(text("ANALYZE fr"))
        c.execute(text("SET LOCAL enable_seqscan = off"))
        nref, nex = c.execute(text("SELECT count(*), count(*) FILTER (WHERE new_exists) FROM fr")).one()
        print(f"   DHMS references of the moved rows: {nref:,} (new id already exists: {nex:,})", flush=True)
        print(f"   DLM rows to move: {sum(plan.values()):,}   mode dlm={a.dlm} dhms={a.dhms}", flush=True)
        if stop:
            raise SystemExit("STOP (rolled back, nothing changed):\n  " + "\n  ".join(stop))
        # ---- backup (inside the transaction, by primary key)
        for t in tables:
            if plan.get(t):
                n = backup_sql(c, f"SELECT t.* FROM fi_{idx[t]} m JOIN {sch}.\"{t}\" t ON t.id::text = m.rid", s3, f"{bk}/{t}")
                print(f"   backup {t:<32} {n:>10,}", flush=True)
        n = backup_sql(c, f"SELECT r.* FROM fr JOIN {sch}.udm_defect_reference r ON r.id = fr.ref_id", s3, f"{bk}/udm_defect_reference")
        n2 = backup_sql(c, f"SELECT cs.* FROM fr JOIN {sch}.dlm_defect_case cs ON cs.defect_reference_id = fr.ref_id", s3, f"{bk}/dlm_defect_case")
        print(f"   backup udm_defect_reference {n:,}, dlm_defect_case {n2:,}   -> s3://{BUCKET}/{bk}/", flush=True)
        # ---- DLM
        order = [t for t in tables if t in referenced]
        while True:
            moved = False
            for _, f in fks.iterrows():
                if f.child in order and f.parent in order and order.index(f.child) < order.index(f.parent):
                    order.remove(f.parent); order.insert(order.index(f.child), f.parent); moved = True
            if not moved:
                break
        copy_tabs = order + ([t for t in tables if t not in order] if a.dlm == "keep-deleted" else [])
        for t in copy_tabs:
            if not plan.get(t):
                continue
            i, cl = idx[t], list(T[t])
            for u in uqs.get(t, []):
                c.execute(text(f"UPDATE {sch}.\"{t}\" t SET \"{u}\" = t.\"{u}\" || '{SUFFIX}' FROM fi_{i} m "
                               f"WHERE t.id::text = m.rid AND t.\"{u}\" IS NOT NULL"))
            sel = [set_expr(x, T[t][x], src=(f"regexp_replace(t.\"{x}\", '{SUFFIX}$', '')" if x in uqs.get(t, []) else None)) for x in cl]
            n = c.execute(text(f"INSERT INTO {sch}.\"{t}\" ({', '.join(chr(34) + x + chr(34) for x in cl)}) "
                               f"SELECT {', '.join(sel)} FROM fi_{i} m JOIN {sch}.\"{t}\" t ON t.id::text = m.rid")).rowcount
            print(f"   copied   {t:<32} {n:>10,}", flush=True)
            if n != plan[t]:
                raise SystemExit(f"STOP: {t} copied {n} != {plan[t]} -> ROLLBACK")
        for t in tables:                                           # move mode: update in place
            if not plan.get(t) or t in copy_tabs:
                continue
            cl = list(T[t]); sets = [x for x in cl if x in ID_COLS + UPC_COLS]
            n = c.execute(text(f"UPDATE {sch}.\"{t}\" t SET {', '.join(chr(34) + x + chr(34) + ' = ' + set_expr(x, T[t][x]) for x in sets)} "
                               f"FROM fi_{idx[t]} m WHERE t.id::text = m.rid")).rowcount
            print(f"   updated  {t:<32} {n:>10,}", flush=True)
            if n != plan[t]:
                raise SystemExit(f"STOP: {t} updated {n} != {plan[t]} -> ROLLBACK")
        for t in reversed(copy_tabs):                              # old rows: kept with is_deleted, or deleted
            if not plan.get(t):
                continue
            i = idx[t]
            if a.dlm == "keep-deleted" and "is_deleted" in T[t]:
                sets_ = ("is_deleted = true" + (", deleted_at = now()" if "deleted_at" in T[t] else "")
                         + (", updated_at = now()" if "updated_at" in T[t] else ""))
                n = c.execute(text(f"UPDATE {sch}.\"{t}\" t SET {sets_} FROM fi_{i} m WHERE t.id::text = m.rid")).rowcount
                what = "old rows is_deleted"
            else:
                n = c.execute(text(f"DELETE FROM {sch}.\"{t}\" t USING fi_{i} m WHERE t.id::text = m.rid")).rowcount
                what = "deleted old rows"
            print(f"   {what:<19} {t:<28} {n:>10,}", flush=True)
            if n != plan[t]:
                raise SystemExit(f"STOP: {t} {what} {n} != {plan[t]} -> ROLLBACK")
        # ---- DHMS (by primary key through fr)
        if a.dhms == "deactivate":
            n_sd = c.execute(text(f"UPDATE {sch}.dlm_defect_case cs SET is_deleted = true, deleted_at = now() FROM fr "
                                  f"WHERE cs.defect_reference_id = fr.ref_id")).rowcount
            n_rd = c.execute(text(f"UPDATE {sch}.udm_defect_reference r SET is_deleted = true, deleted_at = now() FROM fr "
                                  f"WHERE r.id = fr.ref_id")).rowcount
            n_cs = n_rr = 0
            want = (0, nref)
        else:
            n_sd = c.execute(text(f"UPDATE {sch}.dlm_defect_case cs SET is_deleted = true, deleted_at = now() FROM fr "
                                  f"WHERE cs.defect_reference_id = fr.ref_id AND fr.new_exists")).rowcount
            sets = ["upc = fr.new_upc"] + [f"{x} = coalesce(fr.new_{x}::uuid, cs.{x})" for x in SCOPE]
            if a.reassign_contractor:
                sets += ["contractor_id = fr.new_contractor_id::uuid", "ae_ie_id = fr.new_ae_ie_id::uuid"]
            n_cs = c.execute(text(f"UPDATE {sch}.dlm_defect_case cs SET {', '.join(sets)} FROM fr "
                                  f"WHERE cs.defect_reference_id = fr.ref_id AND NOT fr.new_exists")).rowcount
            n_rd = c.execute(text(f"UPDATE {sch}.udm_defect_reference r SET is_deleted = true, deleted_at = now() FROM fr "
                                  f"WHERE r.id = fr.ref_id AND fr.new_exists")).rowcount
            n_rr = c.execute(text(f"UPDATE {sch}.udm_defect_reference r SET defect_id = replace(fr.defect_id, fr.old_us || '_P', "
                                  f"fr.new_us || '_P'), upc = fr.new_upc, ro_id = coalesce(fr.new_region_id::uuid, r.ro_id), "
                                  f"piu_id = coalesce(fr.new_piu_id::uuid, r.piu_id) FROM fr WHERE r.id = fr.ref_id AND NOT fr.new_exists")).rowcount
            want = (nref - nex, nex)
        print(f"   DHMS: cases updated {n_cs:,}, cases soft-deleted {n_sd:,}, references renamed {n_rr:,}, soft-deleted {n_rd:,}", flush=True)
        if (n_rr, n_rd) != want:
            raise SystemExit(f"STOP: references renamed/soft-deleted {n_rr}/{n_rd} != {want} -> ROLLBACK")
    print(f"DONE: committed in {time.time() - t_start:.0f}s. Backup s3://{BUCKET}/{bk}/   Next: re-run gold for these surveys.")


if __name__ == "__main__":
    main()
