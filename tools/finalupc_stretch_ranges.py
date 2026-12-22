"""READ-ONLY: km / GPS range of every stretch (S1/S2/S3 tag in the ids) of the surveys still pushed under a UPC other
than the Status_List Final_UPC(as_per_mapped_1), matched against master_upc_project (start/end GPS, length) of the
target UPCs -> proposed lines for tools/finalupc_stretch_map.csv (then apply_finalupc.py dry run / --apply).

Source: prod master_roughness_parent (1 km blocks, active rows) of the pushed UPC + phase/cycle.
Match: for each stretch, distance (km) between its two ends and the master start/end points of each target UPC
(either direction) + length difference; the survey dates from the Status_List are printed as a second check.

  python tools/finalupc_stretch_ranges.py
"""

import math
import re
import sys
from pathlib import Path

import pandas as pd
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "push_silver"))
from dhms_push import config  # noqa: E402

# pushed UPC, phase, cycle -> {target UPC: Status_List S_No / survey dates}
CASES = [
    ("N/05012/04004/PB", 1, 1, {"N/05012/02006/PB": "S_No 66, 2025-03-01", "N/05012/03001/PB": "S_No 64, 2025-02-20",
                                "N/05012/04001/PB": "S_No 61, 2025-02-19"}),
    ("N/05012/04004/PB", 1, 2, {"N/05012/02006/PB": "S_No 84, 2025-11-10", "N/05012/03001/PB": "S_No 140, 2025-11-15/16",
                                "N/05012/04001/PB": "S_No 141, 2025-11-27"}),
    ("N/02004/13002/AP", 1, 1, {"N/02004/13002/AP": "S_No 212 (stays)", "N/02004/13001/AP": "S_No 211"}),
    ("N/02009/09001/MH", 2, 1, {"N/02009/09001/MH": "S_No 362, 2026-03-27/28", "N/02009/10001/MH": "S_No 353, 2026-03-28"}),
    ("N/01007/04001/DL", 1, 1, {"N/01007/04002/DL": "S_No 19 (whole survey)"}),
    ("N/01007/04001/DL", 1, 2, {"N/01007/04002/DL": "S_No 90 (whole survey)"}),
]
T = "master_roughness_parent"


def key(u):
    return re.sub(r"[^A-Z0-9]", "", str(u).upper())


def km(a, b, c, d):
    if any(v is None or (isinstance(v, float) and math.isnan(v)) for v in (a, b, c, d)):
        return float("nan")
    p = math.pi / 180
    h = math.sin((c - a) * p / 2) ** 2 + math.cos(a * p) * math.cos(c * p) * math.sin((d - b) * p / 2) ** 2
    return 12742 * math.asin(math.sqrt(h))


def main():
    pd.set_option("display.width", 250); pd.set_option("display.max_columns", 30)
    dbs = config.load_db_settings(); sch = dbs.schema
    eng = config.get_engine(dbs)
    out = []
    with eng.connect() as c:
        c.execute(text("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY"))
        cols = set(pd.read_sql(text("SELECT column_name FROM information_schema.columns WHERE table_schema = :s AND table_name = :t"),
                               c, params={"s": sch, "t": T}).column_name)
        want = [x for x in ["id", "parent_id", "upc", "start_chainage", "end_chainage", "start_lat", "start_long", "end_lat",
                            "end_long", "nh_number", "lane", "side", "datetime", "observed_at"] if x in cols]
        mup = pd.read_sql(text(f"SELECT * FROM {sch}.master_upc_project"), c)
        mup["k"] = mup["upc"].map(key)
        lng = "start_lng" if "start_lng" in mup.columns else "start_long"
        elng = "end_lng" if "end_lng" in mup.columns else "end_long"
        for old, p, cy, targets in CASES:
            print(f"\n{'=' * 100}\n{old}  P{p}C{cy}  ->  {', '.join(targets)}")
            d = pd.read_sql(text(f"SELECT {', '.join(x + '::text AS ' + x if x in ('datetime', 'observed_at') else x for x in want)} "
                                 f"FROM {sch}.{T} WHERE upc = :u AND id ~ :pc AND NOT coalesce(is_deleted, false)"),
                            c, params={"u": old, "pc": f"_P{p}_?C{cy}(_|$)"})
            if d.empty:
                print(f"  no active {T} rows for {old} P{p}C{cy} in prod"); continue
            tag = d["id"].str.extract(r"_(S\d)_", expand=False)
            if "parent_id" in d:
                tag = tag.fillna(d["parent_id"].astype(str).str.extract(r"_(S\d)_", expand=False))
            d["stretch"] = tag.fillna("*")
            for x in ["start_chainage", "end_chainage", "start_lat", "start_long", "end_lat", "end_long"]:
                if x in d:
                    d[x] = pd.to_numeric(d[x], errors="coerce")
            dt = "datetime" if "datetime" in d else ("observed_at" if "observed_at" in d else None)
            st = []
            for s, g in d.groupby("stretch"):
                a = g.loc[g["start_chainage"].idxmin()] if g["start_chainage"].notna().any() else g.iloc[0]
                b = g.loc[g["end_chainage"].idxmax()] if g["end_chainage"].notna().any() else g.iloc[-1]
                st.append(dict(stretch=s, rows=len(g), km_from=round(g["start_chainage"].min() / 1000, 3),
                               km_to=round(g["end_chainage"].max() / 1000, 3),
                               length_km=round((g["end_chainage"].max() - g["start_chainage"].min()) / 1000, 2),
                               a_lat=a.get("start_lat"), a_lon=a.get("start_long"), b_lat=b.get("end_lat"), b_lon=b.get("end_long"),
                               nh="|".join(sorted(set(g["nh_number"].dropna().astype(str)))) if "nh_number" in g else "",
                               dates=(f"{g[dt].dropna().str[:10].min()} .. {g[dt].dropna().str[:10].max()}" if dt else "")))
            S = pd.DataFrame(st)
            print("  stretches in prod:\n" + "\n".join("    " + l for l in S.to_string(index=False).splitlines()))
            M = mup[mup["k"].isin({key(t) for t in targets})]
            mk = [x for x in ["upc", "project_name", "length_km", "start_lat", lng, "end_lat", elng, "is_active"] if x in M.columns]
            print("  master_upc_project:\n" + ("\n".join("    " + l for l in M[mk].to_string(index=False).splitlines()) if len(M) else "    NONE of the targets is in master"))
            missing = [t for t in targets if key(t) not in set(M["k"])]
            if missing:
                print(f"  NOT IN MASTER: {', '.join(missing)}  -> cannot move there yet")
            for t, info in targets.items():
                print(f"    {t}: Status_List {info}")
            if S["stretch"].eq("*").all() and len(targets) > 1:
                print("  !! no stretch tags in the ids -> cannot split by tag; needs a km split")
            for _, s in S.iterrows():
                best = []
                for _, m in M.iterrows():
                    ma, mo, mb, me = (pd.to_numeric(m.get(x), errors="coerce") for x in ["start_lat", lng, "end_lat", elng])
                    dist = min(km(s.a_lat, s.a_lon, ma, mo) + km(s.b_lat, s.b_lon, mb, me),
                               km(s.a_lat, s.a_lon, mb, me) + km(s.b_lat, s.b_lon, ma, mo))
                    ln = pd.to_numeric(m.get("length_km"), errors="coerce")
                    best.append((dist, abs(s.length_km - ln) if pd.notna(ln) else float("nan"), m["upc"]))
                best.sort(key=lambda x: (math.isnan(x[0]), x[0]))
                txt = " | ".join(f"{u}: ends {dd:.1f} km off, length diff {ld:.1f} km" for dd, ld, u in best)
                pick = best[0][2] if best and not math.isnan(best[0][0]) else None
                sure = pick and best[0][0] < 15 and (len(best) == 1 or math.isnan(best[1][0]) or best[1][0] - best[0][0] > 10)
                print(f"  {s.stretch}: {txt or 'no master target'}  => {pick or '?'}{'' if sure else '   (CHECK - not clear)'}")
                if pick:
                    out.append(dict(old_upc=old, phase=p, cycle=cy, stretch=s.stretch, new_upc=pick,
                                    list_rows=(re.findall(r"S_No (\d+)", targets.get(pick, "")) or [""])[0], note=f"{s.stretch} km {s.km_from}-{s.km_to}"
                                    + ("" if sure else " CHECK"), ends_km_off=round(best[0][0], 1)))
    if out:
        o = pd.DataFrame(out)
        print(f"\n{'=' * 100}\nPROPOSED finalupc_stretch_map.csv lines (stretches that stay on the same UPC are left out):")
        o = o[o.old_upc.map(key) != o.new_upc.map(key)]
        print(o.drop(columns="ends_km_off").to_csv(index=False))
    print("READ-ONLY - nothing changed.")


if __name__ == "__main__":
    main()
