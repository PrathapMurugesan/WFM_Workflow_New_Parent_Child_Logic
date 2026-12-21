"""Disable surveys with bad data (copied / dummy / stub / UPC not in master) in prod: is_deleted = true.

List: tools/disable_surveys.csv (upc, phase, cycle, include yes|check, reason). Rows of a survey = id starting with
<UPC>_P<p>[_]C<c> (any stretch). One scan per NSV DLM table (cheap LIKE filter) into a temp id list.

Dry run (default, read only), for EVERY line (yes and check):
  active rows per table, DHMS references / cases still active, and a GPS check: the data's centre (10m roughness
  start points) against the project's start / end point in master_upc_project (km) - copied data sits far from its
  own project; for the 'check' lines this shows which survey of a copied group is the real one.
--apply: only include = yes lines (+ --also "UPC P1C1" for check lines you decide to disable). One transaction:
  backup to s3://<bucket>/DHMS/NSV/Backup/disable/<stamp>/ (ids of flagged rows; full rows where deleted),
  DLM tables: is_deleted = true (+ deleted_at); tables without is_deleted (geometry_*): rows deleted,
  udm_defect_reference + dlm_defect_case of those rows: is_deleted = true. Counts must match, else ROLLBACK.

  python tools/disable_surveys.py                                   # dry run
  python tools/disable_surveys.py --apply
  python tools/disable_surveys.py --apply --also "N/02005/10002/UP P1C1"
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
BACKUP = "DHMS/NSV/Backup/disable"
OUT = f"s3://{BUCKET}/DHMS/NSV/push_reports/disable"
NSV_TABLE = re.compile(r"^(geometry_parent|geometry_child|master_(roughness|rutting|cracking|ravelling|pothole)\w*)$")
TEXT = {"text", "character varying", "character"}
PRE = "regexp_replace(substring({c}::text from '^(.+?_P[0-9]_?C[0-9])(_|$)'), '_P([0-9])_?C([0-9])$', '_P\\1C\\2')"


def us(u):
    return re.sub(r"[-/\s]+", "_", str(u).strip()).upper()


def key(u):
    return re.sub(r"[^A-Z0-9]", "", str(u).upper())


def put_csv(df, name):
    b, k = OUT[5:].split("/", 1)
    boto3.client("s3").put_object(Bucket=b, Key=f"{k}/{name}", Body=df.to_csv(index=False).encode())


def to_parquet_s3(s3, d, k):
    for x in d.columns:
        if d[x].dtype == object:
            if d[x].map(lambda v: isinstance(v, (dict, list))).any():
                d[x] = d[x].map(lambda v: json.dumps(v, default=str) if isinstance(v, (dict, list)) else v)
            d[x] = d[x].astype("string")
    buf = io.BytesIO(); d.to_parquet(buf, index=False)
    s3.put_object(Bucket=BUCKET, Key=k, Body=buf.getvalue())


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", default=str(ROOT / "tools" / "disable_surveys.csv"))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--also", action="append", default=[], help='"UPC P<p>C<c>" of a check line to disable too')
    ap.add_argument("--db-name", default="dhms_production")
    a = ap.parse_args()
    pd.set_option("display.width", 250); pd.set_option("display.max_rows", 300); pd.set_option("display.max_columns", 30)
    L = pd.read_csv(a.list, dtype=str).fillna("")
    L["pre"] = L.apply(lambda r: f"{us(r.upc)}_P{r.phase}C{r.cycle}", axis=1)
    also = {f"{us(x.split()[0])}_{x.split()[1].upper()}" for x in a.also}
    L["do"] = (L.include.str.lower() == "yes") | L.pre.isin(also)
    dbs = config.load_db_settings(); sch = dbs.schema
    print(f"DB {dbs.name} schema {sch}   surveys {len(L)} (to disable on --apply: {int(L['do'].sum())})")
    if dbs.name != a.db_name:
        sys.exit(f"STOP: .env points to {dbs.name}, expected {a.db_name}")
    engine = config.get_engine(dbs)
    likes = "ARRAY[" + ", ".join(sorted({"'" + us(u).replace("_", "\\_") + "\\_P%'" for u in L.upc})) + "]"
    pres = sorted(L.pre)
    s3 = boto3.client("s3"); stamp = time.strftime("%Y%m%d_%H%M%S"); bk = f"{BACKUP}/{stamp}"
    t_start = time.time()
    with engine.begin() as c:
        c.execute(text("SET LOCAL statement_timeout = '7200s'"))
        cols = pd.read_sql(text("SELECT table_name, column_name, data_type FROM information_schema.columns WHERE table_schema = :s"),
                           c, params={"s": sch})
        T = {t: dict(zip(g.column_name, g.data_type)) for t, g in cols.groupby("table_name")}
        tables = sorted(t for t in T if NSV_TABLE.match(t) and T[t].get("id") in TEXT)
        counts, ids = [], {}
        for i, t in enumerate(tables):                           # one scan per table
            t0 = time.time(); cl = T[t]
            act = " AND NOT coalesce(t.is_deleted, false)" if "is_deleted" in cl else ""
            c.execute(text(f"CREATE TEMP TABLE dx_{i} ON COMMIT DROP AS SELECT t.id::text AS rid, {PRE.format(c='t.id')} AS pre "
                           f"FROM {sch}.\"{t}\" t WHERE t.id::text LIKE ANY({likes}){act}"))
            c.execute(text(f"DELETE FROM dx_{i} WHERE NOT (pre = ANY(CAST(:p AS text[])))"), {"p": pres})
            c.execute(text(f"CREATE INDEX ON dx_{i} (rid)")); c.execute(text(f"ANALYZE dx_{i}"))
            d = pd.read_sql(text(f"SELECT pre, count(*) AS n FROM dx_{i} GROUP BY 1"), c)
            for r in d.itertuples():
                counts.append({"table": t, "pre": r.pre, "rows": int(r.n)})
            ids[t] = i
            print(f"   scan {t:<32} {int(d.n.sum()) if len(d) else 0:>10,} active rows of the listed surveys ({time.time() - t0:.0f}s)", flush=True)
        C = pd.DataFrame(counts, columns=["table", "pre", "rows"])
        # from here on the big tables are only reached by primary key through the temp id lists
        c.execute(text("SET LOCAL enable_seqscan = off")); c.execute(text("SET LOCAL enable_hashjoin = off"))
        c.execute(text("SET LOCAL enable_mergejoin = off"))
        # GPS check: centre of the 10m roughness rows vs the project's start / end in the master
        gi = ids.get("master_roughness_child_10m")
        gps = pd.DataFrame(columns=["pre", "lat", "lon"])
        if gi is not None and {"start_lat", "start_long"} <= set(T["master_roughness_child_10m"]):
            gps = pd.read_sql(text(f"SELECT x.pre, avg(t.start_lat::float) AS lat, avg(t.start_long::float) AS lon, "
                                   f"min(t.start_chainage::float) AS ch_min, max(t.end_chainage::float) AS ch_max "
                                   f"FROM dx_{gi} x JOIN {sch}.master_roughness_child_10m t ON t.id::text = x.rid GROUP BY 1"), c)
        mp = pd.read_sql(text(f"SELECT upc, start_lat::float AS m_lat1, start_lng::float AS m_lon1, end_lat::float AS m_lat2, "
                              f"end_lng::float AS m_lon2 FROM {sch}.master_upc_project"), c)
        mp["k"] = mp.upc.map(key)
        # DHMS references of these surveys
        c.execute(text(f"CREATE TEMP TABLE dr ON COMMIT DROP AS SELECT r.id AS ref_id, {PRE.format(c='r.defect_id')} AS pre "
                       f"FROM {sch}.udm_defect_reference r WHERE r.defect_id LIKE ANY({likes}) AND NOT r.is_deleted"))
        c.execute(text("DELETE FROM dr WHERE NOT (pre = ANY(CAST(:p AS text[])))"), {"p": pres})
        c.execute(text("CREATE INDEX ON dr (ref_id)")); c.execute(text("ANALYZE dr"))
        R = pd.read_sql(text(f"SELECT dr.pre, count(*) AS refs, count(cs.id) FILTER (WHERE NOT cs.is_deleted) AS cases "
                             f"FROM dr LEFT JOIN {sch}.dlm_defect_case cs ON cs.defect_reference_id = dr.ref_id GROUP BY 1"), c)
        # summary per survey
        S = L[["upc", "phase", "cycle", "include", "do", "reason", "pre"]].copy()
        piv = C.pivot_table(index="pre", columns="table", values="rows", aggfunc="sum", fill_value=0) if len(C) else pd.DataFrame()
        S["dlm_rows"] = S.pre.map(piv.sum(axis=1) if len(piv) else {}).fillna(0).astype(int)
        S["rows_10m"] = S.pre.map(piv.get("master_roughness_child_10m", pd.Series(dtype=int))).fillna(0).astype(int)
        S = S.merge(R, on="pre", how="left").merge(gps, on="pre", how="left")
        S["k"] = S.upc.map(key); S = S.merge(mp.drop(columns="upc"), on="k", how="left").drop(columns="k")

        def km(la1, lo1, la2, lo2):
            import math
            if any(pd.isna(v) for v in (la1, lo1, la2, lo2)):
                return None
            x = math.radians(lo2 - lo1) * math.cos(math.radians((la1 + la2) / 2)); y = math.radians(la2 - la1)
            return round(6371 * math.hypot(x, y), 1)
        S["km_to_project"] = S.apply(lambda r: min([v for v in (km(r.lat, r.lon, r.m_lat1, r.m_lon1), km(r.lat, r.lon, r.m_lat2, r.m_lon2))
                                                    if v is not None], default=None), axis=1)
        show = ["upc", "phase", "cycle", "include", "do", "dlm_rows", "rows_10m", "refs", "cases", "lat", "lon", "ch_min", "ch_max",
                "km_to_project", "reason"]
        print("\n" + S[show].round(3).to_string(index=False))
        put_csv(S[show], f"disable_check_{stamp}.csv")
        print(f"\nfile: {OUT}/disable_check_{stamp}.csv   (km_to_project = data centre to the nearest end of its project; "
              f"far = data of another road)")
        if not a.apply:
            raise SystemExit("DRY RUN - nothing changed (rolled back). Re-run with --apply.")
        do = sorted(S[S["do"]].pre)
        if not do:
            raise SystemExit("nothing marked to disable")
        print(f"\nDISABLE {len(do)} surveys: {', '.join(do)}", flush=True)
        c.execute(text("CREATE TEMP TABLE dd (pre text) ON COMMIT DROP"))
        c.execute(text("INSERT INTO dd VALUES (:p)"), [{"p": p} for p in do])
        for t, i in ids.items():
            want = int(C[(C.table == t) & C.pre.isin(do)].rows.sum())
            if not want:
                continue
            cl = T[t]
            if "is_deleted" in cl:
                d = pd.read_sql(text(f"SELECT x.rid AS id FROM dx_{i} x JOIN dd ON dd.pre = x.pre"), c)
                to_parquet_s3(s3, d, f"{bk}/{t}_ids.parquet")
                sets = "is_deleted = true" + (", deleted_at = now()" if "deleted_at" in cl else "")
                n = c.execute(text(f"UPDATE {sch}.\"{t}\" t SET {sets} FROM dx_{i} x JOIN dd ON dd.pre = x.pre "
                                   f"WHERE t.id::text = x.rid")).rowcount
                what = "is_deleted"
            else:
                d = pd.read_sql(text(f"SELECT t.* FROM dx_{i} x JOIN dd ON dd.pre = x.pre JOIN {sch}.\"{t}\" t ON t.id::text = x.rid"), c)
                to_parquet_s3(s3, d, f"{bk}/{t}_rows.parquet")
                n = c.execute(text(f"DELETE FROM {sch}.\"{t}\" t USING dx_{i} x, dd WHERE dd.pre = x.pre AND t.id::text = x.rid")).rowcount
                what = "deleted"
            print(f"   {what:<10} {t:<32} {n:>10,}", flush=True)
            if n != want:
                raise SystemExit(f"STOP: {t} {n} != {want} -> ROLLBACK, nothing changed")
        want_r = int(R[R.pre.isin(do)].refs.sum()) if len(R) else 0
        d = pd.read_sql(text("SELECT dr.ref_id::text AS ref_id FROM dr JOIN dd ON dd.pre = dr.pre"), c)
        to_parquet_s3(s3, d, f"{bk}/udm_defect_reference_ids.parquet")
        n_c = c.execute(text(f"UPDATE {sch}.dlm_defect_case cs SET is_deleted = true, deleted_at = now() FROM dr JOIN dd ON dd.pre = dr.pre "
                             f"WHERE cs.defect_reference_id = dr.ref_id AND NOT cs.is_deleted")).rowcount
        n_r = c.execute(text(f"UPDATE {sch}.udm_defect_reference r SET is_deleted = true, deleted_at = now() FROM dr JOIN dd ON dd.pre = dr.pre "
                             f"WHERE r.id = dr.ref_id")).rowcount
        print(f"   DHMS: references deactivated {n_r:,}, cases deactivated {n_c:,}", flush=True)
        if n_r != want_r:
            raise SystemExit(f"STOP: references {n_r} != {want_r} -> ROLLBACK, nothing changed")
        s3.put_object(Bucket=BUCKET, Key=f"{bk}/surveys.csv", Body=S[show].to_csv(index=False).encode())
    print(f"DONE: committed in {time.time() - t_start:.0f}s. Backup / id lists: s3://{BUCKET}/{bk}/")


if __name__ == "__main__":
    main()
