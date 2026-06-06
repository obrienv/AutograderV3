"""student_naming.py

Compose per-paper output filenames from identity match + PDF timestamp.

Schema:   <student_id>_<First_Last>_<HH_MM_SS>
Fallback: <paper_stem>   (when no identity match)

Used by dashboard.py to name HTML output files; could be reused by
any future per-student artefact generator. Pure Python helper, no
external dependencies.
"""

from __future__ import annotations

import re
import time
import unicodedata
from pathlib import Path


# Matches "Scan - YYYY-MM-DD HH_MM_SS" (the Brother scanner default
# stem format). The trailing optional whitespace tolerates trailing
# spaces in scanner output.
SCAN_TIMESTAMP_RE = re.compile(
    r"^Scan\s*-\s*\d{4}-\d{2}-\d{2}\s+(\d{2}_\d{2}_\d{2})\s*$"
)


def ascii_fold(text: str) -> str:
    """Drop combining marks. 'Aánay' -> 'Aanay', 'José' -> 'Jose'.

    Uses NFKD normalisation then strips characters whose Unicode
    combining class is non-zero (i.e. diacritic marks)."""
    if not text:
        return ""
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(c for c in nfkd if not unicodedata.combining(c))


def sanitise_name(name: str) -> str:
    """'Jack O'Connor Hearty' -> 'Jack_O_Connor_Hearty'.

    Folds accents, replaces any non-alphanumeric run with a single
    space, title-cases each whitespace-separated word, joins with
    underscores.
    """
    if not name:
        return ""
    name = ascii_fold(name)
    name = re.sub(r"[^A-Za-z0-9]+", " ", name).strip()
    parts = [p[:1].upper() + p[1:].lower() for p in name.split() if p]
    return "_".join(parts)


def extract_scan_time(pdf_path: Path) -> str:
    """Return HH_MM_SS for the given PDF.

    Prefers the scanner-default timestamp embedded in the filename
    (e.g. 'Scan - 2026-05-16 19_40_03.pdf' -> '19_40_03'). When the
    filename doesn't match that pattern, falls back to the file's
    mtime formatted as HH_MM_SS. Returns 'unknown' on a stat error.
    """
    m = SCAN_TIMESTAMP_RE.match(pdf_path.stem)
    if m:
        return m.group(1)
    try:
        mtime = pdf_path.stat().st_mtime
        return time.strftime("%H_%M_%S", time.localtime(mtime))
    except (OSError, FileNotFoundError):
        return "unknown"


def compose_stem(
    paper_stem: str,
    student_id: str | None,
    student_name: str | None,
    pdf_path: Path,
    include_timestamp: bool = True,
) -> str:
    """Compose the output filename stem (no extension).

    Returns:
        <student_id>_<First_Last>_<HH_MM_SS>  default
        <student_id>_<First_Last>             when include_timestamp=False
        <student_id>_<HH_MM_SS>               when no usable name
        <student_id>                          when no usable name + no timestamp
        <paper_stem>                          when no identity match yet

    include_timestamp=False is used by the student-facing dashboard
    variant. The HH_MM_SS suffix is useful internally as a tiebreaker
    when the same student has multiple papers (rare, but it happens
    with re-scans), but students don't need to see it on their copy.
    Collisions are still handled downstream by allocate_stem().
    """
    if not student_id:
        return paper_stem
    name_token = sanitise_name(student_name or "")
    if include_timestamp:
        time_token = extract_scan_time(pdf_path)
        if name_token:
            return f"{student_id}_{name_token}_{time_token}"
        return f"{student_id}_{time_token}"
    else:
        if name_token:
            return f"{student_id}_{name_token}"
        return student_id


def allocate_stem(candidate: str, taken: set[str]) -> str:
    """If `candidate` is already in `taken`, return `candidate_2`,
    `candidate_3`, etc. until a free name is found. Mutates `taken`
    by adding the chosen name to it."""
    if candidate not in taken:
        taken.add(candidate)
        return candidate
    i = 2
    while f"{candidate}_{i}" in taken:
        i += 1
    chosen = f"{candidate}_{i}"
    taken.add(chosen)
    return chosen
