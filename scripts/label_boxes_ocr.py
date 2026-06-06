"""label_boxes_ocr.py

DEFAULT box labeller. For each detected box on a paper, runs
Tesseract on a tight crop of the printed question-text region,
fuzzy-matches the OCR output against the answer key, and falls back
to Claude vision on a per-box basis when the Tesseract confidence is
below threshold. Writes labels to state/labeled/ - the same location
the rest of the pipeline (extract_answers, dashboard, compare_labels)
reads from.

The vision-only labeller lives at scripts/label_boxes_vision.py. It
is preserved as an explicitly-invokable fallback module but is no
longer the default.

Reads:
  state/boxes/<stem>.json
  state/answer_key_version_<X>.json
  state/boxes/_pages/<stem>_p<N>.png   (cached 300 DPI page renders)

Writes:
  state/labeled/<stem>.json    (default; --output overrides)

For each box:
  1. Crop a top strip of the box image (the printed question text
     region; default top 40% by height).
  2. Run pytesseract on the strip.
  3. Tokenise + fuzzy-match using the precision matcher imported
     from label_boxes_vision (no reimplementation of the matching
     code).
  4. If best-match score is below the fallback threshold (default
     0.40), fall back to a single Claude vision call for that one
     box using label_boxes_vision.call_ocr.
  5. Each label is tagged with source: 'tesseract' | 'vision_fallback'.
  6. Fallbacks are logged to stdout.

CLI:
  python scripts/label_boxes_ocr.py --version A
  python scripts/label_boxes_ocr.py --version A --file student_a.pdf
  python scripts/label_boxes_ocr.py --version A --skip-done
  python scripts/label_boxes_ocr.py --version A --no-fallback
  python scripts/label_boxes_ocr.py --version A --top-fraction 0.35
  python scripts/label_boxes_ocr.py --version A --output state/labels_alt/

Cost: free for OCR-resolved boxes; ~$0.04 per fallback (Anthropic
vision). Validated fallback rate is ~2% on this dataset.

Requires Tesseract installed at the OS level - see README.md.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import pytesseract
from dotenv import load_dotenv
from PIL import Image


# Reuse the vision-AI labeller's tokenise / match_score / signature
# builder / call_ocr - no duplication of the matching code.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from label_boxes_vision import (  # noqa: E402
    MIN_MATCH_SCORE as VISION_MIN_MATCH_SCORE,
    build_answer_key_signatures,
    call_ocr as call_vision_ocr,
    match_score,
    score_against_key,
    tokenize,
)


BOXES_DIR = Path("state/boxes")
ANSWER_KEY_DIR = Path("state")
DEFAULT_OUT_DIR = Path("state/labeled")
PAGES_DIR = BOXES_DIR / "_pages"

# Threshold under which a Tesseract read is considered too weak and
# we fall back to vision AI. Set above label_boxes_vision's match
# threshold (0.30) as defence-in-depth: any Tesseract read that
# scores 0.30-0.40 still gets a second opinion from vision, even
# though the score alone might be "good enough".
OCR_FALLBACK_THRESHOLD = 0.40

# Default fraction of the box height to crop for OCR. Question text
# is printed at the top; circuit diagrams and handwriting below add
# noise that hurts Tesseract output.
DEFAULT_TOP_FRACTION = 0.40

# pytesseract page segmentation mode: 11 = sparse text. PSM 6
# (uniform block) fails on layouts with a question stem, a blank
# line, and an option list - it captures only fragments of the
# right side of each line. PSM 11 treats the lines as independent
# text runs and reads them cleanly on this exam's layout.
TESSERACT_CONFIG = "--psm 11"


# --------------------------------------------------------------------------
# Tesseract config
# --------------------------------------------------------------------------

def configure_tesseract() -> str | None:
    """Locate the tesseract binary. Returns the path used, or None
    if it's already on PATH. Raises SystemExit with an actionable
    install hint if no binary is found."""
    # Honour TESSERACT_CMD env var first if set
    env_path = os.environ.get("TESSERACT_CMD")
    candidates = [env_path] if env_path else []
    candidates += [
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
        r"C:\Users\vince\AppData\Local\Programs\Tesseract-OCR\tesseract.exe",
    ]
    for c in candidates:
        if c and Path(c).exists():
            pytesseract.pytesseract.tesseract_cmd = c
            return c
    # Try the default (assume on PATH) and check it works
    try:
        pytesseract.get_tesseract_version()
        return None
    except pytesseract.TesseractNotFoundError:
        raise SystemExit(
            "tesseract binary not found.\n"
            "Install it:\n"
            "  winget install --id UB-Mannheim.TesseractOCR\n"
            "or download https://github.com/UB-Mannheim/tesseract/wiki\n"
            "After install, verify with: tesseract --version\n"
            "If not on PATH, set TESSERACT_CMD=<full path to tesseract.exe>"
        )


# --------------------------------------------------------------------------
# OCR + match per box
# --------------------------------------------------------------------------

def crop_top_strip(
    page_path: Path, bbox: list[int], top_fraction: float
) -> Image.Image:
    img = Image.open(str(page_path))
    x, y, w, h = bbox
    # Extend a small margin and take the top strip only
    margin = 8
    x0 = max(0, x - margin)
    y0 = max(0, y - margin)
    strip_h = int(h * top_fraction)
    x1 = min(img.width, x + w + margin)
    y1 = min(img.height, y + strip_h + margin)
    return img.crop((x0, y0, x1, y1))


def crop_full_box(page_path: Path, bbox: list[int]) -> Image.Image:
    img = Image.open(str(page_path))
    x, y, w, h = bbox
    margin = 8
    return img.crop((
        max(0, x - margin),
        max(0, y - margin),
        min(img.width, x + w + margin),
        min(img.height, y + h + margin),
    ))


def ocr_strip(strip_img: Image.Image) -> str:
    """Run Tesseract on the cropped strip and return its text output."""
    # Grayscale tends to give cleaner OCR on these scans than RGB.
    if strip_img.mode != "L":
        strip_img = strip_img.convert("L")
    return pytesseract.image_to_string(strip_img, config=TESSERACT_CONFIG)


def confidence_from_score(score: float) -> str:
    if score >= 0.60:
        return "high"
    if score >= 0.40:
        return "medium"
    return "low"


# --------------------------------------------------------------------------
# Per-paper processing
# --------------------------------------------------------------------------

def process_paper(
    boxes_json_path: Path,
    answer_key: dict,
    top_fraction: float,
    fallback_threshold: float,
    allow_fallback: bool,
    vision_client,
) -> tuple[dict, dict]:
    """Return (record, paper_stats). paper_stats reports tesseract/
    fallback counts."""
    boxes_data = json.loads(boxes_json_path.read_text(encoding="utf-8"))
    key_sigs = build_answer_key_signatures(answer_key)
    stem = boxes_json_path.stem

    labels: list[dict] = []
    n_tess = 0
    n_fallback = 0
    n_error = 0

    for i, box in enumerate(boxes_data["boxes"]):
        page_n = box["page"]
        page_path = PAGES_DIR / f"{stem}_p{page_n}.png"

        strip = crop_top_strip(page_path, box["bbox_px"], top_fraction)
        try:
            tess_text = ocr_strip(strip)
        except Exception as e:
            print(f"    box {i} p{page_n}: TESSERACT ERROR {e}")
            n_error += 1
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
                "source": "tesseract_error",
            })
            continue

        scored = score_against_key(tess_text, key_sigs)
        best_q, best_score = scored[0]
        second_q, second_score = scored[1] if len(scored) > 1 else (None, 0.0)

        if best_score >= fallback_threshold or not allow_fallback:
            confident = best_score >= fallback_threshold
            labels.append({
                "box_index": i,
                "page": page_n,
                "bbox_px": box["bbox_px"],
                "ocr_text": tess_text,
                "ocr_confidence": confidence_from_score(best_score),
                "ocr_notes": "",
                "matched_question": best_q if confident else None,
                "match_score": round(best_score, 3),
                "second_best": {
                    "question": second_q,
                    "score": round(second_score, 3),
                },
                "source": "tesseract",
            })
            n_tess += 1
            mk = "" if confident else "  LOW-SCORE"
            print(
                f"    box {i:>2} p{page_n}: tess -> {best_q} "
                f"({best_score:.2f}){mk}"
            )
            continue

        # Fallback to vision AI
        print(
            f"    box {i:>2} p{page_n}: tess weak ({best_score:.2f}, "
            f"best={best_q!r}) -> FALLBACK to vision"
        )
        full_crop = crop_full_box(page_path, box["bbox_px"])
        try:
            v = call_vision_ocr(vision_client, full_crop)
            v_text = v.get("printed_text", "") or ""
            v_conf = v.get("confidence", "low")
            v_notes = v.get("notes", "")
        except Exception as e:
            print(f"      vision fallback ERROR {e}")
            n_error += 1
            labels.append({
                "box_index": i,
                "page": page_n,
                "bbox_px": box["bbox_px"],
                "ocr_text": tess_text,
                "ocr_confidence": "error",
                "ocr_notes": (
                    f"tesseract score {best_score:.2f} below threshold; "
                    f"vision fallback failed: {e}"
                ),
                "matched_question": None,
                "match_score": 0.0,
                "second_best": None,
                "source": "vision_fallback_error",
            })
            continue
        vis_scored = score_against_key(v_text, key_sigs)
        vis_best_q, vis_best_score = vis_scored[0]
        vis_second_q, vis_second_score = (
            vis_scored[1] if len(vis_scored) > 1 else (None, 0.0)
        )
        vis_confident = vis_best_score >= VISION_MIN_MATCH_SCORE
        labels.append({
            "box_index": i,
            "page": page_n,
            "bbox_px": box["bbox_px"],
            "ocr_text": v_text,
            "ocr_confidence": v_conf,
            "ocr_notes": (
                f"tesseract score {best_score:.2f} below {fallback_threshold} "
                f"-> vision fallback. " + v_notes
            ),
            "matched_question": vis_best_q if vis_confident else None,
            "match_score": round(vis_best_score, 3),
            "second_best": {
                "question": vis_second_q,
                "score": round(vis_second_score, 3),
            },
            "source": "vision_fallback",
        })
        n_fallback += 1
        print(
            f"      vision -> {vis_best_q} ({vis_best_score:.2f})"
        )

    # Summary derivations
    qcount: dict[str, list[int]] = {}
    for lbl in labels:
        q = lbl["matched_question"]
        if q:
            qcount.setdefault(q, []).append(lbl["box_index"])
    duplicates = {q: idxs for q, idxs in qcount.items() if len(idxs) > 1}
    unmatched = [
        lbl["box_index"] for lbl in labels if lbl["matched_question"] is None
    ]
    matched_uniquely = [q for q, idxs in qcount.items() if len(idxs) == 1]
    missing = [f"Q{i}" for i in range(1, 21) if f"Q{i}" not in matched_uniquely]

    record = {
        "source_filename": boxes_data["source_filename"],
        "version": boxes_data["version"],
        "box_count": boxes_data["box_count"],
        "matched_uniquely": len(matched_uniquely),
        "duplicates": duplicates,
        "unmatched_box_indexes": unmatched,
        "missing_questions": missing,
        "labels": labels,
        "ocr_settings": {
            "top_fraction": top_fraction,
            "fallback_threshold": fallback_threshold,
            "fallback_allowed": allow_fallback,
            "tesseract_config": TESSERACT_CONFIG,
        },
    }
    stats = {
        "n_tesseract": n_tess,
        "n_fallback": n_fallback,
        "n_error": n_error,
        "matched_uniquely": len(matched_uniquely),
        "duplicates": len(duplicates),
        "missing": len(missing),
    }
    return record, stats


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def find_boxes_jsons(version: str, filename: str | None) -> list[Path]:
    all_paths = sorted(BOXES_DIR.glob("*.json"))
    if filename:
        stem = Path(filename).stem
        out = [p for p in all_paths if p.stem == stem]
        if not out:
            raise SystemExit(f"no boxes JSON for {filename}")
        return out
    out = []
    for p in all_paths:
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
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
    ap.add_argument(
        "--no-fallback", action="store_true",
        help="Disable vision-AI fallback; use Tesseract only.",
    )
    ap.add_argument(
        "--top-fraction", type=float, default=DEFAULT_TOP_FRACTION,
        help=f"Top-of-box fraction to OCR (default {DEFAULT_TOP_FRACTION})",
    )
    ap.add_argument(
        "--fallback-threshold", type=float, default=OCR_FALLBACK_THRESHOLD,
        help=f"Match score below which to fall back (default {OCR_FALLBACK_THRESHOLD})",
    )
    ap.add_argument(
        "--output", type=Path, default=DEFAULT_OUT_DIR,
        help=(
            f"Directory to write labels JSON into (default "
            f"{DEFAULT_OUT_DIR}). Override for shadow-pattern A/B runs "
            "where you want to diff a new labeller config against the "
            "canonical labels without overwriting them."
        ),
    )
    args = ap.parse_args()
    out_dir: Path = args.output

    tess_path = configure_tesseract()
    print(
        f"tesseract version: {pytesseract.get_tesseract_version()}"
        + (f"  (binary: {tess_path})" if tess_path else "")
    )

    vision_client = None
    if not args.no_fallback:
        load_dotenv(override=True)
        if not os.environ.get("ANTHROPIC_API_KEY"):
            print(
                "ANTHROPIC_API_KEY not set; running with --no-fallback "
                "implied (will not invoke vision AI).",
                file=sys.stderr,
            )
        else:
            from anthropic import Anthropic
            vision_client = Anthropic()

    key_path = ANSWER_KEY_DIR / f"answer_key_version_{args.version}.json"
    if not key_path.exists():
        raise SystemExit(f"answer key not found: {key_path}")
    answer_key = json.loads(key_path.read_text(encoding="utf-8"))

    boxes_paths = find_boxes_jsons(args.version, args.file)
    if not boxes_paths:
        raise SystemExit("no boxes JSONs to process")
    print(f"Found {len(boxes_paths)} box JSONs for version {args.version}")
    print(f"Writing labels to: {out_dir}")

    out_dir.mkdir(parents=True, exist_ok=True)

    totals = {
        "papers": 0, "boxes": 0,
        "tesseract": 0, "fallback": 0, "error": 0,
    }

    for i, bp in enumerate(boxes_paths, start=1):
        out_path = out_dir / bp.name
        if args.skip_done and out_path.exists():
            print(f"[{i}/{len(boxes_paths)}] {bp.stem}  SKIP")
            continue
        print(f"[{i}/{len(boxes_paths)}] {bp.stem}")
        record, stats = process_paper(
            bp, answer_key,
            top_fraction=args.top_fraction,
            fallback_threshold=args.fallback_threshold,
            allow_fallback=(vision_client is not None),
            vision_client=vision_client,
        )
        out_path.write_text(
            json.dumps(record, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        print(
            f"  tesseract={stats['n_tesseract']}  "
            f"fallback={stats['n_fallback']}  error={stats['n_error']}  "
            f"matched_uniquely={stats['matched_uniquely']}/20  "
            f"duplicates={stats['duplicates']}  missing={stats['missing']}"
        )
        totals["papers"] += 1
        totals["boxes"] += len(record["labels"])
        totals["tesseract"] += stats["n_tesseract"]
        totals["fallback"] += stats["n_fallback"]
        totals["error"] += stats["n_error"]

    print()
    print("=== run totals ===")
    print(
        f"  papers={totals['papers']}  boxes={totals['boxes']}  "
        f"tesseract={totals['tesseract']}  fallback={totals['fallback']}  "
        f"error={totals['error']}"
    )
    if totals["boxes"]:
        pct = 100.0 * totals["fallback"] / totals["boxes"]
        print(f"  fallback rate: {pct:.1f}%")
    return 0


if __name__ == "__main__":
    sys.exit(main())
