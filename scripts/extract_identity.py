"""extract_identity.py

Cover-page identity extraction for AVF2 CA2 papers.

Reads:   inputs/roster.xlsx
         inputs/student_papers/<version>/*.pdf
Writes:  state/identity/<source_stem>.json           one per PDF
         state/identity/crops/<source_stem>_strip.png  identity strip image

For each PDF the cover page (page 1) is rendered at 200 DPI, the top
~35% is cropped to an "identity strip", and that strip is sent to
Claude Opus 4.7 with a structured prompt asking for the typed name,
typed student number, per-field confidence, and notes.

The extracted values are normalised (ID -> lowercase c + 8 digits) and
cross-checked against the roster. Three match statuses:
  - match        ID found in roster AND name agrees
  - partial      one of {ID, name} matched, the other did not
  - no_match     neither matched

Cost: ~1 vision call per PDF. With Opus 4.7 vision pricing this is on
the order of $0.03 per paper.

CLI:
    python scripts/extract_identity.py --version A
    python scripts/extract_identity.py --version A --limit 2
    python scripts/extract_identity.py --version A --skip-done
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import fitz
import openpyxl
from dotenv import load_dotenv
from PIL import Image

from anthropic import Anthropic


ROSTER_PATH = Path("inputs/roster.xlsx")
PAPERS_DIR = Path("inputs/student_papers")
OUT_DIR = Path("state/identity")
CROPS_DIR = OUT_DIR / "crops"

MODEL = "claude-opus-4-7"
COVER_DPI = 200
STRIP_TOP_FRACTION = 0.0
STRIP_BOTTOM_FRACTION = 0.35  # take top 35% of the cover page

ID_RE = re.compile(r"^c\d{8}$")


# --------------------------------------------------------------------------
# Roster loading
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class RosterEntry:
    student_id: str
    first_name: str
    last_name: str

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}"


def load_roster() -> list[RosterEntry]:
    wb = openpyxl.load_workbook(str(ROSTER_PATH), data_only=True)
    ws = wb.active
    out: list[RosterEntry] = []
    for row in ws.iter_rows(values_only=True):
        last, first, sid = (row[0], row[1], row[2])
        if not (last and first and sid):
            continue
        sid = str(sid).strip().lower()
        if not ID_RE.match(sid):
            print(f"  WARN  malformed roster ID: {sid!r}", file=sys.stderr)
            continue
        out.append(RosterEntry(sid, str(first).strip(), str(last).strip()))
    return out


# --------------------------------------------------------------------------
# Cover page rendering
# --------------------------------------------------------------------------

def render_identity_strip(pdf_path: Path, dpi: int = COVER_DPI) -> Image.Image:
    """Render page 1 of the PDF and return the top STRIP_BOTTOM_FRACTION
    as a PIL Image."""
    doc = fitz.open(str(pdf_path))
    page = doc[0]
    mat = fitz.Matrix(dpi / 72, dpi / 72)
    pix = page.get_pixmap(matrix=mat)
    img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    h = img.height
    y0 = int(h * STRIP_TOP_FRACTION)
    y1 = int(h * STRIP_BOTTOM_FRACTION)
    return img.crop((0, y0, img.width, y1))


def image_to_b64_png(img: Image.Image) -> str:
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return base64.standard_b64encode(buf.getvalue()).decode("ascii")


# --------------------------------------------------------------------------
# Vision call
# --------------------------------------------------------------------------

EXTRACTION_SYSTEM_PROMPT = """\
You read the typed-on-handwritten cover page of a student exam paper.
You return strictly a JSON object with the fields listed in the user message.

You are conservative with confidence:
  - "high"   only when the characters are unambiguously legible
  - "medium" when you can read it but a single character could be misread
  - "low"    when the writing is partially illegible, smudged, or ambiguous

You do not invent characters you cannot see. If a field is illegible or
missing you set the value to null and the confidence to "low" and put
a short reason in notes.
"""

EXTRACTION_USER_TEMPLATE = """\
This is the identity strip from the cover page of an exam paper.
It contains three printed labels: "Student Name:", "Student Number:",
and "Date:". The student has written their name and number by hand on
the lines after the first two labels.

Return strictly a JSON object with these fields and no other text:

{
  "name": "<full handwritten name exactly as written, or null>",
  "name_confidence": "high" | "medium" | "low",
  "id_raw": "<handwritten student number exactly as written, or null>",
  "id_confidence": "high" | "medium" | "low",
  "notes": "<short reasoning, especially anything ambiguous>"
}

The student number is expected to be the letter c (or C) followed by
exactly 8 digits. Return id_raw as written; do not normalise case or
strip characters. If the student wrote extra characters (a space, a
slash, a stray mark) keep them.
"""


def call_vision(client: Anthropic, strip_img: Image.Image) -> dict:
    b64 = image_to_b64_png(strip_img)
    resp = client.messages.create(
        model=MODEL,
        max_tokens=600,
        system=EXTRACTION_SYSTEM_PROMPT,
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": b64,
                        },
                    },
                    {"type": "text", "text": EXTRACTION_USER_TEMPLATE},
                ],
            }
        ],
    )
    text = "".join(b.text for b in resp.content if b.type == "text").strip()
    # Strip a possible ```json ... ``` wrapper
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise ValueError(
            f"Model returned non-JSON content: {text!r}"
        ) from e


# --------------------------------------------------------------------------
# Normalisation and matching
# --------------------------------------------------------------------------

def normalise_id(raw: str | None) -> str | None:
    if raw is None:
        return None
    s = raw.strip().lower()
    s = re.sub(r"[^a-z0-9]", "", s)
    if ID_RE.match(s):
        return s
    # Sometimes students write the number without the c prefix
    if re.match(r"^\d{8}$", s):
        return "c" + s
    return None


def normalise_name(name: str | None) -> str:
    if not name:
        return ""
    return re.sub(r"\s+", " ", name.strip().lower())


def name_tokens(name: str) -> set[str]:
    # Split on whitespace, hyphens, apostrophes (ASCII ' and Unicode '),
    # and periods so "O'Reilly", "O’Reilly", "Mary-Ann", and "Mr."
    # produce the same token decomposition as the roster's "O Reilly",
    # "Mary Ann", "Mr". Without this, an OCR'd "Max O'Reilly" tokenises
    # to {max, o'reilly} while the roster's "Max O Reilly" tokenises to
    # {max, o, reilly}, and the 0.5 overlap threshold misses the match.
    return set(
        t for t in re.split(r"[\s\-'’.]+", normalise_name(name)) if t
    )


def match_roster(
    extracted_name: str | None,
    extracted_id: str | None,
    roster: list[RosterEntry],
) -> dict:
    """Return a match dict with status and supporting details."""
    by_id = {e.student_id: e for e in roster}

    id_hit = by_id.get(extracted_id) if extracted_id else None
    name_hit = None
    name_score = 0.0

    if extracted_name:
        ext_tokens = name_tokens(extracted_name)
        best = None
        best_score = 0.0
        for e in roster:
            roster_tokens = name_tokens(e.full_name)
            if not ext_tokens or not roster_tokens:
                continue
            overlap = ext_tokens & roster_tokens
            score = len(overlap) / max(len(ext_tokens), len(roster_tokens))
            if score > best_score:
                best_score = score
                best = e
        # Need at least two-token agreement OR full single-token uniqueness
        if best and best_score >= 0.5:
            name_hit = best
            name_score = best_score

    if id_hit and name_hit and id_hit.student_id == name_hit.student_id:
        return {
            "status": "match",
            "matched_id": id_hit.student_id,
            "matched_name": id_hit.full_name,
            "via": "id+name",
            "name_overlap_score": round(name_score, 3),
            "reason": "ID and name both resolve to the same roster entry.",
        }
    if id_hit and (not name_hit or name_score < 0.5):
        return {
            "status": "partial",
            "matched_id": id_hit.student_id,
            "matched_name": id_hit.full_name,
            "via": "id",
            "name_overlap_score": round(name_score, 3),
            "reason": (
                "ID found in roster; extracted name did not match the "
                "roster entry for that ID."
            ),
        }
    if id_hit and name_hit and id_hit.student_id != name_hit.student_id:
        return {
            "status": "partial",
            "matched_id": id_hit.student_id,
            "matched_name": id_hit.full_name,
            "via": "id-disagrees-with-name",
            "name_overlap_score": round(name_score, 3),
            "reason": (
                f"ID points to {id_hit.full_name} but extracted name "
                f"best matches {name_hit.full_name}. Treating ID as "
                "the truth; please verify by hand."
            ),
        }
    if name_hit and not id_hit:
        return {
            "status": "partial",
            "matched_id": name_hit.student_id,
            "matched_name": name_hit.full_name,
            "via": "name",
            "name_overlap_score": round(name_score, 3),
            "reason": (
                "Extracted ID was not in the roster; matched by name "
                "instead. Please verify the ID by hand."
            ),
        }
    return {
        "status": "no_match",
        "matched_id": None,
        "matched_name": None,
        "via": None,
        "name_overlap_score": round(name_score, 3),
        "reason": "Neither ID nor name resolved to a roster entry.",
    }


# --------------------------------------------------------------------------
# Per-PDF processing
# --------------------------------------------------------------------------

def process_pdf(
    pdf_path: Path,
    version: str,
    roster: list[RosterEntry],
    client: Anthropic,
) -> dict:
    strip = render_identity_strip(pdf_path)
    crop_path = CROPS_DIR / f"{pdf_path.stem}_strip.png"
    crop_path.parent.mkdir(parents=True, exist_ok=True)
    strip.save(str(crop_path), format="PNG", optimize=True)

    extracted = call_vision(client, strip)
    raw_id = extracted.get("id_raw")
    normalised_id = normalise_id(raw_id)
    match = match_roster(
        extracted.get("name"), normalised_id, roster
    )

    record = {
        "source_pdf": str(pdf_path).replace("\\", "/"),
        "source_filename": pdf_path.name,
        "version": version,
        "identity_strip_png": str(crop_path).replace("\\", "/"),
        "model": MODEL,
        "extracted": {
            "name": extracted.get("name"),
            "name_confidence": extracted.get("name_confidence"),
            "id_raw": raw_id,
            "id_normalised": normalised_id,
            "id_confidence": extracted.get("id_confidence"),
            "notes": extracted.get("notes", ""),
        },
        "roster_match": match,
    }
    return record


def find_pdfs(version: str) -> list[Path]:
    folder = PAPERS_DIR / f"version_{version}"
    return sorted(folder.glob("*.pdf"))


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--version", choices=["A", "B"], required=True)
    ap.add_argument("--limit", type=int, default=None,
                    help="Stop after N PDFs (for testing)")
    ap.add_argument("--skip-done", action="store_true",
                    help="Skip PDFs that already have a JSON in state/identity/")
    args = ap.parse_args()

    # override=True so the local .env wins over any empty/placeholder
    # ANTHROPIC_API_KEY inherited from the parent process.
    load_dotenv(override=True)
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("ANTHROPIC_API_KEY not set (check .env)", file=sys.stderr)
        return 1

    roster = load_roster()
    print(f"Loaded {len(roster)} roster entries")

    pdfs = find_pdfs(args.version)
    print(f"Found {len(pdfs)} PDFs in version_{args.version}/")
    if args.limit:
        pdfs = pdfs[: args.limit]
        print(f"Limiting to first {len(pdfs)}")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    CROPS_DIR.mkdir(parents=True, exist_ok=True)
    client = Anthropic()

    n_match = 0
    partials: list[tuple[str, str]] = []
    no_matches: list[tuple[str, str]] = []

    for i, pdf_path in enumerate(pdfs, start=1):
        out_path = OUT_DIR / f"{pdf_path.stem}.json"
        if args.skip_done and out_path.exists():
            print(f"[{i}/{len(pdfs)}] {pdf_path.name}  SKIP (already done)")
            continue

        print(f"[{i}/{len(pdfs)}] {pdf_path.name}")
        try:
            record = process_pdf(pdf_path, args.version, roster, client)
        except Exception as e:
            print(f"  ERROR: {e}")
            continue

        ext = record["extracted"]
        m = record["roster_match"]
        print(
            f"  extracted: name={ext['name']!r} ({ext['name_confidence']}),"
            f"  id_raw={ext['id_raw']!r} -> {ext['id_normalised']!r}"
            f" ({ext['id_confidence']})"
        )
        if ext["notes"]:
            print(f"  model notes: {ext['notes']}")
        print(
            f"  match: {m['status'].upper()}"
            f"  matched_id={m['matched_id']}  matched_name={m['matched_name']!r}"
        )
        if m["status"] != "match":
            print(f"  reason: {m['reason']}")

        out_path.write_text(
            json.dumps(record, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

        if m["status"] == "match":
            n_match += 1
        elif m["status"] == "partial":
            partials.append((pdf_path.name, m["reason"]))
        else:
            no_matches.append((pdf_path.name, m["reason"]))

    print()
    print("=== summary ===")
    print(f"  match:    {n_match}")
    print(f"  partial:  {len(partials)}")
    print(f"  no_match: {len(no_matches)}")
    if partials:
        print()
        print("PARTIAL matches (verify by hand):")
        for fname, reason in partials:
            print(f"  - {fname}")
            print(f"      {reason}")
    if no_matches:
        print()
        print("NO_MATCH (cover-page identity unresolved):")
        for fname, reason in no_matches:
            print(f"  - {fname}")
            print(f"      {reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
