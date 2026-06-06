"""extract_pass2.py

Pass 2 of the three-pass extract-and-grade flow. Re-reads the
medium- and low-confidence entries from Pass 1 with a different
prompt framing - still answer-blind. If the two reads agree the
confidence is bumped up; if they disagree the entry is held at low
confidence and both reads are preserved in the JSON for human
review.

Reads/writes:
  state/answers/<stem>.json    (updated in place)

For each question whose Pass 1 confidence is medium or low:
  1. Re-crop the same box from the cached page PNG
  2. Call Claude Opus 4.7 vision with a re-read prompt that forces
     detailed enumeration of every visible mark before committing
     to a final answer
  3. Compare the two reads
  4. Update the entry:
       - confidence raised if reads agree
       - kept low + flagged with both reads if they disagree

CLI:
  python scripts/extract_pass2.py --version A --file student_a.pdf
  python scripts/extract_pass2.py --version A
  python scripts/extract_pass2.py --version A --skip-done
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import sys
from pathlib import Path

from dotenv import load_dotenv
from PIL import Image

from anthropic import Anthropic


ANSWERS_DIR = Path("state/answers")
PAGES_DIR = Path("state/boxes/_pages")

MODEL = "claude-opus-4-7"


PASS2_SYSTEM_PROMPT = """\
You are re-reading a student's answer on an exam paper after another
reviewer has already extracted a value. You have not been shown the
prior reviewer's read. You do not know the correct answer.

The point of this re-read is to catch what the first reviewer might
have missed. Be especially careful about:
  - Faint pencil marks, small ticks, dots at the end of MCQ options
  - Multiple options apparently selected without crossings
  - Pre-existing marks that look like cross-outs but might not be
  - Numerical values written in the margins or not explicitly boxed
  - Anywhere a student wrote a value and revised it

First describe every answer-relevant mark you can see, in detail.
Only after that do you commit to a final answer.

You err toward LOWER confidence:
  - "high"   single unambiguous mark or boxed/circled value
  - "medium" clear final value with some ambiguity
  - "low"    multiple unresolved marks, no visible commitment,
             or hard-to-read writing

You DO NOT correct the student. You DO NOT know the correct answer.

Return strict JSON with no surrounding prose:

{
  "all_visible_marks": ["<detailed description of each mark>"],
  "value": "<committed final answer string, or null if blank/unclear>",
  "value_kind": "mcq" | "numerical" | "multi_value" | "blank" | "unclear",
  "confidence": "high" | "medium" | "low",
  "reasoning": "<short justification for the final read>"
}
"""

PASS2_USER_PROMPT = (
    "Re-read this exam question box. Enumerate every answer-relevant "
    "mark, then commit to a final value."
)


# --------------------------------------------------------------------------
# Vision call
# --------------------------------------------------------------------------

def image_to_b64_png(img: Image.Image) -> str:
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return base64.standard_b64encode(buf.getvalue()).decode("ascii")


def call_pass2(client: Anthropic, crop: Image.Image) -> dict:
    b64 = image_to_b64_png(crop)
    resp = client.messages.create(
        model=MODEL,
        max_tokens=1000,
        system=PASS2_SYSTEM_PROMPT,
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
                    {"type": "text", "text": PASS2_USER_PROMPT},
                ],
            }
        ],
    )
    text = "".join(b.text for b in resp.content if b.type == "text").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return json.loads(text)


# --------------------------------------------------------------------------
# Agreement check
# --------------------------------------------------------------------------

CONFIDENCE_ORDER = {"low": 0, "medium": 1, "high": 2}
NUMERIC_TOLERANCE_PCT = 1.0  # tight cross-pass tolerance; grading uses 2%


def _is_empty(value, kind) -> bool:
    """blank/unclear/None all count as 'no committed answer'."""
    if value is None:
        return True
    if kind in ("blank", "unclear"):
        return True
    s = str(value).strip()
    return s == "" or s.lower() in ("none", "null")


def _is_mcq_letter(s: str) -> bool:
    return bool(re.match(r"^\s*[A-Ea-e]\b", s.strip()))


def _last_number(text: str) -> float | None:
    """Final numerical value in the string. The last number is
    typically the committed answer; preceding digits inside labels
    like 'R1', 'IR2' are not the final answer."""
    nums = re.findall(r"-?\d+(?:\.\d+)?", str(text))
    if not nums:
        return None
    try:
        return float(nums[-1])
    except ValueError:
        return None


def _multi_value_dict(text: str) -> dict[str, float]:
    """Parse 'V_A = 2 V, V_B = 2 V, V_C = -2 V' style strings
    into {name -> numerical value}. Names that aren't followed by
    a parseable number are dropped (e.g., 'C = not specified')."""
    out: dict[str, float] = {}
    pattern = re.compile(
        r"([A-Za-z_][A-Za-z_0-9]*)\s*=\s*(-?\d+(?:\.\d+)?)"
    )
    for name, val in pattern.findall(str(text)):
        try:
            # Strip an optional leading "V_" so "V_A" and "A" both
            # map to the same key.
            key = name.upper()
            if key.startswith("V_"):
                key = key[2:]
            out[key] = float(val)
        except ValueError:
            continue
    return out


def _numbers_close(a: float, b: float) -> bool:
    tol = max(0.01, abs(max(abs(a), abs(b))) * NUMERIC_TOLERANCE_PCT / 100)
    return abs(a - b) <= tol


def reads_agree(p1_value, p1_kind, p2_value, p2_kind) -> bool:
    """Cross-pass equivalence check, generous about formatting.

    Treats blank/unclear/None as equivalent ('no committed answer').
    For numerical values compares the LAST number in each string
    so 'IR2 = 39.6 mA' agrees with '39.6 mA'.
    For multi-value strings compares each (name, number) pair after
    stripping optional 'V_' prefix.
    """
    p1_empty = _is_empty(p1_value, p1_kind)
    p2_empty = _is_empty(p2_value, p2_kind)
    if p1_empty and p2_empty:
        return True
    if p1_empty or p2_empty:
        return False

    s1 = str(p1_value).strip()
    s2 = str(p2_value).strip()

    # MCQ: take first A-E letter from each
    if _is_mcq_letter(s1) and _is_mcq_letter(s2):
        return s1.lstrip()[0].upper() == s2.lstrip()[0].upper()

    # Multi-value: contains at least one '=' on either side AND we can
    # parse at least two labelled values from each.
    if "=" in s1 and "=" in s2:
        d1 = _multi_value_dict(s1)
        d2 = _multi_value_dict(s2)
        if len(d1) >= 2 and len(d2) >= 2:
            if set(d1.keys()) != set(d2.keys()):
                return False
            return all(_numbers_close(d1[k], d2[k]) for k in d1)

    # Single numerical: compare the last number in each string
    n1 = _last_number(s1)
    n2 = _last_number(s2)
    if n1 is not None and n2 is not None:
        return _numbers_close(n1, n2)

    # Fall back to case-insensitive string equality
    return s1.lower() == s2.lower()


def bump_confidence(level: str) -> str:
    if level == "low":
        return "medium"
    if level == "medium":
        return "high"
    return "high"


# --------------------------------------------------------------------------
# Processing
# --------------------------------------------------------------------------

def needs_pass2(entry: dict) -> bool:
    if "pass2" in entry:
        return False
    return entry.get("confidence") in ("medium", "low")


def process_paper(
    answers_path: Path, client: Anthropic
) -> tuple[int, int, int]:
    """Returns (n_rechecked, n_agreed, n_disagreed) for this paper."""
    data = json.loads(answers_path.read_text(encoding="utf-8"))
    stem = answers_path.stem

    n_rechecked = n_agreed = n_disagreed = 0

    for qkey, entry in data["questions"].items():
        if not needs_pass2(entry):
            continue
        if "bbox_px" not in entry or "page" not in entry:
            continue

        page_path = PAGES_DIR / f"{stem}_p{entry['page']}.png"
        if not page_path.exists():
            print(
                f"    Q{qkey}: page image missing ({page_path}), skipping"
            )
            continue

        img = Image.open(str(page_path))
        x, y, w, h = entry["bbox_px"]
        margin = 12
        crop = img.crop((
            max(0, x - margin),
            max(0, y - margin),
            min(img.width, x + w + margin),
            min(img.height, y + h + margin),
        ))

        try:
            p2 = call_pass2(client, crop)
        except Exception as e:
            print(f"    Q{qkey}: ERROR {e}")
            entry["pass2"] = {"error": str(e)}
            n_rechecked += 1
            continue

        n_rechecked += 1
        # Stash the original pass1 read once
        if "pass1" not in entry:
            entry["pass1"] = {
                "value": entry.get("value"),
                "value_kind": entry.get("value_kind"),
                "confidence": entry.get("confidence"),
                "visible_marks": entry.get("visible_marks", []),
                "notes": entry.get("notes", ""),
            }
        entry["pass2"] = {
            "value": p2.get("value"),
            "value_kind": p2.get("value_kind"),
            "confidence": p2.get("confidence"),
            "all_visible_marks": p2.get("all_visible_marks", []),
            "reasoning": p2.get("reasoning", ""),
        }

        agree = reads_agree(
            entry["pass1"]["value"], entry["pass1"]["value_kind"],
            p2.get("value"), p2.get("value_kind"),
        )
        entry["passes_agree"] = agree
        if agree:
            n_agreed += 1
            # Bump confidence one level (low->medium, medium->high).
            new_conf = bump_confidence(entry["pass1"]["confidence"])
            entry["confidence"] = new_conf
            # The committed value stays as Pass 1 (they're equivalent).
            marker = "AGREE  "
            print(
                f"    Q{qkey}: {marker}  p1={entry['pass1']['value']!r}"
                f"  p2={p2.get('value')!r}  -> {new_conf}"
            )
        else:
            n_disagreed += 1
            entry["confidence"] = "low"  # keep flagged
            existing_notes = entry.get("notes", "") or ""
            entry["notes"] = (
                (existing_notes + " ").strip()
                + f"[Pass 2 disagreed: p1={entry['pass1']['value']!r} "
                f"vs p2={p2.get('value')!r}]"
            )
            marker = "DISAGRE"
            print(
                f"    Q{qkey}: {marker}  p1={entry['pass1']['value']!r}"
                f"  p2={p2.get('value')!r}  -> kept low"
            )

    answers_path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return n_rechecked, n_agreed, n_disagreed


def find_answers_jsons(
    version: str, filename: str | None
) -> list[Path]:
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
    ap.add_argument("--file", default=None,
                    help="Process only this PDF filename")
    ap.add_argument("--skip-done", action="store_true",
                    help="Skip papers whose every medium/low entry already "
                         "has a pass2 field")
    args = ap.parse_args()

    load_dotenv(override=True)
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("ANTHROPIC_API_KEY not set (check .env)", file=sys.stderr)
        return 1

    paths = find_answers_jsons(args.version, args.file)
    if not paths:
        raise SystemExit("no answer JSONs to process")
    print(f"Found {len(paths)} answer JSONs for version {args.version}")

    client = Anthropic()
    totals = (0, 0, 0)

    for i, p in enumerate(paths, start=1):
        if args.skip_done:
            d = json.loads(p.read_text(encoding="utf-8"))
            if not any(needs_pass2(e) for e in d["questions"].values()):
                print(f"[{i}/{len(paths)}] {p.stem}  SKIP")
                continue
        print(f"[{i}/{len(paths)}] {p.stem}")
        rc, ag, dis = process_paper(p, client)
        totals = (totals[0] + rc, totals[1] + ag, totals[2] + dis)
        if rc == 0:
            print("  no medium/low entries; nothing to do")
        else:
            print(f"  rechecked={rc}  agreed={ag}  disagreed={dis}")

    print()
    print("=== summary ===")
    print(f"  total rechecked:  {totals[0]}")
    print(f"  total agreed:     {totals[1]}")
    print(f"  total disagreed:  {totals[2]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
