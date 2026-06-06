"""edit_boxes.py

Manual surgery on a paper's boxes JSON. Use this when neither the
normal detect_boxes pass nor recover_boxes (--retry-undercount) can
recover a box - typically because the box border is broken by
handwriting crossing it, or because the OCR-derived bbox is offset
enough to miss the question stem at the top.

Three operations, each repeatable in a single invocation:
  --add "PAGE,X,Y,W,H"        add a new box at the given location
  --resize "INDEX,X,Y,W,H"    replace existing box's bbox_px
  --delete INDEX              remove the box at INDEX

The script:
  1. Loads state/boxes/<stem>.json.
  2. Applies deletes (in reverse index order, so subsequent indexes
     in the same invocation still refer to their original positions).
  3. Applies resizes.
  4. Applies adds. page_image and page_size_px are inherited from
     any existing box on the same page; if the page is currently
     empty the page PNG is opened to read its size.
  5. Re-sorts boxes by (page, top-y) for reading-order stability.
  6. Recomputes box_count and updates / drops the
     incomplete_paper_box_count and extra_boxes_detected anomalies.
  7. Invalidates downstream state (labeled/answers/graded) unless
     --no-invalidate is passed. This forces the next pipeline run
     to re-label and re-grade with the new box list.

CLI examples:
  # Add a manual Q12 box on page 5 for Mullin
  python scripts/edit_boxes.py \\
      --paper "Scan - 2026-05-16 20_06_00" \\
      --add "5,70,720,2000,900"

  # Resize Liu's Q19 box to include the question stem
  python scripts/edit_boxes.py \\
      --paper "Scan - 2026-05-16 22_46_51" \\
      --resize "18,126,1612,1925,398"

  # Drop an over-detected box and add the right one
  python scripts/edit_boxes.py \\
      --paper "Scan - 2026-05-16 20_40_27" \\
      --delete 3 \\
      --add "7,60,1290,1990,410"

  # Dry-run: show what would change without writing
  python scripts/edit_boxes.py --paper "Scan - ..." --delete 5 --dry-run

  # Inspect current boxes
  python scripts/edit_boxes.py --paper "Scan - ..." --list

No API calls. Idempotent in the sense that re-running with the same
args ends up at the same JSON - though box INDEXES shift after
deletes/adds, so use --list after every change to see the new layout.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import cv2


REPO_ROOT = Path(__file__).resolve().parent.parent
BOXES_DIR = REPO_ROOT / "state" / "boxes"
PAGES_DIR = BOXES_DIR / "_pages"
LABELED_DIR = REPO_ROOT / "state" / "labeled"
ANSWERS_DIR = REPO_ROOT / "state" / "answers"
GRADED_DIR = REPO_ROOT / "state" / "graded"


def parse_5tuple(s: str, name: str) -> tuple[int, int, int, int, int]:
    parts = [p.strip() for p in s.split(",")]
    if len(parts) != 5:
        raise SystemExit(
            f"--{name} expects 5 comma-separated ints, got {s!r}"
        )
    try:
        return tuple(int(p) for p in parts)  # type: ignore[return-value]
    except ValueError:
        raise SystemExit(
            f"--{name} expects ints in 'A,B,C,D,E' form, got {s!r}"
        )


def _get_page_size_and_image(
    page: int, existing_boxes: list[dict], stem: str
) -> tuple[list[int], str]:
    """Return [page_w, page_h] and page_image path for a given page.
    Inherits from any existing box on the same page; if none, opens
    the page PNG to read its size."""
    for b in existing_boxes:
        if b.get("page") == page:
            return list(b["page_size_px"]), b["page_image"]
    # Fallback: open the cached page PNG.
    page_path = PAGES_DIR / f"{stem}_p{page}.png"
    if not page_path.exists():
        raise SystemExit(
            f"cannot add box on page {page}: no existing box to inherit "
            f"page_size_px from, and {page_path} not found"
        )
    img = cv2.imread(str(page_path), cv2.IMREAD_COLOR)
    if img is None:
        raise SystemExit(f"failed to read {page_path}")
    h, w = img.shape[:2]
    page_image = str(page_path.relative_to(REPO_ROOT)).replace("\\", "/")
    return [w, h], page_image


def _drop_anomaly(record: dict, predicate) -> None:
    record["anomalies"] = [
        a for a in record.get("anomalies", []) or [] if not predicate(a)
    ]


def _refresh_count_anomalies(record: dict) -> None:
    """Recompute box_count and update the count-related anomalies to
    match the new state."""
    box_count = len(record.get("boxes", []))
    record["box_count"] = box_count
    expected = record.get("expected_questions", 20)
    # Drop both count-related anomalies first; we'll re-add if needed.
    _drop_anomaly(
        record,
        lambda a: a.get("type")
        in ("incomplete_paper_box_count", "extra_boxes_detected"),
    )
    if box_count < expected:
        record["anomalies"].append({
            "type": "incomplete_paper_box_count",
            "actual": box_count,
            "expected": expected,
            "message": (
                f"only {box_count} boxes detected across all pages "
                f"(expected {expected}); some questions may not be graded"
            ),
        })
    elif box_count > expected:
        record["anomalies"].append({
            "type": "extra_boxes_detected",
            "actual": box_count,
            "expected": expected,
            "message": (
                f"{box_count} boxes detected (expected {expected}); "
                f"likely scanner-edge artefacts or duplicated detections"
            ),
        })


def _invalidate_downstream(stem: str) -> list[str]:
    removed = []
    for d in (LABELED_DIR, ANSWERS_DIR, GRADED_DIR):
        p = d / f"{stem}.json"
        if p.exists():
            p.unlink()
            removed.append(str(p.relative_to(REPO_ROOT)))
    return removed


def _print_boxes(record: dict) -> None:
    """Pretty-print the current box list with indexes."""
    boxes = record.get("boxes", [])
    print(f"  paper: {record.get('source_filename', '?')}")
    print(f"  version: {record.get('version', '?')}  page_count: {record.get('page_count', '?')}")
    print(f"  box_count: {record.get('box_count', '?')}  expected: {record.get('expected_questions', 20)}")
    if record.get("anomalies"):
        print(f"  anomalies: {[a.get('type', '?') for a in record['anomalies']]}")
    print(f"  boxes:")
    for i, b in enumerate(boxes):
        print(f"    [{i:2d}] page={b['page']}  bbox={b['bbox_px']}  page_size={b['page_size_px']}")


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--paper", required=True,
        help="Paper stem (no extension), e.g. 'Scan - 2026-05-16 20_06_00'",
    )
    ap.add_argument(
        "--add", action="append", default=[], metavar='"PAGE,X,Y,W,H"',
        help="Add a box on PAGE at (X,Y,W,H) px. Repeatable.",
    )
    ap.add_argument(
        "--resize", action="append", default=[], metavar='"INDEX,X,Y,W,H"',
        help="Replace box at INDEX with bbox (X,Y,W,H). Repeatable.",
    )
    ap.add_argument(
        "--delete", action="append", default=[], type=int, metavar="INDEX",
        help="Delete box at INDEX. Repeatable.",
    )
    ap.add_argument(
        "--list", action="store_true",
        help="Print current boxes and exit (no changes).",
    )
    ap.add_argument(
        "--dry-run", action="store_true",
        help="Print what would change without writing.",
    )
    ap.add_argument(
        "--no-invalidate", action="store_true",
        help="Skip deletion of labeled/answers/graded JSONs.",
    )
    args = ap.parse_args()

    stem = args.paper
    boxes_path = BOXES_DIR / f"{stem}.json"
    if not boxes_path.exists():
        raise SystemExit(f"boxes JSON not found: {boxes_path}")

    record = json.loads(boxes_path.read_text(encoding="utf-8"))

    if args.list and not (args.add or args.resize or args.delete):
        _print_boxes(record)
        return 0

    if not (args.add or args.resize or args.delete):
        raise SystemExit(
            "no operation given: pass at least one of --add / --resize / "
            "--delete, or use --list to inspect"
        )

    boxes = record["boxes"]

    # Parse + validate args upfront so we don't half-apply.
    deletes = sorted(set(args.delete), reverse=True)
    for idx in deletes:
        if idx < 0 or idx >= len(boxes):
            raise SystemExit(
                f"--delete index {idx} out of range (0..{len(boxes) - 1})"
            )

    resize_ops = []
    for s in args.resize:
        idx, x, y, w, h = parse_5tuple(s, "resize")
        if idx < 0 or idx >= len(boxes):
            raise SystemExit(
                f"--resize index {idx} out of range (0..{len(boxes) - 1})"
            )
        resize_ops.append((idx, x, y, w, h))

    add_ops = []
    for s in args.add:
        page, x, y, w, h = parse_5tuple(s, "add")
        if page < 1 or page > record.get("page_count", 0):
            raise SystemExit(
                f"--add page {page} out of range (1..{record.get('page_count', 0)})"
            )
        add_ops.append((page, x, y, w, h))

    # Apply: deletes first (reverse index order), then resizes, then adds.
    print(f"=== editing {stem} ===")
    if deletes:
        for idx in deletes:
            removed = boxes.pop(idx)
            print(f"  deleted [{idx}]: page={removed['page']} bbox={removed['bbox_px']}")
    if resize_ops:
        # Note: resize indexes are relative to the POST-DELETE list. If
        # you delete + resize in one invocation you need to account for
        # this. The CLI surface keeps it simple - users can run twice.
        for idx, x, y, w, h in resize_ops:
            b = boxes[idx]
            print(
                f"  resized [{idx}]: page={b['page']} {b['bbox_px']} -> [{x},{y},{w},{h}]"
            )
            b["bbox_px"] = [x, y, w, h]
    if add_ops:
        for page, x, y, w, h in add_ops:
            page_size, page_image = _get_page_size_and_image(page, boxes, stem)
            new_box = {
                "page": page,
                "page_image": page_image,
                "bbox_px": [x, y, w, h],
                "page_size_px": page_size,
            }
            boxes.append(new_box)
            print(f"  added on page {page}: bbox=[{x},{y},{w},{h}]  page_size={page_size}")

    # Re-sort boxes by reading order.
    boxes.sort(key=lambda b: (b["page"], b["bbox_px"][1]))

    # Recompute count anomalies.
    _refresh_count_anomalies(record)

    if args.dry_run:
        print()
        print("--- dry-run, nothing written ---")
        _print_boxes(record)
        return 0

    boxes_path.write_text(
        json.dumps(record, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    print(f"  wrote {boxes_path.relative_to(REPO_ROOT)}")

    if not args.no_invalidate:
        removed = _invalidate_downstream(stem)
        for r in removed:
            print(f"  invalidated {r}")
    else:
        print("  --no-invalidate set; downstream state left intact")

    # Print the final layout so user can see new indexes.
    print()
    print("--- post-edit state ---")
    _print_boxes(record)
    return 0


if __name__ == "__main__":
    sys.exit(main())
