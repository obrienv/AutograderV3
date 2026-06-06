"""extract_answer_keys.py

Parse the AVF2 CA2 solution .docx files into JSON answer keys.

Reads:   inputs/solutions/*.docx   (flexible filenames; matches VerA / VerB
                                    / Version A / Version B in the name)
Writes:  state/answer_key_version_A.json
         state/answer_key_version_B.json

Schema per question:
    {
        "topic": "Varactor diode",
        "question_text": "What is a varactor diode? (MCQ, A-E)",
        "type": "mcq" | "numerical" | "multi_numerical",
        "primary_value": "B"  |  9.3  |  "V_A=2, V_B=2, V_C=-2",
        "accepted_values": ["B"]  |  [9.3, 9.5]  |  null (for multi_numerical),
        "unit": null | "V" | "mA" | ...,
        "tolerance_pct": null | 2.0,
        "notes_for_grader": "...",
        "wording_issue": false | true,
        "parts": { ... }   # only present for multi_numerical
    }

Run from the repo root:
    .venv/Scripts/python.exe scripts/extract_answer_keys.py
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import docx


SOLUTIONS_DIR = Path("inputs/solutions")
STATE_DIR = Path("state")
NUMERICAL_TOLERANCE_PCT = 2.0

VERSION_PATTERNS = {
    "A": re.compile(r"(?:Ver|Version[\s_])A\b", re.IGNORECASE),
    "B": re.compile(r"(?:Ver|Version[\s_])B\b", re.IGNORECASE),
}

# Unicode minus sign U+2212 vs ASCII hyphen-minus U+002D
MINUS_CHARS = "−-"

# Regex to find one "name = value unit" or "name approx value unit" segment.
# Used both for multi-part detection and (with a count check) for single
# numerical answers.
PART_RE = re.compile(
    rf"([A-Za-z_][A-Za-z_0-9()]*)\s*[=≈≅]\s*"
    rf"([{MINUS_CHARS}]?[\d.]+)\s*([A-Za-zΩ°]+(?:/[A-Za-z]+)?)?"
)

# Regex to find a bare "value unit" pair, used as a fallback once parens are
# stripped from the answer line.
NUM_UNIT_RE = re.compile(
    rf"([{MINUS_CHARS}]?[\d.]+)\s*"
    rf"([A-Za-zΩ°]+(?:/[A-Za-z]+)?)"
)


def find_solutions_docs() -> dict[str, Path]:
    """Return {'A': path, 'B': path}, raising if duplicates or missing."""
    docs: dict[str, Path] = {}
    for path in sorted(SOLUTIONS_DIR.glob("*.docx")):
        for version, pat in VERSION_PATTERNS.items():
            if pat.search(path.name):
                if version in docs:
                    raise SystemExit(
                        f"Multiple files match Version {version}: "
                        f"{docs[version].name} and {path.name}"
                    )
                docs[version] = path
                break
    return docs


def to_float(s: str) -> float:
    return float(s.replace("−", "-"))


def parse_answer_line(text: str) -> dict:
    """Parse the canonical 'Answer: ...' paragraph.

    Returns one of:
      {"type": "mcq", "primary_value": "B", "accepted_values": ["B"], "unit": None}
      {"type": "numerical", "primary_value": 36.4, "accepted_values": [36.4], "unit": "mA"}
      {"type": "multi_numerical", "primary_value": "<raw>", "parts": {...}}
    """
    text = re.sub(r"^Answer:\s*", "", text).strip()

    # MCQ: starts with single letter A-E followed by a separator
    mcq = re.match(r"^([A-E])\s*[—\-(]", text)
    if mcq:
        letter = mcq.group(1)
        return {
            "type": "mcq",
            "primary_value": letter,
            "accepted_values": [letter],
            "unit": None,
        }

    # Strip parenthetical annotations to simplify scanning
    text_no_parens = re.sub(r"\([^)]*\)", "", text).strip()

    # Multi-part: 2+ "name = value unit" segments
    part_matches = PART_RE.findall(text_no_parens)
    if len(part_matches) >= 2:
        parts: dict[str, dict] = {}
        for name, val_str, unit in part_matches:
            parts[name] = {
                "accepted_values": [to_float(val_str)],
                "tolerance_pct": NUMERICAL_TOLERANCE_PCT,
                "unit": unit or None,
            }
        return {
            "type": "multi_numerical",
            "primary_value": text,
            "parts": parts,
        }

    # Single numerical
    nu = NUM_UNIT_RE.search(text_no_parens)
    if nu:
        return {
            "type": "numerical",
            "primary_value": to_float(nu.group(1)),
            "accepted_values": [to_float(nu.group(1))],
            "unit": nu.group(2),
        }

    raise ValueError(f"Could not parse answer line: {text!r}")


def extra_accepted_from_notes(notes_text: str, unit: str) -> list[float]:
    """If the notes mention 'accept either', return numerical values matching
    the primary unit. Returns an empty list when no signal is present."""
    if not notes_text or not unit:
        return []
    low = notes_text.lower()
    if "either" not in low and "accept" not in low:
        return []
    pattern = re.compile(
        rf"([{MINUS_CHARS}]?[\d.]+)\s*{re.escape(unit)}\b"
    )
    return [to_float(m) for m in pattern.findall(notes_text)]


def has_wording_issue(notes_text: str) -> bool:
    if not notes_text:
        return False
    low = notes_text.lower()
    needles = (
        "no multiple-choice options",
        "treat as fill-in",
        "diagram has an error",
        "does not map to anything on the diagram",
        "does not appear anywhere on the diagram",
    )
    return any(n in low for n in needles)


def extract_one_doc(path: Path, version: str) -> dict:
    doc = docx.Document(str(path))

    # Group paragraphs by their owning question (Heading 2 starts a new one).
    questions_raw: dict[int, dict] = {}
    current_qnum: int | None = None
    current_topic: str | None = None
    current_paras: list[str] = []

    qheader_re = re.compile(r"^Q(\d+)\s+(.+)$")

    def flush():
        if current_qnum is not None:
            questions_raw[current_qnum] = {
                "topic": current_topic,
                "paragraphs": current_paras[:],
            }

    for p in doc.paragraphs:
        style = p.style.name if p.style else ""
        text = p.text.strip()
        if not text:
            continue
        if style == "Heading 2":
            flush()
            m = qheader_re.match(text)
            if m:
                current_qnum = int(m.group(1))
                current_topic = m.group(2).strip()
                current_paras = []
            else:
                current_qnum = None
        elif current_qnum is not None:
            current_paras.append(text)
    flush()

    if not questions_raw:
        raise SystemExit(f"No question sections found in {path.name}")

    # Build the per-question entries.
    questions: dict[str, dict] = {}
    for qnum in sorted(questions_raw.keys()):
        info = questions_raw[qnum]
        paras = info["paragraphs"]
        question_text = paras[0] if paras else ""

        answer_line = None
        section: str | None = None
        note_paras: list[str] = []
        working_paras: list[str] = []

        for para in paras[1:]:
            if para.startswith("Answer:"):
                section = "answer"
                answer_line = para
            elif para == "Working":
                section = "working"
            elif para.startswith("Note:"):
                section = "note"
                note_paras.append(para)
            elif para.startswith("Watch for:"):
                section = "watch"
            elif section == "note":
                note_paras.append(para)
            elif section == "working":
                working_paras.append(para)
            # else: still inside pre-Answer body, or in Watch-for - ignore

        if answer_line is None:
            raise ValueError(
                f"Q{qnum} in version {version}: no 'Answer:' paragraph"
            )

        ans = parse_answer_line(answer_line)
        notes_text = " ".join(note_paras)

        if ans["type"] == "numerical" and ans.get("unit"):
            extras = extra_accepted_from_notes(notes_text, ans["unit"])
            for v in extras:
                if v not in ans["accepted_values"]:
                    ans["accepted_values"].append(v)

        # Strip the leading "Answer:" prefix to keep the prose only.
        answer_explanation = re.sub(r"^Answer:\s*", "", answer_line).strip()

        entry = {
            "topic": info["topic"],
            "question_text": question_text,
            "type": ans["type"],
            "primary_value": ans["primary_value"],
            "accepted_values": ans.get("accepted_values"),
            "unit": ans.get("unit"),
            "tolerance_pct": (
                None if ans["type"] == "mcq" else NUMERICAL_TOLERANCE_PCT
            ),
            "notes_for_grader": notes_text,
            "wording_issue": has_wording_issue(notes_text),
            "answer_explanation": answer_explanation,
            "worked_solution": working_paras,
        }
        if ans["type"] == "multi_numerical":
            entry["parts"] = ans["parts"]
            entry["accepted_values"] = None

        questions[f"Q{qnum}"] = entry

    return {
        "version": version,
        "source_filename": path.name,
        "question_count": len(questions),
        "tolerance_pct_default": NUMERICAL_TOLERANCE_PCT,
        "questions": questions,
    }


def cross_check_against_summary_table(doc_path: Path, key: dict) -> list[str]:
    """Return a list of warning strings where the detailed answer is not
    represented in the summary-table answer cell."""
    doc = docx.Document(str(doc_path))
    if not doc.tables:
        return ["No summary table found in document"]
    t = doc.tables[-1]
    warnings: list[str] = []
    for row in t.rows[1:]:
        cells = [c.text.strip() for c in row.cells]
        if len(cells) < 3 or not cells[0].isdigit():
            continue
        qnum = int(cells[0])
        table_answer = cells[2]
        entry = key["questions"].get(f"Q{qnum}")
        if not entry:
            warnings.append(f"Q{qnum}: in table but not in detailed sections")
            continue
        if entry["type"] == "mcq":
            if entry["primary_value"] not in table_answer:
                warnings.append(
                    f"Q{qnum}: detailed letter {entry['primary_value']!r} "
                    f"not in table cell {table_answer!r}"
                )
        elif entry["type"] == "numerical":
            # Look for the primary numeric value (within ~1% rounding) in cell
            pv = entry["primary_value"]
            cell_nums = [
                to_float(m)
                for m in re.findall(
                    rf"([{MINUS_CHARS}]?[\d.]+)", table_answer
                )
            ]
            if not any(
                abs(c - pv) <= max(0.05, abs(pv) * 0.01) for c in cell_nums
            ):
                warnings.append(
                    f"Q{qnum}: detailed primary {pv} not in table "
                    f"cell {table_answer!r} (cell nums: {cell_nums})"
                )
    return warnings


def main() -> int:
    # Windows console defaults to cp1252; force UTF-8 so unicode symbols
    # (Ω, ≈, U+2212 minus, etc.) print cleanly.
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass

    docs = find_solutions_docs()
    if not docs:
        print(
            f"No solutions .docx found in {SOLUTIONS_DIR}/",
            file=sys.stderr,
        )
        return 1

    STATE_DIR.mkdir(parents=True, exist_ok=True)

    for version in sorted(docs.keys()):
        path = docs[version]
        print(f"=== Version {version}: {path.name} ===")
        key = extract_one_doc(path, version)
        out_path = STATE_DIR / f"answer_key_version_{version}.json"
        out_path.write_text(
            json.dumps(key, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        print(f"  wrote {out_path}  ({key['question_count']} questions)")

        for qnum, q in key["questions"].items():
            tag = ""
            if q["type"] == "numerical" and len(q["accepted_values"]) > 1:
                tag = f"  multi-accept={q['accepted_values']}"
            elif q["type"] == "multi_numerical":
                tag = f"  parts={list(q['parts'].keys())}"
            wi = "  WORDING-ISSUE" if q["wording_issue"] else ""
            print(
                f"  {qnum:>3} {q['type']:<16} primary={q['primary_value']!r}"
                f"{tag}{wi}"
            )

        warnings = cross_check_against_summary_table(path, key)
        if warnings:
            print(f"  cross-check vs summary table:")
            for w in warnings:
                print(f"    WARN  {w}")
        else:
            print(f"  cross-check vs summary table: all primary values found")
        print()

    return 0


if __name__ == "__main__":
    sys.exit(main())
