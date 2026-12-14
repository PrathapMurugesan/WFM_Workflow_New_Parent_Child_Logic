"""READ ONLY (S3 only, no database): trace the data-team warnings end to end  RAW Excel -> BRONZE -> SILVER.

    python trace_warnings.py --list surveys/warn_trace_84.txt --out reports/warn_trace_<date>

--list: tab separated  warning  zone  phase  cycle  upc  survey_upc(- if none)  what_looks_wrong
  warning 1 = dummy silver data (30 m piece)   2 = copied silver data   3 = chainage   4 = very short survey
  For warning 3 the other cycles of the same UPC (from --all, default surveys/all_prod_765.txt) are traced too
  (warning "3-other") so the chainage of every cycle can be compared.

Per survey, per layer:
  RAW     the vendor download: RAW_S3_ROOT of ../.env (or env) + DHMS/NSV/WFM_Raw (--raw-roots to change).
          Zone X / Phase p / Cycle c / <UPC folder> / [road] / Deliverable 2 ... / *.xlsx: every sheet with a
          chainage column is read (rows, lanes, chainage from/to in metres, gaps > 1 km, a data signature)
  BRONZE  DHMS/NSV/Bronze/Zone=/Phase=/Cycle=/UPC=/d2: manifest status + the CA parquet (same numbers)
  SILVER  Silver/.../dlm_kpi_new: master_roughness_parent + master_roughness_child_10m
Then a verdict says in which layer the problem starts (vendor Excel or our pipeline).

Writes into --out:  warn_trace.csv (one line per survey = the file to share), raw_sheets.csv (every raw sheet read),
files.csv (every raw / bronze file listed), summary.txt
"""
import argparse, hashlib, io, json, os, re, sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

import boto3
import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from batch_push import read_surveys, silver_of, key_of  # noqa: E402

BUCKET = "dhms-new-stgae"
BRONZE = "DHMS/NSV/Bronze"
ZONE = re.compile(r"^zone[\s_\-=]*([A-Za-z])$", re.I)
PHASE = re.compile(r"^phase[\s_\-=]*(\d+)$", re.I)
CYCLE = re.compile(r"^cycle[\s_\-=]*(\d+)$", re.I)
DELIV = re.compile(r"^deliverable\s*[-_.]?\s*(\d)\b", re.I)
EXCEL = (".xlsx", ".xls", ".xlsm", ".xlsb", ".csv")
s3 = boto3.client("s3")
nk = lambda x: re.sub(r"[^0-9a-z]", "", str(x).lower())


# ------------------------------------------------------------------ S3 helpers
def split(uri):
    b, _, k = uri[len("s3://"):].partition("/")
    return b, k


def subdirs(bucket, prefix):
    out = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix, Delimiter="/"):
        out += [p["Prefix"] for p in page.get("CommonPrefixes", [])]
    return out


def objects(bucket, prefix):
    out = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        out += [{"key": o["Key"], "size": o["Size"], "etag": o["ETag"].strip('"')} for o in page.get("Contents", [])]
    return out


def get(bucket, key):
    return s3.get_object(Bucket=bucket, Key=key)["Body"].read()


def raw_root_from_env():
    v = os.environ.get("RAW_S3_ROOT", "").strip()
    for f in (os.path.join(HERE, "..", ".env"), os.path.join(HERE, ".env")):
        if not v and os.path.isfile(f):
            for line in open(f, encoding="utf-8", errors="replace"):   # only this one key is read
                if line.strip().startswith("RAW_S3_ROOT="):
                    v = line.split("=", 1)[1].strip().strip('"').strip("'")
    return v


def index_raw(root):
    """{upc key: [(zone, phase, cycle, s3 uri of the UPC folder)]} for one download root (zone folders found up to
    3 levels below the root)."""
    bucket, prefix = split(root.rstrip("/") + "/")
    prefix = re.sub(r"/+", "/", prefix) if prefix.strip("/") else ""
    idx, todo, zones = defaultdict(list), [(prefix, 0)], []
    while todo:
        p, d = todo.pop()
        for c in subdirs(bucket, p):
            name = c[len(p):].strip("/")
            if ZONE.match(name):
                zones.append((c, ZONE.match(name).group(1).upper()))
            elif d < 3:
                todo.append((c, d + 1))
    for zp, z in zones:
        for pp in subdirs(bucket, zp):
            m = PHASE.match(pp[len(zp):].strip("/"))
            if not m:
                continue
            for cp in subdirs(bucket, pp):
                mc = CYCLE.match(cp[len(pp):].strip("/"))
                if not mc:
                    continue
                for up in subdirs(bucket, cp):
                    idx[nk(up[len(cp):])].append((z, m.group(1), mc.group(1), f"s3://{bucket}/{up}"))
    return idx


# ------------------------------------------------------------------ table statistics
def to_num(s):
    return pd.to_numeric(pd.Series(s).astype(str).str.replace(",", "").str.strip(), errors="coerce")


def find_cols(cols):
    low = {c: str(c).lower() for c in cols}
    ch = [c for c in cols if re.search(r"chain|\bkm\b|\(km\)|\bch\b", low[c]) and not re.search(r"date|time|total|length|iri|rough|\bbi\b|rut|depth|speed|area", low[c])]
    fr = next((c for c in ch if re.search(r"from|start", low[c])), None)
    to = next((c for c in ch if re.search(r"\bto\b|end", low[c]) and c != fr), None)
    if fr is None and ch:
        fr = ch[0]
        to = ch[1] if len(ch) > 1 else ch[0]
    to = to or fr
    lane = next((c for c in cols if "lane" in low[c] and "no of" not in low[c] and "count" not in low[c]), None)
    return fr, to, lane


def in_metres(v, name):
    v = v.dropna()
    if not len(v):
        return v, "?"
    n = str(name).lower()
    if "km" in n and "(m)" not in n:
        return v * 1000, "km"
    if v.abs().max() < 1000 and (v % 1 != 0).any():
        return v * 1000, "km?"
    return v, "m"


def stats(df, fr=None, to=None, lane=None):
    """rows, lanes, chainage from/to (m), km covered, gaps > 1 km, max gap (m), data signature"""
    if df is None or not len(df):
        return {"rows": 0}
    if fr is None:
        fr, to, lane = find_cols(list(df.columns))
    if fr is None:
        return {"rows": len(df), "note": "no chainage column"}
    a, ua = in_metres(to_num(df[fr]).reset_index(drop=True), fr)
    b, _ = in_metres(to_num(df[to]).reset_index(drop=True), to)
    t = pd.DataFrame({"f": a, "t": b})
    t["l"] = df[lane].astype(str).str.strip().str.upper().values if lane else "ALL"
    t = t.dropna(subset=["f"])
    if not len(t):
        return {"rows": 0, "note": f"chainage column '{fr}' has no numbers"}
    t["t"] = t["t"].fillna(t["f"])
    lo, hi = np.minimum(t["f"], t["t"]), np.maximum(t["f"], t["t"])
    t["lo"], t["hi"] = lo, hi
    gaps, maxgap, cov = 0, 0.0, 0.0
    for _, g in t.groupby("l"):
        g = g.sort_values("lo")
        cov += (g["hi"] - g["lo"]).clip(lower=0).sum()
        gap = (g["lo"].values[1:] - np.maximum.accumulate(g["hi"].values)[:-1]) if len(g) > 1 else np.array([])
        if len(gap):
            gaps += int((gap > 1000).sum())
            maxgap = max(maxgap, float(gap.max()))
    num = df.apply(lambda c: to_num(c).round(3)).dropna(axis=1, how="all")
    sig = hashlib.md5((str(len(t)) + "|" + "|".join(",".join(f"{x:.3f}" for x in sorted(num[c].dropna()))
                                                     for c in sorted(num.columns, key=str))).encode()).hexdigest()[:10]
    nl = t["l"].nunique()
    return {"rows": len(t), "lanes": nl, "lane_names": "/".join(sorted(t["l"].unique()))[:60],
            "from_m": round(float(lo.min()), 1), "to_m": round(float(hi.max()), 1),
            "span_km": round(float(hi.max() - lo.min()) / 1000, 3),
            "km_per_lane": round(float(cov) / 1000 / max(nl, 1), 3), "gaps_over_1km": gaps, "max_gap_m": round(maxgap, 1),
            "unit": ua, "chainage_cols": f"{fr} | {to}", "sig": sig}


def excel_sheets(body, name):
    """{sheet: dataframe with its header} for every sheet that has a chainage column"""
    if name.lower().endswith(".csv"):
        raws = {"csv": pd.read_csv(io.BytesIO(body), header=None, dtype=str, low_memory=False)}
    else:
        raws = pd.read_excel(io.BytesIO(body), sheet_name=None, header=None, dtype=str)
    out = {}
    for sh, raw in raws.items():
        if raw is None or len(raw) < 2:
            continue
        h = next((i for i in range(min(30, len(raw)))
                  if raw.iloc[i].astype(str).str.contains("chain", case=False, na=False).any()), None)
        if h is None:
            continue
        top = raw.iloc[h].ffill().fillna("").astype(str).str.strip()
        sub = raw.iloc[h + 1].fillna("").astype(str).str.strip() if h + 1 < len(raw) else None
        if sub is not None and sub.str.contains(r"^(?:from|to|start|end)\b", case=False, regex=True).any():
            cols, start = [f"{a} {b}".strip() for a, b in zip(top, sub)], h + 2
        else:
            cols, start = list(top), h + 1
        seen, uniq = defaultdict(int), []
        for c in cols:                               # duplicate header names -> name, name.1 ...
            uniq.append(c if not seen[c] else f"{c}.{seen[c]}")
            seen[c] += 1
        df = raw.iloc[start:].copy()
        df.columns = uniq
        out[str(sh)] = df.dropna(how="all")
    return out


def pick_main(sheets):
    """(name, stats) of the CA sheet: name with 'ca' and not 'irc', else the one with most rows"""
    ok = [(n, s) for n, s in sheets if s.get("rows", 0) > 0 and "sig" in s]
    if not ok:
        return None, {}
    ca = [x for x in ok if re.search(r"(^|[^a-z])ca([^a-z]|$)|as per ca", x[0].lower()) and "irc" not in x[0].lower()]
    return max(ca or ok, key=lambda x: x[1]["rows"])


# ------------------------------------------------------------------ one survey
def trace(s, raw_idx, max_mb):
    r = {"warning": s["warning"], "zone": s["zone"], "phase": s["phase"], "cycle": s["cycle"], "upc": s["upc"],
         "survey_upc": s["survey_upc"], "what_looks_wrong": s.get("wrong", "")}
    files, sheets_out = [], []
    keys = [key_of(u, 0, 0)[0] for u in [s["upc"]] + [x for x in re.split(r"[;|]", s["survey_upc"]) if x]]

    # ---- RAW
    hits, other = [], []
    for root, idx in raw_idx.items():
        for k in keys:
            for z, p, c, uri in idx.get(k, []):
                if (z, p, c) == (s["zone"], s["phase"], s["cycle"]):
                    hits.append((root, uri))
                else:
                    other.append(f"{z}/P{p}C{c}")
    r["raw_folder"] = " | ".join(u for _, u in hits)[:400]
    r["raw_in_other_cycles"] = ", ".join(sorted(set(other)))[:200]
    d2, nfiles, mb = [], 0, 0.0
    for _, uri in hits:
        b, k = split(uri)
        for o in objects(b, k):
            nfiles += 1
            mb += o["size"] / 1e6
            rel = o["key"][len(k):]
            dl = next((DELIV.match(seg).group(1) for seg in rel.split("/") if DELIV.match(seg)), "")
            is_d2 = (dl == "2" or (not dl and re.search(r"roughness|iri|d2|deliverable.?2", rel, re.I)))
            if rel.lower().endswith(EXCEL):
                files.append({"layer": "raw", "upc": s["upc"], "phase": s["phase"], "cycle": s["cycle"],
                              "deliverable": dl, "file": rel, "mb": round(o["size"] / 1e6, 2), "etag": o["etag"]})
                if is_d2:
                    d2.append((b, o))
    r["raw_files"], r["raw_mb"] = nfiles, round(mb, 1)
    r["raw_d2_excels"] = len(d2)
    r["raw_d2_names"] = " | ".join(o["key"].rsplit("/", 1)[-1] for _, o in d2)[:300]
    r["raw_d2_etags"] = ";".join(sorted(f"{o['etag']}:{o['size']}" for _, o in d2))
    raw_sheets = []
    for b, o in d2:
        nm = o["key"].rsplit("/", 1)[-1]
        if o["size"] > max_mb * 1e6:
            sheets_out.append({"upc": s["upc"], "phase": s["phase"], "cycle": s["cycle"], "file": nm,
                               "note": f"skipped, {o['size'] / 1e6:.0f} MB > --max-mb"})
            continue
        try:
            for sh, df in excel_sheets(get(b, o["key"]), nm).items():
                st = stats(df)
                raw_sheets.append((f"{nm} :: {sh}", st))
                sheets_out.append({"upc": s["upc"], "phase": s["phase"], "cycle": s["cycle"], "file": nm,
                                   "sheet": sh, **st})
        except Exception as e:  # noqa: BLE001
            sheets_out.append({"upc": s["upc"], "phase": s["phase"], "cycle": s["cycle"], "file": nm,
                               "note": f"could not read: {type(e).__name__}: {str(e)[:120]}"})
    name, st = pick_main(raw_sheets)
    r["raw_sheet"] = name or ""
    for f in ("rows", "lanes", "from_m", "to_m", "span_km", "km_per_lane", "gaps_over_1km", "max_gap_m", "unit", "sig"):
        r[f"raw_{f}"] = st.get(f, "")

    # ---- BRONZE
    bz, bfold = None, ""
    for k in [s["upc"]] + [x for x in re.split(r"[;|]", s["survey_upc"]) if x]:
        pre = f"{BRONZE}/Zone={s['zone']}/Phase={s['phase']}/Cycle={s['cycle']}/UPC={re.sub(r'[-/ ]+', '_', k).upper()}/"
        obs = objects(BUCKET, pre)
        if obs:
            bz, bfold = obs, pre
            break
    r["bronze_folder"] = f"s3://{BUCKET}/{bfold}" if bfold else ""
    r["bronze_files"] = len(bz or [])
    r["bronze_deliverables"] = ",".join(sorted({o["key"][len(bfold):].split("/")[0] for o in bz or []}))
    for o in bz or []:
        files.append({"layer": "bronze", "upc": s["upc"], "phase": s["phase"], "cycle": s["cycle"],
                      "deliverable": o["key"][len(bfold):].split("/")[0], "file": o["key"][len(bfold):],
                      "mb": round(o["size"] / 1e6, 2), "etag": o["etag"]})
    d2b = [o for o in bz or [] if o["key"][len(bfold):].startswith("d2/")]
    man = next((o for o in d2b if o["key"].endswith("d2_manifest.json")), None)
    if man:
        try:
            txt = get(BUCKET, man["key"]).decode("utf-8", "replace")
            r["bronze_d2_status"] = json.loads(txt).get("status", "")
            r["bronze_d2_source_files"] = " | ".join(dict.fromkeys(
                re.findall(r"[^\"/\\]+\.(?:xlsx|xls|xlsm|xlsb|csv)", txt, re.I)))[:300]
        except Exception as e:  # noqa: BLE001
            r["bronze_d2_status"] = f"manifest unreadable: {type(e).__name__}"
    pq = [o for o in d2b if o["key"].endswith(".parquet") and "/meta/" not in o["key"]]
    ca = [o for o in pq if "_ca" in o["key"].rsplit("/", 1)[-1].lower() and "irc" not in o["key"].lower()] or \
         sorted(pq, key=lambda o: -o["size"])[:1]
    st = {}
    if ca:
        r["bronze_ca_file"] = ca[0]["key"].rsplit("/", 1)[-1]
        try:
            st = stats(pd.read_parquet(io.BytesIO(get(BUCKET, ca[0]["key"]))))
        except Exception as e:  # noqa: BLE001
            st = {"note": f"could not read: {type(e).__name__}"}
    for f in ("rows", "lanes", "from_m", "to_m", "span_km", "km_per_lane", "gaps_over_1km", "max_gap_m", "sig"):
        r[f"bronze_{f}"] = st.get(f, "")

    # ---- SILVER
    folder, _ = silver_of(s)
    r["silver_folder"] = folder
    for t, pre in (("master_roughness_parent", "silver"), ("master_roughness_child_10m", "silver10m")):
        b, k = split(folder)
        try:
            df = pd.read_parquet(io.BytesIO(get(b, f"{k}/{t}.parquet")))
            if "threshold_name" in df.columns:            # every segment is written twice (CA + IRC twin)
                ca_rows = df["threshold_name"].astype(str).str.strip() == "As per CA"
                df = df[ca_rows] if ca_rows.any() else df
            st = stats(df, "start_chainage", "end_chainage", "lane" if "lane" in df else None)
            if pre == "silver" and "iri_value" in df:
                v = to_num(df["iri_value"]).dropna()
                st["sig"] = hashlib.md5((str(len(df)) + "|" + ",".join(f"{x:.3f}" for x in sorted(v))).encode()).hexdigest()[:10]
        except Exception as e:  # noqa: BLE001
            st = {"rows": 0, "note": f"{t}: {type(e).__name__}"}
        keep = ("rows", "lanes", "from_m", "to_m", "span_km", "km_per_lane", "gaps_over_1km", "max_gap_m", "sig") \
            if pre == "silver" else ("rows", "from_m", "to_m", "span_km", "gaps_over_1km", "max_gap_m")
        for f in keep:
            r[f"{pre}_{f}"] = st.get(f, "")
    return r, files, sheets_out


# ------------------------------------------------------------------ verdicts
def f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def close(a, b, tol=100):
    return a is not None and b is not None and abs(a - b) <= tol


def verdict(r):
    w = str(r["warning"])
    raw_ok, bz_ok = bool(r.get("raw_rows")), bool(r.get("bronze_rows"))
    rk, bk, sk = f(r.get("raw_span_km")), f(r.get("bronze_span_km")), f(r.get("silver_span_km"))
    if not r["raw_folder"]:
        where = f" (UPC found under {r['raw_in_other_cycles']})" if r["raw_in_other_cycles"] else ""
        base = f"RAW NOT IN S3 for this cycle{where}"
        return ("RAW_MISSING", base + (" - bronze exists, compare bronze vs silver" if bz_ok else " - no bronze either"))
    if not r["raw_d2_excels"]:
        return ("RAW_NO_D2", "raw folder has no Deliverable 2 Excel (roughness) - vendor upload incomplete")
    if not raw_ok:
        return ("RAW_D2_UNREADABLE", "Deliverable 2 Excel found but no chainage rows could be read - open raw_sheets.csv")

    if w in ("1", "4"):
        if rk is not None and rk < 1:
            return ("SHORT_IN_RAW", f"vendor Excel itself has only {rk} km ({r['raw_rows']} rows) - vendor data problem")
        if bk is not None and bk < max(1, 0.5 * (rk or 0)):
            return ("LOST_RAW_TO_BRONZE", f"raw {rk} km but bronze {bk} km - bronze must be re-run")
        if not bz_ok:
            return ("NO_BRONZE", f"raw {rk} km but no bronze CA rows - run bronze then silver")
        if sk is None or sk < max(1, 0.5 * (bk or 0)):
            return ("LOST_BRONZE_TO_SILVER", f"raw {rk} km, bronze {bk} km, silver {sk} km - silver must be rebuilt")
        return ("OK_NOW", f"raw {rk} km, bronze {bk} km, silver {sk} km - silver is full now, re-push only")

    if w == "2":
        if r.get("same_raw_file_as") or r.get("same_raw_data_as"):
            return ("SAME_IN_RAW", "vendor Excel has the same data as " + (r.get("same_raw_file_as") or r.get("same_raw_data_as"))
                    + " - vendor sent copied files")
        if r.get("same_bronze_as"):
            return ("COPIED_RAW_TO_BRONZE", "raw differs but bronze same as " + r["same_bronze_as"] + " - bronze picked wrong files")
        if r.get("same_silver_as"):
            return ("COPIED_BRONZE_TO_SILVER", "raw + bronze differ but silver same as " + r["same_silver_as"] + " - silver rebuild")
        return ("NOT_COPIED_NOW", "raw, bronze and silver all differ from the other surveys now - silver may already be fixed")

    # 3 / 3-other: chainage
    rf, rt, sf, st_ = f(r.get("raw_from_m")), f(r.get("raw_to_m")), f(r.get("silver_from_m")), f(r.get("silver_to_m"))
    gaps = f"; raw gaps > 1 km: {r.get('raw_gaps_over_1km')} (max {r.get('raw_max_gap_m')} m)"
    if close(rf, sf, 1000) and close(rt, st_, 1000):
        return ("SAME_AS_RAW", f"silver chainage {sf:.0f}-{st_:.0f} m = vendor Excel {rf:.0f}-{rt:.0f} m - vendor chainage" + gaps)
    bf, bt = f(r.get("bronze_from_m")), f(r.get("bronze_to_m"))
    if close(rf, bf, 1000) and close(rt, bt, 1000):
        return ("CHANGED_BRONZE_TO_SILVER", f"raw/bronze {rf}-{rt} m but silver {sf}-{st_} m" + gaps)
    return ("CHANGED_RAW_TO_BRONZE", f"raw {rf}-{rt} m, bronze {bf}-{bt} m, silver {sf}-{st_} m" + gaps)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", required=True)
    ap.add_argument("--all", default=os.path.join(HERE, "surveys", "all_prod_765.txt"))
    ap.add_argument("--out", required=True)
    ap.add_argument("--raw-roots", help="comma separated s3:// roots (default RAW_S3_ROOT + DHMS/NSV/WFM_Raw)")
    ap.add_argument("--max-mb", type=float, default=150)
    ap.add_argument("--workers", type=int, default=6)
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)

    surveys = []
    for line in open(a.list, encoding="utf-8"):
        if not line.strip() or line.startswith("#"):
            continue
        p = line.rstrip("\n").split("\t")
        surveys.append({"warning": p[0], "zone": p[1].upper(), "phase": p[2], "cycle": p[3], "upc": p[4],
                        "survey_upc": "" if p[5] == "-" else p[5], "wrong": p[6] if len(p) > 6 else ""})
    have = {key_of(s["upc"], s["phase"], s["cycle"]) for s in surveys}
    ch_upcs = {key_of(s["upc"], 0, 0)[0] for s in surveys if s["warning"] == "3"}
    for s in read_surveys(a.all):                       # the other cycles of chainage-warning UPCs
        if key_of(s["upc"], 0, 0)[0] in ch_upcs and key_of(s["upc"], s["phase"], s["cycle"]) not in have:
            surveys.append({**s, "warning": "3-other", "wrong": "other cycle of a chainage-warning UPC (for comparison)"})
            have.add(key_of(s["upc"], s["phase"], s["cycle"]))
    print(f"{len(surveys)} surveys to trace", flush=True)

    roots = [x.strip() for x in (a.raw_roots or "").split(",") if x.strip()] or \
        [x for x in (raw_root_from_env(), f"s3://{BUCKET}/DHMS/NSV/WFM_Raw/") if x]
    raw_idx = {}
    for root in roots:
        try:
            raw_idx[root] = index_raw(root)
            print(f"raw root {root[:90]}: {len(raw_idx[root])} UPC folders", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"raw root {root[:90]}: NOT READABLE ({type(e).__name__}: {str(e)[:100]})", flush=True)

    rows, files, sheets = [], [], []
    with ThreadPoolExecutor(a.workers) as ex:
        futs = [ex.submit(trace, s, raw_idx, a.max_mb) for s in surveys]
        for i, fu in enumerate(futs, 1):
            try:
                r, fl, sh = fu.result()
            except Exception as e:  # noqa: BLE001
                s = surveys[i - 1]
                r, fl, sh = {**{k: s[k] for k in ("warning", "zone", "phase", "cycle", "upc", "survey_upc")},
                             "error": f"{type(e).__name__}: {str(e)[:200]}"}, [], []
            rows.append(r)
            files += fl
            sheets += sh
            print(f"  {i}/{len(surveys)}  {r['upc']} P{r['phase']}C{r['cycle']}  raw rows {r.get('raw_rows', '-')}  "
                  f"bronze rows {r.get('bronze_rows', '-')}  silver rows {r.get('silver_rows', '-')}", flush=True)

    df = pd.DataFrame(rows)
    # same data in other UPCs, per layer (only between DIFFERENT UPCs)
    df["k"] = [key_of(u, 0, 0)[0] for u in df["upc"]]
    df["lbl"] = df["upc"] + " P" + df["phase"].astype(str) + "C" + df["cycle"].astype(str)
    for col, out in (("raw_d2_etags", "same_raw_file_as"), ("raw_sig", "same_raw_data_as"),
                     ("bronze_sig", "same_bronze_as"), ("silver_sig", "same_silver_as")):
        df[out] = ""
        if col not in df:
            continue
        for v, g in df[df[col].astype(str).str.len() > 3].groupby(col):
            if g["k"].nunique() > 1:
                for i in g.index:
                    df.at[i, out] = ", ".join(g.loc[g["k"] != df.at[i, "k"], "lbl"])[:300]
    vv = [verdict(r) if not r.get("error") else ("ERROR", r["error"]) for r in df.to_dict("records")]
    df["verdict"], df["explanation"] = [v[0] for v in vv], [v[1] for v in vv]
    df["problem_starts_in"] = df["verdict"].map(lambda v: "vendor / raw Excel" if v in (
        "RAW_MISSING", "RAW_NO_D2", "SHORT_IN_RAW", "SAME_IN_RAW", "SAME_AS_RAW") else
        "bronze" if v in ("LOST_RAW_TO_BRONZE", "COPIED_RAW_TO_BRONZE", "CHANGED_RAW_TO_BRONZE", "NO_BRONZE") else
        "silver" if v in ("LOST_BRONZE_TO_SILVER", "COPIED_BRONZE_TO_SILVER", "CHANGED_BRONZE_TO_SILVER") else
        "none now" if v in ("OK_NOW", "NOT_COPIED_NOW") else "check")
    first = ["warning", "zone", "phase", "cycle", "upc", "survey_upc", "verdict", "problem_starts_in", "explanation",
             "what_looks_wrong", "same_raw_file_as", "same_raw_data_as", "same_bronze_as", "same_silver_as"]
    df = df.drop(columns=["k", "lbl"])
    df = df[[c for c in first if c in df] + [c for c in df.columns if c not in first]]
    df.sort_values(["warning", "upc", "phase", "cycle"]).to_csv(os.path.join(a.out, "warn_trace.csv"), index=False)
    pd.DataFrame(files).to_csv(os.path.join(a.out, "files.csv"), index=False)
    pd.DataFrame(sheets).to_csv(os.path.join(a.out, "raw_sheets.csv"), index=False)

    lines = [f"raw roots: {', '.join(r[:90] for r in roots)}", f"surveys traced: {len(df)}", ""]
    for w, g in df.groupby("warning"):
        lines.append(f"warning {w}: {len(g)}  " + str(g["verdict"].value_counts().to_dict()))
    lines += ["", "problem starts in: " + str(df["problem_starts_in"].value_counts().to_dict()), ""]
    for _, r in df.sort_values(["warning", "upc"]).iterrows():
        lines.append(f"[{r['warning']}] {r['upc']} P{r['phase']}C{r['cycle']}  {r['verdict']}: {r['explanation']}")
    open(os.path.join(a.out, "summary.txt"), "w", encoding="utf-8").write("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
