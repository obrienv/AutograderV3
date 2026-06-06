"""dashboard.py

Per-student self-contained HTML dashboards. Renders iteratively:
a paper appears as soon as ANY upstream step has produced a state
file for it; upstream steps that have not yet run are shown as
"pending" rather than crashing or silently rendering blank.

Reads (each optional - missing files surface as "pending"):
  state/graded/<stem>.json
  state/answers/<stem>.json   (includes embedded Pass 2 results)
  state/identity/<stem>.json
  state/labeled/<stem>.json
  state/boxes/<stem>.json + cached page PNGs (state/boxes/_pages/)
  state/answer_key_version_<X>.json  (always required - drives layout)

Writes:
  outputs/version_<X>/<student_id_or_stem>.html

Each dashboard is a single self-contained HTML file. Images
(identity strip, per-question crops) are downsized and embedded
inline as base64 JPEGs so the dashboard works without a server
and can be emailed.

CLI:
  python scripts/dashboard.py --version A
  python scripts/dashboard.py --version A --file student_a.pdf
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import sys
import time
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from PIL import Image

# Local helper - filename composition from identity + PDF timestamp.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from student_naming import allocate_stem, compose_stem  # noqa: E402


ANSWERS_DIR = Path("state/answers")
GRADED_DIR = Path("state/graded")
IDENTITY_DIR = Path("state/identity")
ANSWER_KEY_DIR = Path("state")
LABELED_DIR = Path("state/labeled")
BOXES_DIR = Path("state/boxes")
PAGES_DIR = BOXES_DIR / "_pages"
TEMPLATE_DIR = Path("scripts/templates")
OUTPUTS_DIR = Path("outputs")
INPUTS_PAPERS_DIR = Path("inputs/student_papers")

# State directories scanned for paper-stem discovery in iterative mode.
# A paper appears in the dashboard as soon as any of these has a
# matching JSON.
STATE_SCAN_DIRS = [BOXES_DIR, LABELED_DIR, IDENTITY_DIR, ANSWERS_DIR, GRADED_DIR]

# Image sizing knobs - tune for dashboard filesize.
QBOX_MAX_WIDTH_PX = 1200
QBOX_JPEG_QUALITY = 78
IDENTITY_MAX_WIDTH_PX = 1400
IDENTITY_JPEG_QUALITY = 80


def img_to_data_url(
    img: Image.Image, max_width: int, quality: int
) -> str:
    if img.mode != "RGB":
        img = img.convert("RGB")
    if img.width > max_width:
        ratio = max_width / img.width
        new_size = (max_width, int(img.height * ratio))
        img = img.resize(new_size, Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=True)
    b64 = base64.standard_b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


def crop_box_from_page(page_path: Path, bbox: list[int]) -> Image.Image:
    img = Image.open(str(page_path))
    x, y, w, h = bbox
    margin = 8
    x0 = max(0, x - margin)
    y0 = max(0, y - margin)
    x1 = min(img.width, x + w + margin)
    y1 = min(img.height, y + h + margin)
    return img.crop((x0, y0, x1, y1))


def load_json(path: Path) -> dict | None:
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def build_questions_context(
    graded: dict | None,
    answers: dict | None,
    answer_key: dict,
    labeled: dict | None,
    paper_stem: str,
) -> list[dict]:
    """Assemble the per-question context for the template.

    Each entry carries box_status / answer_status / verdict_status
    so the template can render 'pending' for steps that have not yet
    written data. Steps:
      box_status     - 'ready' once a labelled bbox + page PNG exists
                       for this Q; 'pending' when labels have not run;
                       'no_image' when labels ran but this Q has no
                       bbox (e.g. a partial scan with missing pages).
      answer_status  - 'ready' when state/answers/<stem>.json exists;
                       'pending' otherwise.
      verdict_status - 'ready' when state/graded/<stem>.json exists;
                       'pending' otherwise. Forced to 'pending' when
                       answers are pending (verdict depends on them).
    """
    out: list[dict] = []
    answer_key_qs = answer_key["questions"]
    has_labels = labeled is not None
    has_answers = answers is not None
    has_graded = graded is not None and has_answers

    student_qs = (answers or {}).get("questions", {})
    graded_qs = (graded or {}).get("questions", {})

    # Box bboxes keyed by matched_question (only available once labels exist)
    bbox_by_q: dict[str, tuple[int, list[int]]] = {}
    if has_labels:
        for lbl in (labeled or {}).get("labels", []):
            q = lbl.get("matched_question")
            if not q:
                continue
            if q not in bbox_by_q:
                bbox_by_q[q] = (lbl["page"], lbl["bbox_px"])

    for qn in range(1, 21):
        qkey = str(qn)
        qkey_long = f"Q{qn}"
        key_entry = answer_key_qs.get(qkey_long, {})
        graded_entry = graded_qs.get(qkey, {})
        student_entry = student_qs.get(qkey, {})

        # ----- box image -----
        box_data_url = None
        if not has_labels:
            box_status = "pending"
        elif qkey_long in bbox_by_q:
            page_n, bbox = bbox_by_q[qkey_long]
            page_path = PAGES_DIR / f"{paper_stem}_p{page_n}.png"
            if page_path.exists():
                try:
                    crop = crop_box_from_page(page_path, bbox)
                    box_data_url = img_to_data_url(
                        crop, QBOX_MAX_WIDTH_PX, QBOX_JPEG_QUALITY
                    )
                    box_status = "ready"
                except Exception as e:
                    print(f"    Q{qn}: image crop failed: {e}")
                    box_status = "no_image"
            else:
                box_status = "no_image"
        else:
            box_status = "no_image"

        # ----- Pass 1 / Pass 2 notes -----
        student_notes = student_entry.get("notes") or ""
        pass1_val = None
        pass2_val = None
        passes_agree = student_entry.get("passes_agree")
        if "pass1" in student_entry:
            pass1_val = student_entry["pass1"].get("value")
        if "pass2" in student_entry:
            pass2_val = student_entry["pass2"].get("value")

        answer_status = "ready" if has_answers else "pending"
        verdict_status = "ready" if has_graded else "pending"

        # Verdict + class. When verdict_status is pending we use a
        # neutral 'pending' qcard class so the left border colour
        # does not lie about the outcome.
        verdict = graded_entry.get("verdict") if has_graded else None
        if not has_graded:
            qcard_class = "pending"
        elif verdict == "right":
            qcard_class = "right"
        elif verdict == "wrong":
            qcard_class = "wrong"
        else:
            qcard_class = "unknown"

        out.append({
            "qnum": qn,
            "topic": key_entry.get("topic", ""),
            "question_text": key_entry.get("question_text", ""),
            "verdict": verdict if has_graded else "pending",
            "verdict_source": graded_entry.get("verdict_source", "") if has_graded else "",
            "verdict_reason": graded_entry.get("reason", "") if has_graded else "",
            "verdict_status": verdict_status,
            "marks": graded_entry.get("marks", 0) if has_graded else None,
            "max_marks": graded_entry.get("max_marks", 1.5),
            "student_value": graded_entry.get("student_value") if has_graded
                              else student_entry.get("value"),
            "student_confidence": graded_entry.get("student_confidence") if has_graded
                              else student_entry.get("confidence"),
            "student_kind": graded_entry.get("student_kind") if has_graded
                              else student_entry.get("value_kind"),
            "answer_status": answer_status,
            "correct_primary": key_entry.get("primary_value"),
            "accepted_values": key_entry.get("accepted_values") or [],
            "unit": key_entry.get("unit"),
            "wording_issue": key_entry.get("wording_issue", False),
            "notes_for_grader": key_entry.get("notes_for_grader", ""),
            "answer_explanation": key_entry.get("answer_explanation", ""),
            "worked_solution": key_entry.get("worked_solution", []) or [],
            "student_notes": student_notes,
            "box_data_url": box_data_url,
            "box_status": box_status,
            "passes_agree": passes_agree,
            "pass1_value": pass1_val,
            "pass2_value": pass2_val,
            "qcard_class": qcard_class,
        })
    return out


def build_identity_context(
    identity_path: Path,
) -> dict | None:
    ident = load_json(identity_path)
    if not ident:
        return None
    extracted = ident.get("extracted", {})
    match = ident.get("roster_match", {})

    strip_data_url = None
    strip_path = ident.get("identity_strip_png")
    if strip_path and Path(strip_path).exists():
        try:
            img = Image.open(strip_path)
            strip_data_url = img_to_data_url(
                img, IDENTITY_MAX_WIDTH_PX, IDENTITY_JPEG_QUALITY
            )
        except Exception as e:
            print(f"    identity strip embed failed: {e}")

    return {
        "extracted_name": extracted.get("name"),
        "extracted_id_raw": extracted.get("id_raw"),
        "extracted_id_normalised": extracted.get("id_normalised"),
        "name_confidence": extracted.get("name_confidence"),
        "id_confidence": extracted.get("id_confidence"),
        "match_status": match.get("status"),
        "match_reason": match.get("reason"),
        "strip_data_url": strip_data_url,
    }


def _pick_first(*sources, field):
    """Return the first non-None value of `field` across the supplied dicts."""
    for s in sources:
        if s is None:
            continue
        v = s.get(field)
        if v is not None:
            return v
    return None


def render_one(
    stem: str,
    answer_key: dict,
    env: Environment,
    outputs_dir: Path,
    version: str,
    taken_stems: set[str],
    student_view: bool = False,
    show_solutions: bool = False,
) -> Path:
    # Each of these is optional. Missing -> that step is "pending".
    boxes = load_json(BOXES_DIR / f"{stem}.json")
    labeled = load_json(LABELED_DIR / f"{stem}.json")
    answers = load_json(ANSWERS_DIR / f"{stem}.json")
    graded = load_json(GRADED_DIR / f"{stem}.json")
    identity_ctx = build_identity_context(IDENTITY_DIR / f"{stem}.json")

    has_identity = identity_ctx is not None
    has_boxes = boxes is not None
    has_labels = labeled is not None
    has_answers = answers is not None
    has_graded = graded is not None and has_answers

    pipeline_status = {
        "identity": "ready" if has_identity else "pending",
        "boxes":    "ready" if has_boxes    else "pending",
        "labels":   "ready" if has_labels   else "pending",
        "answers":  "ready" if has_answers  else "pending",
        "graded":   "ready" if has_graded   else "pending",
    }
    any_pending = any(v == "pending" for v in pipeline_status.values())

    questions_ctx = build_questions_context(
        graded, answers, answer_key, labeled, stem
    )

    # Surface paper-level anomalies emitted by detect_boxes (only the
    # structured dict format - legacy string anomalies are ignored).
    paper_alerts: list[dict] = []
    if has_boxes:
        for a in (boxes or {}).get("anomalies", []) or []:
            if isinstance(a, dict) and a.get("type") in (
                "zero_boxes_on_page",
                "incomplete_paper_box_count",
                "low_page_count",
                "extra_boxes_detected",
            ):
                paper_alerts.append(a)

    if has_graded:
        vc = graded.get("verdict_counts", {})
        summary = {
            "right": vc.get("right", 0),
            "wrong": vc.get("wrong", 0),
            "unknown": vc.get("unknown", 0),
            "needs_review": graded.get("needs_review", []),
            "status": "ready",
        }
    else:
        summary = {
            "right": None, "wrong": None, "unknown": None,
            "needs_review": [], "status": "pending",
        }

    # Look up paper-level fields from whichever upstream step has them.
    paper_ctx = {
        "source_filename": _pick_first(
            graded, answers, labeled, boxes, field="source_filename"
        ) or f"{stem}.pdf",
        "student_id": _pick_first(graded, answers, field="student_id"),
        "student_name": _pick_first(graded, answers, field="student_name"),
        "version": _pick_first(
            graded, answers, labeled, boxes, field="version"
        ),
        "score": graded.get("score") if has_graded else None,
        "max_score": graded.get("max_score") if has_graded else 30.0,
        "percent": graded.get("percent") if has_graded else None,
        "graded_status": "ready" if has_graded else "pending",
    }

    template = env.get_template("dashboard.html.j2")
    html = template.render(
        paper=paper_ctx,
        identity=identity_ctx,
        summary=summary,
        questions=questions_ctx,
        pipeline_status=pipeline_status,
        any_pending=any_pending,
        paper_alerts=paper_alerts,
        generated_at=time.strftime("%Y-%m-%d %H:%M"),
        student_view=student_view,
        show_solutions=show_solutions,
    )

    # Output filename: <student_id>_<First_Last>_<HH_MM_SS>.html when
    # identity matched; bare paper stem otherwise (see student_naming
    # for the rules). Old c00<id>.html files generated by the previous
    # naming scheme are left in place - we do not auto-delete them so
    # the operator can compare side-by-side before cleaning up.
    pdf_path = INPUTS_PAPERS_DIR / f"version_{version}" / f"{stem}.pdf"
    candidate = compose_stem(
        paper_stem=stem,
        student_id=paper_ctx["student_id"],
        student_name=paper_ctx["student_name"],
        pdf_path=pdf_path,
        include_timestamp=not student_view,
    )
    chosen = allocate_stem(candidate, taken_stems)
    out_path = outputs_dir / f"{chosen}.html"
    out_path.write_text(html, encoding="utf-8")
    return out_path


def find_paper_stems(
    version: str, filename: str | None
) -> list[str]:
    """Collect paper stems for the requested version from ANY state dir.
    A paper appears in the dashboard as soon as any upstream step has
    produced a JSON for it; steps that have not yet run are rendered
    as 'pending' in the dashboard."""
    stem_versions: dict[str, str] = {}
    for d in STATE_SCAN_DIRS:
        if not d.is_dir():
            continue
        for p in d.glob("*.json"):
            if p.stem in stem_versions:
                continue
            try:
                v = json.loads(p.read_text(encoding="utf-8")).get("version")
            except Exception:
                continue
            if v:
                stem_versions[p.stem] = v
    stems = sorted(s for s, v in stem_versions.items() if v == version)
    if filename:
        wanted = Path(filename).stem
        stems = [s for s in stems if s == wanted]
        if not stems:
            raise SystemExit(f"no state data for {filename}")
    return stems


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--version", choices=["A", "B"], required=True)
    ap.add_argument("--file", default=None)
    ap.add_argument(
        "--student-view", action="store_true",
        help=(
            "Render the student-facing variant: hides paper alerts, "
            "identity status / read-name / read-id / match-reason, "
            "per-question confidence / judge / override / needs-review "
            "pills, Pass 2 disagree notes, answer-key notes, "
            "extraction notes, and source-filename in the header."
        ),
    )
    ap.add_argument(
        "--output-dir", default=None,
        help=(
            "Override the output directory. Default is "
            "outputs/version_<X>/. Use this with --student-view to "
            "route student dashboards to a combined folder."
        ),
    )
    ap.add_argument(
        "--show-solutions", action="store_true",
        help=(
            "Render a 'Solution' panel for every wrong-verdict question, "
            "showing the worked solution from the answer key. Optional - "
            "default off so the output stays identical to the previous "
            "student-view rendering."
        ),
    )
    args = ap.parse_args()

    key_path = ANSWER_KEY_DIR / f"answer_key_version_{args.version}.json"
    if not key_path.exists():
        raise SystemExit(f"answer key not found: {key_path}")
    answer_key = json.loads(key_path.read_text(encoding="utf-8"))

    stems = find_paper_stems(args.version, args.file)
    if not stems:
        raise SystemExit("no papers found in state/ for this version")
    print(f"Found {len(stems)} papers for version {args.version}")

    if args.output_dir:
        outputs_dir = Path(args.output_dir)
    else:
        outputs_dir = OUTPUTS_DIR / f"version_{args.version}"
    outputs_dir.mkdir(parents=True, exist_ok=True)

    env = Environment(
        loader=FileSystemLoader(str(TEMPLATE_DIR)),
        autoescape=select_autoescape(["html"]),
    )

    # Collision tracker - threaded through render_one so two papers
    # producing the same <id>_<name>_<time> stem get _2, _3 suffixes.
    taken_stems: set[str] = set()

    for i, stem in enumerate(stems, start=1):
        print(f"[{i}/{len(stems)}] {stem}")
        out_path = render_one(
            stem, answer_key, env, outputs_dir,
            version=args.version, taken_stems=taken_stems,
            student_view=args.student_view,
            show_solutions=args.show_solutions,
        )
        size_kb = out_path.stat().st_size // 1024
        print(f"  -> {out_path}  ({size_kb} KB)")

    return 0


if __name__ == "__main__":
    sys.exit(main())
