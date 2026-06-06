"""assign_identity.py

Manual identity assignment helper. Use this when extract_identity.py
failed to resolve a paper to the roster (NO_MATCH, or a PARTIAL where
the auto-resolved match was wrong) and you want to patch in the
correct student id and name post-hoc.

What it does, in order:
  1. Patches state/identity/<stem>.json: rewrites the roster_match
     block to a synthesised match with via="manual_override". Keeps
     the original extracted block intact so the audit trail (what the
     OCR actually saw) is preserved.
  2. Patches state/answers/<stem>.json top-level student_id /
     student_name (if file exists). These are the fields dashboard.py
     reads.
  3. Patches state/graded/<stem>.json (if it exists) the same way.
  4. Re-renders the paper's dashboard so the new filename + header
     reflect the assignment.
  5. Optionally deletes the old stem-fallback HTML
     (outputs/version_<X>/<stem>.html) with --delete-old-html.

CLI:
  python scripts/assign_identity.py --version A \\
      --paper "Scan - 2026-05-16 19_40_03" \\
      --id c00321119 --name "Max O Reilly"

  python scripts/assign_identity.py --version A \\
      --paper "Scan - 2026-05-16 19_40_03" \\
      --id c00321119 --name "Max O Reilly" --delete-old-html

No API calls. Idempotent: running again with the same args just rewrites
the same fields to the same values and produces the same dashboard.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent
IDENTITY_DIR = REPO_ROOT / "state" / "identity"
ANSWERS_DIR = REPO_ROOT / "state" / "answers"
GRADED_DIR = REPO_ROOT / "state" / "graded"
OUTPUTS_DIR = REPO_ROOT / "outputs"

ID_RE = re.compile(r"^c\d{8}$")


def patch_identity_json(path: Path, sid: str, name: str) -> bool:
    if not path.exists():
        print(f"  identity JSON not found: {path}")
        return False
    data = json.loads(path.read_text(encoding="utf-8"))
    # Preserve the original auto-resolution for the audit trail by
    # tucking it under a sibling key. If we've patched before, leave
    # whatever's already there - don't overwrite the original record.
    existing_match = data.get("roster_match", {})
    if existing_match.get("via") != "manual_override":
        data["roster_match_original"] = existing_match
    data["roster_match"] = {
        "status": "match",
        "matched_id": sid,
        "matched_name": name,
        "via": "manual_override",
        "name_overlap_score": None,
        "reason": "Manually assigned via assign_identity.py.",
    }
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"  patched {path.relative_to(REPO_ROOT)}")
    return True


def patch_top_level_id_name(path: Path, sid: str, name: str) -> bool:
    if not path.exists():
        print(f"  skipping (not present): {path.relative_to(REPO_ROOT)}")
        return False
    data = json.loads(path.read_text(encoding="utf-8"))
    data["student_id"] = sid
    data["student_name"] = name
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"  patched {path.relative_to(REPO_ROOT)}")
    return True


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--version", choices=["A", "B"], required=True)
    ap.add_argument(
        "--paper", required=True,
        help="PDF stem (no extension), e.g. 'Scan - 2026-05-16 19_40_03'",
    )
    ap.add_argument(
        "--id", required=True,
        help="Student ID, format: c followed by 8 digits, e.g. c00321119",
    )
    ap.add_argument(
        "--name", required=True,
        help="Student full name as it should appear in the dashboard, "
             "e.g. \"Max O Reilly\". Apostrophes are fine but typically "
             "the roster stores names without them.",
    )
    ap.add_argument(
        "--delete-old-html", action="store_true",
        help="After re-render, delete the stem-fallback HTML if it exists.",
    )
    ap.add_argument(
        "--no-rerender", action="store_true",
        help="Skip the dashboard.py re-render step.",
    )
    args = ap.parse_args()

    sid = args.id.strip().lower()
    if not ID_RE.match(sid):
        raise SystemExit(
            f"--id must be 'c' + 8 digits (got {args.id!r})"
        )
    name = " ".join(args.name.split())  # collapse internal whitespace
    if not name:
        raise SystemExit("--name must not be empty")

    stem = args.paper

    print(f"=== assigning {sid} ({name}) to '{stem}' ===")

    ident_path = IDENTITY_DIR / f"{stem}.json"
    answers_path = ANSWERS_DIR / f"{stem}.json"
    graded_path = GRADED_DIR / f"{stem}.json"

    # 1) identity
    if not patch_identity_json(ident_path, sid, name):
        return 1
    # 2) answers
    patch_top_level_id_name(answers_path, sid, name)
    # 3) graded
    patch_top_level_id_name(graded_path, sid, name)

    # 4) re-render dashboard
    if not args.no_rerender:
        print(f"  re-rendering dashboard for this paper...")
        cmd = [
            sys.executable, "scripts/dashboard.py",
            "--version", args.version,
            "--file", f"{stem}.pdf",
        ]
        try:
            result = subprocess.run(
                cmd, cwd=REPO_ROOT, check=False,
                capture_output=True, text=True, encoding="utf-8",
            )
        except FileNotFoundError as e:
            print(f"  dashboard re-render failed to launch: {e}")
            return 1
        if result.returncode != 0:
            print(f"  dashboard re-render FAILED (exit {result.returncode}):")
            sys.stderr.write(result.stderr or "")
            return 1
        # Echo the relevant line from dashboard's output (the -> path).
        for line in (result.stdout or "").splitlines():
            line = line.rstrip()
            if line.lstrip().startswith("->"):
                print(f"  new dashboard: {line.strip()}")

    # 5) optionally delete the old stem-fallback HTML
    outputs_dir = OUTPUTS_DIR / f"version_{args.version}"
    old_html = outputs_dir / f"{stem}.html"
    if old_html.exists():
        if args.delete_old_html:
            old_html.unlink()
            print(f"  deleted old stem-fallback: {old_html.name}")
        else:
            print(
                f"  note: stem-fallback file still on disk: {old_html.name}"
            )
            print(f"        re-run with --delete-old-html to remove it.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
