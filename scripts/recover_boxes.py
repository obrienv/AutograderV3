"""recover_boxes.py

Edge-clean recovery stage for pages flagged with a zero_boxes_on_page
anomaly. For each affected page:
  1. Load the cached page PNG (300 DPI render from detect_boxes).
  2. Detect dark border bands at the page edges (rows/columns where
     >= EDGE_FRACTION_THRESHOLD of pixels are darker than
     DARKNESS_THRESHOLD), mask them with white.
  3. Apply small open + close morphological cleanup to drop tiny
     dark speckles while leaving box borders intact.
  4. Save the cleaned image alongside the original at
     state/boxes/_pages/<stem>_p<N>_cleaned.png.
  5. Re-run the existing detect_boxes_on_page detector (imported,
     not duplicated) against the cleaned image.
  6. If new boxes were found:
       - Append them to state/boxes/<stem>.json's boxes list
       - Recompute box_count and update / drop the
         incomplete_paper_box_count anomaly
       - Remove the zero_boxes_on_page anomaly for that page
       - Set top-level recovery_method = "edge_clean"
       - INVALIDATE downstream state: delete
         state/labeled/<stem>.json, state/answers/<stem>.json,
         state/graded/<stem>.json so the next pipeline run picks
         the paper back up
  7. If recovery failed (still zero boxes):
       - Leave the zero_boxes_on_page anomaly in place
       - Stamp it with "recovery_attempted": "edge_clean" so
         subsequent invocations skip it

The script is idempotent. A paper with no unresolved
zero_boxes_on_page anomaly is skipped. A paper whose anomaly already
has recovery_attempted is skipped unless --force is passed.

CLI:
  python scripts/recover_boxes.py --version A
  python scripts/recover_boxes.py --version A --paper "Scan - ..."
  python scripts/recover_boxes.py --version A --dry-run
  python scripts/recover_boxes.py --version A --force
  python scripts/recover_boxes.py --version A --retry-undercount

--retry-undercount additionally probes every page on a paper that
carries an incomplete_paper_box_count anomaly. It re-runs the same
edge_clean + RETR_LIST detector on each page and merges in any boxes
that don't overlap an existing box. Use this to recover from "page
detected 1 box when there were really 3" rather than "page detected
zero boxes."

No API calls.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

import cv2
import numpy as np


REPO_ROOT = Path(__file__).resolve().parent.parent
BOXES_DIR = REPO_ROOT / "state" / "boxes"
PAGES_DIR = BOXES_DIR / "_pages"
LABELED_DIR = REPO_ROOT / "state" / "labeled"
ANSWERS_DIR = REPO_ROOT / "state" / "answers"
GRADED_DIR = REPO_ROOT / "state" / "graded"

# Reuse the existing detector - never duplicate the box-detection logic.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from detect_boxes import detect_boxes_on_page  # noqa: E402

# Recovery uses RETR_LIST so nested contours inside a page-spanning
# wrapper are also returned. The normal-flow default of RETR_EXTERNAL
# can miss legitimate boxes when a faint perimeter frame wraps them.
RECOVERY_CONTOUR_MODE = cv2.RETR_LIST


# Tunables for edge cleaning.
DARKNESS_THRESHOLD = 64           # pixel value below this = "dark"
EDGE_FRACTION_THRESHOLD = 0.80    # row/col is part of border band if >= 80% dark

# Always mask at least this many pixels at each edge, even when no dark band is
# detected. A faint 1-2 px perimeter line will form a page-spanning closed
# contour that swallows every legitimate box under RETR_EXTERNAL (the mode
# detect_boxes_on_page uses). Forcing a minimum mask breaks that perimeter
# without needing to tune the band-detection threshold. Page edges are
# whitespace on a normal exam paper, so masking 2-3 px is harmless.
MIN_PERIMETER_MASK_PX = 3

# IoU threshold for treating a newly-detected box as "already present"
# during under-count retry. Question boxes don't overlap one another in
# practice, so anything >= this is the same box re-found.
UNDERCOUNT_DEDUPE_IOU = 0.5


# ----------------------------------------------------------------------------
# Edge-clean implementation
# ----------------------------------------------------------------------------

def _find_dark_band(is_dark: np.ndarray, axis: int, from_start: bool) -> int:
    """Walk inward from one edge of a 2-D boolean array. Return the
    width (in pixels) of the contiguous dark band starting at that
    edge. Stops at the first row/column whose dark fraction falls
    below EDGE_FRACTION_THRESHOLD.

    axis=0 -> sweep rows (top/bottom bands), axis=1 -> sweep columns
    (left/right bands).
    """
    n = is_dark.shape[axis]
    band = 0
    if from_start:
        for i in range(n):
            slab = is_dark[i, :] if axis == 0 else is_dark[:, i]
            if slab.mean() >= EDGE_FRACTION_THRESHOLD:
                band = i + 1
            else:
                break
    else:
        for i in range(n - 1, -1, -1):
            slab = is_dark[i, :] if axis == 0 else is_dark[:, i]
            if slab.mean() >= EDGE_FRACTION_THRESHOLD:
                band = n - i
            else:
                break
    return band


def edge_clean(page_rgb: np.ndarray) -> tuple[np.ndarray, dict]:
    """Return (cleaned_rgb, band_widths). band_widths reports how many
    pixels were masked at each edge so the caller can log it."""
    cleaned = page_rgb.copy()
    h, w = cleaned.shape[:2]
    gray = cv2.cvtColor(cleaned, cv2.COLOR_RGB2GRAY)
    is_dark = gray < DARKNESS_THRESHOLD

    detected_bands = {
        "top": _find_dark_band(is_dark, axis=0, from_start=True),
        "bottom": _find_dark_band(is_dark, axis=0, from_start=False),
        "left": _find_dark_band(is_dark, axis=1, from_start=True),
        "right": _find_dark_band(is_dark, axis=1, from_start=False),
    }
    # Force a minimum perimeter mask to break any page-spanning closed
    # contour (a faint 1-2 px frame around the page edge that doesn't
    # qualify as a "dark band" but still wraps the whole page when
    # contours are extracted with RETR_EXTERNAL).
    bands = {k: max(v, MIN_PERIMETER_MASK_PX) for k, v in detected_bands.items()}
    cleaned[:bands["top"], :] = 255
    cleaned[h - bands["bottom"]:, :] = 255
    cleaned[:, :bands["left"]] = 255
    cleaned[:, w - bands["right"]:] = 255

    # No speckle-removal step: a 3x3 OPEN+CLOSE-based write-back of
    # "newly-white" pixels paints over thin (1-2 px) box borders just
    # as readily as it paints over true speckles. Empirically this
    # destroyed Q15 and Q16 borders on Dunne's page 6 even though the
    # perimeter-mask-only output detects all three boxes cleanly. The
    # perimeter mask + RETR_LIST in detect_boxes_on_page is enough.

    return cleaned, bands


# ----------------------------------------------------------------------------
# JSON munging
# ----------------------------------------------------------------------------

def _box_to_dict(box, page_image: str) -> dict:
    """Mirror detect_boxes.process_paper's per-box dict shape."""
    return {
        "page": box.page,
        "page_image": page_image,
        "bbox_px": list(box.bbox),
        "page_size_px": [box.page_w, box.page_h],
    }


def _pages_with_unresolved_zero_boxes(
    record: dict, allow_retry: bool
) -> list[dict]:
    """Return anomaly dicts of type zero_boxes_on_page that still need
    a recovery attempt. With allow_retry, includes ones already marked
    recovery_attempted."""
    out = []
    for a in record.get("anomalies", []) or []:
        if not isinstance(a, dict) or a.get("type") != "zero_boxes_on_page":
            continue
        if "recovery_attempted" in a and not allow_retry:
            continue
        out.append(a)
    return out


def _drop_anomaly(record: dict, predicate) -> None:
    """Remove anomalies for which predicate(a) returns True."""
    record["anomalies"] = [
        a for a in record.get("anomalies", []) or [] if not predicate(a)
    ]


def _update_incomplete_count_anomaly(record: dict) -> None:
    """Recompute box_count and update / drop the
    incomplete_paper_box_count anomaly to match."""
    box_count = len(record.get("boxes", []))
    record["box_count"] = box_count
    expected = record.get("expected_questions", 20)
    if box_count >= expected:
        _drop_anomaly(
            record, lambda a: a.get("type") == "incomplete_paper_box_count"
        )
        return
    for a in record.get("anomalies", []) or []:
        if a.get("type") == "incomplete_paper_box_count":
            a["actual"] = box_count
            a["message"] = (
                f"only {box_count} boxes detected across all pages "
                f"(expected {expected}); some questions may not be graded"
            )
            return


def _box_iou_with_dict(existing: dict, nb) -> float:
    """IoU between an existing box dict (bbox_px [x,y,w,h] on a given page)
    and a freshly-detected Box object. Returns 0 if they're on different
    pages."""
    if existing.get("page") != nb.page:
        return 0.0
    ex, ey, ew, eh = existing["bbox_px"]
    ax1, ay1, ax2, ay2 = ex, ey, ex + ew, ey + eh
    bx1, by1, bx2, by2 = nb.x, nb.y, nb.x + nb.w, nb.y + nb.h
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = (ix2 - ix1) * (iy2 - iy1)
    union = ew * eh + nb.w * nb.h - inter
    return inter / union if union else 0.0


def _retry_undercount(record: dict, stem: str) -> dict:
    """Probe every question page on a paper that's flagged with
    incomplete_paper_box_count. Run the same edge_clean + RETR_LIST
    detection used by zero-box recovery, and merge in any NEW boxes
    that don't overlap an existing box (IoU < UNDERCOUNT_DEDUPE_IOU).

    Returns {"boxes_added": int, "pages_with_additions": [(page_n, n), ...]}.
    Mutates record["boxes"] in place; caller is responsible for
    re-sorting, recomputing box_count, invalidating downstream, etc.
    """
    stats = {"boxes_added": 0, "pages_with_additions": []}
    page_count = record.get("page_count", 0)
    if page_count < 2:
        return stats

    existing_boxes = record.get("boxes", [])
    # Question pages are 2..page_count (cover is page 1).
    for page_n in range(2, page_count + 1):
        page_path = PAGES_DIR / f"{stem}_p{page_n}.png"
        if not page_path.exists():
            continue
        page_bgr = cv2.imread(str(page_path), cv2.IMREAD_COLOR)
        if page_bgr is None:
            continue
        page_rgb = cv2.cvtColor(page_bgr, cv2.COLOR_BGR2RGB)
        cleaned_rgb, _ = edge_clean(page_rgb)
        page_index = page_n - 1
        detected = detect_boxes_on_page(
            cleaned_rgb, page_index, contour_mode=RECOVERY_CONTOUR_MODE
        )
        if not detected:
            continue

        page_image_rel = (
            str(page_path.relative_to(REPO_ROOT)).replace("\\", "/")
        )
        new_count = 0
        for nb in detected:
            # Skip if it overlaps any existing box (on the same page).
            if any(
                _box_iou_with_dict(eb, nb) >= UNDERCOUNT_DEDUPE_IOU
                for eb in existing_boxes
            ):
                continue
            new_box_dict = _box_to_dict(nb, page_image_rel)
            existing_boxes.append(new_box_dict)
            new_count += 1

        if new_count > 0:
            stats["boxes_added"] += new_count
            stats["pages_with_additions"].append((page_n, new_count))
            print(
                f"    page {page_n}: undercount retry added {new_count} box(es)"
            )

    return stats


def _invalidate_downstream(stem: str) -> list[str]:
    """Delete labeled / answers / graded JSONs for this paper.
    Returns the list of paths that actually existed and were removed."""
    removed = []
    for d in (LABELED_DIR, ANSWERS_DIR, GRADED_DIR):
        p = d / f"{stem}.json"
        if p.exists():
            p.unlink()
            removed.append(str(p))
    return removed


# ----------------------------------------------------------------------------
# Per-paper recovery
# ----------------------------------------------------------------------------

def recover_paper(
    boxes_json_path: Path,
    dry_run: bool,
    allow_retry: bool,
    retry_undercount: bool = False,
) -> dict:
    """Process one paper. Returns a per-paper stats dict."""
    record = json.loads(boxes_json_path.read_text(encoding="utf-8"))
    stem = boxes_json_path.stem
    targets = _pages_with_unresolved_zero_boxes(record, allow_retry)
    has_undercount = retry_undercount and any(
        isinstance(a, dict) and a.get("type") == "incomplete_paper_box_count"
        for a in record.get("anomalies", []) or []
    )
    stats = {
        "stem": stem,
        "source_filename": record.get("source_filename", stem),
        "pages_targeted": [a["page"] for a in targets],
        "pages_recovered": [],
        "pages_failed": [],
        "boxes_added": 0,
        "undercount_added": 0,
        "undercount_pages": [],
        "downstream_invalidated": [],
        "dry_run": dry_run,
    }

    if not targets and not has_undercount:
        return stats

    if dry_run:
        # Nothing to do beyond reporting what would happen.
        return stats

    new_boxes_total = 0

    for anomaly in targets:
        page_n = anomaly["page"]
        page_path = Path(anomaly["page_image"])
        if not page_path.is_absolute():
            page_path = REPO_ROOT / page_path
        if not page_path.exists():
            print(
                f"    page {page_n}: page image missing at {page_path}, skipping"
            )
            anomaly["recovery_attempted"] = "edge_clean"
            anomaly["recovery_error"] = "page_image_missing"
            continue

        page_bgr = cv2.imread(str(page_path), cv2.IMREAD_COLOR)
        if page_bgr is None:
            print(f"    page {page_n}: imread failed for {page_path}")
            anomaly["recovery_attempted"] = "edge_clean"
            anomaly["recovery_error"] = "imread_failed"
            continue
        page_rgb = cv2.cvtColor(page_bgr, cv2.COLOR_BGR2RGB)

        cleaned_rgb, bands = edge_clean(page_rgb)
        cleaned_path = PAGES_DIR / f"{stem}_p{page_n}_cleaned.png"
        cv2.imwrite(
            str(cleaned_path),
            cv2.cvtColor(cleaned_rgb, cv2.COLOR_RGB2BGR),
        )

        # detect_boxes_on_page takes (page_rgb, page_index) where
        # page_index is 0-based and the returned Box.page is page_index + 1.
        # RECOVERY_CONTOUR_MODE = RETR_LIST so nested boxes are picked up
        # even when a page-spanning wrapper survives the edge-clean step.
        page_index = page_n - 1
        new_boxes = detect_boxes_on_page(
            cleaned_rgb, page_index, contour_mode=RECOVERY_CONTOUR_MODE
        )

        print(
            f"    page {page_n}: bands="
            f"top={bands['top']}, bot={bands['bottom']}, "
            f"left={bands['left']}, right={bands['right']}  "
            f"-> {len(new_boxes)} box(es) after recovery"
        )

        if not new_boxes:
            anomaly["recovery_attempted"] = "edge_clean"
            anomaly["recovery_bands"] = bands
            stats["pages_failed"].append(page_n)
            continue

        # Successful recovery for this page.
        page_image_rel = (
            str(page_path.relative_to(REPO_ROOT)).replace("\\", "/")
        )
        for b in new_boxes:
            record["boxes"].append(_box_to_dict(b, page_image_rel))
            new_boxes_total += 1
        stats["pages_recovered"].append(page_n)

        # Drop only the resolved anomaly entry (this page's).
        _drop_anomaly(
            record,
            lambda a: (
                a.get("type") == "zero_boxes_on_page"
                and a.get("page") == page_n
            ),
        )

    # Under-count retry: probe every page for boxes the original
    # detect_boxes missed entirely (boxes that were under-detected,
    # not zero-detected). Runs only when --retry-undercount is set
    # AND the paper carries an incomplete_paper_box_count anomaly.
    if has_undercount:
        uc_stats = _retry_undercount(record, stem)
        new_boxes_total += uc_stats["boxes_added"]
        stats["undercount_added"] = uc_stats["boxes_added"]
        stats["undercount_pages"] = uc_stats["pages_with_additions"]

    if new_boxes_total > 0:
        _update_incomplete_count_anomaly(record)
        record["recovery_method"] = "edge_clean"
        stats["boxes_added"] = new_boxes_total
        stats["downstream_invalidated"] = _invalidate_downstream(stem)

    # Re-sort boxes by page then top y so the list stays in reading order.
    record["boxes"].sort(key=lambda b: (b["page"], b["bbox_px"][1]))

    boxes_json_path.write_text(
        json.dumps(record, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return stats


# ----------------------------------------------------------------------------
# Driver
# ----------------------------------------------------------------------------

def find_targets(version: str, paper: str | None) -> list[Path]:
    paths = sorted(BOXES_DIR.glob("*.json"))
    keep: list[Path] = []
    for p in paths:
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if d.get("version") != version:
            continue
        if paper and p.stem != paper:
            continue
        keep.append(p)
    if paper and not keep:
        raise SystemExit(
            f"no boxes JSON found for paper {paper!r} on version {version}"
        )
    return keep


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--version", choices=["A", "B"], required=True)
    ap.add_argument(
        "--paper", default=None,
        help="Process this paper stem only (omit to process all)."
    )
    ap.add_argument(
        "--dry-run", action="store_true",
        help="Report targets without modifying anything.",
    )
    ap.add_argument(
        "--force", action="store_true",
        help="Retry pages whose recovery already failed (recovery_attempted set).",
    )
    ap.add_argument(
        "--retry-undercount", action="store_true",
        help=(
            "Also probe every page on papers flagged with "
            "incomplete_paper_box_count and merge in any boxes the "
            "original detect_boxes missed entirely (additive; IoU-dedup'd "
            "against existing boxes)."
        ),
    )
    args = ap.parse_args()

    targets = find_targets(args.version, args.paper)
    print(
        f"Scanning {len(targets)} boxes JSON(s) for unresolved "
        f"zero_boxes_on_page anomalies"
    )

    total_papers_processed = 0
    total_pages_recovered = 0
    total_pages_failed = 0
    total_boxes_added = 0
    total_downstream_invalidated = 0

    for bp in targets:
        record = json.loads(bp.read_text(encoding="utf-8"))
        unresolved = _pages_with_unresolved_zero_boxes(record, args.force)
        has_undercount = args.retry_undercount and any(
            isinstance(a, dict)
            and a.get("type") == "incomplete_paper_box_count"
            for a in record.get("anomalies", []) or []
        )
        if not unresolved and not has_undercount:
            continue
        total_papers_processed += 1
        bits = []
        if unresolved:
            bits.append(", ".join(f"p{a['page']}" for a in unresolved))
        if has_undercount:
            bits.append("undercount-retry all pages")
        print(f"[{bp.stem}]  targeting {' + '.join(bits)}")
        if args.dry_run:
            continue
        stats = recover_paper(
            bp,
            dry_run=False,
            allow_retry=args.force,
            retry_undercount=args.retry_undercount,
        )
        total_pages_recovered += len(stats["pages_recovered"])
        total_pages_failed += len(stats["pages_failed"])
        total_boxes_added += stats["boxes_added"]
        if stats["downstream_invalidated"]:
            total_downstream_invalidated += 1
            print(
                f"  recovered {len(stats['pages_recovered'])} zero-box page(s), "
                f"undercount-added {stats['undercount_added']} box(es), "
                f"total {stats['boxes_added']} new box(es); invalidated:"
            )
            for r in stats["downstream_invalidated"]:
                print(f"    - {r}")
        elif stats["pages_failed"]:
            print(
                f"  recovery failed on {len(stats['pages_failed'])} page(s); "
                f"anomalies stamped recovery_attempted"
            )

    print()
    print("=== recover_boxes summary ===")
    print(f"  papers with targets:           {total_papers_processed}")
    if args.dry_run:
        print("  dry-run mode: nothing modified.")
    else:
        print(f"  pages recovered:               {total_pages_recovered}")
        print(f"  pages still failing:           {total_pages_failed}")
        print(f"  total new boxes added:         {total_boxes_added}")
        print(f"  papers w/ downstream invalidated: {total_downstream_invalidated}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
