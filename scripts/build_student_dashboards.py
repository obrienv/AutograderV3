"""build_student_dashboards.py

Render the student-facing variant of every dashboard into a single
combined folder, with no version_A / version_B split.

Wraps dashboard.py: for each paper in state/graded/ (or, with
--include-pending, any paper found in any state subdir), invokes
dashboard.py with --student-view + --output-dir
outputs/student_view/.

The student-view variant hides instructor-only content:
  - Paper alerts ("Paper needs attention" yellow card)
  - Identity status / read-name / read-id rows / match-reason
  - Per-question confidence pills (high/medium/low)
  - judge / override pills on the verdict
  - needs-review verdict pills
  - Pass 2 disagree notes
  - Answer-key notes
  - Extraction notes
  - Source-filename in the header subtitle
  - Unknown count and needs-review pill in the summary card
  - Pipeline status strip

What's kept: matched student name + ID, version, score and percent,
right/wrong counts, identity strip image, per-question image,
student's extracted value, correct value, also-accepted values,
marks awarded, reason, right/wrong verdict pills, wording-issue
pill if applicable.

CLI:
  # All papers in both versions
  python scripts/build_student_dashboards.py

  # A specific set of papers (by stem; can repeat)
  python scripts/build_student_dashboards.py \\
      --paper "Scan - 2026-05-16 12_34_56" \\
      --paper "Scan - 2026-05-16 12_35_00"

  # A specific version only
  python scripts/build_student_dashboards.py --version A

  # Dry-run: just list what would be rendered
  python scripts/build_student_dashboards.py --dry-run

  # Override the output directory
  python scripts/build_student_dashboards.py \\
      --output-dir outputs/student_view_test

No API calls.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = REPO_ROOT / "state"
GRADED_DIR = STATE_DIR / "graded"
DEFAULT_OUTPUT_DIR = REPO_ROOT / "outputs" / "student_view"


def discover_papers() -> list[tuple[str, str]]:
    """Walk state/graded/*.json and return [(stem, version), ...]
    sorted by stem. Only graded papers are included by default - an
    ungraded paper has nothing useful to show a student."""
    out: list[tuple[str, str]] = []
    if not GRADED_DIR.is_dir():
        return out
    for p in sorted(GRADED_DIR.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        v = data.get("version")
        if v in ("A", "B"):
            out.append((p.stem, v))
    return out


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--paper", action="append", default=[],
        help="Process this paper stem only (no extension). Repeatable.",
    )
    ap.add_argument(
        "--version", choices=["A", "B"], default=None,
        help="Filter to one version only.",
    )
    ap.add_argument(
        "--output-dir", default=str(DEFAULT_OUTPUT_DIR),
        help=f"Output folder. Default: {DEFAULT_OUTPUT_DIR.relative_to(REPO_ROOT)}",
    )
    ap.add_argument(
        "--with-solutions", action="store_true",
        help=(
            "Pass --show-solutions through to dashboard.py: each "
            "wrong-verdict question gets an extra 'Solution' panel "
            "showing the worked solution from the answer key. Optional - "
            "default off so re-running without this flag reverts to the "
            "previous student-view layout."
        ),
    )
    ap.add_argument(
        "--dry-run", action="store_true",
        help="List what would be rendered, do not write any files.",
    )
    args = ap.parse_args()

    all_papers = discover_papers()
    if not all_papers:
        raise SystemExit(
            "no graded papers found under state/graded/ - "
            "nothing to render"
        )

    # Apply filters.
    selected = all_papers
    if args.version:
        selected = [(s, v) for s, v in selected if v == args.version]
    if args.paper:
        wanted = {Path(p).stem for p in args.paper}
        selected = [(s, v) for s, v in selected if s in wanted]
        missing = wanted - {s for s, _ in selected}
        if missing:
            raise SystemExit(
                f"requested paper(s) not found in state/graded: "
                f"{sorted(missing)}"
            )

    if not selected:
        raise SystemExit("no papers matched the filters")

    output_dir = Path(args.output_dir)
    if not output_dir.is_absolute():
        output_dir = REPO_ROOT / output_dir
    output_dir.mkdir(parents=True, exist_ok=True)

    print(
        f"Rendering {len(selected)} paper(s) to {output_dir.relative_to(REPO_ROOT)}"
    )
    if args.dry_run:
        for stem, v in selected:
            print(f"  [DRY] V_{v}: {stem}")
        print(f"\n--- dry-run, nothing written ---")
        return 0

    failures: list[tuple[str, str]] = []
    for i, (stem, v) in enumerate(selected, start=1):
        print(f"[{i}/{len(selected)}] V_{v}: {stem}")
        cmd = [
            sys.executable, "scripts/dashboard.py",
            "--version", v,
            "--file", f"{stem}.pdf",
            "--student-view",
            "--output-dir", str(output_dir),
        ]
        if args.with_solutions:
            cmd.append("--show-solutions")
        result = subprocess.run(
            cmd, cwd=REPO_ROOT, capture_output=True, text=True,
            encoding="utf-8",
        )
        if result.returncode != 0:
            print(f"  FAILED (exit {result.returncode}):")
            sys.stderr.write(result.stderr or "")
            failures.append((stem, v))
            continue
        # Echo the -> line from dashboard.py's output
        for line in (result.stdout or "").splitlines():
            if "->" in line and line.lstrip().startswith("->"):
                print(f"  {line.strip()}")

    print()
    print(f"=== build_student_dashboards summary ===")
    print(f"  rendered: {len(selected) - len(failures)}/{len(selected)}")
    if failures:
        print(f"  failed:")
        for s, v in failures:
            print(f"    V_{v}: {s}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
