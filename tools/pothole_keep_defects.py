"""Prod master_pothole = ONLY the defects of the S3 silver: area_sqm > --min-area AND max_depth_mm > --min-depth.

Silver: every Silver/Zone=*/Phase=*/Cycle=*/UPC=*/dlm_kpi_new/master_pothole.parquet; area = area_sqm, depth =
nsv.max_depth_mm (else measures). Kept rows K (~280). Prod ids = silver ids.

--apply, ONE transaction (any check fails -> ROLLBACK, nothing changed):
  1. backup to s3://<bucket>/DHMS/NSV/Backup/pothole_keep_defects/<stamp>/ (prod rows of K + active re-inserted rows)
  2. every active re-inserted pothole (id number >= 100000, from the area/depth run) -> is_deleted
  3. K rows deactivated by the refresh_all run (deleted_at = --refresh-stamp) -> active again, with the silver
     area_sqm / nsv (area_sqm + max_depth_mm) / measures and breach_flag = 1. Rows deleted EARLIER (disabled surveys)
     and silver ids not in prod are NOT touched (listed).
  4. their DHMS udm_defect_reference + dlm_defect_case deactivated by that run -> active again (usually none: a DHMS
     sync job keeps the refs in step with the DLM rows by updated_at, so every changed row gets updated_at = now())
Every other NSV pothole stays is_deleted. Stops when another session is updating cracking / DHMS refs.

  python tools/pothole_keep_defects.py            # dry run: counts + lists, nothing written
  python tools/pothole_keep_defects.py --apply
"""

import argparse
import io
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import boto3
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "push_silver"))
from dhms_push import config  # noqa: E402

BUCKET = "dhms-new-stgae"
SILVER = "DHMS/NSV/Silver/Zone="
BACKUP = "DHMS/NSV/Backup/pothole_keep_defects"
NSV = "^[NM]_.*_P[0-9]_?C[0-9]_"
PRE = r"regexp_replace(substring(id from '^(.+?_P[0-9]_?C[0-9])(_|$)'), '_P([0-9])_?C([0-9])$', '_P\1C\2')"
OFFSET = 100000


def js(v):
    if isinstance(v, dict):
        return v
    try:
        d = json.loads(v) if isinstance(v, str) and v.strip() else {}
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def first(dicts, names):
    for d in dicts:
        for n in names:
            if d.get(n) is not None:
                return d[n]
    return None


def silver_keep(s3, a):
    keys = {}
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=SILVER):
        for o in page.get("Contents", []):
            if o["Key"].endswith("/dlm_kpi_new/master_pothole.parquet"):
                keys[o["Key"].rsplit("/dlm_kpi_new/", 1)[0]] = o["Key"]

    def read(folder):
        df = pd.read_parquet(io.BytesIO(s3.get_object(Bucket=BUCKET, Key=keys[folder])["Body"].read())).reset_index(drop=True)
        n = len(df)
        nsv = df["nsv"].map(js) if "nsv" in df else pd.Series([{}] * n)
        mea = df["measures"].map(js) if "measures" in df else pd.Series([{}] * n)
        area = pd.to_numeric(df["area_sqm"], errors="coerce") if "area_sqm" in df else pd.Series(np.nan, index=range(n))
        area = area.fillna(pd.to_numeric(pd.Series([first([m, s], ["area_sqm"]) for m, s in zip(mea, nsv)]), errors="coerce"))
        depth = pd.to_numeric(pd.Series([first([s, m], ["max_depth_mm", "max_depth"]) for s, m in zip(nsv, mea)], dtype=object),
                              errors="coerce")
        keep = ((area > a.min_area) & (depth > a.min_depth)).values
        k = df.loc[keep, ["id"]].copy()
        k["area"] = area[keep].values
        k["depth"] = depth[keep].values
        # nsv as pushed: area_sqm + max_depth_mm (+ any other keys the silver has)
        k["nsv"] = [json.dumps({**s, "area_sqm": float(ar), "max_depth_mm": float(dp)})
                    for s, ar, dp in zip(nsv[keep], area[keep], depth[keep])]
        k["measures"] = [json.dumps(m) if m else None for m in mea[keep]]
        k["folder"] = folder.split("Silver/", 1)[-1]
        return len(df), k

    with ThreadPoolExecutor(a.jobs) as ex:
        res = list(ex.map(read, sorted(keys)))
    k = pd.concat([r for _, r in res], ignore_index=True)
    k["id"] = k["id"].astype(str)
    return len(keys), sum(n for n, _ in res), k


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--min-area", type=float, default=0.1)
    ap.add_argument("--min-depth", type=float, default=100.0)
    ap.add_argument("--refresh-stamp", default="2026-12-22T06:48:35+00:00", help="deleted_at of the refresh_all run")
    ap.add_argument("--jobs", type=int, default=16)
    ap.add_argument("--db-name", default="dhms_production")
    a = ap.parse_args()
    pd.set_option("display.width", 250); pd.set_option("display.max_columns", 30); pd.set_option("display.max_rows", 300)
    s3 = boto3.client("s3")
    stamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    tag = time.strftime("%Y%m%d_%H%M%S")
    t0 = time.time()

    nf, nrows, k = silver_keep(s3, a)
    dup = k[k.id.duplicated(keep=False)]
    k = k.drop_duplicates("id").reset_index(drop=True)
    print(f"{'APPLY' if a.apply else 'DRY RUN'} | rule area_sqm > {a.min_area} AND max_depth_mm > {a.min_depth} | "
          f"refresh stamp {a.refresh_stamp} | this stamp {stamp}")
    print(f"silver: {nf:,} folders, {nrows:,} potholes -> KEEP {len(k):,} ids "
          f"({dup.id.nunique():,} ids were in 2+ folders, counted once) ({time.time() - t0:.0f}s)\n", flush=True)

    dbs = config.load_db_settings(); sch = dbs.schema
    if dbs.name != a.db_name:
        sys.exit(f"STOP: .env points to {dbs.name}, expected {a.db_name}")
    raw = config.get_engine(dbs).raw_connection()
    try:
        cur = raw.cursor()
        q = lambda sql, p=None: pd.read_sql(sql, raw, params=p)
        cur.execute("SET statement_timeout = '3600s'"); cur.execute("SET lock_timeout = '60s'")
        busy = q("""SELECT pid, state, now() - query_start AS running, left(query, 120) AS query FROM pg_stat_activity
                    WHERE pid <> pg_backend_pid() AND state = 'active' AND query ~* 'update .*(master_cracking|master_pothole|udm_defect_reference|dlm_defect_case)'""")
        if len(busy):
            print("OTHER SESSIONS UPDATING cracking / potholes / DHMS refs right now:\n" + busy.to_string(index=False))
            if a.apply:
                sys.exit("STOP: wait until that run is DONE (never two applies at once) -> nothing changed")
        cols = q("SELECT column_name, data_type FROM information_schema.columns WHERE table_schema = %s AND table_name = %s",
                 (sch, "master_pothole"))
        T = dict(zip(cols.column_name, cols.data_type))
        cast = lambda c: f"k.{c}::{T[c]}" if T.get(c) in ("jsonb", "json") else f"k.{c}"

        cur.execute("CREATE TEMP TABLE k (id text PRIMARY KEY, area float8, depth float8, nsv text, measures text, folder text)")
        buf = io.StringIO(); k[["id", "area", "depth", "nsv", "measures", "folder"]].to_csv(buf, index=False, header=False); buf.seek(0)
        cur.copy_expert("COPY k FROM STDIN WITH (FORMAT csv)", buf)
        cur.execute(f"""CREATE TEMP TABLE pk AS SELECT t.id::text AS id, k.folder, {PRE.replace('id from', 't.id from')} AS survey,
                            coalesce(t.is_deleted, false) AS del, t.deleted_at = CAST(%s AS timestamptz) AS this_run,
                            t.area_sqm AS prod_area, (t.nsv::jsonb ->> 'max_depth_mm') AS prod_depth, k.area, k.depth, t.breach_flag
                        FROM k LEFT JOIN {sch}.master_pothole t ON t.id = k.id""", (a.refresh_stamp,))
        cur.execute(f"""CREATE TEMP TABLE ri AS SELECT id::text AS id FROM {sch}.master_pothole
                        WHERE id::text ~ '{NSV}' AND NOT coalesce(is_deleted, false)
                          AND substring(id from '_master_pothole_([0-9]+)$')::int >= {OFFSET}""")
        st = q("""SELECT CASE WHEN survey IS NULL THEN '4 not in prod' WHEN NOT del THEN '0 already active'
                              WHEN this_run THEN '1 deleted by refresh run -> RE-ACTIVATE'
                              ELSE '3 deleted EARLIER (disabled survey) -> left' END AS prod_state,
                         count(*) AS rows, count(DISTINCT coalesce(survey, folder)) AS surveys FROM pk GROUP BY 1 ORDER BY 1""")
        print("== KEEP ids in prod ==\n" + st.to_string(index=False))
        n_act = int(st.loc[st.prod_state.str.startswith("1"), "rows"].sum())
        n_ri = int(q("SELECT count(*) AS n FROM ri").n.iat[0])
        act_before = int(q(f"SELECT count(*) AS n FROM {sch}.master_pothole WHERE id::text ~ '{NSV}' AND NOT coalesce(is_deleted, false)").n.iat[0])
        expect = act_before - n_ri + n_act
        n_ri_k = q(f"SELECT count(*) AS n FROM ri JOIN k ON k.id = regexp_replace(ri.id, '_master_pothole_[0-9]+$', '') || "
                   f"'_master_pothole_' || lpad((substring(ri.id from '_master_pothole_([0-9]+)$')::int - {OFFSET})::text, 6, '0')").n.iat[0]
        print(f"\nactive re-inserted rows (area/depth run, number >= {OFFSET}): {n_ri:,} -> is_deleted "
              f"({n_ri_k:,} of them are KEEP ids, which come back under their own id)")
        dif = q("""SELECT count(*) FILTER (WHERE abs(coalesce(prod_area, -1) - area) > 1e-6) AS area_differs,
                          count(*) FILTER (WHERE prod_depth IS NULL) AS prod_no_depth,
                          count(*) FILTER (WHERE prod_depth ~ '^-?[0-9.]+$' AND abs(prod_depth::float8 - depth) > 1e-6) AS depth_differs,
                          count(*) FILTER (WHERE breach_flag IS DISTINCT FROM 1) AS breach_not_1
                   FROM pk WHERE survey IS NOT NULL""")
        print("\nprod values vs silver (KEEP ids in prod; the apply writes the silver area / nsv / measures):\n" + dif.to_string(index=False))
        refs = q("""SELECT r.is_deleted, r.deleted_at = CAST(%s AS timestamptz) AS by_refresh_run, count(DISTINCT r.id) AS refs,
                           count(cs.id) AS cases, count(cs.id) FILTER (WHERE cs.deleted_at = CAST(%s AS timestamptz)) AS cases_by_run
                    FROM pk JOIN udm_defect_reference r ON r.defect_id = pk.id
                    LEFT JOIN dlm_defect_case cs ON cs.defect_reference_id = r.id
                    WHERE pk.this_run GROUP BY 1, 2 ORDER BY 1, 2""".replace("udm_defect_reference", f"{sch}.udm_defect_reference")
                 .replace("dlm_defect_case", f"{sch}.dlm_defect_case"), (a.refresh_stamp, a.refresh_stamp))
        print("\nDHMS references of the rows to re-activate:\n" + (refs.to_string(index=False) if len(refs) else "  none"))
        oth = q("""SELECT coalesce(survey, folder) AS survey, CASE WHEN survey IS NULL THEN 'not in prod' ELSE 'deleted earlier' END AS why,
                          count(*) AS keep_rows FROM pk WHERE survey IS NULL OR (del AND NOT coalesce(this_run, false))
                   GROUP BY 1, 2 ORDER BY 2, 1""")
        if len(oth):
            print("\nKEEP rows NOT re-activated (survey not in prod / disabled earlier):\n" + oth.to_string(index=False))
        per = q("SELECT survey, count(*) AS defects FROM pk WHERE this_run GROUP BY 1 ORDER BY 2 DESC, 1")
        print(f"\nNOW active NSV potholes {act_before:,} ({n_ri:,} re-inserted)  ->  AFTER {expect:,} "
              f"({n_act:,} defects re-activated in {len(per):,} surveys)")
        print(per.head(30).to_string(index=False))

        if not a.apply:
            raw.rollback()
            print(f"\nDRY RUN - nothing changed ({time.time() - t0:.0f}s). Re-run with --apply.")
            return

        # ── apply: one transaction ──
        bk = f"{BACKUP}/{tag}"
        d = q(f"SELECT t.* FROM {sch}.master_pothole t WHERE t.id IN (SELECT id FROM k UNION ALL SELECT id FROM ri)")
        for c in d.columns:
            if d[c].dtype == object:
                d[c] = d[c].map(lambda v: v if v is None or isinstance(v, str) else json.dumps(v, default=str)
                                if isinstance(v, (dict, list)) else str(v)).astype("string")
        b = io.BytesIO(); d.to_parquet(b, index=False)
        s3.put_object(Bucket=BUCKET, Key=f"{bk}/master_pothole_rows.parquet", Body=b.getvalue())
        s3.put_object(Bucket=BUCKET, Key=f"{bk}/keep_ids.csv", Body=k.drop(columns=["nsv", "measures"]).to_csv(index=False).encode())
        print(f"\nbackup {len(d):,} rows -> s3://{BUCKET}/{bk}/", flush=True)

        # updated_at too: the DHMS sync picks up changed DLM rows by updated_at (it made / deleted the refs on its own)
        dl = (", deleted_at = CAST(%s AS timestamptz)" if "deleted_at" in T else "") + (", updated_at = now()" if "updated_at" in T else "")
        cur.execute(f"UPDATE {sch}.master_pothole t SET is_deleted = true{dl} FROM ri WHERE t.id = ri.id",
                    (stamp,) if "deleted_at" in T else None)
        if cur.rowcount != n_ri:
            raise SystemExit(f"STOP: re-inserted rows deactivated {cur.rowcount} != {n_ri} -> ROLLBACK")
        n1 = cur.rowcount
        sets = ["is_deleted = false", "breach_flag = 1", "area_sqm = coalesce(k.area, t.area_sqm)", f"nsv = {cast('nsv')}"]
        if "measures" in T:
            sets.append(f"measures = coalesce({cast('measures')}, t.measures)")
        if "deleted_at" in T:
            sets.append("deleted_at = NULL")
        if "updated_at" in T:
            sets.append("updated_at = now()")
        cur.execute(f"UPDATE {sch}.master_pothole t SET {', '.join(sets)} FROM k WHERE t.id = k.id AND t.is_deleted "
                    f"AND t.deleted_at = CAST(%s AS timestamptz)", (a.refresh_stamp,))
        if cur.rowcount != n_act:
            raise SystemExit(f"STOP: re-activated {cur.rowcount} != {n_act} -> ROLLBACK")
        n2 = cur.rowcount
        cur.execute(f"""CREATE TEMP TABLE rr AS SELECT r.id FROM {sch}.udm_defect_reference r JOIN pk ON pk.id = r.defect_id
                        WHERE pk.this_run AND r.is_deleted AND r.deleted_at = CAST(%s AS timestamptz)""", (a.refresh_stamp,))
        cur.execute(f"UPDATE {sch}.dlm_defect_case cs SET is_deleted = false, deleted_at = NULL FROM rr "
                    f"WHERE cs.defect_reference_id = rr.id AND cs.is_deleted AND cs.deleted_at = CAST(%s AS timestamptz)", (a.refresh_stamp,))
        n_c = cur.rowcount
        cur.execute(f"UPDATE {sch}.udm_defect_reference r SET is_deleted = false, deleted_at = NULL FROM rr WHERE r.id = rr.id")
        n_r = cur.rowcount
        act = q(f"SELECT count(*) AS n FROM {sch}.master_pothole WHERE id::text ~ '{NSV}' AND NOT coalesce(is_deleted, false)").n.iat[0]
        if act != expect:
            raise SystemExit(f"STOP: active NSV potholes after = {act} != {expect} -> ROLLBACK")
        raw.commit()
        print(f"DONE: re-inserted rows deactivated {n1:,} | defects re-activated {n2:,} | DHMS refs {n_r:,}, cases {n_c:,} | "
              f"active NSV potholes now {act:,} ({time.time() - t0:.0f}s)")
        print(f"Undo: UPDATE {sch}.master_pothole SET is_deleted = true, deleted_at = '{a.refresh_stamp}' WHERE id IN (keep ids "
              f"re-activated, s3://{BUCKET}/{bk}/keep_ids.csv); UPDATE {sch}.master_pothole SET is_deleted = false, deleted_at = NULL "
              f"WHERE deleted_at = '{stamp}'; old values: s3://{BUCKET}/{bk}/master_pothole_rows.parquet")
    except BaseException:
        raw.rollback()
        raise
    finally:
        raw.close()


if __name__ == "__main__":
    main()
