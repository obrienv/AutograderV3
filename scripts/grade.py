"""grade.py

Deterministic grading - compare each student's extracted answers
against the answer key. No API calls.

Reads:
  state/answers/<stem>.json               (Pass 1 + Pass 2 results)
  state/answer_key_version_<X>.json

Writes:
  state/graded/<stem>.json                per-student verdicts
  outputs/class_summary.csv               INCREMENTAL, one row per student

Grading rules per the handoff:
  - MCQ: case-insensitive letter exact match against accepted_values
  - Numerical: 2% tolerance by default, SI prefix equivalence on units
    (kΩ/Ω, mA/A, etc.)
  - Multi-numerical: each labelled part must match independently
  - Per-question override toggle: if a field literally named
    'override_verdict' exists on the student entry, its value
    overrides the deterministic verdict. The parked '_if_right'
    and '_if_wrong' suffixes are ignored.

Each question is worth 1.5 marks (binary right/wrong, no partial).
Total = 20 * 1.5 = 30.

CLI:
  python scripts/grade.py --version A
  python scripts/grade.py --version A --file student_a.pdf
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from pathlib import Path


ANSWERS_DIR = Path("state/answers")
ANSWER_KEY_DIR = Path("state")
GRADED_DIR = Path("state/graded")
OUTPUTS_DIR = Path("outputs")
CLASS_SUMMARY_CSV = OUTPUTS_DIR / "class_summary.csv"

MARKS_PER_Q = 1.5
N_QUESTIONS = 20
ABS_TOLERANCE_FLOOR = 1e-9


# SI prefix multipliers. Lowercase only because we case-normalise
# units before prefix lookup (avoid M = mega vs m = milli ambiguity
# by accepting 'M' as mega only when followed by 'Hz' or by itself).
SI_PREFIX = {
    "f": 1e-15, "p": 1e-12, "n": 1e-9, "u": 1e-6,
    "mu": 1e-6, "μ": 1e-6,
    "m": 1e-3, "": 1.0, "k": 1e3,
    "meg": 1e6, "g": 1e9,
}

# Unit aliases - normalise so 'ohm', 'ohms', 'Ω' compare equal etc.
UNIT_ALIASES = {
    "ohm": "ohm", "ohms": "ohm", "Ω": "ohm", "Ω.": "ohm",
    "v": "v", "volt": "v", "volts": "v",
    "a": "a", "amp": "a", "amps": "a", "ampere": "a", "amperes": "a",
    "w": "w", "watt": "w", "watts": "w",
    "hz": "hz", "hertz": "hz",
}


def _normalise_unit(raw: str) -> tuple[str, str]:
    """Split a unit string into (prefix_factor_key, base_unit_canonical).

    Examples:
        'mA'  -> ('m', 'a')
        'kΩ'  -> ('k', 'ohm')
        'V'   -> ('',  'v')
        'MHz' -> ('meg', 'hz')
    Returns ('', '') when the input is empty.
    """
    if not raw:
        return ("", "")
    s = raw.strip()
    # Unicode Ω normal -> 'ohm' alias matching
    s = s.replace("Ω", "ohm")

    # Try prefix tokens longest first to avoid mistaking 'm' for 'meg'
    s_lc = s.lower()
    for prefix in ("meg", "mu"):
        if s_lc.startswith(prefix) and len(s_lc) > len(prefix):
            rest = s_lc[len(prefix):]
            base = UNIT_ALIASES.get(rest, rest)
            return (prefix, base)

    # Capital 'M' before a known mega-unit means mega
    if s.startswith("M") and len(s) > 1:
        rest = s[1:].lower()
        if rest in ("hz", "ohm", "v", "w", "a"):
            return ("meg", UNIT_ALIASES.get(rest, rest))

    # Single-character prefix candidates (case sensitive for K vs k
    # only matters if K is by itself; we treat both as kilo).
    for prefix in ("k", "m", "u", "n", "p", "f", "g"):
        if s_lc.startswith(prefix) and len(s_lc) > 1:
            rest = s_lc[1:]
            if rest in UNIT_ALIASES or rest in ("ohm", "v", "a", "w", "hz"):
                base = UNIT_ALIASES.get(rest, rest)
                return (prefix, base)

    base = UNIT_ALIASES.get(s_lc, s_lc)
    return ("", base)


def _last_numeric_with_unit(text: str) -> tuple[float, str] | None:
    """Pull the last number+optional-unit pair out of a free-form string.

    Matches patterns like '36.4 mA', '9.3V', '-2 V', '0.05', '2/3' (as
    a number 0.667 via fraction handling).
    Returns None if no parseable number is found.
    """
    if text is None:
        return None
    s = str(text).strip()
    if not s:
        return None
    s_norm = s.replace("−", "-").replace(",", "")

    # Fraction form: 'a / b' or 'a/b' -> a/b float, no unit
    frac = re.search(
        r"(-?\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)\s*([A-Za-zΩμ%]*)\s*$",
        s_norm,
    )
    if frac:
        num = float(frac.group(1))
        den = float(frac.group(2))
        if den == 0:
            return None
        unit = frac.group(3) or ""
        # Percent fraction handling
        if unit == "%":
            return (num / den / 100.0, "")
        return (num / den, unit)

    # Percent form: '66.7%'
    pct = re.search(r"(-?\d+(?:\.\d+)?)\s*%\s*$", s_norm)
    if pct:
        return (float(pct.group(1)) / 100.0, "")

    # Standard number + optional unit, take the LAST one in the string
    pattern = re.compile(r"(-?\d+(?:\.\d+)?)\s*([A-Za-zΩμ]+(?:/[A-Za-zΩ]+)?)?")
    matches = list(pattern.finditer(s_norm))
    if not matches:
        return None
    last = matches[-1]
    try:
        val = float(last.group(1))
    except ValueError:
        return None
    unit = (last.group(2) or "").strip()
    return (val, unit)


def _to_base(value: float, unit: str) -> tuple[float, str]:
    prefix, base = _normalise_unit(unit)
    factor = SI_PREFIX.get(prefix, 1.0)
    return (value * factor, base)


def _numeric_close(
    student_val: float,
    student_unit: str,
    accepted_val: float,
    accepted_unit: str,
    tolerance_pct: float,
) -> bool:
    """Compare in SI base units. Returns True when within tolerance."""
    sv, su = _to_base(student_val, student_unit)
    av, au = _to_base(accepted_val, accepted_unit)
    # If both have a base unit and they differ, the answer is wrong
    if su and au and su != au:
        return False
    tol = max(abs(av) * (tolerance_pct / 100.0), ABS_TOLERANCE_FLOOR)
    return abs(sv - av) <= tol


def _grade_mcq(student_value, accepted) -> tuple[str, str]:
    if student_value is None:
        return ("wrong", "Blank answer.")
    s = str(student_value).strip()
    m = re.match(r"^\s*([A-Ea-e])\b", s)
    if not m:
        return ("wrong", f"Could not read MCQ letter from {s!r}.")
    letter = m.group(1).upper()
    accepted_letters = [str(a).strip().upper() for a in accepted]
    if letter in accepted_letters:
        return ("right", f"MCQ letter {letter} matches.")
    return ("wrong", f"MCQ letter {letter} not in accepted {accepted_letters}.")


def _grade_numerical(
    student_entry: dict, key_entry: dict
) -> tuple[str, str]:
    # Blank answers earn no marks
    if (student_entry.get("value") is None
            or student_entry.get("value_kind") == "blank"):
        return ("wrong", "Blank answer.")
    parsed = _last_numeric_with_unit(student_entry.get("value"))
    if parsed is None:
        return ("unknown", f"Could not parse numerical value: {student_entry.get('value')!r}")
    sv, su = parsed
    tol = key_entry.get("tolerance_pct") or 2.0
    key_unit = key_entry.get("unit") or ""
    for accepted in key_entry["accepted_values"]:
        try:
            av = float(accepted)
        except (TypeError, ValueError):
            continue
        if _numeric_close(sv, su, av, key_unit, tol):
            return ("right",
                    f"Numerical {sv} {su or '(no unit)'} matches "
                    f"{av} {key_unit} within {tol}%.")
    return ("wrong",
            f"Numerical {sv} {su or '(no unit)'} not within {tol}% of "
            f"any accepted {key_entry['accepted_values']} {key_unit}.")


def _grade_multi(student_entry: dict, key_entry: dict) -> tuple[str, str]:
    text = student_entry.get("value")
    if text is None or student_entry.get("value_kind") == "blank":
        return ("wrong", "Blank multi-value answer.")
    # Extract (name, value, optional unit) tuples from student text
    triples = re.findall(
        r"([A-Za-z_][A-Za-z_0-9]*)\s*=\s*(-?\d+(?:\.\d+)?)\s*([A-Za-zΩ]+)?",
        str(text),
    )
    parsed: dict[str, tuple[float, str]] = {}
    for name, val, unit in triples:
        key = name.upper()
        if key.startswith("V_"):
            key = key[2:]
        try:
            parsed[key] = (float(val), unit or "")
        except ValueError:
            continue

    expected_parts = key_entry.get("parts", {})
    if not expected_parts:
        return ("unknown", "Answer key has no parts defined for multi-value.")

    missing: list[str] = []
    for raw_name in expected_parts:
        canon = raw_name.upper()
        if canon.startswith("V_"):
            canon = canon[2:]
        if canon not in parsed:
            missing.append(raw_name)
    if missing:
        return ("wrong", f"Missing parts in student answer: {missing}")

    reasons: list[str] = []
    all_ok = True
    for raw_name, part in expected_parts.items():
        canon = raw_name.upper()
        if canon.startswith("V_"):
            canon = canon[2:]
        sv, su = parsed[canon]
        ok = False
        for accepted in part["accepted_values"]:
            if _numeric_close(
                sv, su, float(accepted),
                part.get("unit") or "",
                part.get("tolerance_pct", 2.0),
            ):
                ok = True
                break
        if not ok:
            reasons.append(
                f"{raw_name}={sv} {su or ''} not within tolerance of "
                f"{part['accepted_values']} {part.get('unit') or ''}"
            )
            all_ok = False
    if all_ok:
        return ("right", "All parts within tolerance.")
    return ("wrong", "; ".join(reasons))


def grade_question(
    student_entry: dict, key_entry: dict
) -> dict:
    # Override check first
    if "override_verdict" in student_entry:
        v = str(student_entry["override_verdict"]).strip().lower()
        if v in ("right", "wrong"):
            return {
                "verdict": v,
                "verdict_source": "override",
                "reason": "Verdict set by override_verdict field.",
            }

    qtype = key_entry["type"]
    if qtype == "mcq":
        verdict, reason = _grade_mcq(
            student_entry.get("value"), key_entry["accepted_values"]
        )
    elif qtype == "numerical":
        verdict, reason = _grade_numerical(student_entry, key_entry)
    elif qtype == "multi_numerical":
        verdict, reason = _grade_multi(student_entry, key_entry)
    else:
        verdict, reason = ("unknown", f"Unknown question type: {qtype}")
    return {
        "verdict": verdict,
        "verdict_source": "deterministic",
        "reason": reason,
    }


def grade_paper(answers_path: Path, key: dict) -> dict:
    student = json.loads(answers_path.read_text(encoding="utf-8"))
    key_questions: dict[str, dict] = key["questions"]
    graded: dict[str, dict] = {}
    score = 0.0
    counts = {"right": 0, "wrong": 0, "unknown": 0}
    wrong_qs: list[str] = []
    needs_review: list[str] = []

    for qn in range(1, N_QUESTIONS + 1):
        qkey_short = str(qn)
        qkey_long = f"Q{qn}"
        student_entry = student["questions"].get(qkey_short)
        key_entry = key_questions.get(qkey_long)

        if not key_entry:
            graded[qkey_short] = {
                "verdict": "unknown",
                "verdict_source": "deterministic",
                "reason": f"No answer-key entry for {qkey_long}.",
                "student_value": None,
                "student_kind": None,
                "student_confidence": None,
                "correct_primary": None,
                "accepted_values": None,
                "marks": 0.0,
                "max_marks": MARKS_PER_Q,
            }
            counts["unknown"] += 1
            continue

        if student_entry is None:
            graded[qkey_short] = {
                "verdict": "wrong",
                "verdict_source": "deterministic",
                "reason": f"No student answer recorded for {qkey_long}.",
                "student_value": None,
                "student_kind": None,
                "student_confidence": None,
                "correct_primary": key_entry["primary_value"],
                "accepted_values": key_entry.get("accepted_values"),
                "marks": 0.0,
                "max_marks": MARKS_PER_Q,
            }
            counts["wrong"] += 1
            wrong_qs.append(qkey_short)
            needs_review.append(qkey_short)
            continue

        result = grade_question(student_entry, key_entry)
        verdict = result["verdict"]
        marks = MARKS_PER_Q if verdict == "right" else 0.0
        score += marks

        graded[qkey_short] = {
            **result,
            "student_value": student_entry.get("value"),
            "student_kind": student_entry.get("value_kind"),
            "student_confidence": student_entry.get("confidence"),
            "correct_primary": key_entry["primary_value"],
            "accepted_values": key_entry.get("accepted_values"),
            "marks": marks,
            "max_marks": MARKS_PER_Q,
        }
        counts[verdict] += 1
        if verdict == "wrong":
            wrong_qs.append(qkey_short)
        if student_entry.get("confidence") == "low":
            needs_review.append(qkey_short)

    max_score = N_QUESTIONS * MARKS_PER_Q
    return {
        "source_filename": student["source_filename"],
        "student_id": student.get("student_id"),
        "student_name": student.get("student_name"),
        "version": student.get("version"),
        "score": score,
        "max_score": max_score,
        "percent": round(100.0 * score / max_score, 2) if max_score else 0.0,
        "verdict_counts": counts,
        "wrong_questions": wrong_qs,
        "needs_review": sorted(set(needs_review)),
        "questions": graded,
    }


def write_class_summary_row(record: dict) -> None:
    """Append/update one row per student in outputs/class_summary.csv.

    Incremental: written each time grade_paper is called, so a killed
    run leaves the partial state on disk."""
    OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
    new_row = {
        "student_id": record["student_id"] or "",
        "student_name": record["student_name"] or "",
        "version": record["version"] or "",
        "source_filename": record["source_filename"],
        "score": record["score"],
        "max_score": record["max_score"],
        "percent": record["percent"],
        "right": record["verdict_counts"]["right"],
        "wrong": record["verdict_counts"]["wrong"],
        "unknown": record["verdict_counts"]["unknown"],
        "needs_review_count": len(record["needs_review"]),
        "needs_review_qs": ",".join(record["needs_review"]),
        "wrong_qs": ",".join(record["wrong_questions"]),
    }

    rows: list[dict] = []
    if CLASS_SUMMARY_CSV.exists():
        with CLASS_SUMMARY_CSV.open(encoding="utf-8") as f:
            rows = list(csv.DictReader(f))

    # Replace existing row for this source_filename, else append.
    replaced = False
    for i, row in enumerate(rows):
        if row.get("source_filename") == new_row["source_filename"]:
            rows[i] = {k: str(v) for k, v in new_row.items()}
            replaced = True
            break
    if not replaced:
        rows.append({k: str(v) for k, v in new_row.items()})

    fieldnames = list(new_row.keys())
    with CLASS_SUMMARY_CSV.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(rows)


def find_answers_jsons(version: str, filename: str | None) -> list[Path]:
    all_paths = sorted(ANSWERS_DIR.glob("*.json"))
    if filename:
        stem = Path(filename).stem
        out = [p for p in all_paths if p.stem == stem]
        if not out:
            raise SystemExit(f"no answers JSON for {filename}")
        return out
    out = []
    for p in all_paths:
        d = json.loads(p.read_text(encoding="utf-8"))
        if d.get("version") == version:
            out.append(p)
    return out


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--version", choices=["A", "B"], required=True)
    ap.add_argument("--file", default=None)
    args = ap.parse_args()

    key_path = ANSWER_KEY_DIR / f"answer_key_version_{args.version}.json"
    if not key_path.exists():
        raise SystemExit(f"answer key not found: {key_path}")
    answer_key = json.loads(key_path.read_text(encoding="utf-8"))

    paths = find_answers_jsons(args.version, args.file)
    if not paths:
        raise SystemExit("no answer JSONs to process")
    print(f"Found {len(paths)} answer JSONs for version {args.version}")

    GRADED_DIR.mkdir(parents=True, exist_ok=True)

    rows: list[tuple] = []
    for i, p in enumerate(paths, start=1):
        record = grade_paper(p, answer_key)
        out = GRADED_DIR / p.name
        out.write_text(
            json.dumps(record, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        write_class_summary_row(record)
        rows.append((
            p.stem,
            record["student_id"] or "—",
            record["score"], record["max_score"], record["percent"],
            record["verdict_counts"]["right"],
            record["verdict_counts"]["wrong"],
            record["verdict_counts"]["unknown"],
            len(record["needs_review"]),
        ))
        print(
            f"[{i}/{len(paths)}] {p.stem}  "
            f"id={record['student_id'] or 'NONE'}  "
            f"score={record['score']:.1f}/{record['max_score']:.1f} "
            f"({record['percent']}%)  "
            f"R={record['verdict_counts']['right']}  "
            f"W={record['verdict_counts']['wrong']}  "
            f"U={record['verdict_counts']['unknown']}  "
            f"review={len(record['needs_review'])}"
        )

    print()
    print("=== class summary ===")
    print(
        f"  {'paper':<32} {'id':<11} {'score':>5} / {'max':<4} "
        f"{'%':>5}  R / W / U  rev"
    )
    for stem, sid, sc, mx, pct, r, w, u, rev in rows:
        print(
            f"  {stem[:32]:<32} {sid:<11} {sc:>5.1f} / {mx:<4.1f} "
            f"{pct:>5.1f}  {r:>2}/{w:>2}/{u:>2}  {rev:>3}"
        )
    print()
    print(f"class_summary.csv written to {CLASS_SUMMARY_CSV}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
