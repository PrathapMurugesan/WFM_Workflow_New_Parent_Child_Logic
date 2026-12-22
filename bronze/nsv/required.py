"""New-format WFM input contract. Optional inputs never determine success."""
import os


def usable_sheet(manifest, workbook, sheet):
    for key, wb in manifest.get("workbooks", {}).items():
        if key != workbook and wb.get("variant_of") != workbook and not key.startswith(workbook + "__"):
            continue
        for name, item in wb.get("sheets", {}).items():
            if name == sheet or item.get("variant_of") == sheet or name.startswith(sheet + "__"):
                # A fuzzy match to the other standard (or a generic Sheet1) is not a valid D2 comparison.
                from nsv.matching import normalize_name
                if workbook == "comparison":
                    std = sheet.rsplit("_", 1)[-1]
                    if "comparisonasper" + std not in normalize_name(item.get("sheet_name", ""), False):
                        continue
                if workbook == "ris" and item.get("sheet_name") and "pavementtype" not in normalize_name(item["sheet_name"], False):
                    continue
                if workbook == "defect_report" and item.get("sheet_name") and "datasheet" not in normalize_name(item["sheet_name"], False):
                    continue
                if item.get("status") == "saved" and item.get("empty_check", {}).get("has_data"):
                    return True
    return False


def required_errors(manifest):
    d = manifest["deliverable"]
    if d == "d1":
        return []                       # D1 optional: extracted if delivered, never used (pavement type from D4)
    if d == "d4":
        return [] if usable_sheet(manifest, "defect_report", "data_sheet") else ["D4 Defect Report Data Sheet missing/unusable"]
    if d == "d2":
        standard = os.environ.get("NSV_D2_STANDARD", "").strip().upper()
        if standard not in ("", "CA", "IRC"):
            return ["NSV_D2_STANDARD must be CA or IRC"]
        found = {s: usable_sheet(manifest, "comparison", "comparison_" + s.lower()) for s in ("CA", "IRC")}
        if standard:
            return [] if found[standard] else [f"D2 Comparison as per {standard} missing/unusable"]
        return [] if any(found.values()) else ["D2 CA/IRC comparison missing/unusable"]
    return []
