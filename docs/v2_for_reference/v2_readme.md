# AutoGraderV2

Automated grading pipeline for a multi-version, hand-written, mostly-numerical
exam paper. The original deployment target was an avionics-fundamentals
exam (20 questions, 1.5 marks each, 30 marks total, two paper versions),
but the pipeline is designed to be adapted to any exam with a similar
shape — see `docs/ADAPTING.md`.

The pipeline takes scanned PDFs of student papers and produces:

- one self-contained HTML dashboard per student (full audit trail with
  cropped images, OCR'd answers, grading verdicts, and judge reasoning),
- an incremental `class_summary.csv` written one row at a time,
- a polished `class_results.xlsx` joined against the roster with all
  discrepancies flagged.

Status: fully built. Has been run end-to-end on a real class of 60+
papers across two paper versions. All scripts in `scripts/` are
production code; the helper scripts under "Manual surgery" below cover
the residual cases where the automatic flow can't decide.

---

## Contents

- [What the system does](#what-the-system-does)
- [Architecture in one picture](#architecture-in-one-picture)
- [Setup](#setup)
- [Inputs](#inputs)
- [Quickstart: grade a class](#quickstart-grade-a-class)
- [Pipeline stages in detail](#pipeline-stages-in-detail)
- [State directory: the audit trail](#state-directory-the-audit-trail)
- [Outputs](#outputs)
- [Manual surgery: when automation can't decide](#manual-surgery-when-automation-cant-decide)
- [Student-facing dashboards](#student-facing-dashboards)
- [Re-running and incremental behaviour](#re-running-and-incremental-behaviour)
- [Recovery flow for missing boxes](#recovery-flow-for-missing-boxes)
- [Privacy and data handling](#privacy-and-data-handling)
- [Adapting to a different exam](#adapting-to-a-different-exam)
- [Troubleshooting](#troubleshooting)
- [Conventions](#conventions)

---

## What the system does

1. **Reads each student's PDF.** Cover page is OCR'd for student name +
   ID, cross-checked against the roster spreadsheet.
2. **Finds the question boxes.** Each question on the printed paper is
   surrounded by a bordered rectangle; the pipeline finds those
   rectangles geometrically (no question numbers needed on the paper),
   then OCR's the printed prompt inside each one to label it Q1..Q20.
3. **Reads the student's handwritten answer in each box.** Vision-LLM
   pass with an answer-blind prompt; a second pass double-checks any
   low-confidence answers.
4. **Grades each answer deterministically** against an answer key
   parsed from the solutions docs. MCQ exact match. Numerical with 2 %
   tolerance and SI-prefix-aware unit equivalence (mA, kΩ, MHz, etc.).
5. **Optional Pass 3 LLM-as-judge** on items the deterministic grader
   marked wrong, to catch equivalences like "2/3 ≡ 0.667 ≡ 66.7 %".
6. **Renders a per-student HTML dashboard** with cropped images, OCR'd
   values, verdicts, and reasoning, plus a class CSV and final Excel.

Everything between the OCR pass and the dashboard is a small JSON file
on disk per paper — an editable audit trail. Manual edits at that
level are first-class and tracked. Re-running any stage is idempotent.

---

## Architecture in one picture

```
inputs/                        state/                          outputs/
  student_papers/                identity/  <stem>.json          version_A/  *.html  (per student)
    version_A/  *.pdf      ─►   boxes/     <stem>.json          version_B/  *.html
    version_B/  *.pdf      ─►   labeled/   <stem>.json          class_summary.csv
  solutions/                     answers/   <stem>.json          class_results.xlsx
    version_A.docx         ─►   graded/    <stem>.json
    version_B.docx               answer_key_version_A.json
  roster.xlsx              ─►   answer_key_version_B.json
                              (per-stage stage-out JSONs are the audit trail)
```

The pipeline runs in 8 stages. Each stage reads the previous stages'
JSONs, computes its own JSON, writes it to `state/<stage>/<stem>.json`.
Idempotency is per-stage: skip a stage for a paper if its output JSON
already exists (with `--skip-done`). Killed runs leave honest partial
state — the next run picks up where the last one stopped.

---

## Setup

Tested on Windows 10/11 with Python 3.10+ via the bundled CPython.
macOS/Linux should work; the only Windows-specific path is the Tesseract
binary install.

```bash
# 1. Clone and create a virtual environment
git clone <repo-url> AutoGraderV2
cd AutoGraderV2
python -m venv .venv
.venv\Scripts\activate              # Windows
# source .venv/bin/activate         # macOS/Linux

# 2. Python dependencies
pip install -r requirements.txt
```

### Tesseract OCR

The default box labeller uses Tesseract first (free, fast) and falls
back to Claude vision only when Tesseract confidence drops below 0.40.
Validated fallback rate on the test set is ~2 % of boxes.

Install the binary at the OS level:

```bash
# Windows (preferred)
winget install --id UB-Mannheim.TesseractOCR

# macOS
brew install tesseract

# Linux (Debian/Ubuntu)
sudo apt install tesseract-ocr
```

Default install path on Windows is `C:\Program Files\Tesseract-OCR\`.
Verify with `tesseract --version`. If `tesseract` is not on PATH, set
the `TESSERACT_CMD` environment variable to the absolute path of the
binary.

### API key

The pipeline uses the Anthropic Claude API (vision + text). Copy the
template and fill in your key:

```bash
cp .env.example .env
# edit .env and set ANTHROPIC_API_KEY=sk-ant-...
```

`.env` is gitignored. The pipeline loads it via `python-dotenv` so you
don't need to export the variable in every shell.

### Optional: pre-commit checks

None bundled. Code is plain Python with no formatter or linter gate.

---

## Inputs

All inputs are gitignored — only the scaffold, code, and templates are
version-controlled. You drop your own files into the slots below.

### `inputs/student_papers/version_<X>/*.pdf`

One PDF per student, scanned at any DPI the rendering can tolerate
(the pipeline always re-renders pages to 300 DPI from the PDF, so the
embedded DPI doesn't matter). Cover page + 6 question pages = 7 pages
total is the default; the box detector tolerates `page_count < 7` and
flags a `low_page_count` anomaly.

Filenames can be anything; the pipeline uses the filename stem as the
internal ID. Best practice: keep the scanner-default `Scan - ...pdf`
naming for traceability.

### `inputs/solutions/version_<X>.docx`

One Word doc per version of the paper. The solutions doc must be in
the format expected by `extract_answer_keys.py` — see
`docs/PIPELINE.md` for the schema and an example. Each Q section
contains the question stem (used by box labelling to identify which
box is which question) and the answer (single value, or
`accepted_values: [...]` for questions that have multiple acceptable
answers).

### `inputs/roster.xlsx`

Spreadsheet with these columns (header row optional):

| A         | B          | C            | D | E | F     |
|-----------|------------|--------------|---|---|-------|
| Last Name | First Name | Student ID   | – | – | Notes |

- **Student ID**: lowercase `c` followed by 8 digits, e.g. `c00000001`.
- **Notes** (col F): freeform text used by `build_results_xlsx.py` and
  manual review.

The exact column letters are fixed by `extract_identity.py` and
`build_results_xlsx.py`. Don't rearrange.

---

## Quickstart: grade a class

```bash
# After putting PDFs into inputs/student_papers/version_A/ etc.
python scripts/run_pipeline.py --version A
python scripts/run_pipeline.py --version B

# Final consolidated Excel + discrepancy report
python scripts/build_results_xlsx.py
```

That's it for the happy path. The orchestrator:

- discovers every PDF in `inputs/student_papers/version_<X>/`,
- runs each pipeline stage in order,
- skips any stage whose output JSON already exists for a given paper
  (`--skip-done` behaviour is on by default),
- writes the class CSV incrementally as each paper completes,
- writes per-paper HTML dashboards into `outputs/version_<X>/`.

For a dry run that reports what would happen without spending any
API budget:

```bash
python scripts/run_pipeline.py --version A --dry-run
```

To re-process every paper from scratch (will re-spend the API budget):

```bash
python scripts/run_pipeline.py --version A --force
```

To process a single paper end-to-end, every individual stage script
accepts `--file <filename.pdf>`:

```bash
python scripts/extract_identity.py --version A --file <stem>.pdf
python scripts/detect_boxes.py     --version A --file <stem>.pdf
# ... etc
```

---

## Pipeline stages in detail

The orchestrator runs these eight stages in order. Costs are
conservative averages from validated runs.

| # | Stage              | Script                     | Cost / paper | Idempotent? |
|---|--------------------|----------------------------|--------------|-------------|
| 1 | Identity           | `extract_identity.py`      | ~$0.03       | yes         |
| 2 | Box detection      | `detect_boxes.py`          | $0           | yes         |
| 3 | Recovery           | `recover_boxes.py`         | $0           | yes         |
| 4 | Box labelling      | `label_boxes_ocr.py`       | ~$0.02       | yes         |
| 5 | Extraction Pass 1  | `extract_answers.py`       | ~$0.80       | yes         |
| 6 | Extraction Pass 2  | `extract_pass2.py`         | ~$0.12       | yes (per-Q) |
| 7 | Grading            | `grade.py`                 | $0           | always re-runs |
| 8 | Dashboard          | `dashboard.py`             | $0           | always re-runs |

**Stage 1 – Identity** (`extract_identity.py`)

Crops the cover page, vision-OCR's the handwritten name + ID, and
fuzzy-matches against `roster.xlsx`. Three outcomes:

- `match` (ID and name both consistent with one roster entry),
- `partial` (matched via ID-only, name-only, or "id-disagrees-with-name"),
- `no_match` (neither resolved confidently).

Writes `state/identity/<stem>.json`. Partial / no-match papers are
listed in the discrepancy report and can be patched with
`assign_identity.py`.

**Stage 2 – Box detection** (`detect_boxes.py`)

OpenCV-only contour detection on each non-cover page. Finds the
bordered question boxes. Writes per-paper bbox list and per-page
overlay PNGs (for human eyeballing) to `state/boxes/_overlay/`.

Raises anomalies on:

- `zero_boxes_on_page` — a page rendered but no boxes found,
- `incomplete_paper_box_count` — fewer boxes than expected total,
- `extra_boxes_detected` — more boxes than expected,
- `low_page_count` — PDF has fewer pages than the expected 7.

**Stage 3 – Recovery** (`recover_boxes.py`)

Only acts on pages flagged `zero_boxes_on_page`. Detects the dark
"scanner border band" along each edge, masks it white, re-runs box
detection with a `RETR_LIST` contour mode (catches boxes nested
inside a faint page-spanning wrapper). If new boxes are found,
invalidates this paper's downstream JSONs (`labeled`, `answers`,
`graded`) so the next pipeline run re-processes them.

`--retry-undercount`: also re-probe pages on any paper carrying an
`incomplete_paper_box_count` anomaly (boxes were detected but not
enough). New boxes are merged in via IoU-dedupe against existing ones.

**Stage 4 – Box labelling** (`label_boxes_ocr.py`)

Tesseract OCR on the printed question-prompt region of each box, then
fuzzy match against the answer key's question stems to decide which
box is Q1, Q2, ..., Q20. Falls back to Claude vision per-box when
Tesseract score < 0.40. Writes `state/labeled/<stem>.json`.

A vision-only labeller is preserved at `label_boxes_vision.py` (~$0.80
per paper). `compare_labels.py` runs both and reports disagreements.

**Stage 5 – Extraction Pass 1** (`extract_answers.py`)

For each labelled box, send the cropped image to Claude vision with an
answer-blind prompt. The model reports `value`, `confidence`
(high/medium/low), `kind` (mcq/numerical/multi_value/blank), and
notes about anything weird (multiple marks, crossings, ambiguity).

Writes `state/answers/<stem>.json`.

**Stage 6 – Extraction Pass 2** (`extract_pass2.py`)

Same model, different prompt framing, only runs on entries where
Pass 1 confidence was `medium` or `low`. Pass 2's verdict is stored
in a sibling `pass2` field so Pass 1 stays auditable. The grader
prefers Pass 2 when present.

**Stage 7 – Grading** (`grade.py`)

Deterministic. Walks each paper's answers, compares against the
answer key for that version, writes a verdict per question:

- `right` / `wrong` / `needs_review` (e.g. blank, or both passes
  disagreed),
- with `verdict_source` (`deterministic` / `manual_override`) and
  `reason` (a short human-readable explanation),
- with `marks` and `max_marks`.

Writes `state/graded/<stem>.json` and upserts a row into
`outputs/class_summary.csv` (incremental — one row per paper, even
on a `--file` run).

MCQ: case-insensitive letter exact match. Numerical: 2 % relative
tolerance, SI prefix and unit-alias equivalence. Each question is
worth `MARKS_PER_Q` (default 1.5).

**Stage 8 – Dashboard** (`dashboard.py`)

Renders a Jinja2 template into a self-contained HTML file per student
in `outputs/version_<X>/`. Filename is
`<student_id>_<First_Last>_<HH_MM_SS>.html`, e.g.
`c00000001_Sample_Student_12_34_56.html`. Each dashboard contains:

- the identity panel (matched name + ID, cropped cover image,
  match status),
- summary card (score, percent, R/W/needs-review counts),
- one card per question with the cropped box image, OCR'd answer,
  expected answer, verdict pill, and reasoning,
- the alert card listing any unresolved anomalies for the paper.

Papers whose identity didn't resolve fall back to a stem-named
filename so they're visible to a human.

---

## State directory: the audit trail

```
state/
  answer_key_version_A.json     parsed solutions doc
  answer_key_version_B.json
  identity/    <stem>.json      stage 1 output
  boxes/       <stem>.json      stage 2 + 3 output (+_pages/, _overlay/ debug imgs)
  labeled/     <stem>.json      stage 4 output
  answers/     <stem>.json      stage 5 + 6 output
  graded/      <stem>.json      stage 7 output
```

Everything under `state/` is gitignored. These files are the editable
audit trail — `edit_grading.py` and `edit_boxes.py` write directly to
them and re-render downstream artefacts.

JSON shape and field semantics are documented in `docs/PIPELINE.md`.

---

## Outputs

```
outputs/
  version_A/      *.html        per-student INSTRUCTOR dashboards (full audit trail)
  version_B/      *.html
  student_view/   *.html        per-student STUDENT-FACING dashboards (sanitised)
  class_summary.csv             incremental, one row per graded paper
  class_results.xlsx            built by build_results_xlsx.py (joined with roster)
```

Instructor and student dashboards are two variants of the same data
rendered from the same Jinja2 template. The instructor variant keeps
the full audit trail (anomalies, OCR confidence pills, judge / override
badges, Pass 2 disagreements, answer-key notes, extraction notes).
The student variant strips all of that, keeps just what a student
needs to read their result, and is documented under
"Student-facing dashboards" below.

`class_summary.csv` columns:
`source_filename`, `student_id`, `student_name`, `version`, `score`,
`max_score`, `percent`, `right`, `wrong`, `needs_review_count`,
`wrong_questions`, `recovery_method`.

`class_results.xlsx` is built by `build_results_xlsx.py` and contains:

- **Results** sheet: one row per roster student (sorted by last name),
  joined to `class_summary.csv`. Colour-coded for absent students,
  partial roster matches, low scores. Includes a trailing row for any
  paper whose identity couldn't be resolved.
- **Discrepancies** sheet: every cross-check failure laid out for
  human review (absentees, duplicates, blank IDs, partial matches).

Run it any time after grading:

```bash
python scripts/build_results_xlsx.py
```

---

## Manual surgery: when automation can't decide

Five small helper scripts let you patch the audit trail without
re-running the pipeline from scratch. Each script preserves the
original auto-extracted data in a sibling field so the audit trail
stays honest.

### `assign_identity.py` — fix a wrong roster match

Use when `extract_identity.py` resolved to the wrong student (or
`no_match`).

```bash
python scripts/assign_identity.py --version A \
    --paper "Scan - 2026-05-16 12_34_56" \
    --id c00000001 --name "Sample Student" \
    --delete-old-html
```

Patches `state/identity/<stem>.json`, `state/answers/<stem>.json`,
`state/graded/<stem>.json`, re-renders the dashboard with the proper
filename, and optionally deletes the old stem-fallback HTML. Original
auto-resolution stays under `roster_match_original`.

### `edit_boxes.py` — add, resize, or delete a box

Use when box detection failed to find a question (handwriting broke
the border) or grabbed something bogus (scanner edge strip).

```bash
# Inspect current boxes (no changes)
python scripts/edit_boxes.py --paper "<stem>" --list

# Add a manual box on page 5 (PAGE, X, Y, W, H in pixels)
python scripts/edit_boxes.py --paper "<stem>" --add "5,70,720,2000,900"

# Resize an existing box (INDEX, X, Y, W, H)
python scripts/edit_boxes.py --paper "<stem>" --resize "18,126,1612,1925,398"

# Drop a bogus detection
python scripts/edit_boxes.py --paper "<stem>" --delete 3
```

Operations are repeatable in one invocation. Deletes apply in
reverse-index order so the indexes you pass stay stable. Downstream
state is invalidated automatically.

### `edit_grading.py` — fix marks / verdicts / displayed values

Use for small content corrections that don't justify re-running OCR
(e.g. the OCR misread a numerical value, but the student's answer is
visibly correct on the dashboard image).

```bash
# Flip Q3 to right, give Q5 partial credit (1 mark)
python scripts/edit_grading.py --version A --paper "<stem>" \
    --set-verdict "Q3,right" \
    --set-verdict "Q5,right" --set-mark "Q5,1"

# Display-only fix to the OCR'd identity block
python scripts/edit_grading.py --version A --paper "<stem>" \
    --set-read-id c00000001
```

Operations:

- `--set-mark Qx,N` — override mark value (auto-derives verdict if it
  crosses zero).
- `--set-verdict Qx,right|wrong|review[,STUDENT_VALUE]` — flip the
  verdict; optionally fix the student value the OCR misread.
- `--set-answer Qx,VALUE` — display-only override of the student's
  answer (no grading change).
- `--set-read-name "..."` / `--set-read-id ...` — update the OCR'd
  identity block.

Every edit stamps `verdict_source = "manual_override"` so the audit
trail is preserved. Dashboard re-render and CSV upsert are automatic.

### `build_results_xlsx.py` — final consolidated Excel

Documented above. Run after any change to the class CSV.

---

## Student-facing dashboards

The instructor dashboards in `outputs/version_<X>/` contain the full
audit trail — anomalies, OCR confidence pills, judge / override
badges, Pass 2 disagreements, the source-scan filename, the OCR'd
identity strip's match status, and any answer-key or extraction
notes. None of that is useful to a student, and most of it shouldn't
be shown to a student.

`scripts/build_student_dashboards.py` renders a parallel
**student-facing variant** of every dashboard into a single combined
folder (`outputs/student_view/`, no version split). It wraps
`dashboard.py --student-view` per paper and routes the output.

```bash
# Render every graded paper, no solution panels
python scripts/build_student_dashboards.py

# Same, with a worked-solution panel under every wrong-verdict question
python scripts/build_student_dashboards.py --with-solutions

# Subset
python scripts/build_student_dashboards.py --with-solutions \
    --paper "Scan - 2026-05-16 12_34_56" \
    --paper "Scan - 2026-05-16 12_35_00"

# Version-filtered
python scripts/build_student_dashboards.py --version A --with-solutions

# Dry-run (list, don't write)
python scripts/build_student_dashboards.py --dry-run

# Custom destination
python scripts/build_student_dashboards.py \
    --output-dir outputs/student_view_alt
```

**What's stripped in student view:**

- Paper alerts card ("Paper needs attention" yellow box)
- Identity status / Read-name / Read-ID rows + match-reason
- Per-question student-confidence pill (high / medium / low)
- judge and override pills on the verdict
- needs-review verdict pill
- wording-issue pill
- Pass 2 disagreed notes block
- Answer-key notes block
- Extraction notes block
- Source-filename in the header subtitle
- Summary card's "unknown" count and "needs review" pill
- Pipeline-status strip
- `HH_MM_SS` timestamp suffix on the output filename

**What's kept:**

- Matched student name + ID, version, score, percent, R / W counts
- The cropped cover-page identity strip image (visual evidence)
- Each question's cropped box image
- The student's extracted answer (`Student value`)
- The correct answer (`Correct value`) + any `Also accepted` values
- Marks awarded for the question
- The grader's reason (e.g. "Numerical 5.59 V not within 2.0 % of any
  accepted [9.3] V") — genuinely useful for the student to see *why*
  a verdict was given
- Right / wrong verdict pills (and only those)

**Worked solution panel (optional):**

With `--with-solutions`, every wrong-verdict question gets an extra
green "Solution" panel underneath, showing the worked solution from
`state/answer_key_version_<X>.json`. Pulled from the `worked_solution`
field that `extract_answer_keys.py` writes by parsing the "Working"
section of each Q in the solutions doc.

**Reversibility.** The solution panel is gated by the
`show_solutions` Jinja flag, default off. Re-running
`build_student_dashboards.py` without `--with-solutions` overwrites
every file with the previous panel-less version. No template revert
or commit revert needed.

**Filename pattern.** Student-view filenames omit the `HH_MM_SS`
timestamp:

| | Instructor | Student |
|---|---|---|
| Format | `<id>_<First_Last>_<HH_MM_SS>.html` | `<id>_<First_Last>.html` |
| Example | `c00000001_Sample_Student_12_34_56.html` | `c00000001_Sample_Student.html` |

The timestamp is kept in instructor view as a tie-breaker for
re-scans of the same student; students don't need to see it.
`compose_stem()` in `scripts/student_naming.py` controls this via an
`include_timestamp` parameter (default True for backward
compatibility).

---

## Re-running and incremental behaviour

The orchestrator's contract:

- **First run**: every stage runs for every paper.
- **Subsequent runs**: each stage's `is_done_for(stem)` check decides
  whether to re-run. Stages 1, 2, 4, 5, 6 skip if their per-paper
  output JSON exists. Stage 3 (recovery) skips if there's no
  unresolved zero-box anomaly. Stages 7 (grading) and 8 (dashboard)
  always re-run — they're free and reflect any manual edits.
- **`--force`**: ignores `--skip-done`, re-runs every stage from
  scratch (re-spends API budget).
- **Killed mid-run**: incremental CSV writes mean any papers that
  completed before the kill leave honest partial state. The next run
  picks up where the previous left off.

Downstream invalidation happens automatically when an upstream JSON is
edited via the helper scripts: `edit_boxes.py` and `edit_grading.py`
delete the JSONs of stages they invalidate so the next pipeline run
re-runs them. `recover_boxes.py` does the same when it finds new boxes.

---

## Recovery flow for missing boxes

When a paper comes out the other end with fewer than the expected
number of question boxes, follow this ladder:

1. **Look at the anomaly.** Open `state/boxes/<stem>.json` and check
   the `anomalies` field, or open the colour-coded overlay PNGs
   under `state/boxes/_overlay/<stem>_p*.png`.
2. **Run `recover_boxes.py`** on the paper if it's not already been
   tried. With `--retry-undercount` to also probe under-count pages
   (pages that detected 1-2 boxes when 3 were expected).
   ```bash
   python scripts/recover_boxes.py --version A \
       --paper "<stem>" --retry-undercount
   ```
3. **If recovery still doesn't find a box**, fall back to
   `edit_boxes.py --add` with a manually-estimated bbox. Crop the
   page PNG (`state/boxes/_pages/<stem>_pN.png`) at your candidate
   bbox first to verify it covers the right content.
4. **Re-run downstream stages** for the paper:
   ```bash
   python scripts/label_boxes_ocr.py --version A --file "<stem>.pdf"
   python scripts/extract_answers.py --version A --file "<stem>.pdf"
   python scripts/grade.py           --version A --file "<stem>.pdf"
   python scripts/dashboard.py       --version A --file "<stem>.pdf"
   ```
5. **Final consolidated check**:
   ```bash
   python scripts/build_results_xlsx.py
   ```

---

## Privacy and data handling

The repository is structured so that **no real student data is ever
committed to git**:

- `inputs/student_papers/`, `inputs/solutions/`, `inputs/roster.xlsx`
  are gitignored.
- `state/` (every per-paper JSON) is gitignored.
- `outputs/` (HTML dashboards, CSV, Excel) is gitignored.
- `.env` (API key) is gitignored.

Only code, templates, scaffold `.gitkeep`s, and this documentation are
version-controlled.

When sharing code snippets, error messages, or examples from this
repository, use placeholder student IDs (`c00000001` and up) and
placeholder names ("Sample Student"). Real cohort data must not appear
in commit messages, GitHub issues, or external documents.

The `state/` directory is a snapshot of identifiable cohort data on
disk. Treat it like a database backup: restrict filesystem access,
don't sync it to public cloud storage, and delete it once the cohort's
results are finalised.

---

## Adapting to a different exam

The pipeline is structured to be ported. See `docs/ADAPTING.md` for a
checklist. The main knobs:

- **Number of questions**: `EXPECTED_QUESTIONS` and `N_QUESTIONS`
  constants in `detect_boxes.py` and `grade.py`.
- **Marks per question / total marks**: `MARKS_PER_Q` constant in
  `grade.py`. If marks vary per question, switch to the `max_marks`
  field already supported per-question in the graded JSON.
- **Number of pages per paper**: implicit; the box detector tolerates
  variable page counts but raises `low_page_count` if `< 7`. Change
  the threshold in `detect_boxes.py` if your paper layout differs.
- **Two versions**: the pipeline assumes versions A and B. Either is
  optional. To run a single-version exam, leave the other version's
  folder empty.
- **Solutions doc format**: `extract_answer_keys.py` parses a
  specific Word doc layout. Adjust the parser there if your solutions
  doc looks different.
- **Cover page layout**: `extract_identity.py` crops a fixed region of
  page 1 to read the name + ID. Adjust the crop bbox there if your
  cover page is laid out differently.
- **Numerical tolerance**: 2 % by default in `grade.py`. Adjust
  `ABS_TOLERANCE_PCT` if your exam needs different tolerances.

---

## Troubleshooting

**`ANTHROPIC_API_KEY not set`** — copy `.env.example` to `.env` and
fill in your key. Pipeline scripts load `.env` automatically.

**`tesseract is not installed or it's not in your PATH`** — install
the binary (see Setup), or set `TESSERACT_CMD` to the absolute path.

**`zero_boxes_on_page` anomaly that recovery couldn't fix** — see the
"Recovery flow for missing boxes" ladder above.

**Paper graded against wrong answer key (version mismatch)** — make
sure the PDF is in `version_A/` if it's version A. The pipeline does
not cross-check the on-paper version signature; that's the operator's
responsibility.

**Dashboard shows a question with no image** — either the box wasn't
detected (run `edit_boxes.py --list` to confirm) or the cropped image
is genuinely empty (the student's answer was blank or the box was
mis-cropped). Use `edit_boxes.py --resize` to adjust the bbox.

**`UnicodeEncodeError: 'charmap' codec` on Windows** — wrap script
output through `PYTHONIOENCODING=utf-8` or `chcp 65001` in your
shell. Most pipeline scripts auto-reconfigure stdout, but standalone
diagnostic snippets sometimes don't.

**API call failed mid-run** — the orchestrator exits non-zero. Re-run
the same command; stages that finished are skipped via `--skip-done`
and only the failed paper's failed stage onwards is retried.

**Manual edit didn't show up in the dashboard** — the manual edit
scripts auto-invalidate downstream state, but if you hand-edited a
JSON file directly, delete the relevant downstream JSONs yourself
and re-run grading + dashboard.

---

## Conventions

- **ASCII only.** No unicode emoji or symbol characters in code,
  output, commit messages, or dashboards. Some console output is
  forced via `sys.stdout.reconfigure(encoding="utf-8")` because of
  legitimate unicode in OCR'd text (e.g. `Ω`, `μ`).
- **Per-stage JSONs are the audit trail.** Manual edits are
  first-class. Each helper script preserves the original auto-output
  in a sibling field (`roster_match_original`, etc.).
- **Commit after each working module.** Helper scripts and pipeline
  changes are committed independently so the history stays bisectable.
- **No real student data in commits.** Use placeholder IDs (`c00000001`)
  and names ("Sample Student") in tests, examples, and documentation.

---

## Further reading

- `docs/PIPELINE.md` — schemas, prompts, internal data flow.
- `docs/ADAPTING.md` — porting checklist for a different exam.
- `AVF2_v2_handoff.md` — the original design doc (kept for historical
  context; this README supersedes it for operations).
