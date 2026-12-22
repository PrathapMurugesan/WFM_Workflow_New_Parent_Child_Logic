"""Latest surveys (Status_List Is_Latest = Yes): deactivate cracking, keep only real potholes - in prod.

For every survey given (--only "UPC P2C1", repeatable, or --list csv with upc, phase, cycle):
  master_cracking_as_per_ca + master_cracking_child_10m : every active row of the survey -> is_deleted = true
  master_pothole : every active row -> is_deleted = true, then the rows with
                   area_sqm > --min-area (0.1 m2) AND nsv.max_depth_mm > --min-depth (100 mm)
                   are inserted again as new rows: same values, new id (number + 100000:
                   ..._master_pothole_000005 -> ..._master_pothole_100005), parent_id = new id.
                   The old rows keep their ids (DHMS references stay pointing at deactivated rows);
                   DHMS creates references for the new ids itself.
  DHMS: udm_defect_reference (defect_id = id of every deactivated row) + its dlm_defect_case -> is_deleted.
Rows of a survey = id starting with <UPC>_P<p>[_]C<c> (any stretch), as tools/disable_surveys.py.

Dry run (default, read only): per survey cracking rows, potholes (total / pass / fail, blank area or depth), refs, cases.
--apply: one transaction, backup to s3://<bucket>/DHMS/NSV/Backup/refresh_latest/<stamp>/ (ids + full pothole rows),
         every count checked, else ROLLBACK. Stops if the survey's potholes were already refreshed (number >= 100000).

  python tools/refresh_latest_surveys.py --only "N/08063/01003/GJ P2C1" --only "N/02008/08002/MP P2C1"
  python tools/refresh_latest_surveys.py --only ... --apply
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
BACKUP = "DHMS/NSV/Backup/refresh_latest"
OUT = f"s3://{BUCKET}/DHMS/NSV/push_reports/refresh_latest"
CRACK = ["master_cracking_as_per_ca", "master_cracking_child_10m"]
POT = "master_pothole"
OFFSET = 100000
PRE = "regexp_replace(substring({c}::text from '^(.+?_P[0-9]_?C[0-9])(_|$)'), '_P([0-9])_?C([0-9])$', '_P\\1C\\2')"
NUM = "CASE WHEN ({x}) ~ '^-?[0-9]+(\\.[0-9]+)?([eE][-+]?[0-9]+)?$' THEN ({x})::float END"


def us(u):
    return re.sub(r"[-/\s]+", "_", str(u).strip()).upper()


def put(s3, k, body):
    s3.put_object(Bucket=BUCKET, Key=k, Body=body)


def to_parquet_s3(s3, d, k):
    for x in d.columns:
        if d[x].dtype == object:
            if d[x].map(lambda v: isinstance(v, (dict, list))).any():
                d[x] = d[x].map(lambda v: json.dumps(v, default=str) if isinstance(v, (dict, list)) else v)
            d[x] = d[x].astype("string")
    buf = io.BytesIO(); d.to_parquet(buf, index=False)
    put(s3, k, buf.getvalue())


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", action="append", default=[], help='"UPC P<p>C<c>"')
    ap.add_argument("--list", help="csv with upc, phase, cycle")
    ap.add_argument("--min-area", type=float, default=0.1)
    ap.add_argument("--min-depth", type=float, default=100.0)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--db-name", default="dhms_production")
    a = ap.parse_args()
    pd.set_option("display.width", 250); pd.set_option("display.max_columns", 30); pd.set_option("display.max_rows", 500)

    rows = [{"upc": x.split()[0], "pc": x.split()[1].upper()} for x in a.only]
    if a.list:
        L = pd.read_csv(a.list, dtype=str).fillna("")
        rows += [{"upc": r.upc, "pc": f"P{r.phase}C{r.cycle}"} for r in L.itertuples()]
    if not rows:
        sys.exit("give --only or --list")
    S = pd.DataFrame(rows).drop_duplicates()
    S["pre"] = S.apply(lambda r: f"{us(r.upc)}_{r.pc}", axis=1)
    pres = sorted(S.pre)
    likes = "ARRAY[" + ", ".join(sorted({"'" + us(u).replace("_", "\\_") + "\\_P%'" for u in S.upc})) + "]"

    dbs = config.load_db_settings(); sch = dbs.schema
    print(f"DB {dbs.name} schema {sch} | surveys {len(S)} | pothole kept if area_sqm > {a.min_area} AND max_depth_mm > {a.min_depth}")
    if dbs.name != a.db_name:
        sys.exit(f"STOP: .env points to {dbs.name}, expected {a.db_name}")
    engine = config.get_engine(dbs)
    s3 = boto3.client("s3"); stamp = time.strftime("%Y%m%d_%H%M%S"); bk = f"{BACKUP}/{stamp}"
    t_start = time.time()
    with engine.begin() as c:
        c.execute(text("SET LOCAL statement_timeout = '7200s'"))
        cols = pd.read_sql(text("SELECT table_name, column_name, data_type FROM information_schema.columns "
                                "WHERE table_schema = :s AND table_name = ANY(:t) ORDER BY ordinal_position"),
                           c, params={"s": sch, "t": CRACK + [POT]})
        T = {t: dict(zip(g.column_name, g.data_type)) for t, g in cols.groupby("table_name", sort=False)}
        for t in CRACK + [POT]:
            if t not in T or "is_deleted" not in T[t]:
                sys.exit(f"STOP: {t} missing or has no is_deleted column")
        for k in ("area_sqm", "nsv", "parent_id"):
            if k not in T[POT]:
                sys.exit(f"STOP: {POT} has no column {k}")
        ids = {}
        for i, t in enumerate(CRACK + [POT]):                    # one scan per table, active rows of the surveys
            t0 = time.time()
            c.execute(text(f"CREATE TEMP TABLE rx_{i} ON COMMIT DROP AS SELECT t.id::text AS rid, {PRE.format(c='t.id')} AS pre "
                           f"FROM {sch}.\"{t}\" t WHERE t.id::text LIKE ANY({likes}) AND NOT coalesce(t.is_deleted, false)"))
            c.execute(text(f"DELETE FROM rx_{i} WHERE NOT (pre = ANY(CAST(:p AS text[])))"), {"p": pres})
            c.execute(text(f"CREATE INDEX ON rx_{i} (rid)")); c.execute(text(f"ANALYZE rx_{i}"))
            n = c.execute(text(f"SELECT count(*) FROM rx_{i}")).scalar()
            ids[t] = i
            print(f"   scan {t:<28} {n:>9,} active rows ({time.time() - t0:.0f}s)", flush=True)
        c.execute(text("SET LOCAL enable_seqscan = off")); c.execute(text("SET LOCAL enable_hashjoin = off"))
        c.execute(text("SET LOCAL enable_mergejoin = off"))
        pi = ids[POT]
        area = NUM.format(x="t.area_sqm::text")
        depth = NUM.format(x="(t.nsv::jsonb ->> 'max_depth_mm')")
        c.execute(text(f"CREATE TEMP TABLE pf ON COMMIT DROP AS SELECT x.rid, x.pre, {area} AS area, {depth} AS depth, "
                       f"substring(x.rid from '_master_pothole_([0-9]+)$') AS num FROM rx_{pi} x JOIN {sch}.{POT} t ON t.id::text = x.rid"))
        c.execute(text("ALTER TABLE pf ADD COLUMN keep boolean"))
        c.execute(text("UPDATE pf SET keep = coalesce(area > :a AND depth > :d, false)"), {"a": a.min_area, "d": a.min_depth})
        P = pd.read_sql(text("SELECT pre, count(*) AS potholes, count(*) FILTER (WHERE keep) AS pot_keep, "
                             "count(*) FILTER (WHERE area IS NULL) AS no_area, count(*) FILTER (WHERE depth IS NULL) AS no_depth, "
                             "count(*) FILTER (WHERE area > :a) AS area_ok, count(*) FILTER (WHERE depth > :d) AS depth_ok, "
                             "count(*) FILTER (WHERE num IS NULL) AS bad_id, count(*) FILTER (WHERE num::int >= :o) AS refreshed, "
                             "round(max(depth)::numeric, 1) AS depth_max, round(max(area)::numeric, 3) AS area_max "
                             "FROM pf GROUP BY 1"), c, params={"a": a.min_area, "d": a.min_depth, "o": OFFSET})
        C = []
        for t in CRACK:
            d = pd.read_sql(text(f"SELECT pre, count(*) AS n FROM rx_{ids[t]} GROUP BY 1"), c)
            C.append(d.set_index("pre").n.rename(t))
        # DHMS references of every row that gets deactivated (collection + id)
        # matched on defect_id only: DHMS uses its own collection names (pothole_child_ca, cracking_child_ca ...),
        # the DLM ids are unique across tables (they carry the table name)
        c.execute(text("CREATE TEMP TABLE dr (ref_id uuid, pre text, coll text) ON COMMIT DROP"))
        for t in CRACK + [POT]:
            c.execute(text(f"INSERT INTO dr SELECT r.id, x.pre, r.defect_collection FROM rx_{ids[t]} x "
                           f"JOIN {sch}.udm_defect_reference r ON r.defect_id = x.rid WHERE NOT r.is_deleted"))
        print("   DHMS refs by collection: " + ", ".join(f"{r.coll} {r.n:,}" for r in pd.read_sql(
            text("SELECT coll, count(*) AS n FROM dr GROUP BY 1 ORDER BY 1"), c).itertuples()), flush=True)
        c.execute(text("CREATE INDEX ON dr (ref_id)")); c.execute(text("ANALYZE dr"))
        R = pd.read_sql(text(f"SELECT dr.pre, count(*) AS refs, count(cs.id) FILTER (WHERE NOT cs.is_deleted) AS cases "
                             f"FROM dr LEFT JOIN {sch}.dlm_defect_case cs ON cs.defect_reference_id = dr.ref_id GROUP BY 1"), c)
        out = S[["upc", "pc", "pre"]].set_index("pre").join(C).join(P.set_index("pre")).join(R.set_index("pre")).fillna(0)
        num_cols = [x for x in out.columns if x not in ("upc", "pc", "depth_max", "area_max")]
        out[num_cols] = out[num_cols].astype(int)
        print("\n" + out.reset_index(drop=True).to_string(index=False))
        put(s3, f"{OUT[len('s3://' + BUCKET) + 1:]}/refresh_check_{stamp}.csv", out.to_csv().encode())
        print(f"\nfile: {OUT}/refresh_check_{stamp}.csv")
        bad = out[(out.bad_id > 0) | (out.refreshed > 0)]
        if len(bad):
            sys.exit(f"STOP: pothole ids not in ..._master_pothole_NNNNNN form, or already refreshed: {', '.join(bad.index)}")
        if not a.apply:
            raise SystemExit("DRY RUN - nothing changed (rolled back). Re-run with --apply.")

        # ── apply ──
        uq = pd.read_sql(text("SELECT i.indexrelid::regclass::text AS idx, array_agg(a.attname::text ORDER BY a.attnum) AS cols "
                              "FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey) "
                              "WHERE i.indrelid = (:s || '.' || :t)::regclass AND i.indisunique AND NOT i.indisprimary GROUP BY 1"),
                         c, params={"s": sch, "t": POT})
        other_uq = [cl for cl in uq.cols if cl not in (["id"], ["parent_id"])]
        if any(len(cl) > 1 for cl in other_uq):
            sys.exit(f"STOP: multi-column unique index on {POT}: {other_uq} - not handled, nothing changed")
        sfx_cols = [cl[0] for cl in other_uq]                    # e.g. defect_id unique: old rows get '~refold'
        for t in CRACK:
            d = pd.read_sql(text(f"SELECT rid AS id FROM rx_{ids[t]}"), c)
            to_parquet_s3(s3, d, f"{bk}/{t}_ids.parquet")
        d = pd.read_sql(text(f"SELECT t.* FROM pf JOIN {sch}.{POT} t ON t.id::text = pf.rid"), c)
        to_parquet_s3(s3, d, f"{bk}/{POT}_rows.parquet")
        d = pd.read_sql(text("SELECT ref_id::text AS ref_id FROM dr"), c)
        to_parquet_s3(s3, d, f"{bk}/udm_defect_reference_ids.parquet")
        new_id = (f"regexp_replace(t.id::text, '_master_pothole_[0-9]+$', '') || '_master_pothole_' || "
                  f"lpad((pf.num::int + {OFFSET})::text, 6, '0')")
        clash = c.execute(text(f"SELECT count(*) FROM pf JOIN {sch}.{POT} t ON t.id::text = pf.rid JOIN {sch}.{POT} o "
                               f"ON o.id::text = {new_id} WHERE pf.keep")).scalar()
        if clash:
            sys.exit(f"STOP: {clash} new pothole ids already exist -> ROLLBACK, nothing changed")
        for t in CRACK + [POT]:
            cl = T[t]; i = ids[t]
            want = c.execute(text(f"SELECT count(*) FROM rx_{i}")).scalar()
            sets = "is_deleted = true" + (", deleted_at = now()" if "deleted_at" in cl else "")
            if t == POT:
                sets += "".join(f", \"{k}\" = \"{k}\" || '~refold'" for k in sfx_cols)
            n = c.execute(text(f"UPDATE {sch}.\"{t}\" t SET {sets} FROM rx_{i} x WHERE t.id::text = x.rid")).rowcount
            print(f"   is_deleted {t:<28} {n:>9,}", flush=True)
            if n != want:
                raise SystemExit(f"STOP: {t} {n} != {want} -> ROLLBACK, nothing changed")
        names = list(T[POT])
        val = {k: f't."{k}"' for k in names}
        val["id"] = new_id
        val["parent_id"] = new_id
        val["is_deleted"] = "false"
        for k in sfx_cols:
            val[k] = f"regexp_replace(t.\"{k}\", '~refold$', '')"
        for k in ("deleted_at",):
            if k in val:
                val[k] = "NULL"
        for k in ("created_at", "updated_at"):
            if k in val:
                val[k] = "now()"
        want_k = int(out.pot_keep.sum())
        n = c.execute(text(f"INSERT INTO {sch}.{POT} ({', '.join(chr(34) + k + chr(34) for k in names)}) "
                           f"SELECT {', '.join(val[k] for k in names)} FROM pf JOIN {sch}.{POT} t ON t.id::text = pf.rid "
                           f"WHERE pf.keep")).rowcount
        print(f"   inserted   {POT:<28} {n:>9,} (area > {a.min_area}, depth > {a.min_depth})", flush=True)
        if n != want_k:
            raise SystemExit(f"STOP: inserted {n} != {want_k} -> ROLLBACK, nothing changed")
        want_r = int(out.refs.sum())
        n_c = c.execute(text(f"UPDATE {sch}.dlm_defect_case cs SET is_deleted = true, deleted_at = now() FROM dr "
                             f"WHERE cs.defect_reference_id = dr.ref_id AND NOT cs.is_deleted")).rowcount
        n_r = c.execute(text(f"UPDATE {sch}.udm_defect_reference r SET is_deleted = true, deleted_at = now() FROM dr "
                             f"WHERE r.id = dr.ref_id")).rowcount
        print(f"   DHMS: references deactivated {n_r:,}, cases deactivated {n_c:,}", flush=True)
        if n_r != want_r:
            raise SystemExit(f"STOP: references {n_r} != {want_r} -> ROLLBACK, nothing changed")
        put(s3, f"{bk}/surveys.csv", out.to_csv().encode())
    print(f"DONE: committed in {time.time() - t_start:.0f}s. Backup: s3://{BUCKET}/{bk}/")


if __name__ == "__main__":
    main()
