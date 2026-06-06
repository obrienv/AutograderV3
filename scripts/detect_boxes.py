"""detect_boxes.py

Geometric detection of question boxes on student exam papers.

Reads:   inputs/student_papers/<version>/*.pdf
Writes:  state/boxes/<source_stem>.json                per-paper box list
         state/boxes/_overlay/<source_stem>_p<N>.png   visual sanity overlays

Detection is OpenCV-only, no model calls. Each non-cover page is rendered
at 300 DPI, thresholded, and full-width rectangles are found by external
contour search. The visual overlays let a human eyeball the result
before the labelling pass (OCR + answer-key match) is run.

CLI:
    python scripts/detect_boxes.py --version A
    python scripts/detect_boxes.py --version A --file student_a.pdf
    python scripts/detect_boxes.py --version A --skip-done

Per-paper JSON shape:
{
  "source_pdf": "...",
  "source_filename": "student_a.pdf",
  "render_dpi": 300,
  "page_count": 7,
  "expected_questions": 20,
  "boxes": [
    {
      "page": 2,
      "page_image": "state/boxes/_pages/student_a_p2.png",
      "bbox_px": [x, y, w, h],
      "page_size_px": [W, H]
    }, ...
  ],
  "box_count": 20,
  "anomalies": []
}
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path

import cv2
import fitz
import numpy as np


PAPERS_DIR = Path("inputs/student_papers")
OUT_DIR = Path("state/boxes")
PAGES_DIR = OUT_DIR / "_pages"
OVERLAY_DIR = OUT_DIR / "_overlay"

RENDER_DPI = 300
EXPECTED_QUESTIONS = 20

# Detection thresholds (in fractions of page dimensions)
MIN_BOX_WIDTH_FRAC = 0.80  # box must span at least 80% of page width
MIN_BOX_HEIGHT_FRAC = 0.04  # at least 4% of page height
MAX_BOX_HEIGHT_FRAC = 0.85  # cap to avoid taking the whole page as one box
DEDUPE_IOU_THRESHOLD = 0.85
# Scanner-edge artifacts produce "wrapper" rectangles that touch both
# the left and right page edges. Real question boxes always have an
# inset; observed inset is >= 43 px at 300 DPI.
EDGE_TOUCH_PX = 15


@dataclass
class Box:
    page: int
    x: int
    y: int
    w: int
    h: int
    page_w: int
    page_h: int

    @property
    def bbox(self) -> tuple[int, int, int, int]:
        return (self.x, self.y, self.w, self.h)

    @property
    def area(self) -> int:
        return self.w * self.h

    def iou(self, other: "Box") -> float:
        ax1, ay1, ax2, ay2 = self.x, self.y, self.x + self.w, self.y + self.h
        bx1, by1, bx2, by2 = other.x, other.y, other.x + other.w, other.y + other.h
        ix1, iy1 = max(ax1, bx1), max(ay1, by1)
        ix2, iy2 = min(ax2, bx2), min(ay2, by2)
        if ix2 <= ix1 or iy2 <= iy1:
            return 0.0
        inter = (ix2 - ix1) * (iy2 - iy1)
        union = self.area + other.area - inter
        return inter / union if union else 0.0


def render_page_rgb(pdf_path: Path, page_index: int, dpi: int) -> np.ndarray:
    doc = fitz.open(str(pdf_path))
    page = doc[page_index]
    mat = fitz.Matrix(dpi / 72, dpi / 72)
    pix = page.get_pixmap(matrix=mat)
    arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(
        pix.height, pix.width, pix.n
    )
    if pix.n == 4:
        arr = cv2.cvtColor(arr, cv2.COLOR_RGBA2RGB)
    return arr  # RGB


def detect_boxes_on_page(
    page_rgb: np.ndarray,
    page_index: int,
    contour_mode: int = cv2.RETR_EXTERNAL,
) -> list[Box]:
    """Find full-width bordered boxes on a single page image.

    contour_mode: default RETR_EXTERNAL returns only the outermost
    contours, which is what the normal flow wants (the size and
    wrapper-removal filters do the rest). Pass RETR_LIST to also pick
    up contours nested inside a page-spanning wrapper - useful from
    recover_boxes.py for papers whose page has a faint perimeter frame
    that swallows the legitimate boxes under RETR_EXTERNAL.
    """
    page_h, page_w = page_rgb.shape[:2]
    gray = cv2.cvtColor(page_rgb, cv2.COLOR_RGB2GRAY)

    # Otsu binary inverse: borders become white pixels on black.
    _, binary = cv2.threshold(
        gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU
    )

    # Close small gaps in the border lines so contours form clean rects.
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
    closed = cv2.morphologyEx(binary, cv2.MORPH_CLOSE, kernel, iterations=1)

    contours, _ = cv2.findContours(
        closed, contour_mode, cv2.CHAIN_APPROX_SIMPLE
    )

    candidates: list[Box] = []
    min_w = int(page_w * MIN_BOX_WIDTH_FRAC)
    min_h = int(page_h * MIN_BOX_HEIGHT_FRAC)
    max_h = int(page_h * MAX_BOX_HEIGHT_FRAC)

    for c in contours:
        x, y, w, h = cv2.boundingRect(c)
        if w < min_w:
            continue
        if h < min_h or h > max_h:
            continue
        candidates.append(Box(page_index + 1, x, y, w, h, page_w, page_h))

    # Sort top-to-bottom
    candidates.sort(key=lambda b: b.y)

    # Dedupe overlapping near-duplicates (outer + inner of thick border)
    deduped: list[Box] = []
    for b in candidates:
        if any(b.iou(k) >= DEDUPE_IOU_THRESHOLD for k in deduped):
            continue
        deduped.append(b)

    # Drop three kinds of spurious detections:
    #   1. Wrapper rectangles: a box whose interior contains another
    #      smaller box (>=90% of the smaller's area lies inside it).
    #   2. Scanner-edge artifacts that touch both left and right page
    #      edges AND significantly overlap another detected box on the
    #      same page. The overlap check matters: a question whose
    #      border happens to merge with the scanner edge will still be
    #      a real question if it does not overlap anything else.
    #   3. Scanner-edge strips at the top or bottom of the page: thin
    #      bands whose top edge is within EDGE_TOUCH_PX of the page top,
    #      or whose bottom edge is within EDGE_TOUCH_PX of the page
    #      bottom. Real question boxes always have inset from the
    #      top/bottom of the page (observed minimum: ~100 px); anything
    #      flush with the top or bottom edge is a scanner artifact. This
    #      filter is mostly relevant under RETR_LIST (recovery flow)
    #      where nested contours can surface footer strips that
    #      RETR_EXTERNAL would otherwise miss.
    def overlaps_significantly(a: Box, b: Box) -> bool:
        ix1, iy1 = max(a.x, b.x), max(a.y, b.y)
        ix2 = min(a.x + a.w, b.x + b.w)
        iy2 = min(a.y + a.h, b.y + b.h)
        if ix2 <= ix1 or iy2 <= iy1:
            return False
        inter = (ix2 - ix1) * (iy2 - iy1)
        return inter / min(a.area, b.area) >= 0.4

    kept: list[Box] = []
    for b in deduped:
        # 1. containment
        contains_other = False
        for other in deduped:
            if other is b or other.area >= b.area:
                continue
            ix1, iy1 = max(other.x, b.x), max(other.y, b.y)
            ix2 = min(other.x + other.w, b.x + b.w)
            iy2 = min(other.y + other.h, b.y + b.h)
            if ix2 <= ix1 or iy2 <= iy1:
                continue
            inter = (ix2 - ix1) * (iy2 - iy1)
            if inter / other.area >= 0.9:
                contains_other = True
                break
        if contains_other:
            continue

        # 2. edge-touching wrapper that overlaps another box
        touches_left = b.x <= EDGE_TOUCH_PX
        touches_right = (b.x + b.w) >= (b.page_w - EDGE_TOUCH_PX)
        if touches_left and touches_right:
            if any(
                other is not b and overlaps_significantly(b, other)
                for other in deduped
            ):
                continue

        # 3. top/bottom-edge strip - real question boxes never sit
        # flush with the top or bottom of the page.
        touches_top = b.y <= EDGE_TOUCH_PX
        touches_bottom = (b.y + b.h) >= (b.page_h - EDGE_TOUCH_PX)
        if touches_top or touches_bottom:
            continue

        kept.append(b)

    return kept


def draw_overlay(page_rgb: np.ndarray, boxes: list[Box]) -> np.ndarray:
    """Return a BGR image with each box outlined and numbered."""
    out = cv2.cvtColor(page_rgb, cv2.COLOR_RGB2BGR).copy()
    for i, b in enumerate(boxes, start=1):
        cv2.rectangle(
            out, (b.x, b.y), (b.x + b.w, b.y + b.h),
            color=(0, 0, 255), thickness=4,
        )
        label = f"box {i} on page {b.page}  {b.w}x{b.h}"
        cv2.putText(
            out, label, (b.x + 10, b.y + 35),
            cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 255), 2,
        )
    return out


def process_paper(pdf_path: Path, version: str) -> dict:
    doc = fitz.open(str(pdf_path))
    page_count = len(doc)
    stem = pdf_path.stem
    boxes_all: list[Box] = []
    anomalies: list[dict] = []

    if page_count < 7:
        anomalies.append({
            "type": "low_page_count",
            "page_count": page_count,
            "expected": 7,
            "message": f"page_count={page_count} (expected 7); paper may be incomplete",
        })

    # Iterate question pages only - cover (page 1) is handled by identity step.
    for page_idx in range(1, page_count):
        page_rgb = render_page_rgb(pdf_path, page_idx, RENDER_DPI)
        # Save the raw page image once - downstream OCR will reuse it.
        page_img_path = PAGES_DIR / f"{stem}_p{page_idx + 1}.png"
        page_img_path.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(
            str(page_img_path),
            cv2.cvtColor(page_rgb, cv2.COLOR_RGB2BGR),
        )

        page_boxes = detect_boxes_on_page(page_rgb, page_idx)
        boxes_all.extend(page_boxes)

        overlay = draw_overlay(page_rgb, page_boxes)
        overlay_path = OVERLAY_DIR / f"{stem}_p{page_idx + 1}.png"
        overlay_path.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(overlay_path), overlay)

        print(
            f"    page {page_idx + 1}: {len(page_boxes)} boxes  "
            f"({page_rgb.shape[1]}x{page_rgb.shape[0]} px)"
        )

        # Page rendered fine but no boxes - silent under-scoring is the
        # wrong failure mode. Flag it loud.
        if len(page_boxes) == 0:
            anomalies.append({
                "type": "zero_boxes_on_page",
                "page": page_idx + 1,
                "page_image": str(page_img_path).replace("\\", "/"),
                "overlay_image": str(overlay_path).replace("\\", "/"),
                "message": (
                    f"page {page_idx + 1} rendered but zero boxes were "
                    f"detected; questions on that page may be missing answers"
                ),
            })

    box_count = len(boxes_all)
    if box_count < EXPECTED_QUESTIONS:
        anomalies.append({
            "type": "incomplete_paper_box_count",
            "actual": box_count,
            "expected": EXPECTED_QUESTIONS,
            "message": (
                f"only {box_count} boxes detected across all pages "
                f"(expected {EXPECTED_QUESTIONS}); some questions may not be graded"
            ),
        })
    elif box_count > EXPECTED_QUESTIONS:
        # Surface as a different anomaly - too many boxes is usually
        # over-detection (false positives), not a missing-question problem.
        anomalies.append({
            "type": "extra_boxes_detected",
            "actual": box_count,
            "expected": EXPECTED_QUESTIONS,
            "message": (
                f"{box_count} boxes detected (expected {EXPECTED_QUESTIONS}); "
                f"likely scanner-edge artefacts or duplicated detections"
            ),
        })

    record = {
        "source_pdf": str(pdf_path).replace("\\", "/"),
        "source_filename": pdf_path.name,
        "version": version,
        "render_dpi": RENDER_DPI,
        "page_count": page_count,
        "expected_questions": EXPECTED_QUESTIONS,
        "box_count": box_count,
        "boxes": [
            {
                "page": b.page,
                "page_image": str(
                    PAGES_DIR / f"{stem}_p{b.page}.png"
                ).replace("\\", "/"),
                "bbox_px": list(b.bbox),
                "page_size_px": [b.page_w, b.page_h],
            }
            for b in boxes_all
        ],
        "anomalies": anomalies,
    }
    return record


def find_pdfs(version: str, filename: str | None) -> list[Path]:
    folder = PAPERS_DIR / f"version_{version}"
    if filename:
        path = folder / filename
        if not path.exists():
            raise SystemExit(f"file not found: {path}")
        return [path]
    return sorted(folder.glob("*.pdf"))


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--version", choices=["A", "B"], required=True)
    ap.add_argument("--file", default=None,
                    help="Process only this filename in version_<X>/")
    ap.add_argument("--skip-done", action="store_true")
    args = ap.parse_args()

    pdfs = find_pdfs(args.version, args.file)
    print(f"Found {len(pdfs)} PDF(s) to process")

    OUT_DIR.mkdir(parents=True, exist_ok=True)

    for i, pdf_path in enumerate(pdfs, start=1):
        out_path = OUT_DIR / f"{pdf_path.stem}.json"
        if args.skip_done and out_path.exists():
            print(f"[{i}/{len(pdfs)}] {pdf_path.name}  SKIP")
            continue
        print(f"[{i}/{len(pdfs)}] {pdf_path.name}")
        record = process_paper(pdf_path, args.version)
        out_path.write_text(
            json.dumps(record, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        print(
            f"  total boxes: {record['box_count']}  "
            f"(expected {EXPECTED_QUESTIONS})"
        )
        if record["anomalies"]:
            for a in record["anomalies"]:
                # Anomalies are dicts now; print the message field.
                if isinstance(a, dict):
                    print(f"  ANOMALY [{a.get('type', '?')}]: {a.get('message', a)}")
                else:
                    print(f"  ANOMALY: {a}")
        print(f"  overlays: {OVERLAY_DIR}/{pdf_path.stem}_p*.png")

    return 0


if __name__ == "__main__":
    sys.exit(main())
