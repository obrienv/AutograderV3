"""label_boxes_vision.py

Vision-AI-only box labeller. Per-box OCR via Claude Opus 4.7 plus
answer-key fuzzy match to label Q1..Q20 on each paper.

This module is NOT the default labeller. The default is
scripts/label_boxes_ocr.py (Tesseract + per-box vision fallback),
which is faster and cheaper for the common case. label_boxes_vision
is preserved as an explicitly-invokable module for cases where
Tesseract is unavailable, where you want to re-OCR everything with
the model directly, or where you're doing a vision-vs-OCR shadow
comparison.

The matching code (tokenize, match_score, score_against_key,
build_answer_key_signatures, call_ocr) lives here and is imported
unchanged by label_boxes_ocr - do not duplicate it.

Reads:
  state/boxes/<stem>.json                (from detect_boxes.py)
  state/answer_key_version_<X>.json      (from extract_answer_keys.py)
  state/boxes/_pages/<stem>_p<N>.png     (cached page renders)

Writes:
  state/labeled/<stem>.json

For each detected box on a paper, this module:
  1. Crops the box from the cached page PNG.
  2. Sends the crop to Claude Opus 4.7 vision asking for the printed
     question text only (the typed exam wording, not handwriting or
     circuit annotations).
  3. Scores the OCR text against every question in the answer key
     using a precision metric on question_text + topic combined.
  4. Assigns each box its highest-scoring question label.
  5. Flags duplicates (two boxes -> same Q) and unmatched boxes.

Cost: ~20 vision calls per paper (~$0.80 per paper).

CLI:
  python scripts/label_boxes_vision.py --version A --file student_a.pdf
  python scripts/label_boxes_vision.py --version A
  python scripts/label_boxes_vision.py --version A --skip-done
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


BOXES_DIR = Path("state/boxes")
ANSWER_KEY_DIR = Path("state")
OUT_DIR = Path("state/labeled")

MODEL = "claude-opus-4-7"

# Minimum acceptable precision score for a confident label.
# Below this the box is flagged as needing human review.
MIN_MATCH_SCORE = 0.30


# --------------------------------------------------------------------------
# Prompts
# --------------------------------------------------------------------------

OCR_SYSTEM_PROMPT = """\
You read the printed (typeset) question text from a single question box
on an avionics exam paper. You ignore everything that is not the printed
question:
  - student handwriting (calculations, circled letters, scribbles)
  - circuit diagrams and component symbols
  - any extracted-answer text the student wrote

You return only the printed text inside the box exactly as printed,
including any printed multiple-choice options A through E.

Return strictly a JSON object with no surrounding prose:

{
  "printed_text": "<the full printed question text including any options>",
  "confidence": "high" | "medium" | "low",
  "notes": "<short reasoning, especially anything ambiguous or partially obscured by handwriting>"
}
"""

OCR_USER_PROMPT = "Read the printed question text from this question box."


# --------------------------------------------------------------------------
# OCR call
# --------------------------------------------------------------------------

def image_to_b64_png(img: Image.Image) -> str:
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return base64.standard_b64encode(buf.getvalue()).decode("ascii")


def call_ocr(client: Anthropic, crop: Image.Image) -> dict:
    b64 = image_to_b64_png(crop)
    resp = client.messages.create(
        model=MODEL,
        max_tokens=1200,
        system=OCR_SYSTEM_PROMPT,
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
                    {"type": "text", "text": OCR_USER_PROMPT},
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
# Matching
# --------------------------------------------------------------------------

_STOPWORDS = {
    "a", "an", "the", "is", "are", "was", "were", "of", "in", "on", "at",
    "to", "for", "and", "or", "but", "with", "as", "by", "from", "be",
    "this", "that", "it", "its", "if", "then", "what", "which", "when",
    "where", "how", "why", "circuit", "shown", "find", "value", "answer",
    "given", "below", "above", "following", "statement", "statements",
    "correct", "true", "mcq",
}


def tokenize(text: str) -> set[str]:
    """Build a token set for fuzzy answer-key matching.

    Combines two signals:
      1. Multichar alphanumeric runs (preserves 'R1', 'Vin_1', '50K' whole).
      2. Bare numeric runs (so '50K' also yields '50', matching the
         spaced answer-key form '50 kΩ' which yields '50').

    This dual extraction lets OCR forms like '4V', '50K' match the
    answer key's '4 V', '50 kΩ' without losing the longer alphanumeric
    component labels that disambiguate near-duplicate questions.
    """
    if not text:
        return set()
    # Normalise a few unicode forms back to ASCII-ish for fair matching
    text = text.lower()
    text = text.replace("ω", " ohm ").replace("µ", "u")
    text = text.replace("≈", " ").replace("≅", " ").replace("π", "pi")
    text = text.replace("β", "beta").replace("α", "alpha")

    # Multichar alphanumeric (length >= 2) runs
    multichar = set(re.findall(r"[a-z0-9_]{2,}", text))
    # Plain integer runs (catches single digits and numbers embedded
    # next to letters, e.g., '4' inside '4V' or '1' inside 'Vin_1')
    numbers = set(re.findall(r"\d+", text))

    return (multichar | numbers) - _STOPWORDS


def match_score(ocr_tokens: set[str], key_tokens: set[str]) -> float:
    """Precision-style score: fraction of the answer-key signature that
    appears in the OCR text. Jaccard would penalise short keys (the
    union balloons with the OCR's MCQ option text), so we use precision
    against the smaller key signature instead. Returns 0 if either side
    is empty."""
    if not ocr_tokens or not key_tokens:
        return 0.0
    inter = ocr_tokens & key_tokens
    return len(inter) / len(key_tokens)


def build_answer_key_signatures(answer_key: dict) -> dict[str, set[str]]:
    """Return {qnum: token set} combining question_text + topic."""
    sigs: dict[str, set[str]] = {}
    for qnum, q in answer_key["questions"].items():
        sigs[qnum] = tokenize(
            f"{q.get('question_text', '')} {q.get('topic', '')}"
        )
    return sigs


def score_against_key(
    ocr_text: str, key_sigs: dict[str, set[str]]
) -> list[tuple[str, float]]:
    ocr_tokens = tokenize(ocr_text)
    scored = [(q, match_score(ocr_tokens, sig)) for q, sig in key_sigs.items()]
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored


# --------------------------------------------------------------------------
# Per-paper processing
# --------------------------------------------------------------------------

def process_paper(
    boxes_json_path: Path,
    answer_key: dict,
    client: Anthropic,
) -> dict:
    boxes_data = json.loads(boxes_json_path.read_text(encoding="utf-8"))
    key_sigs = build_answer_key_signatures(answer_key)

    labels: list[dict] = []
    page_cache: dict[int, Image.Image] = {}

    for i, box in enumerate(boxes_data["boxes"]):
        page_n = box["page"]
        if page_n not in page_cache:
            page_cache[page_n] = Image.open(box["page_image"])
        page_img = page_cache[page_n]

        x, y, w, h = box["bbox_px"]
        # Add a small margin so we don't clip the printed text
        margin = 8
        x0 = max(0, x - margin)
        y0 = max(0, y - margin)
        x1 = min(page_img.width, x + w + margin)
        y1 = min(page_img.height, y + h + margin)
        crop = page_img.crop((x0, y0, x1, y1))

        try:
            ocr = call_ocr(client, crop)
            ocr_text = ocr.get("printed_text", "") or ""
            ocr_conf = ocr.get("confidence", "low")
            ocr_notes = ocr.get("notes", "")
        except Exception as e:
            print(f"    box {i} (page {page_n}): OCR ERROR {e}")
            labels.append({
                "box_index": i,
                "page": page_n,
                "bbox_px": box["bbox_px"],
                "ocr_text": None,
                "ocr_confidence": "error",
                "ocr_notes": str(e),
                "matched_question": None,
                "match_score": 0.0,
                "second_best": None,
            })
            continue

        scored = score_against_key(ocr_text, key_sigs)
        best_q, best_score = scored[0]
        second_q, second_score = scored[1] if len(scored) > 1 else (None, 0.0)

        confident = best_score >= MIN_MATCH_SCORE
        labels.append({
            "box_index": i,
            "page": page_n,
            "bbox_px": box["bbox_px"],
            "ocr_text": ocr_text,
            "ocr_confidence": ocr_conf,
            "ocr_notes": ocr_notes,
            "matched_question": best_q if confident else None,
            "match_score": round(best_score, 3),
            "second_best": {
                "question": second_q,
                "score": round(second_score, 3),
            },
        })
        marker = "" if confident else "  LOW-SCORE"
        print(
            f"    box {i} p{page_n}: -> {best_q} ({best_score:.2f}){marker}"
            f"   ocr={ocr_text[:80]!r}"
        )

    # Find duplicate matches (two boxes -> same question)
    qcount: dict[str, list[int]] = {}
    for lbl in labels:
        q = lbl["matched_question"]
        if q:
            qcount.setdefault(q, []).append(lbl["box_index"])
    duplicates = {q: idxs for q, idxs in qcount.items() if len(idxs) > 1}

    unmatched = [
        lbl["box_index"] for lbl in labels if lbl["matched_question"] is None
    ]

    matched_questions = sorted(
        q for q in qcount.keys() if len(qcount[q]) == 1
    )
    missing_questions = [
        f"Q{i}" for i in range(1, 21) if f"Q{i}" not in matched_questions
    ]

    return {
        "source_filename": boxes_data["source_filename"],
        "version": boxes_data["version"],
        "box_count": boxes_data["box_count"],
        "matched_uniquely": len(matched_questions),
        "duplicates": duplicates,
        "unmatched_box_indexes": unmatched,
        "missing_questions": missing_questions,
        "labels": labels,
    }


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def find_boxes_jsons(version: str, filename: str | None) -> list[Path]:
    all_paths = sorted(BOXES_DIR.glob("*.json"))
    if filename:
        wanted_stem = Path(filename).stem
        out = [p for p in all_paths if p.stem == wanted_stem]
        if not out:
            raise SystemExit(f"no boxes JSON for {filename}")
        return out
    # filter by version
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
                    help="Process only this PDF filename (boxes JSON stem)")
    ap.add_argument("--skip-done", action="store_true")
    args = ap.parse_args()

    load_dotenv(override=True)
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("ANTHROPIC_API_KEY not set (check .env)", file=sys.stderr)
        return 1

    key_path = ANSWER_KEY_DIR / f"answer_key_version_{args.version}.json"
    if not key_path.exists():
        raise SystemExit(
            f"answer key not found: {key_path}. "
            f"Run scripts/extract_answer_keys.py first."
        )
    answer_key = json.loads(key_path.read_text(encoding="utf-8"))

    boxes_paths = find_boxes_jsons(args.version, args.file)
    if not boxes_paths:
        raise SystemExit("no boxes JSONs to process")
    print(f"Found {len(boxes_paths)} box JSONs for version {args.version}")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    client = Anthropic()

    for i, bp in enumerate(boxes_paths, start=1):
        out_path = OUT_DIR / bp.name
        if args.skip_done and out_path.exists():
            print(f"[{i}/{len(boxes_paths)}] {bp.stem}  SKIP")
            continue
        print(f"[{i}/{len(boxes_paths)}] {bp.stem}")
        record = process_paper(bp, answer_key, client)
        out_path.write_text(
            json.dumps(record, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        print(
            f"  matched uniquely: {record['matched_uniquely']}/20"
            f"   duplicates: {len(record['duplicates'])}"
            f"   unmatched boxes: {len(record['unmatched_box_indexes'])}"
            f"   missing Qs: {len(record['missing_questions'])}"
        )
        if record["duplicates"]:
            print(f"  DUPLICATES: {record['duplicates']}")
        if record["missing_questions"]:
            print(f"  MISSING: {record['missing_questions']}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
