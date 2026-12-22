"""ALL pushed NSV surveys in prod: cracking -> is_deleted, potholes -> only area_sqm > 0.1 AND max_depth_mm > 100 stay.
(The 4-survey version is tools/refresh_latest_surveys.py; this one walks whole tables, no per-survey scan.)

NSV rows = id ~ '^[NM]_.*_P[0-9]_?C[0-9]_' (the pushed survey ids; DAMS / other sources are not touched).

--part cracking : master_cracking_as_per_ca + master_cracking_child_10m, every active NSV row -> is_deleted.
                  Walks the primary key in ranges (--workers ranges per table), UPDATE by id range of --batch rows,
                  commit per batch: resumable, rows already is_deleted are skipped. deleted_at = run stamp.
--part potholes : one transaction: every active NSV pothole with number < 100000 -> is_deleted; the ones with
                  area_sqm > --min-area AND nsv.max_depth_mm > --min-depth are inserted again (id number + 100000,
                  parent_id = new id). Rows >= 100000 are earlier re-inserted ones and are left alone.
--part refs     : DHMS udm_defect_reference of a cracking / pothole row that is now is_deleted (matched on
                  defect_id) + its dlm_defect_case -> is_deleted, in batches.
Default --part all = cracking, potholes, refs. Dry run (default) = counts only.

  python tools/refresh_all_cracking_potholes.py                                  # dry run (full count scans)
  python tools/refresh_all_cracking_potholes.py --apply --part potholes
  python tools/refresh_all_cracking_potholes.py --apply --part cracking --workers 3 --batch 20000
  python tools/refresh_all_cracking_potholes.py --apply --part refs
"""

import argparse
import io
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import boto3
import pandas as pd
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "push_silver"))
from dhms_push import config  # noqa: E402

BUCKET = "dhms-new-stgae"
BACKUP = "DHMS/NSV/Backup/refresh_all"
CRACK = ["master_cracking_as_per_ca", "master_cracking_child_10m"]
POT = "master_pothole"
NSV = "^[NM]_.*_P[0-9]_?C[0-9]_"
OFFSET = 100000
NUM = "CASE WHEN ({x}) ~ '^-?[0-9]+(\\.[0-9]+)?([eE][-+]?[0-9]+)?$' THEN ({x})::float END"
LOCK = threading.Lock()


def log(m):
    with LOCK:
        print(f"{time.strftime('%H:%M:%S')} {m}", flush=True)


def bounds(engine, sch, t, k):
    """k-1 primary-key split points from a small sample -> k ranges (lo, hi]."""
    if k <= 1:
        return [(None, None)]
    with engine.connect() as c:
        ids = c.execute(text(f"SELECT id::text FROM {sch}.\"{t}\" TABLESAMPLE SYSTEM (0.2) ORDER BY 1")).scalars().all()
    if len(ids) < k:
        return [(None, None)]
    cut = [ids[len(ids) * i // k] for i in range(1, k)]
    return list(zip([None] + cut, cut + [None]))


def crack_range(engine, sch, t, lo, hi, batch, stamp, has_del, stop_at):
    done, last, t0 = 0, lo, time.time()
    sets = "is_deleted = true" + (", deleted_at = CAST(:st AS timestamptz)" if has_del else "")
    with engine.connect() as c:
        c.execute(text("SET statement_timeout = '3600s'")); c.execute(text("SET lock_timeout = '30s'"))
        while True:
            q = (f"SELECT id::text FROM {sch}.\"{t}\" WHERE (CAST(:l AS text) IS NULL OR id::text > :l) "
                 f"AND (CAST(:h AS text) IS NULL OR id::text <= :h) ORDER BY id OFFSET :o LIMIT 1")
            end = c.execute(text(q), {"l": last, "h": hi, "o": batch - 1}).scalar()
            upto = end if end is not None else hi
            cond = ("(CAST(:l AS text) IS NULL OR id::text > :l) AND " +
                    ("id::text <= :e" if end is not None else "(CAST(:h AS text) IS NULL OR id::text <= :h)"))
            n = c.execute(text(f"UPDATE {sch}.\"{t}\" SET {sets} WHERE {cond} AND NOT coalesce(is_deleted, false) "
                               f"AND id::text ~ '{NSV}'"), {"l": last, "h": hi, "e": end, "st": stamp}).rowcount
            c.commit()
            done += n
            log(f"   {t:<27} [{(lo or '')[:28]:<28}..] +{n:>7,} = {done:>11,} ({int(done / max(time.time() - t0, 1)):,}/s)")
            if end is None or (stop_at and done >= stop_at):
                break
            last = upto
    return t, done


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--part", choices=["all", "cracking", "potholes", "refs"], default="all")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--workers", type=int, default=3, help="parallel key ranges per cracking table")
    ap.add_argument("--batch", type=int, default=20000)
    ap.add_argument("--max-rows", type=int, default=0, help="stop each cracking range after about this many rows (a wave)")
    ap.add_argument("--min-area", type=float, default=0.1)
    ap.add_argument("--min-depth", type=float, default=100.0)
    ap.add_argument("--db-name", default="dhms_production")
    a = ap.parse_args()
    pd.set_option("display.width", 250); pd.set_option("display.max_columns", 30)
    dbs = config.load_db_settings(); sch = dbs.schema
    if dbs.name != a.db_name:
        sys.exit(f"STOP: .env points to {dbs.name}, expected {a.db_name}")
    engine = config.get_engine(dbs)
    stamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    tag = time.strftime("%Y%m%d_%H%M%S")
    parts = ["cracking", "potholes", "refs"] if a.part == "all" else [a.part]
    with engine.connect() as c:
        cols = pd.read_sql(text("SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = :s "
                                "AND table_name = ANY(:t) ORDER BY ordinal_position"), c, params={"s": sch, "t": CRACK + [POT]})
    T = {t: list(g.column_name) for t, g in cols.groupby("table_name", sort=False)}
    print(f"{'APPLY' if a.apply else 'DRY RUN'} | DB {dbs.name} | parts {parts} | NSV ids ~ '{NSV}' | stamp {stamp}", flush=True)

    # ── dry run counts ──
    if not a.apply:
        with engine.connect() as c:
            c.execute(text("SET statement_timeout = '7200s'"))
            for t in CRACK + [POT]:
                t0 = time.time()
                d = pd.read_sql(text(f"SELECT (id::text ~ '{NSV}') AS nsv, coalesce(is_deleted, false) AS deleted, count(*) AS n "
                                     f"FROM {sch}.\"{t}\" GROUP BY 1, 2 ORDER BY 1, 2"), c)
                print(f"\n{t} ({time.time() - t0:.0f}s)\n{d.to_string(index=False)}", flush=True)
            area = NUM.format(x="area_sqm::text"); depth = NUM.format(x="(nsv::jsonb ->> 'max_depth_mm')")
            d = pd.read_sql(text(f"SELECT count(*) AS active_nsv, count(*) FILTER (WHERE {area} > :a AND {depth} > :d) AS keep, "
                                 f"count(*) FILTER (WHERE {area} > :a) AS area_ok, count(*) FILTER (WHERE {depth} > :d) AS depth_ok, "
                                 f"count(*) FILTER (WHERE substring(id from '_master_pothole_([0-9]+)$') IS NULL) AS bad_id, "
                                 f"count(*) FILTER (WHERE substring(id from '_master_pothole_([0-9]+)$')::int >= {OFFSET}) AS refreshed, "
                                 f"max({depth}) AS depth_max FROM {sch}.{POT} "
                                 f"WHERE NOT coalesce(is_deleted, false) AND id::text ~ '{NSV}'"), c,
                            params={"a": a.min_area, "d": a.min_depth})
            print(f"\npotholes (area > {a.min_area} AND depth > {a.min_depth}):\n{d.to_string(index=False)}")
            r = pd.read_sql(text("SELECT defect_collection, count(*) AS active_refs FROM public.udm_defect_reference "
                                 "WHERE NOT is_deleted GROUP BY 1 ORDER BY 2 DESC"), c)
            print(f"\nactive DHMS references by collection:\n{r.to_string(index=False)}")
            c.rollback()
        print("\nDRY RUN - nothing changed. Re-run with --apply (--part potholes first: small; then cracking; then refs).")
        return

    s3 = boto3.client("s3")
    # ── potholes: one transaction ──
    if "potholes" in parts:
        t0 = time.time()
        with engine.begin() as c:
            c.execute(text("SET LOCAL statement_timeout = '7200s'"))
            area = NUM.format(x="t.area_sqm::text"); depth = NUM.format(x="(t.nsv::jsonb ->> 'max_depth_mm')")
            c.execute(text(f"CREATE TEMP TABLE pf ON COMMIT DROP AS SELECT t.id::text AS rid, "
                           f"substring(t.id from '_master_pothole_([0-9]+)$') AS num, "
                           f"coalesce({area} > :a AND {depth} > :d, false) AS keep FROM {sch}.{POT} t "
                           f"WHERE NOT coalesce(t.is_deleted, false) AND t.id::text ~ '{NSV}'"), {"a": a.min_area, "d": a.min_depth})
            if c.execute(text("SELECT count(*) FROM pf WHERE num IS NULL")).scalar():
                sys.exit("STOP: pothole ids not in ..._master_pothole_NNNNNN form -> nothing changed")
            c.execute(text(f"DELETE FROM pf WHERE num::int >= {OFFSET}"))           # earlier re-inserted rows stay
            c.execute(text("CREATE INDEX ON pf (rid)")); c.execute(text("ANALYZE pf"))
            n_all = c.execute(text("SELECT count(*) FROM pf")).scalar()
            n_keep = c.execute(text("SELECT count(*) FROM pf WHERE keep")).scalar()
            d = pd.read_sql(text(f"SELECT t.* FROM pf JOIN {sch}.{POT} t ON t.id::text = pf.rid"), c)
            for x in d.columns:
                if d[x].dtype == object:
                    d[x] = d[x].map(lambda v: v if v is None or isinstance(v, str) else json.dumps(v, default=str) if isinstance(v, (dict, list)) else str(v)).astype("string")
            buf = io.BytesIO(); d.to_parquet(buf, index=False)
            s3.put_object(Bucket=BUCKET, Key=f"{BACKUP}/{tag}/{POT}_rows.parquet", Body=buf.getvalue())
            new_id = (f"regexp_replace(t.id::text, '_master_pothole_[0-9]+$', '') || '_master_pothole_' || "
                      f"lpad((pf.num::int + {OFFSET})::text, 6, '0')")
            if c.execute(text(f"SELECT count(*) FROM pf JOIN {sch}.{POT} t ON t.id::text = pf.rid JOIN {sch}.{POT} o "
                              f"ON o.id::text = {new_id} WHERE pf.keep")).scalar():
                sys.exit("STOP: some new pothole ids already exist -> nothing changed")
            sets = "is_deleted = true" + (", deleted_at = CAST(:st AS timestamptz)" if "deleted_at" in T[POT] else "")
            n = c.execute(text(f"UPDATE {sch}.{POT} t SET {sets} FROM pf WHERE t.id::text = pf.rid"), {"st": stamp}).rowcount
            if n != n_all:
                sys.exit(f"STOP: pothole is_deleted {n} != {n_all} -> ROLLBACK")
            names = T[POT]
            val = {k: f't."{k}"' for k in names}
            val.update({"id": new_id, "parent_id": new_id, "is_deleted": "false"})
            for k in ("deleted_at",):
                if k in val:
                    val[k] = "NULL"
            for k in ("created_at", "updated_at"):
                if k in val:
                    val[k] = "now()"
            ins = c.execute(text(f"INSERT INTO {sch}.{POT} ({', '.join(chr(34) + k + chr(34) for k in names)}) "
                                 f"SELECT {', '.join(val[k] for k in names)} FROM pf JOIN {sch}.{POT} t ON t.id::text = pf.rid "
                                 f"WHERE pf.keep")).rowcount
            if ins != n_keep:
                sys.exit(f"STOP: inserted {ins} != {n_keep} -> ROLLBACK")
        log(f"potholes: is_deleted {n_all:,}, re-inserted {n_keep:,} ({time.time() - t0:.0f}s) backup s3://{BUCKET}/{BACKUP}/{tag}/")

    # ── cracking: key ranges in parallel, committed batches ──
    if "cracking" in parts:
        jobs = []
        for t in CRACK:
            k = a.workers if t == "master_cracking_child_10m" else 1
            jobs += [(t, lo, hi) for lo, hi in bounds(engine, sch, t, k)]
        log(f"cracking: {len(jobs)} key ranges, batch {a.batch:,}, deleted_at {stamp}")
        tot = {}
        with ThreadPoolExecutor(max_workers=len(jobs)) as ex:
            for t, n in ex.map(lambda j: crack_range(engine, sch, j[0], j[1], j[2], a.batch, stamp,
                                                      "deleted_at" in T[j[0]], a.max_rows), jobs):
                tot[t] = tot.get(t, 0) + n
        log("cracking done: " + ", ".join(f"{t} {n:,}" for t, n in tot.items()))

    # ── DHMS references of deleted cracking / pothole rows ──
    if "refs" in parts:
        t0 = time.time(); tr = tc = 0
        with engine.connect() as c:
            c.execute(text("SET statement_timeout = '3600s'"))
            c.execute(text(f"CREATE TEMP TABLE rr AS SELECT r.id AS ref_id, r.defect_id FROM {sch}.udm_defect_reference r "
                           f"WHERE NOT r.is_deleted AND r.defect_id ~ '{NSV}' AND (r.defect_collection ILIKE 'cracking%' "
                           f"OR r.defect_collection ILIKE 'pothole%')"))
            c.execute(text("ALTER TABLE rr ADD COLUMN seq bigserial")); c.execute(text("CREATE INDEX ON rr (seq)"))
            c.commit()
            mx = c.execute(text("SELECT coalesce(max(seq), 0) FROM rr")).scalar()
            log(f"refs: {mx:,} active cracking / pothole references of NSV ids to check")
            dead = " OR ".join(f"EXISTS (SELECT 1 FROM {sch}.\"{t}\" t WHERE t.id = rr.defect_id AND t.is_deleted)"
                               for t in CRACK + [POT])
            for lo in range(1, mx + 1, 50000):
                c.execute(text(f"CREATE TEMP TABLE rb AS SELECT ref_id FROM rr WHERE seq BETWEEN :lo AND :hi AND ({dead})"),
                          {"lo": lo, "hi": lo + 49999})
                nc = c.execute(text(f"UPDATE {sch}.dlm_defect_case cs SET is_deleted = true, deleted_at = CAST(:st AS timestamptz) "
                                    f"FROM rb WHERE cs.defect_reference_id = rb.ref_id AND NOT cs.is_deleted"), {"st": stamp}).rowcount
                nr = c.execute(text(f"UPDATE {sch}.udm_defect_reference r SET is_deleted = true, deleted_at = CAST(:st AS timestamptz) "
                                    f"FROM rb WHERE r.id = rb.ref_id AND NOT r.is_deleted"), {"st": stamp}).rowcount
                c.execute(text("DROP TABLE rb")); c.commit()
                tr += nr; tc += nc
                log(f"   refs {min(lo + 49999, mx):>10,} / {mx:,} checked: deactivated refs {tr:,}, cases {tc:,}")
        log(f"refs done in {time.time() - t0:.0f}s: references {tr:,}, cases {tc:,}")
    print(f"\nDONE. Undo: UPDATE <table> SET is_deleted = false, deleted_at = NULL WHERE deleted_at = '{stamp}'; "
          f"(potholes: also delete the re-inserted ids ..._1NNNNN of this run; backup s3://{BUCKET}/{BACKUP}/{tag}/)")


if __name__ == "__main__":
    main()
