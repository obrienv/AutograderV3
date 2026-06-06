"""extract_answers.py

Pass 1 of the three-pass extract-and-grade flow. Reads the student's
final committed answer from each question box. ANSWER-BLIND - the
model is never shown the correct answer.

Reads:
  state/labeled/<stem>.json           (from label_boxes_ocr.py, the
                                       default labeller; or
                                       label_boxes_vision.py if it was
                                       invoked directly)
  state/identity/<stem>.json          (from extract_identity.py, optional)
  state/boxes/_pages/<stem>_p<N>.png  (cached 300 DPI page renders)

Writes:
  state/answers/<stem>.json           per-student answer audit trail

Per-student schema (handoff-compliant):
{
  "source_filename": "student_a.pdf",
  "student_id": "c00000001",
  "student_name": "Student A",
  "version": "A",
  "questions": {
    "1": {
      "value": "A",
      "value_kind": "mcq",
      "confidence": "high",
      "visible_marks": ["circled letter A"],
      "notes": "",
      "override_verdict_if_right": "right",
      "override_verdict_if_wrong": "wrong"
    },
    ...
  }
}

Override usage: to force a verdict on Q7, edit Q7's entry in the
student JSON and delete the _if_right or _if_wrong suffix on one
line so the field reads override_verdict. The grader acts only on a
field literally named override_verdict; the unused parked toggle
sits there harmlessly.

CLI:
  python scripts/extract_answers.py --version A --file student_a.pdf
  python scripts/extract_answers.py --version A
  python scripts/extract_answers.py --version A --skip-done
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


LABELED_DIR = Path("state/labeled")
IDENTITY_DIR = Path("state/identity")
OUT_DIR = Path("state/answers")

MODEL = "claude-opus-4-7"

EXTRACT_SYSTEM_PROMPT = """\
You read the student's FINAL committed answer from a single question
box on an avionics exam paper. The box has a printed question (and
optionally a circuit diagram) at the top and the student's
handwritten work and answer in the remaining space.

You DO NOT know the correct answer and you DO NOT speculate about
what it should be. You DO NOT correct the student. If the answer
looks wrong to you, you still report what the student actually
wrote.

You enumerate every visible answer-relevant mark before deciding
the committed value:
  - For MCQ-style questions, look for circled letters, ticked
    options, underlined or otherwise visibly-selected options A
    through E. A single mark = committed. Multiple marks without
    crossings = no clear commitment. Crossed out and re-marked =
    the most recent mark.
  - For calculation questions, look for circled or boxed numerical
    values, an explicit "Answer = X" or similar, or the last value
    written in the working. Circled or boxed values are canonical
    when present.
  - For multi-part calculation questions (e.g. asks for V_A, V_B,
    V_C), look for a labelled value for each part. Return them
    together as a single value string like "V_A = 2 V, V_B = 2 V,
    V_C = -2 V" and set value_kind = "multi_value".

You err toward LOWER confidence:
  - "high"   single unambiguous mark or boxed/circled value
  - "medium" clear final value with some ambiguity (faint, small
             unit confusion, etc.)
  - "low"    multiple unresolved marks, no visible answer, scribbled
             out without replacement, or hard-to-read writing

You return strict JSON with no surrounding prose:

{
  "value": "<committed answer as a string, or null if blank/unclear>",
  "value_kind": "mcq" | "numerical" | "multi_value" | "blank" | "unclear",
  "confidence": "high" | "medium" | "low",
  "visible_marks": ["<short description of each answer-relevant mark>"],
  "notes": "<short reasoning, especially anything ambiguous>"
}
"""

EXTRACT_USER_PROMPT = (
    "Read the student's final committed answer from this question box."
)


# --------------------------------------------------------------------------
# Vision call
# --------------------------------------------------------------------------

def image_to_b64_png(img: Image.Image) -> str:
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return base64.standard_b64encode(buf.getvalue()).decode("ascii")


def call_extract(client: Anthropic, crop: Image.Image) -> dict:
    b64 = image_to_b64_png(crop)
    resp = client.messages.create(
        model=MODEL,
        max_tokens=900,
        system=EXTRACT_SYSTEM_PROMPT,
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
                    {"type": "text", "text": EXTRACT_USER_PROMPT},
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
# Per-paper processing
# --------------------------------------------------------------------------

def find_page_image(labeled: dict, label: dict, paper_stem: str) -> Path:
    """The labeled JSON keeps bbox_px and page; the page PNG path was
    written by detect_boxes.py to state/boxes/_pages/<stem>_p<N>.png."""
    return Path("state/boxes/_pages") / f"{paper_stem}_p{label['page']}.png"


def load_identity(stem: str) -> dict | None:
    p = IDENTITY_DIR / f"{stem}.json"
    if not p.exists():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def crop_box(page_path: Path, bbox: list[int], margin: int = 12) -> Image.Image:
    img = Image.open(str(page_path))
    x, y, w, h = bbox
    x0 = max(0, x - margin)
    y0 = max(0, y - margin)
    x1 = min(img.width, x + w + margin)
    y1 = min(img.height, y + h + margin)
    return img.crop((x0, y0, x1, y1))


def process_paper(
    labeled_path: Path, client: Anthropic
) -> dict:
    labeled = json.loads(labeled_path.read_text(encoding="utf-8"))
    stem = labeled_path.stem
    ident = load_identity(stem)

    student_id = None
    student_name = None
    if ident:
        rm = ident.get("roster_match", {})
        student_id = rm.get("matched_id")
        student_name = rm.get("matched_name")

    questions: dict[str, dict] = {}

    for lbl in labeled["labels"]:
        qnum = lbl.get("matched_question")
        if not qnum:
            # Unmatched box - record under an "unmatched_<i>" key so we
            # do not silently drop it.
            key = f"unmatched_box_{lbl['box_index']}"
            questions[key] = {
                "value": None,
                "value_kind": "unclear",
                "confidence": "low",
                "visible_marks": [],
                "notes": (
                    "Box was not labelled to a question in Phase B. "
                    "No extraction attempted."
                ),
                "box_index": lbl["box_index"],
                "page": lbl["page"],
                "bbox_px": lbl["bbox_px"],
                "override_verdict_if_right": "right",
                "override_verdict_if_wrong": "wrong",
            }
            continue

        qnum_int = int(qnum.lstrip("Q"))
        qkey = str(qnum_int)
        if qkey in questions:
            # Duplicate match from Phase B - this should be rare and
            # is already flagged in the labeled JSON. Skip this second
            # box; keep the first.
            print(
                f"    WARN: {qkey} already filled - duplicate match. "
                f"Skipping box {lbl['box_index']}."
            )
            continue

        page_path = find_page_image(labeled, lbl, stem)
        crop = crop_box(page_path, lbl["bbox_px"])

        try:
            extracted = call_extract(client, crop)
        except Exception as e:
            print(f"    box {lbl['box_index']} ({qkey}): ERROR {e}")
            questions[qkey] = {
                "value": None,
                "value_kind": "unclear",
                "confidence": "low",
                "visible_marks": [],
                "notes": f"Extraction error: {e}",
                "box_index": lbl["box_index"],
                "page": lbl["page"],
                "bbox_px": lbl["bbox_px"],
                "override_verdict_if_right": "right",
                "override_verdict_if_wrong": "wrong",
            }
            continue

        entry = {
            "value": extracted.get("value"),
            "value_kind": extracted.get("value_kind", "unclear"),
            "confidence": extracted.get("confidence", "low"),
            "visible_marks": extracted.get("visible_marks", []),
            "notes": extracted.get("notes", ""),
            "box_index": lbl["box_index"],
            "page": lbl["page"],
            "bbox_px": lbl["bbox_px"],
            "override_verdict_if_right": "right",
            "override_verdict_if_wrong": "wrong",
        }
        questions[qkey] = entry
        print(
            f"    box {lbl['box_index']} -> Q{qnum_int}: "
            f"value={entry['value']!r} ({entry['confidence']})  kind={entry['value_kind']}"
        )

    return {
        "source_filename": labeled["source_filename"],
        "version": labeled["version"],
        "student_id": student_id,
        "student_name": student_name,
        "questions": questions,
    }


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def find_labeled_jsons(version: str, filename: str | None) -> list[Path]:
    all_paths = sorted(LABELED_DIR.glob("*.json"))
    if filename:
        stem = Path(filename).stem
        out = [p for p in all_paths if p.stem == stem]
        if not out:
            raise SystemExit(f"no labeled JSON for {filename}")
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
    ap.add_argument("--skip-done", action="store_true")
    args = ap.parse_args()

    load_dotenv(override=True)
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("ANTHROPIC_API_KEY not set (check .env)", file=sys.stderr)
        return 1

    labeled_paths = find_labeled_jsons(args.version, args.file)
    if not labeled_paths:
        raise SystemExit("no labeled JSONs to process")
    print(f"Found {len(labeled_paths)} papers for version {args.version}")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    client = Anthropic()

    summary_rows: list[tuple[str, int, int, int]] = []

    for i, lp in enumerate(labeled_paths, start=1):
        out_path = OUT_DIR / lp.name
        if args.skip_done and out_path.exists():
            print(f"[{i}/{len(labeled_paths)}] {lp.stem}  SKIP")
            continue
        print(f"[{i}/{len(labeled_paths)}] {lp.stem}")
        record = process_paper(lp, client)
        out_path.write_text(
            json.dumps(record, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

        high = sum(
            1 for q in record["questions"].values()
            if q["confidence"] == "high"
        )
        medium = sum(
            1 for q in record["questions"].values()
            if q["confidence"] == "medium"
        )
        low = sum(
            1 for q in record["questions"].values()
            if q["confidence"] == "low"
        )
        print(
            f"  confidence: high={high}  medium={medium}  low={low}"
            f"   student_id={record['student_id']}"
        )
        summary_rows.append((lp.stem, high, medium, low))

    if summary_rows:
        print()
        print("=== summary ===")
        print(f"  {'paper':<40}  high  med  low")
        for stem, h, m, lo in summary_rows:
            print(f"  {stem[:40]:<40}  {h:>4}  {m:>3}  {lo:>3}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
