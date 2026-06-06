"""compare_labels.py

Shadow-pattern label comparator. Compares the canonical labels under
state/labeled/ (currently written by label_boxes_ocr.py, the default
labeller) against an alternative set under state/labels_ocr/.

Originally used to validate the OCR + vision-fallback pipeline
against the vision-only output before promoting OCR to default;
preserved as a generic A/B harness for future labeller experiments.
To run a new shadow comparison, point label_boxes_ocr.py at an
alternative output directory with --output <path>, then point this
script at the same path via the ALT_DIR constant or a future
--alt-dir flag.

For each paper:
  - For each box: report whether the two pipelines assigned the same
    matched_question, plus per-box scores and the OCR source flag.
  - Summary row: agreement count, disagreement count, fallback count.

Cross-paper summary at the end. Disagreements include the cached box
image path so the operator can eyeball each one.

Does NOT modify state/labeled/ or any downstream state. Read-only
comparison.

CLI:
  python scripts/compare_labels.py --version A
  python scripts/compare_labels.py --version A --file student_a.pdf
  python scripts/compare_labels.py --version A --include-broken
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


CANONICAL_DIR = Path("state/labeled")     # the labels downstream reads
ALT_DIR = Path("state/labels_ocr")        # alternative set under test
PAGES_DIR = Path("state/boxes/_pages")    # box image source for crops

# Papers known to be incomplete - ignored unless --include-broken.
KNOWN_BROKEN_STEMS = {"Scan - 2026-05-16 18_37_40"}


def load(path: Path) -> dict | None:
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def labels_by_box(record: dict) -> dict[int, dict]:
    """Index a labels JSON by box_index for easy per-box lookup."""
    return {lbl["box_index"]: lbl for lbl in record.get("labels", [])}


def compare_paper(vision: dict, ocr: dict) -> dict:
    v_by_box = labels_by_box(vision)
    o_by_box = labels_by_box(ocr)

    all_indexes = sorted(set(v_by_box) | set(o_by_box))

    agreements: list[int] = []
    disagreements: list[dict] = []
    only_vision: list[int] = []
    only_ocr: list[int] = []
    n_tess = 0
    n_fallback = 0
    n_error = 0

    for i in all_indexes:
        v = v_by_box.get(i)
        o = o_by_box.get(i)
        if not v:
            only_ocr.append(i)
            continue
        if not o:
            only_vision.append(i)
            continue
        source = o.get("source", "")
        if source.startswith("tesseract"):
            if source == "tesseract":
                n_tess += 1
            else:
                n_error += 1
        elif source.startswith("vision_fallback"):
            if source == "vision_fallback":
                n_fallback += 1
            else:
                n_error += 1

        v_q = v.get("matched_question")
        o_q = o.get("matched_question")
        if v_q == o_q:
            agreements.append(i)
        else:
            disagreements.append({
                "box_index": i,
                "page": v.get("page"),
                "bbox_px": v.get("bbox_px"),
                "vision_q": v_q,
                "vision_score": v.get("match_score"),
                "ocr_q": o_q,
                "ocr_score": o.get("match_score"),
                "ocr_source": source,
                "page_image": str(
                    PAGES_DIR / f"{ocr.get('source_filename', '?').replace('.pdf','')}_p{v.get('page')}.png"
                ),
            })

    return {
        "agreements": agreements,
        "disagreements": disagreements,
        "only_vision": only_vision,
        "only_ocr": only_ocr,
        "tesseract_count": n_tess,
        "fallback_count": n_fallback,
        "error_count": n_error,
        "total_compared": len(agreements) + len(disagreements),
    }


def stem_image_path(stem: str, page: int) -> str:
    return str(PAGES_DIR / f"{stem}_p{page}.png").replace("\\", "/")


def find_paper_stems(version: str, filename: str | None) -> list[str]:
    """Use the union of vision and OCR records as the paper list."""
    stems: dict[str, str] = {}
    for d in (CANONICAL_DIR, ALT_DIR):
        if not d.is_dir():
            continue
        for p in d.glob("*.json"):
            if p.stem in stems:
                continue
            try:
                v = json.loads(p.read_text(encoding="utf-8")).get("version")
            except Exception:
                continue
            if v:
                stems[p.stem] = v
    out = sorted(s for s, v in stems.items() if v == version)
    if filename:
        wanted = Path(filename).stem
        out = [s for s in out if s == wanted]
        if not out:
            raise SystemExit(f"no labels for {filename}")
    return out


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--version", choices=["A", "B"], required=True)
    ap.add_argument("--file", default=None,
                    help="Compare only this PDF filename")
    ap.add_argument(
        "--include-broken", action="store_true",
        help="Include known-broken scans in the comparison "
             f"(default: skip {len(KNOWN_BROKEN_STEMS)} known-broken)",
    )
    args = ap.parse_args()

    stems = find_paper_stems(args.version, args.file)
    if not args.include_broken:
        stems = [s for s in stems if s not in KNOWN_BROKEN_STEMS]
    if not stems:
        raise SystemExit("no papers to compare")
    print(f"Comparing {len(stems)} papers for version {args.version}")
    if not args.include_broken and KNOWN_BROKEN_STEMS:
        print(
            f"  (skipping {len(KNOWN_BROKEN_STEMS)} known-broken; "
            f"use --include-broken to include)"
        )

    grand = {
        "papers": 0, "fully_agree": 0,
        "total_boxes": 0, "agree": 0, "disagree": 0,
        "only_vision": 0, "only_ocr": 0,
        "tesseract": 0, "fallback": 0, "error": 0,
    }
    all_disagreements: list[tuple[str, dict]] = []

    for stem in stems:
        v = load(CANONICAL_DIR / f"{stem}.json")
        o = load(ALT_DIR / f"{stem}.json")
        if not v:
            print(f"[{stem}]  no canonical labels at {CANONICAL_DIR}; skipping")
            continue
        if not o:
            print(f"[{stem}]  no alt labels at {ALT_DIR}; skipping")
            continue
        res = compare_paper(v, o)
        grand["papers"] += 1
        grand["agree"] += len(res["agreements"])
        grand["disagree"] += len(res["disagreements"])
        grand["only_vision"] += len(res["only_vision"])
        grand["only_ocr"] += len(res["only_ocr"])
        grand["total_boxes"] += res["total_compared"]
        grand["tesseract"] += res["tesseract_count"]
        grand["fallback"] += res["fallback_count"]
        grand["error"] += res["error_count"]
        if not res["disagreements"]:
            grand["fully_agree"] += 1

        tag = "OK " if not res["disagreements"] else "DIFF"
        print(
            f"[{tag}] {stem:<40}  "
            f"agree={len(res['agreements'])}/{res['total_compared']}  "
            f"tess={res['tesseract_count']}  "
            f"fallback={res['fallback_count']}  "
            f"error={res['error_count']}"
        )
        for d in res["disagreements"]:
            all_disagreements.append((stem, d))

    print()
    print("=== summary ===")
    print(f"  papers compared:        {grand['papers']}")
    print(f"  papers fully agreeing:  {grand['fully_agree']}/{grand['papers']}")
    print(f"  total boxes compared:   {grand['total_boxes']}")
    print(f"  per-box agree:          {grand['agree']}")
    print(f"  per-box disagree:       {grand['disagree']}")
    print(f"  only canonical had label: {grand['only_vision']}")
    print(f"  only alt had label:       {grand['only_ocr']}")
    print(f"  alt: tesseract calls:     {grand['tesseract']}")
    print(f"  alt: vision-fallback calls: {grand['fallback']}")
    print(f"  errors:                 {grand['error']}")
    if grand['total_boxes']:
        pct = 100.0 * grand['agree'] / grand['total_boxes']
        print(f"  per-box agreement:      {pct:.1f}%")

    if all_disagreements:
        print()
        print("=== DISAGREEMENTS ===")
        for stem, d in all_disagreements:
            stem_clean = stem.replace(".pdf", "")
            img = stem_image_path(stem_clean, d["page"])
            print(
                f"  {stem}  box {d['box_index']:>2} p{d['page']}:\n"
                f"    canonical -> {d['vision_q']} (score "
                f"{d['vision_score']})\n"
                f"    alt       -> {d['ocr_q']} (score {d['ocr_score']})  "
                f"[source: {d['ocr_source']}]\n"
                f"    bbox_px={d['bbox_px']}\n"
                f"    page image: {img}"
            )
    else:
        print()
        print("All compared boxes agree.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
