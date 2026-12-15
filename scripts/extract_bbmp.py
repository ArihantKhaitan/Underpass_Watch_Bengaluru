"""Extract BBMP's 2020-21 list of flood-vulnerable points (with coordinates) to CSV.

Source: BBMP Storm Water Drain dept., "List of vulnerable points identified for the
year 2020-21" (18.5.2020), published by Citizen Matters:
https://citizenmatters.in/wp-content/uploads/2020/06/SWD-Vul-lat-long-details-18.5.2020-1.pdf

  .venv\\Scripts\\python.exe -m pip install -r requirements-data.txt
  .venv\\Scripts\\python.exe scripts\\extract_bbmp.py

Writes data/raw/bbmp_vulnerable_points.csv. Rows whose coordinates are missing or fall
outside Bengaluru are kept but flagged in `problem`, and are never used for matching.
"""
from __future__ import annotations

import csv
import re
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
URL = "https://citizenmatters.in/wp-content/uploads/2020/06/SWD-Vul-lat-long-details-18.5.2020-1.pdf"
PDF = ROOT / "data" / "raw" / "bbmp" / "SWD-Vul-lat-long-details-18.5.2020.pdf"
OUT = ROOT / "data" / "raw" / "bbmp_vulnerable_points.csv"
BBOX = (12.80, 77.38, 13.25, 77.85)
FIELDS = ["zone", "category", "sl_no", "location", "lat", "lon", "buffer_m", "remarks", "problem"]


def _clean(cell) -> str:
    return re.sub(r"\s+", " ", cell or "").strip()


def _last_line(cell) -> str:
    """Header text sometimes merges into the first data row: 'Sl. No.\\n3' -> '3'."""
    return (cell or "").split("\n")[-1].strip()


def parse(pdf_path: Path) -> list[dict]:
    import pdfplumber

    rows, zone, category = [], "", ""
    with pdfplumber.open(pdf_path) as pdf:
        # Zone headings sit partly outside the tables, and some sections have none, so read
        # the a)/b) headings in order from the page text and note which zone each belongs to.
        sections, text_zone, prev = [], "", ""
        for page in pdf.pages:
            for line in (page.extract_text() or "").split("\n"):
                line = line.strip()
                if re.fullmatch(r"[A-Z .&]+ZONE", line):
                    text_zone, prev = line.title(), ""
                elif re.match(r"[ab]\)\s*(Severely|Moderately)", line):
                    kind = "severe" if "Severely" in line else "moderate"
                    if kind == "severe" and prev == "moderate":
                        text_zone = ""                 # new section, PDF gives no zone name
                    sections.append(text_zone or "(zone not named in PDF)")
                    prev = kind
        sec = iter(sections)
        for page in pdf.pages:
            for table in page.extract_tables():
                for r in table:
                    r = list(r) + [None] * (7 - len(r))
                    first = _clean(r[0])
                    if re.fullmatch(r"[A-Z .&]+ZONE", first):
                        continue                          # zone comes from `sections`
                    low = first.lower()
                    if "severely vulnerable" in low or "moderately vulnerable" in low:
                        category = "severe" if "severely" in low else "moderate"
                        zone = next(sec, "(zone not named in PDF)")
                        continue
                    sl = _last_line(r[0])
                    if not sl.isdigit():
                        continue                          # header rows
                    loc = r[1] or ""
                    if loc.startswith("Vulnerable Locations"):
                        loc = loc.split("\n", 1)[-1]
                    lat_s, lon_s = _clean(r[2]), _clean(r[3])
                    buf_s = _last_line(r[4])
                    buf_digits = re.sub(r"\D", "", buf_s.split("(")[0])
                    remarks = r[5] or ""
                    if remarks.startswith("Remarks"):
                        remarks = remarks.split("\n", 1)[-1]
                    row = {"zone": zone, "category": category, "sl_no": sl, "location": _clean(loc),
                           "lat": lat_s, "lon": lon_s, "buffer_m": buf_digits,
                           "remarks": _clean(remarks), "problem": ""}
                    problems = []
                    try:
                        lat, lon = float(lat_s), float(lon_s)
                        if not (BBOX[0] <= lat <= BBOX[2] and BBOX[1] <= lon <= BBOX[3]):
                            problems.append("coordinates outside Bengaluru (typo in source?)")
                    except ValueError:
                        problems.append("no coordinates in source")
                    if not buf_digits:
                        problems.append("no buffer radius")
                    elif not re.fullmatch(r"\d+\s*M?", buf_s.replace("(m)", "").strip(), re.I):
                        problems.append(f"buffer cell garbled in PDF text: '{buf_s}'")
                    if not category:
                        problems.append("no category heading")
                    row["problem"] = "; ".join(problems)
                    rows.append(row)
    return rows


def main() -> int:
    if not PDF.exists():
        PDF.parent.mkdir(parents=True, exist_ok=True)
        print(f"downloading {URL}")
        r = httpx.get(URL, timeout=60, follow_redirects=True)
        r.raise_for_status()
        PDF.write_bytes(r.content)
    rows = parse(PDF)
    with OUT.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    ok = [r for r in rows if not r["problem"]]
    print(f"{len(rows)} points ({sum(r['category'] == 'severe' for r in rows)} severe, "
          f"{sum(r['category'] == 'moderate' for r in rows)} moderate); "
          f"{len(rows) - len(ok)} flagged -> {OUT.relative_to(ROOT)}")
    for r in rows:
        if r["problem"]:
            print(f"  flagged: {r['zone']} #{r['sl_no']} {r['location'][:45]}: {r['problem']}")
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
