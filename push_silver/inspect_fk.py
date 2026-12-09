"""READ ONLY: why 10m child parent_id does not match the parent defect_id (silver S3 + prod DB).
usage: python inspect_fk.py <UPC> <phase> <cycle> <rutting|roughness|ravelling> [zone=B]"""
import io, os, re, sys
import pandas as pd

upc, phase, cycle, defect = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
zone = sys.argv[5] if len(sys.argv) > 5 else "B"
UPC_ = re.sub(r"[-/\s]+", "_", upc).upper()
ROOT = os.getenv("SILVER_ROOT", "s3://dhms-new-stgae/DHMS/NSV/Silver")
folder = f"{ROOT}/Zone={zone}/Phase={phase}/Cycle={cycle}/UPC={UPC_}/dlm_kpi_new"
PARENT = {"rutting": "master_rutting_parent", "roughness": "master_roughness_parent",
          "ravelling": "master_ravelling"}[defect]
CHILD = {"rutting": "master_rutting_child_10m", "roughness": "master_roughness_child_10m",
         "ravelling": "master_ravelling_10m"}[defect]


def read(name):
    p = f"{folder}/{name}.parquet"
    if p.startswith("s3://"):
        import boto3
        b, k = p[5:].split("/", 1)
        return pd.read_parquet(io.BytesIO(boto3.client("s3").get_object(Bucket=b, Key=k)["Body"].read()))
    return pd.read_parquet(p)


def s(v):
    return None if v is None or (isinstance(v, float) and pd.isna(v)) or str(v).strip() in ("", "nan", "None") \
        else str(v).strip()


def show(df, cols, n=5):
    cols = [c for c in cols if c in df.columns]
    print(df[cols].head(n).to_string(index=False) if len(df) else "   (none)")


print(f"=== SILVER {folder}\n")
par, ch = read(PARENT), read(CHILD)
print(f"--- {PARENT}: {len(par):,} rows")
print("breach_flag:", par["breach_flag"].value_counts(dropna=False).to_dict() if "breach_flag" in par else "no column")
for c in ["id", "parent_id", "record_id", "defect_id"]:
    if c in par:
        print(f"  {c:10s} non-null {par[c].map(s).notna().sum():,}")
show(par, ["id", "parent_id", "record_id", "defect_id", "lane", "side", "parent_start_chainage",
           "parent_end_chainage", "breach_flag", "metric_value", "threshold_value"])

print(f"\n--- {CHILD}: {len(ch):,} rows")
cp = ch["parent_id"].map(s)
print(f"  parent_id non-null {cp.notna().sum():,} | distinct {cp.nunique():,}")
show(ch, ["id", "parent_id", "lane", "side", "parent_start_chainage", "parent_end_chainage", "breach_flag"])

dids = set(par["defect_id"].map(s).dropna()) if "defect_id" in par else set()
print(f"\n--- MATCH child.parent_id -> parent column (rows of {len(ch):,})")
for c in ["defect_id", "parent_id", "record_id", "id"]:
    if c in par:
        vals = set(par[c].map(s).dropna())
        print(f"  parent.{c:10s} {cp.isin(vals).sum():>8,} rows match")

if "parent_id" in par and "breach_flag" in par:
    bf = pd.to_numeric(par["breach_flag"], errors="coerce")
    key_bf = dict(zip(par["parent_id"].map(s), bf))
    miss = cp[cp.notna() & ~cp.isin(dids)]
    kinds = miss.map(lambda k: "parent exists, breach_flag=1 but no defect_id" if key_bf.get(k) == 1 else
                     "parent exists, NOT breaching (no defect_id by design)" if k in key_bf and key_bf.get(k) == 0 else
                     "parent exists, breach_flag NULL (no threshold)" if k in key_bf else
                     "NO parent row with this key (id format / block differs)")
    print(f"\n--- WHY the {len(miss):,} non-matching child rows do not match")
    print(kinds.value_counts().to_string() if len(miss) else "   all child parent_ids match a defect_id")
    nf = miss[kinds == "NO parent row with this key (id format / block differs)"].drop_duplicates().head(5).tolist()
    if nf:
        print("  child keys without parent :", nf)
        print("  parent keys (parent_id)   :", par["parent_id"].map(s).dropna().head(5).tolist())

if "breach_flag" in ch:
    print(f"\n--- child breach_flag: {pd.to_numeric(ch['breach_flag'], errors='coerce').value_counts(dropna=False).to_dict()}")

# ── prod DB ───────────────────────────────────────────────────────────────────────────────────────────────
if os.getenv("DB_HOST"):
    import psycopg2
    c = psycopg2.connect(host=os.environ["DB_HOST"], port=os.environ.get("DB_PORT", "5432"),
                         dbname=os.environ["DB_NAME"], user=os.environ["DB_USER"], password=os.environ["DB_PASSWORD"])
    c.set_session(readonly=True)
    cur = c.cursor()
    key = re.sub(r"[^0-9a-z]", "", upc.lower())
    w = ("regexp_replace(lower(upc_code::text),'[^0-9a-z]','','g') = %s "
         "AND regexp_replace(phase::text,'[^0-9]','','g') = %s AND regexp_replace(cycle::text,'[^0-9]','','g') = %s")
    print(f"\n=== PROD DB {os.environ['DB_NAME']}")
    cur.execute(f"SELECT count(*), count(defect_id), count(*) FILTER (WHERE breach_flag::text = '1') "
                f"FROM public.{PARENT} WHERE {w}", (key, phase, cycle))
    print(f"  {PARENT:28s} rows, with defect_id, breach_flag=1:", cur.fetchone())
    cur.execute(f"SELECT count(*), count(parent_id) FROM public.{CHILD} WHERE {w}", (key, phase, cycle))
    print(f"  {CHILD:28s} rows, with parent_id:", cur.fetchone())
    cur.execute(f"SELECT defect_id, breach_flag, parent_start_chainage, side FROM public.{PARENT} "
                f"WHERE {w} AND defect_id IS NOT NULL LIMIT 5", (key, phase, cycle))
    print("  parent rows with defect_id (sample):", cur.fetchall())
    cur.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = %s::regclass AND contype = 'f'",
                (f"public.{CHILD}",))
    print("  child foreign keys:", [r[0] for r in cur.fetchall()])
