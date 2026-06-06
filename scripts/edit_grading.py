"""edit_grading.py

Manual post-grading edits to a paper. Use this for cases where the
roster spreadsheet says "Change Q3 to Correct" or "Change read name to
Danas" - i.e. small content corrections that would otherwise require
re-running the OCR/grading stack from scratch.

Five operations, all repeatable in a single invocation:
  --set-mark      "Qx,N"                      override marks awarded
  --set-verdict   "Qx,right|wrong|review[,STUDENT_VALUE]"
                                              flip verdict (+ marks)
  --set-answer    "Qx,value"                  display-only override of
                                              the student_value field
  --set-read-name "..."                       update identity extracted.name
  --set-read-id   "c00321119"                 update identity extracted.id

Order of application within one invocation:
  1. set_answer  (student_value only, no verdict change)
  2. set_verdict ('right' -> marks = max_marks, 'wrong' -> 0,
                  'review' -> leave marks)
  3. set_mark    (final marks value; auto-adjusts verdict 'wrong<->right'
                  if marks crosses zero)

So if you want 'right' + partial mark (e.g. Boyd Q5 = 1 mark out of
1.5), pass BOTH --set-verdict "Q5,right" --set-mark "Q5,1". The mark
override is final.

After any edit, the script:
  - Updates state/graded/<stem>.json (score, verdict_counts,
    wrong_questions, needs_review, percent all recomputed).
  - Updates state/identity/<stem>.json if read_name / read_id changed.
  - Re-renders the dashboard via dashboard.py (skip with --no-rerender).
  - Updates outputs/class_summary.csv via grade.py --file (skip with
    --no-csv-update).

Each edited question's verdict_source is stamped "manual_override"
and reason set to something explaining the change, so the audit
trail is preserved.

CLI examples:
  # Boyd: Q3 correct, Q5 partial credit
  python scripts/edit_grading.py --version A \\
      --paper "Scan - 2026-05-16 18_38_19" \\
      --set-verdict "Q3,right" \\
      --set-verdict "Q5,right" --set-mark "Q5,1"

  # Fitzgerald: Q3 correct, with corrected student value
  python scripts/edit_grading.py --version A \\
      --paper "Scan - 2026-05-16 ..." \\
      --set-verdict "Q3,right,27 mA"

  # Foley: display-only fix to read ID
  python scripts/edit_grading.py --version A \\
      --paper "Scan - 2026-05-16 ..." --set-read-id c00321317

  # Brennan M: change displayed answer (no grading change)
  python scripts/edit_grading.py --version A \\
      --paper "Scan - 2026-05-16 ..." --set-answer "Q14,10 V"

No API calls. Idempotent: re-running with the same args ends up at
the same JSON state.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import subprocess
import sys
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent
GRADED_DIR = REPO_ROOT / "state" / "graded"
IDENTITY_DIR = REPO_ROOT / "state" / "identity"
ANSWERS_DIR = REPO_ROOT / "state" / "answers"
OUTPUTS_DIR = REPO_ROOT / "outputs"
CLASS_SUMMARY_CSV = OUTPUTS_DIR / "class_summary.csv"

QN_RE = re.compile(r"^Q?(\d{1,2})$", re.IGNORECASE)
ID_RE = re.compile(r"^c\d{8}$")


def parse_qn(s: str) -> str:
    """Accept 'Q3', 'Q15', '3', '15' and return canonical '3', '15'."""
    m = QN_RE.match(s.strip())
    if not m:
        raise SystemExit(f"expected question number like 'Q3' or '3', got {s!r}")
    return m.group(1)


def split_n(s: str, n: int, name: str) -> list[str]:
    parts = [p.strip() for p in s.split(",", n - 1)]
    if len(parts) != n:
        raise SystemExit(
            f"--{name} expects {n} comma-separated parts, got {s!r}"
        )
    return parts


def _recompute_totals(record: dict) -> None:
    """Recompute score, verdict_counts, wrong_questions, needs_review,
    percent from per-question state. Mirrors grade.py's aggregator."""
    qs = record.get("questions", {}) or {}
    score = 0.0
    max_score = 0.0
    counts: dict[str, int] = {}
    wrong: list[str] = []
    review: list[str] = []
    # Iterate by integer order so question lists come out sorted.
    for qn_str in sorted(qs.keys(), key=lambda k: int(k)):
        q = qs[qn_str]
        m = float(q.get("marks", 0) or 0)
        mm = float(q.get("max_marks", 0) or 0)
        score += m
        max_score += mm
        v = q.get("verdict", "wrong")
        counts[v] = counts.get(v, 0) + 1
        if v == "wrong":
            wrong.append(f"Q{qn_str}")
        elif v == "review":
            review.append(f"Q{qn_str}")
    record["score"] = round(score, 4)
    record["max_score"] = round(max_score, 4)
    record["percent"] = (
        round(100.0 * score / max_score, 2) if max_score > 0 else 0.0
    )
    record["verdict_counts"] = counts
    record["wrong_questions"] = wrong
    record["needs_review"] = review


def _stamp_override(q: dict, reason: str) -> None:
    q["verdict_source"] = "manual_override"
    q["reason"] = reason


def _write_class_summary_row(record: dict) -> None:
    """Upsert one row in outputs/class_summary.csv from a graded record.
    Mirrors grade.py's write_class_summary_row so manual_override edits
    flow through to the CSV without needing to re-run grade.py (which
    would overwrite our changes by re-grading from raw answers)."""
    OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
    counts = record.get("verdict_counts") or {}
    new_row = {
        "student_id": record.get("student_id") or "",
        "student_name": record.get("student_name") or "",
        "version": record.get("version") or "",
        "source_filename": record["source_filename"],
        "score": record["score"],
        "max_score": record["max_score"],
        "percent": record["percent"],
        "right": counts.get("right", 0),
        "wrong": counts.get("wrong", 0),
        "unknown": counts.get("unknown", 0),
        "needs_review_count": len(record.get("needs_review", []) or []),
        "needs_review_qs": ",".join(record.get("needs_review", []) or []),
        "wrong_qs": ",".join(record.get("wrong_questions", []) or []),
    }
    rows: list[dict] = []
    if CLASS_SUMMARY_CSV.exists():
        with CLASS_SUMMARY_CSV.open(encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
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


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--version", choices=["A", "B"], required=True)
    ap.add_argument("--paper", required=True, help="Paper stem (no extension)")
    ap.add_argument(
        "--set-mark", action="append", default=[], metavar='"Qx,N"',
        help="Override marks awarded for a question. Repeatable.",
    )
    ap.add_argument(
        "--set-verdict", action="append", default=[],
        metavar='"Qx,right|wrong|review[,STUDENT_VALUE]"',
        help="Flip verdict. Repeatable.",
    )
    ap.add_argument(
        "--set-answer", action="append", default=[], metavar='"Qx,value"',
        help="Override student_value display only. Repeatable.",
    )
    ap.add_argument(
        "--set-read-name", default=None,
        help="Update identity.extracted.name (display fix).",
    )
    ap.add_argument(
        "--set-read-id", default=None,
        help="Update identity.extracted.id_raw + id_normalised. "
             "Format: c followed by 8 digits.",
    )
    ap.add_argument(
        "--no-rerender", action="store_true",
        help="Skip dashboard.py re-render at the end.",
    )
    ap.add_argument(
        "--no-csv-update", action="store_true",
        help="Skip class_summary.csv update via grade.py --file.",
    )
    ap.add_argument(
        "--dry-run", action="store_true",
        help="Print what would change without writing.",
    )
    args = ap.parse_args()

    stem = args.paper
    graded_path = GRADED_DIR / f"{stem}.json"
    identity_path = IDENTITY_DIR / f"{stem}.json"

    # Validate the ID format upfront if read_id given.
    if args.set_read_id is not None:
        rid = args.set_read_id.strip().lower()
        if not ID_RE.match(rid):
            raise SystemExit(
                f"--set-read-id must be 'c' + 8 digits (got {args.set_read_id!r})"
            )

    has_grading_ops = bool(args.set_mark or args.set_verdict or args.set_answer)
    has_identity_ops = (
        args.set_read_name is not None or args.set_read_id is not None
    )

    if not (has_grading_ops or has_identity_ops):
        raise SystemExit(
            "no operation given: pass at least one --set-* flag"
        )

    print(f"=== editing {stem} ===")

    # ---- grading edits ----
    if has_grading_ops:
        if not graded_path.exists():
            raise SystemExit(f"graded JSON not found: {graded_path}")
        record = json.loads(graded_path.read_text(encoding="utf-8"))
        qs = record.get("questions", {}) or {}

        def get_q(qn_str: str) -> dict:
            if qn_str not in qs:
                raise SystemExit(f"question Q{qn_str} not found in graded JSON")
            return qs[qn_str]

        # 1. set_answer (display only)
        for spec in args.set_answer:
            qn_raw, value = split_n(spec, 2, "set-answer")
            qn = parse_qn(qn_raw)
            q = get_q(qn)
            old = q.get("student_value")
            q["student_value"] = value
            _stamp_override(
                q, f"Manual override of displayed student value: was {old!r}, now {value!r}."
            )
            print(f"  Q{qn}: student_value {old!r} -> {value!r}")

        # 2. set_verdict
        for spec in args.set_verdict:
            parts = split_n(spec, 2, "set-verdict") if spec.count(",") < 2 \
                else split_n(spec, 3, "set-verdict")
            qn_raw, new_verdict = parts[0], parts[1]
            student_value_override = parts[2] if len(parts) == 3 else None
            qn = parse_qn(qn_raw)
            new_verdict = new_verdict.strip().lower()
            if new_verdict not in ("right", "wrong", "review"):
                raise SystemExit(
                    f"--set-verdict verdict must be right/wrong/review, "
                    f"got {new_verdict!r}"
                )
            q = get_q(qn)
            old_verdict = q.get("verdict")
            old_marks = q.get("marks")
            q["verdict"] = new_verdict
            mm = float(q.get("max_marks", 0) or 0)
            if new_verdict == "right":
                q["marks"] = mm
            elif new_verdict == "wrong":
                q["marks"] = 0.0
            # review: leave marks alone
            extra = ""
            if student_value_override is not None:
                old_sv = q.get("student_value")
                q["student_value"] = student_value_override
                extra = f"; student_value {old_sv!r} -> {student_value_override!r}"
            _stamp_override(
                q,
                f"Manual override: verdict {old_verdict!r} -> {new_verdict!r}, "
                f"marks {old_marks} -> {q['marks']}{extra}.",
            )
            print(
                f"  Q{qn}: verdict {old_verdict!r} -> {new_verdict!r}, "
                f"marks {old_marks} -> {q['marks']}{extra}"
            )

        # 3. set_mark
        for spec in args.set_mark:
            qn_raw, n = split_n(spec, 2, "set-mark")
            qn = parse_qn(qn_raw)
            try:
                n_val = float(n)
            except ValueError:
                raise SystemExit(f"--set-mark N must be a number, got {n!r}")
            q = get_q(qn)
            mm = float(q.get("max_marks", 0) or 0)
            if n_val < 0 or n_val > mm:
                raise SystemExit(
                    f"Q{qn}: --set-mark {n_val} out of range 0..{mm}"
                )
            old_marks = q.get("marks")
            old_verdict = q.get("verdict")
            q["marks"] = n_val
            # Auto-adjust verdict if marks crossed zero boundary
            new_verdict = old_verdict
            if n_val == 0 and old_verdict != "wrong":
                new_verdict = "wrong"
            elif n_val > 0 and old_verdict == "wrong":
                new_verdict = "right"
            q["verdict"] = new_verdict
            _stamp_override(
                q,
                f"Manual override of marks: {old_marks} -> {n_val} "
                f"(out of {mm}); verdict {old_verdict!r} -> {new_verdict!r}.",
            )
            print(
                f"  Q{qn}: marks {old_marks} -> {n_val} "
                f"(of {mm}); verdict {old_verdict!r} -> {new_verdict!r}"
            )

        _recompute_totals(record)
        print(
            f"  totals: {record['score']}/{record['max_score']} "
            f"({record['percent']}%)  R={record['verdict_counts'].get('right', 0)}  "
            f"W={record['verdict_counts'].get('wrong', 0)}  "
            f"rev={record['verdict_counts'].get('review', 0)}"
        )

        if not args.dry_run:
            graded_path.write_text(
                json.dumps(record, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            print(f"  wrote {graded_path.relative_to(REPO_ROOT)}")

    # ---- identity edits ----
    if has_identity_ops:
        if not identity_path.exists():
            raise SystemExit(f"identity JSON not found: {identity_path}")
        idata = json.loads(identity_path.read_text(encoding="utf-8"))
        extracted = idata.setdefault("extracted", {})
        if args.set_read_name is not None:
            old = extracted.get("name")
            new = " ".join(args.set_read_name.split())
            extracted["name"] = new
            print(f"  extracted.name {old!r} -> {new!r}")
        if args.set_read_id is not None:
            rid = args.set_read_id.strip().lower()
            old_raw = extracted.get("id_raw")
            old_norm = extracted.get("id_normalised")
            extracted["id_raw"] = rid.upper()  # display form keeps caps
            extracted["id_normalised"] = rid
            print(
                f"  extracted.id_raw {old_raw!r} -> {rid.upper()!r}, "
                f"id_normalised {old_norm!r} -> {rid!r}"
            )
        if not args.dry_run:
            identity_path.write_text(
                json.dumps(idata, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            print(f"  wrote {identity_path.relative_to(REPO_ROOT)}")

    if args.dry_run:
        print("--- dry-run, nothing written, no re-render ---")
        return 0

    # ---- class summary CSV update (only if grading changed) ----
    # We write the CSV row directly from the now-edited graded JSON,
    # rather than calling grade.py - grade.py re-grades from raw
    # answers + answer_key and would overwrite our manual_override
    # edits.
    if has_grading_ops and not args.no_csv_update:
        _write_class_summary_row(record)
        print(f"  updated row in {CLASS_SUMMARY_CSV.relative_to(REPO_ROOT)}")

    # ---- dashboard re-render ----
    if not args.no_rerender:
        print(f"  re-rendering dashboard...")
        cmd = [
            sys.executable, "scripts/dashboard.py",
            "--version", args.version,
            "--file", f"{stem}.pdf",
        ]
        result = subprocess.run(
            cmd, cwd=REPO_ROOT, check=False,
            capture_output=True, text=True, encoding="utf-8",
        )
        if result.returncode != 0:
            print(f"  dashboard re-render FAILED (exit {result.returncode}):")
            sys.stderr.write(result.stderr or "")
            return 1
        for line in (result.stdout or "").splitlines():
            line = line.rstrip()
            if line.lstrip().startswith("->"):
                print(f"  new dashboard: {line.strip()}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
