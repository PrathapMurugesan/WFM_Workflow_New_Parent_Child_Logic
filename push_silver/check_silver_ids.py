"""Read-only: do the silver ids (S3) of a survey match the database ids and udm_defect_reference?

For every survey of the list and every status table (roughness / rutting parent, ravelling, pothole, cracking CA):
  silver   rows, breached rows, the id tag the silver keys carry (_P1C1 / _P1_C1 / none), a sample key
  db       rows of the survey in the master table and their tag (rows of the UPC whose id has this phase/cycle)
  refs     udm_defect_reference rows of the table's collection for the UPC + this phase/cycle
  match    silver keys found in udm_defect_reference as they are, and after --prefix-ids (what push.py wrote)
Verdict per survey:
  OK               silver keys match the references as they are
  SILVER_NO_TAG    silver keys only match after the _P<p>C<c> tag is added -> silver in S3 is older than prod
  NO_REFERENCES    the database has breached rows but udm_defect_reference has none for this survey
  MISMATCH         neither form matches - look at the sample keys
  + REFS_MISSING   added when a table has fewer references than breached silver rows (e.g. pothole 0/310): DHMS did
                   not create references for those defects (not a silver id problem)

    python check_silver_ids.py --surveys surveys/gandhinagar_13.txt [--out reports/gandhinagar_ids.csv]
Nothing is written to the database (READ ONLY session). udm_defect_reference is read once for all UPCs.
"""
import argparse
import copy
import csv
import re

import pandas as pd
from sqlalchemy import text

from batch_push import read_surveys, silver_of
from dhms_push import config
from dhms_push.id_prefix import prefix_ids
from dhms_push.silver import read_silver
from dhms_push.survey import survey_of
from dhms_push.upc_override import override_upc

# db / silver table, silver key matched to udm_defect_reference.defect_id, collections (gold ris_view config)
STATUS = [
    ("master_roughness_parent", "defect_id", ["roughness_parent"]),
    ("master_rutting_parent", "defect_id", ["rutting_parent"]),
    ("master_ravelling", "id", ["ravelling_parent", "ravelling_child_ca"]),
    ("master_pothole", "id", ["pothole_child_ca"]),
    ("master_cracking_as_per_ca", "id", ["cracking_child_ca"]),
]
TAG = re.compile(r"_P\d_?C\d")


def keys(series):
    s = series.dropna().astype(str).str.strip()
    return set(s[s != ""].str.replace(r"^(-?\d+)\.0+$", r"\1", regex=True))


def tag_of(values):
    tags = {(TAG.search(v).group(0) if TAG.search(v) else "none") for v in list(values)[:2000]}
    return "/".join(sorted(tags)) or "-"


def breached(df):
    if df is None or "breach_flag" not in df.columns:
        return None
    return int(df["breach_flag"].astype(str).str.strip().str.lower().isin(["1", "1.0", "true"]).sum())


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--surveys", required=True, help="zone phase cycle upc [survey_upc] per line")
    ap.add_argument("--out", default="reports/check_silver_ids.csv")
    a = ap.parse_args()

    surveys = read_surveys(a.surveys)
    db = config.load_db_settings()
    rows, verdicts = [], []
    with config.get_engine(db).connect() as c:
        c.execute(text("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY"))
        print(f"db {db.name} | {len(surveys)} surveys | reading udm_defect_reference for their UPCs (one scan) ...",
              flush=True)
        pats = sorted({re.sub(r"[-/\s]+", "_", s["upc"]).upper() + "%" for s in surveys})
        ref = pd.read_sql(text(f"SELECT defect_collection, defect_id FROM {db.schema}.udm_defect_reference "
                               f"WHERE defect_id LIKE ANY(:p)"), c, params={"p": pats})
        ref["defect_id"] = ref["defect_id"].astype(str).str.strip()
        print(f"  {len(ref):,} references found\n", flush=True)
        fetched = {p[:-1] for p in pats}                   # UPC prefixes already read from udm_defect_reference

        for i, s in enumerate(surveys, 1):
            upc, ph, cy = s["upc"], s["phase"], s["cycle"]
            ukey = re.sub(r"[-/\s]+", "_", upc).upper()
            # the folder the push read: UPC folder first, then the survey UPC folder (batch_push.silver_of); a UPC
            # folder without status tables (e.g. an old empty one) falls back to the survey UPC folder
            folder, _ = silver_of(s)
            frames = {t: read_silver(folder, t)[0] for t, _, _ in STATUS}
            if s.get("survey_upc") and all(df is None for df in frames.values()):
                su = s["survey_upc"].split(";")[0]
                folder, _ = silver_of({**s, "upc": su, "survey_upc": ""})
                frames = {t: read_silver(folder, t)[0] for t, _, _ in STATUS}
            if s.get("survey_upc"):
                # silver of another (e.g. combined) survey UPC, pushed with push.py --upc: write its UPC as this
                # UPC in the id columns, the same way the push did (upc_override.py); no-op when it is this UPC
                old = survey_of(frames, folder)["upc"]
                if old and re.sub(r"[^0-9A-Z]", "", old.upper()) != re.sub(r"[^0-9A-Z]", "", upc.upper()):
                    override_upc(frames, old, upc)
                    print(f"  note: silver of survey UPC {old}, ids read as {upc} (like push.py --upc)")
            tagged = copy.deepcopy(frames)
            prefix_ids(tagged, {"upc": upc, "phase": ph, "cycle": cy})
            print(f"[{i}/{len(surveys)}] {upc} P{ph}C{cy}  silver {folder}")
            # multi-stretch survey: the ids of each stretch carry the stretch's own UPC (N_03010_04003_MP_P2C1_...)
            # -> references of every UPC found in the silver ids belong to this survey too (fetched once each)
            pre = {ukey}
            for t, key, _ in STATUS:
                df = tagged[t]
                if df is not None and key in df.columns:
                    pre |= {m.group(1) for m in (re.match(r"^(.+?)_P\d_?C\d(?:_|$)", k) for k in keys(df[key])) if m}
            new = sorted(p for p in pre if p not in fetched)
            if new:
                more = pd.read_sql(text(f"SELECT defect_collection, defect_id FROM {db.schema}.udm_defect_reference "
                                        f"WHERE defect_id LIKE ANY(:p)"), c, params={"p": [p + "%" for p in new]})
                more["defect_id"] = more["defect_id"].astype(str).str.strip()
                ref = pd.concat([ref, more], ignore_index=True).drop_duplicates()
                fetched.update(new)
                print(f"  note: stretch UPC(s) in the silver ids: {', '.join(new)} - {len(more):,} references added")
            cyc_re = re.compile(rf"^(?:{'|'.join(re.escape(p) for p in sorted(pre))})_P{ph}_?C{cy}(_|$)")
            s_refs = s_as = s_pre = s_br = 0
            for table, key, colls in STATUS:
                df = frames[table]
                r = ref[ref["defect_collection"].isin(colls)]
                r_keys = {k for k in r["defect_id"] if cyc_re.match(k)}
                ucol = "upc"
                dbn = c.execute(text(f"SELECT count(*) FROM {db.schema}.{table} WHERE {ucol} = :u "
                                     f"AND id ~ :t"), {"u": upc, "t": rf"_P{ph}_?C{cy}_"}).scalar()
                if df is None or key not in df.columns:
                    sk, pk = set(), set()
                else:
                    sk, pk = keys(df[key]), keys(tagged[table][key])
                row = {"upc": upc, "phase": ph, "cycle": cy, "table": table,
                       "silver_rows": 0 if df is None else len(df), "silver_breached": breached(df),
                       "silver_tag": tag_of(sk), "db_rows": dbn, "refs": len(r_keys),
                       "match_as_is": len(sk & r_keys), "match_after_tag": len(pk & r_keys),
                       "sample_silver": next(iter(sorted(sk)), ""), "sample_ref": next(iter(sorted(r_keys)), "")}
                rows.append(row)
                s_refs += row["refs"]; s_as += row["match_as_is"]; s_pre += row["match_after_tag"]
                s_br += row["silver_breached"] or 0
                print(f"   {table:27s} silver {row['silver_rows']:>7,} breached {str(row['silver_breached']):>6s} "
                      f"tag {row['silver_tag']:8s} | db {dbn:>7,} | refs {row['refs']:>6,} | match as-is "
                      f"{row['match_as_is']:>6,} after-tag {row['match_after_tag']:>6,}")
                print(f"   {'':27s} silver e.g. {row['sample_silver'][:60]}  ref e.g. {row['sample_ref'][:60]}")
            if s_refs == 0:
                v = "NO_REFERENCES" if s_br else "NO_BREACHES"
            elif s_as >= s_refs:
                v = "OK"
            elif s_pre >= s_refs:
                v = "SILVER_NO_TAG"
            else:
                v = f"MISMATCH (as-is {s_as}/{s_refs}, after tag {s_pre}/{s_refs})"
            short = [f"{r['table'].replace('master_', '')} {r['refs']}/{r['silver_breached']}"
                     for r in rows[-len(STATUS):] if (r["silver_breached"] or 0) > r["refs"]]
            if short and v != "NO_REFERENCES":
                v += f" + REFS_MISSING ({', '.join(short)} refs/breached)"
            verdicts.append((upc, ph, cy, v))
            print(f"   => {v}\n", flush=True)

    with open(a.out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    print("SUMMARY")
    for upc, ph, cy, v in verdicts:
        print(f"  {upc:20s} P{ph}C{cy}  {v}")
    print(f"\ndetail: {a.out}")


if __name__ == "__main__":
    main()
