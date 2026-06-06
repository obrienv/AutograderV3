"""run_pipeline.py

Orchestrator. One command that walks PDFs for a given exam version and
runs the full 7-stage per-paper pipeline, skipping any stage whose
output already exists for that paper. Designed for incremental runs:
drop new PDFs into inputs/student_papers/version_<X>/, invoke this,
and only the new papers cost API spend.

Pipeline stages (in order):
  1. extract_identity.py     - cover-page name + ID OCR              (~$0.03/paper)
  2. detect_boxes.py         - geometric box detection                (free)
  3. recover_boxes.py        - edge-clean recovery for failed pages   (free)
  4. label_boxes_ocr.py      - Tesseract + vision-fallback labelling  (~$0.02/paper avg)
  5. extract_answers.py      - Pass 1 student-answer OCR              (~$0.80/paper)
  6. extract_pass2.py        - Pass 2 double-check on low confidence  (~$0.12/paper avg)
  7. grade.py                - deterministic grading + class CSV      (free)
  8. dashboard.py            - per-student self-contained HTML        (free)

Stages 1-5 expose --skip-done and skip per-paper when their per-paper
output JSON already exists. The orchestrator passes --skip-done by
default; --force omits it to re-process every paper.

Stages 6-7 do not have --skip-done; they're cheap (no API, fast) and
designed to be re-run unconditionally. The orchestrator always invokes
them at the end of a run so the class CSV and dashboards stay current
with any newly-added paper data.

CLI:
  python scripts/run_pipeline.py --version A
  python scripts/run_pipeline.py --version A --dry-run
  python scripts/run_pipeline.py --version A --force

Exit code is 0 on success, non-zero if any stage failed.
"""

from __future__ import annotations

import argparse
import csv
import json
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent
PAPERS_DIR = REPO_ROOT / "inputs" / "student_papers"
STATE_DIR = REPO_ROOT / "state"
OUTPUTS_DIR = REPO_ROOT / "outputs"

IDENTITY_DIR = STATE_DIR / "identity"
BOXES_DIR = STATE_DIR / "boxes"
LABELED_DIR = STATE_DIR / "labeled"
ANSWERS_DIR = STATE_DIR / "answers"
GRADED_DIR = STATE_DIR / "graded"

CLASS_SUMMARY_CSV = OUTPUTS_DIR / "class_summary.csv"


# Per-paper API spend assumptions (USD). Conservative averages from the
# validated 13-paper run.
COST_PER_PAPER = {
    "extract_identity":  0.03,
    "detect_boxes":      0.00,
    "recover_boxes":     0.00,
    "label_boxes_ocr":   0.02,   # ~2% of 20 boxes need vision fallback
    "extract_answers":   0.80,
    "extract_pass2":     0.12,   # ~3 medium/low entries per paper avg
    "grade":             0.00,
    "dashboard":         0.00,
}


def needs_pass2_for_paper(answers_path: Path) -> bool:
    """True if any question in this paper's answers JSON has
    confidence in {medium, low} AND no 'pass2' field yet. Mirrors
    extract_pass2.needs_pass2 so the orchestrator's dry-run matches
    Pass 2's actual behaviour."""
    if not answers_path.exists():
        return False
    try:
        data = json.loads(answers_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    for entry in data.get("questions", {}).values():
        if "pass2" in entry:
            continue
        if entry.get("confidence") in ("medium", "low"):
            return True
    return False


# ----------------------------------------------------------------------------
# Stage definitions
# ----------------------------------------------------------------------------

@dataclass
class Stage:
    key: str                    # short identifier
    script: str                 # path under repo root
    supports_skip_done: bool    # whether the script has --skip-done
    cost_per_paper: float       # USD

    def is_done_for(self, stem: str) -> bool:
        raise NotImplementedError


@dataclass
class IdentityStage(Stage):
    def is_done_for(self, stem: str) -> bool:
        return (IDENTITY_DIR / f"{stem}.json").exists()


@dataclass
class BoxesStage(Stage):
    def is_done_for(self, stem: str) -> bool:
        return (BOXES_DIR / f"{stem}.json").exists()


@dataclass
class RecoverStage(Stage):
    """Recovery for pages flagged with zero_boxes_on_page. The script
    is naturally idempotent: it only acts on anomalies that lack a
    recovery_attempted marker. is_done_for here returns True when no
    such unresolved anomaly exists for the paper."""

    def is_done_for(self, stem: str) -> bool:
        p = BOXES_DIR / f"{stem}.json"
        if not p.exists():
            # If detect_boxes hasn't run, there's nothing for recovery
            # to do yet. Treat as 'done' here; the stage script no-ops.
            return True
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return True
        for a in data.get("anomalies", []) or []:
            if not isinstance(a, dict):
                continue
            if a.get("type") != "zero_boxes_on_page":
                continue
            if "recovery_attempted" in a:
                continue
            return False
        return True


@dataclass
class LabelStage(Stage):
    def is_done_for(self, stem: str) -> bool:
        return (LABELED_DIR / f"{stem}.json").exists()


@dataclass
class AnswersStage(Stage):
    def is_done_for(self, stem: str) -> bool:
        return (ANSWERS_DIR / f"{stem}.json").exists()


@dataclass
class Pass2Stage(Stage):
    def is_done_for(self, stem: str) -> bool:
        # Done means: no entry still needs Pass 2.
        return not needs_pass2_for_paper(ANSWERS_DIR / f"{stem}.json")


@dataclass
class GradeStage(Stage):
    # Always re-run. is_done_for is unused.
    def is_done_for(self, stem: str) -> bool:
        return False


@dataclass
class DashboardStage(Stage):
    # Always re-run. is_done_for is unused.
    def is_done_for(self, stem: str) -> bool:
        return False


def stages() -> list[Stage]:
    return [
        IdentityStage("extract_identity",  "scripts/extract_identity.py",  True,  COST_PER_PAPER["extract_identity"]),
        BoxesStage(   "detect_boxes",      "scripts/detect_boxes.py",      True,  COST_PER_PAPER["detect_boxes"]),
        RecoverStage( "recover_boxes",     "scripts/recover_boxes.py",     False, COST_PER_PAPER["recover_boxes"]),
        LabelStage(   "label_boxes_ocr",   "scripts/label_boxes_ocr.py",   True,  COST_PER_PAPER["label_boxes_ocr"]),
        AnswersStage( "extract_answers",   "scripts/extract_answers.py",   True,  COST_PER_PAPER["extract_answers"]),
        Pass2Stage(   "extract_pass2",     "scripts/extract_pass2.py",     True,  COST_PER_PAPER["extract_pass2"]),
        GradeStage(   "grade",             "scripts/grade.py",             False, COST_PER_PAPER["grade"]),
        DashboardStage("dashboard",        "scripts/dashboard.py",         False, COST_PER_PAPER["dashboard"]),
    ]


# ----------------------------------------------------------------------------
# Paper discovery
# ----------------------------------------------------------------------------

def find_pdfs(version: str) -> list[Path]:
    folder = PAPERS_DIR / f"version_{version}"
    if not folder.is_dir():
        raise SystemExit(f"input folder not found: {folder}")
    return sorted(folder.glob("*.pdf"))


def student_label(stem: str) -> str:
    """Try to enrich a paper stem with the matched student name and
    ID via state/identity/<stem>.json. Falls back to the stem if no
    identity record is present yet."""
    p = IDENTITY_DIR / f"{stem}.json"
    if not p.exists():
        return stem
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return stem
    m = d.get("roster_match", {})
    sid = m.get("matched_id")
    name = m.get("matched_name")
    if sid and name:
        return f"{sid} ({name}) [{stem}.pdf]"
    if sid:
        return f"{sid} [{stem}.pdf]"
    return stem


# ----------------------------------------------------------------------------
# CSV orphan check (refinement 1)
# ----------------------------------------------------------------------------

def collect_box_anomalies(version: str) -> list[dict]:
    """Walk state/boxes/*.json (for the requested version) and return
    every structured anomaly dict of the types we want to surface at
    paper-level: zero_boxes_on_page, incomplete_paper_box_count,
    low_page_count, extra_boxes_detected.

    Old-format string anomalies are silently ignored - they pre-date
    the structured schema and don't carry actionable per-page info.
    """
    surfaced = []
    if not BOXES_DIR.is_dir():
        return surfaced
    surfaced_types = {
        "zero_boxes_on_page",
        "incomplete_paper_box_count",
        "low_page_count",
        "extra_boxes_detected",
    }
    for p in sorted(BOXES_DIR.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if data.get("version") != version:
            continue
        for a in data.get("anomalies", []) or []:
            if not isinstance(a, dict):
                continue  # legacy string format
            if a.get("type") in surfaced_types:
                surfaced.append({
                    "paper_stem": p.stem,
                    "source_filename": data.get("source_filename", p.stem),
                    **a,
                })
    return surfaced


def print_attention_section(anomalies: list[dict]) -> None:
    """Format the 'PAPERS NEEDING ATTENTION' block. Groups anomalies
    by paper so the operator sees one bullet per affected paper, with
    every issue listed under it plus direct paths to the overlay
    images for easy click-through inspection."""
    if not anomalies:
        return
    by_paper: dict[str, list[dict]] = {}
    for a in anomalies:
        by_paper.setdefault(a["paper_stem"], []).append(a)
    print()
    print("=== PAPERS NEEDING ATTENTION ===")
    for stem in sorted(by_paper):
        print(f"  {student_label(stem)}")
        for a in by_paper[stem]:
            print(f"    - [{a['type']}] {a.get('message', '')}")
            if a.get("overlay_image"):
                print(f"        overlay: {a['overlay_image']}")
            elif a.get("page_image"):
                print(f"        page image: {a['page_image']}")


def check_csv_orphans() -> list[tuple[str, list[str]]]:
    """Look for class_summary.csv rows that resolve to the same
    student_id via state/identity/<stem>.json. Returns a list of
    (student_id, [source_filenames]) for any duplicates."""
    if not CLASS_SUMMARY_CSV.exists():
        return []
    sid_to_filenames: dict[str, list[str]] = {}
    with CLASS_SUMMARY_CSV.open(encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            fname = row.get("source_filename") or ""
            if not fname:
                continue
            stem = Path(fname).stem
            ident_path = IDENTITY_DIR / f"{stem}.json"
            if ident_path.exists():
                try:
                    ident = json.loads(ident_path.read_text(encoding="utf-8"))
                    sid = (ident.get("roster_match") or {}).get("matched_id")
                except (OSError, json.JSONDecodeError):
                    sid = None
            else:
                sid = row.get("student_id") or None
            if sid:
                sid_to_filenames.setdefault(sid, []).append(fname)
    return [
        (sid, fns) for sid, fns in sid_to_filenames.items() if len(fns) > 1
    ]


# ----------------------------------------------------------------------------
# Stage execution
# ----------------------------------------------------------------------------

def invoke_stage(stage: Stage, version: str, force: bool) -> int:
    """Run a single stage as a subprocess. Returns the process exit code."""
    cmd = [sys.executable, stage.script, "--version", version]
    if stage.supports_skip_done and not force:
        cmd.append("--skip-done")
    # recover_boxes has reversed polarity: its default already skips
    # pages whose recovery was previously attempted. --force is how we
    # ask it to retry those failed pages.
    if isinstance(stage, RecoverStage) and force:
        cmd.append("--force")
    print(f"--- {stage.key}: {' '.join(cmd[1:])} ---")
    try:
        result = subprocess.run(cmd, cwd=REPO_ROOT, check=False)
        return result.returncode
    except FileNotFoundError as e:
        print(f"  ERROR: {e}")
        return 127


def plan_for_stage(stage: Stage, stems: list[str], force: bool) -> list[str]:
    """Return the list of stems this stage WOULD process given the
    current on-disk state. With --force, returns every input stem
    (or every found stem for grade/dashboard, which always re-run)."""
    if isinstance(stage, (GradeStage, DashboardStage)):
        # These always re-process everything they find. In the orchestrator
        # we treat their "pending set" as the full input list - they aren't
        # incremental.
        return list(stems)
    if isinstance(stage, RecoverStage):
        # Recovery scope is always "papers with zero_boxes anomalies",
        # not "all papers". --force just expands the target set to
        # include anomalies whose recovery was previously attempted.
        out: list[str] = []
        for s in stems:
            p = BOXES_DIR / f"{s}.json"
            if not p.exists():
                continue
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            for a in data.get("anomalies", []) or []:
                if not isinstance(a, dict):
                    continue
                if a.get("type") != "zero_boxes_on_page":
                    continue
                if "recovery_attempted" in a and not force:
                    continue
                out.append(s)
                break
        return out
    if force:
        return list(stems)
    return [s for s in stems if not stage.is_done_for(s)]


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------

def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--version", choices=["A", "B"], required=True)
    ap.add_argument(
        "--dry-run", action="store_true",
        help="Predict what each stage would do without running anything.",
    )
    ap.add_argument(
        "--force", action="store_true",
        help="Re-process every paper even if outputs exist.",
    )
    args = ap.parse_args()

    pdfs = find_pdfs(args.version)
    if not pdfs:
        print(f"no PDFs in {PAPERS_DIR / f'version_{args.version}'}/")
        return 0
    stems = [p.stem for p in pdfs]
    print(f"Found {len(stems)} PDF(s) in inputs/student_papers/version_{args.version}/")

    all_stages = stages()
    plan: dict[str, list[str]] = {
        s.key: plan_for_stage(s, stems, args.force) for s in all_stages
    }

    # --- plan / dry-run report --------------------------------------------
    print()
    print("=== plan ===")
    cost_total = 0.0
    for s in all_stages:
        pending = plan[s.key]
        # Stages that always re-run shouldn't claim a per-paper API cost.
        cost = 0.0 if s.cost_per_paper == 0.0 else len(pending) * s.cost_per_paper
        cost_total += cost
        marker = "" if pending else "  (nothing to do)"
        if isinstance(s, (GradeStage, DashboardStage)):
            print(f"  {s.key:<18} would run unconditionally over {len(pending)} paper(s)")
        else:
            print(f"  {s.key:<18} would process {len(pending):>2}/{len(stems)} paper(s)  est ${cost:.2f}{marker}")

    # The "fresh" papers are those that need at least one API stage.
    api_stage_keys = {"extract_identity", "extract_answers", "extract_pass2",
                      "label_boxes_ocr"}
    fresh_stems = sorted({
        stem for k in api_stage_keys for stem in plan[k]
    })

    print(f"  ---")
    print(f"  estimated API spend this run:  ~${cost_total:.2f}")
    print(f"  papers needing any API work:   {len(fresh_stems)}/{len(stems)}")

    if args.dry_run:
        print()
        print("dry-run mode: nothing executed.")
        if fresh_stems:
            print("would touch (any stage):")
            for stem in fresh_stems:
                print(f"  - {student_label(stem)}")
        # Run the orphan check even in dry-run - it's a passive read-only
        # scan and surfaces stale duplicates left over from prior renames.
        orphans = check_csv_orphans()
        if orphans:
            print()
            print("WARNING: class_summary.csv has rows resolving to the same student_id")
            print("via state/identity/ (likely orphan from a renamed PDF):")
            for sid, fnames in orphans:
                print(f"  {sid}: {fnames}")
        anomalies = collect_box_anomalies(args.version)
        if anomalies:
            print_attention_section(anomalies)
        return 0

    # --- real run ---------------------------------------------------------
    t0 = time.time()
    failures: list[tuple[str, int]] = []
    print()
    print("=== running ===")
    for s in all_stages:
        rc = invoke_stage(s, args.version, args.force)
        if rc != 0:
            failures.append((s.key, rc))
            print(f"  STAGE FAILED: {s.key} (exit {rc})")
            # Continue - downstream stages will simply find less to do.

    # --- end-of-run summary ----------------------------------------------
    elapsed = time.time() - t0
    print()
    print("=== summary ===")
    print(f"papers in inputs/version_{args.version}/:  {len(stems)}")
    print(f"papers needing any API work this run:  {len(fresh_stems)}/{len(stems)}")
    print(f"papers fully cached before this run:   {len(stems) - len(fresh_stems)}/{len(stems)}")
    print(f"estimated API spend this run:          ~${cost_total:.2f}")
    print(f"wall-clock:                            {elapsed:.1f}s")

    print()
    print("per-stage pending (BEFORE this run):")
    for s in all_stages:
        n = len(plan[s.key])
        if isinstance(s, (GradeStage, DashboardStage)):
            print(f"  {s.key:<18} re-ran over {n} paper(s) unconditionally")
        else:
            print(f"  {s.key:<18} {n} paper(s) pending  ->  processed")

    if fresh_stems:
        print()
        print("papers newly processed (any stage):")
        for stem in fresh_stems:
            print(f"  - {student_label(stem)}")
            # Per-paper breakdown of which stages it triggered
            per_stage = []
            for s in all_stages:
                if isinstance(s, (GradeStage, DashboardStage)):
                    continue
                if stem in plan[s.key]:
                    per_stage.append(s.key)
            print(f"      stages: {', '.join(per_stage) or '(none)'}")

    # --- CSV orphan check (refinement 1) ---------------------------------
    orphans = check_csv_orphans()
    if orphans:
        print()
        print("WARNING: class_summary.csv has rows resolving to the same student_id")
        print("via state/identity/. This usually means a paper was renamed between")
        print("runs and an orphan row was left behind. Review and clean by hand.")
        for sid, fnames in orphans:
            print(f"  {sid}: {fnames}")

    # --- box-level anomalies (papers needing attention) ------------------
    anomalies = collect_box_anomalies(args.version)
    if anomalies:
        print_attention_section(anomalies)

    if failures:
        print()
        print(f"STAGE FAILURES: {failures}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
