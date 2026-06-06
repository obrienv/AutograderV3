"""build_results_xlsx.py

Joins inputs/roster.xlsx with outputs/class_summary.csv to produce
outputs/class_results.xlsx with two sheets:

  Sheet 1 'Results' — one row per roster student:
    First Name | Last Name | Student ID | Version | Score | Max | %
    | Right | Wrong | Needs Review | Status
    Rows colour-coded:
      green   = clean match
      yellow  = roster_match was partial (id or name only)
      orange  = score < 40%
      pink    = no paper submitted, or no identity could be resolved

  Sheet 2 'Discrepancies':
    - Roster students with no paper in class_summary
    - Duplicate paper rows (same student_id appears twice in CSV)
    - CSV rows with blank student_id
    - Papers whose state/identity/*.json has roster_match.status != 'match'

Run:
    python scripts/build_results_xlsx.py

No API calls. Idempotent: re-running overwrites outputs/class_results.xlsx.
"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter


REPO_ROOT = Path(__file__).resolve().parent.parent
ROSTER_PATH = REPO_ROOT / "inputs" / "roster.xlsx"
CSV_PATH = REPO_ROOT / "outputs" / "class_summary.csv"
IDENTITY_DIR = REPO_ROOT / "state" / "identity"
OUT_PATH = REPO_ROOT / "outputs" / "class_results.xlsx"


def load_roster() -> list[dict]:
    wb = openpyxl.load_workbook(str(ROSTER_PATH), data_only=True)
    ws = wb[wb.sheetnames[0]]
    out: list[dict] = []
    for row in ws.iter_rows(values_only=True):
        if not row or not row[2]:
            continue
        out.append({
            "last": (row[0] or "").strip(),
            "first": (row[1] or "").strip(),
            "sid": (row[2] or "").strip().lower(),
            "notes": (row[5] or "").strip() if row[5] else "",
        })
    return out


def load_csv() -> list[dict]:
    with CSV_PATH.open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def load_identity_status() -> dict[str, tuple[str, str]]:
    """Return {student_id: (status, via)} for every identity JSON."""
    out: dict[str, tuple[str, str]] = {}
    for p in IDENTITY_DIR.glob("*.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        rm = d.get("roster_match", {}) or {}
        sid = rm.get("matched_id") or ""
        if sid:
            out[sid] = (rm.get("status") or "", rm.get("via") or "")
    return out


def dedup_csv_by_sid(rows: list[dict]) -> tuple[dict[str, dict], dict[str, list[dict]]]:
    """Return (preferred_row_by_sid, duplicates_by_sid).
    Prefers Scan-named filenames over test-named ones when an ID
    appears twice."""
    preferred: dict[str, dict] = {}
    dupes: dict[str, list[dict]] = {}
    for r in rows:
        sid = r["student_id"]
        if not sid:
            continue
        if sid not in preferred:
            preferred[sid] = r
            continue
        prev = preferred[sid]
        dupes.setdefault(sid, [prev]).append(r)
        if r["source_filename"].startswith("Scan -") and not prev[
            "source_filename"
        ].startswith("Scan -"):
            preferred[sid] = r
    return preferred, dupes


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass

    roster = load_roster()
    csv_rows = load_csv()
    identity_status = load_identity_status()
    csv_by_sid, duplicates = dedup_csv_by_sid(csv_rows)
    no_sid_rows = [r for r in csv_rows if not r["student_id"]]

    # ---------- Build workbook ----------
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Results"

    headers = [
        "First Name", "Last Name", "Student ID", "Version",
        "Score", "Max Score", "Percent",
        "Right", "Wrong", "Needs Review", "Status",
    ]
    ws.append(headers)

    header_fill = PatternFill("solid", fgColor="1F4E78")
    header_font = Font(bold=True, color="FFFFFF")
    thin = Side(border_style="thin", color="808080")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    for c in ws[1]:
        c.fill = header_fill
        c.font = header_font
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = border

    absent_fill = PatternFill("solid", fgColor="FFE0E0")
    partial_fill = PatternFill("solid", fgColor="FFF2CC")
    ok_fill = PatternFill("solid", fgColor="E2EFDA")
    low_fill = PatternFill("solid", fgColor="FCE4D6")

    roster_sorted = sorted(
        roster, key=lambda r: (r["last"].lower(), r["first"].lower())
    )

    for r in roster_sorted:
        sid = r["sid"]
        csv_row = csv_by_sid.get(sid)
        if csv_row is None:
            ws.append([
                r["first"], r["last"], sid, "", "", "", "", "", "", "",
                "No paper submitted",
            ])
            for c in ws[ws.max_row]:
                c.fill = absent_fill
                c.border = border
            continue

        status_label = "OK"
        id_match_status, id_match_via = identity_status.get(sid, ("", ""))
        if id_match_status == "partial":
            status_label = f"Match: partial ({id_match_via})"
        elif id_match_status == "no_match":
            status_label = "Match: no_match"

        score = float(csv_row["score"])
        max_score = float(csv_row["max_score"])
        pct = float(csv_row["percent"])

        ws.append([
            r["first"], r["last"], sid, csv_row["version"],
            score, max_score, pct,
            int(csv_row["right"]),
            int(csv_row["wrong"]),
            int(csv_row["needs_review_count"]),
            status_label,
        ])
        row_cells = ws[ws.max_row]
        fill = ok_fill
        if id_match_status and id_match_status != "match":
            fill = partial_fill
        elif pct < 40:
            fill = low_fill
        for c in row_cells:
            c.fill = fill
            c.border = border
        for col_idx in (3, 4, 5, 6, 7, 8, 9, 10):
            row_cells[col_idx - 1].alignment = Alignment(horizontal="center")

    # Trailing rows for papers whose identity wasn't resolved
    for r in no_sid_rows:
        ws.append([
            "?", "?", "", r["version"],
            float(r["score"]), float(r["max_score"]), float(r["percent"]),
            int(r["right"]), int(r["wrong"]),
            int(r["needs_review_count"]),
            f'No identity ({r["source_filename"]})',
        ])
        for c in ws[ws.max_row]:
            c.fill = absent_fill
            c.border = border

    widths = [16, 18, 13, 9, 8, 10, 9, 7, 7, 14, 32]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A2"

    # ---------- Discrepancies sheet ----------
    ws2 = wb.create_sheet("Discrepancies")
    ws2.append(["Type / ID", "Detail"])
    for c in ws2[1]:
        c.font = header_font
        c.fill = header_fill
        c.alignment = Alignment(horizontal="center")

    roster_sids = {r["sid"] for r in roster}
    csv_sids = set(csv_by_sid)
    absent = sorted(roster_sids - csv_sids)
    partials = [
        (sid, st, via) for sid, (st, via) in identity_status.items()
        if st and st != "match"
    ]

    section_font = Font(bold=True)

    def section(title: str, count_str: str) -> None:
        ws2.append(["", ""])
        ws2.append([title, count_str])
        cell = ws2.cell(row=ws2.max_row, column=1)
        cell.font = section_font

    section("Roster students with no paper", f"{len(absent)} students")
    for sid in absent:
        rr = next(x for x in roster if x["sid"] == sid)
        ws2.append([f"  {sid}", f'{rr["first"]} {rr["last"]}'])

    section(
        "Duplicate papers (same student_id in CSV)",
        f"{len(duplicates)} students",
    )
    for sid, drows in duplicates.items():
        files = ", ".join(r["source_filename"] for r in drows)
        scores = ", ".join(r["score"] for r in drows)
        ws2.append([
            f"  {sid}",
            f'{drows[0]["student_name"]}: files=[{files}]  scores=[{scores}]',
        ])

    section(
        "CSV rows with blank student_id", f"{len(no_sid_rows)} rows"
    )
    for r in no_sid_rows:
        ws2.append([
            f'  {r["source_filename"]}',
            "No identity could be resolved",
        ])

    section(
        "Papers with partial roster_match (manual review recommended)",
        f"{len(partials)} papers",
    )
    for sid, st, via in sorted(partials):
        rr = next((x for x in roster if x["sid"] == sid), None)
        name = f'{rr["first"]} {rr["last"]}' if rr else "?"
        ws2.append([f"  {sid}", f"{name}: status={st}, via={via}"])

    ws2.column_dimensions["A"].width = 38
    ws2.column_dimensions["B"].width = 90
    ws2.freeze_panes = "A2"

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(OUT_PATH))

    print(f"Wrote {OUT_PATH.relative_to(REPO_ROOT)}")
    print()
    print(f"Roster students:                  {len(roster)}")
    print(f"CSV rows total:                   {len(csv_rows)}")
    print(f"Unique student IDs in CSV:        {len(csv_by_sid)}")
    print(f"Roster students with paper:       {len(roster_sids & csv_sids)}")
    print(f"Roster students with no paper:    {len(absent)}")
    print(f"CSV papers with no roster ID:     {len(no_sid_rows)}")
    print(f"Duplicate-paper IDs in CSV:       {len(duplicates)}")
    print(f"Identity partial-match papers:    {len(partials)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
