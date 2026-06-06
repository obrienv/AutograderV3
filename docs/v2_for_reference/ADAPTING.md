# Adapting to a different exam

The pipeline was built for a 20-question, 30-mark, two-version
hand-written exam. Most of those assumptions are encoded as constants
that can be tuned. Some are baked into prompts and templates that
need light editing.

This document is a checklist for porting. Work through it in order;
each step is independent of the rest.

---

## 1. Number of questions

Change in two places:

- `scripts/detect_boxes.py`: `EXPECTED_QUESTIONS`
- `scripts/grade.py`: `N_QUESTIONS`

Box detection anomalies (`incomplete_paper_box_count`,
`extra_boxes_detected`) compare detected box count against
`EXPECTED_QUESTIONS`. Grading uses `N_QUESTIONS` to compute max
score and iterate through question keys.

---

## 2. Marks per question / total marks

- `scripts/grade.py`: `MARKS_PER_Q` (default 1.5)

If marks vary per question (e.g. Q1-Q10 worth 1, Q11-Q20 worth 2),
remove `MARKS_PER_Q` as a global and add per-question `max_marks` to
the answer key JSON. The grader already reads `max_marks` per
question when present — adapting it to read from the answer key is
small.

---

## 3. Page count expectations

- `scripts/detect_boxes.py`: the threshold for `low_page_count`
  anomaly is hardcoded to `7` (cover + 6 question pages).

Change the literal `if page_count < 7` in `process_paper` to your
expected count.

---

## 4. Paper versions

The pipeline assumes versions A and B. To support a single-version
exam, leave one version's folder empty — every script's `--version`
arg expects either `A` or `B`. To support a single version cleanly,
update `argparse` choices in every script and remove the version
dimension from `inputs/solutions/`.

To support more than two versions (C, D, ...), broaden every
`choices=["A", "B"]` to a wider list, ensure roster matching is
version-agnostic (it already is — roster is shared across versions),
and produce one answer key JSON per version.

---

## 5. Solutions doc format

`scripts/extract_answer_keys.py` parses `.docx` files with a specific
layout. For each question, expects (in order):

  1. A `Heading 2` paragraph of the form `Q<n>   <Topic name>`
  2. A question-recap paragraph
  3. An `Answer: ...` paragraph (gold left bar in the source doc)
  4. A literal `Working` paragraph (acts as the section header)
  5. One or more body paragraphs of the worked solution
  6. Optional `Note: ...` paragraphs (rust left bar)
  7. Optional `Watch for: ...` paragraphs (grey left bar)

The parser captures:

- the topic from the Heading 2,
- the answer value / accepted_values / unit from the Answer line,
- the `answer_explanation` prose after "Answer:" (used by the
  optional Solution panel header in dashboard.py),
- the `worked_solution` paragraphs between `Working` and the next
  Note/Watch-for block (used by the Solution panel body).

If your solutions doc looks different:

- Read the existing parser to see what shape it expects.
- Either reformat your doc to match, or rewrite the parser to handle
  yours. Keep the output JSON shape stable (see `docs/PIPELINE.md`
  Stage 0) — the rest of the pipeline reads from that, not from the
  doc directly.
- If you skip `worked_solution` and `answer_explanation`, the optional
  `--show-solutions` student-view variant will have nothing to
  render (it gates on those fields being non-empty); everything else
  still works.

Output schema (`state/answer_key_version_<X>.json`) is documented in
`docs/PIPELINE.md` Stage 0. As long as you produce a JSON in that
shape, the downstream pipeline doesn't care how you got there.

---

## 6. Roster format

`scripts/extract_identity.py` and `scripts/build_results_xlsx.py`
both read `inputs/roster.xlsx` and expect:

- Column A: last name
- Column B: first name
- Column C: student ID (`c` + 8 digits, lowercase)
- Column F: optional notes (used by `build_results_xlsx`)

To change the column layout, update the column indices in both
scripts. The student ID format is also assumed in several places —
search for the `ID_RE` regex in `assign_identity.py` and
`extract_identity.py` and update for your institution's format.

---

## 7. Cover page layout

`scripts/extract_identity.py` crops a fixed region of page 1 to read
the handwritten name + ID. The crop coordinates are in the script.

If your cover page has the name + ID in different positions, or if
identification uses different fields (e.g. surname + first initial,
or a barcode), update the crop logic and the prompt that vision-OCR
sees.

---

## 8. Question box layout on the paper

The box detector assumes:

- Each question is in a bordered rectangle.
- Boxes are full-width (≥ 80 % of page width by default —
  `MIN_BOX_WIDTH_FRAC`).
- Boxes have inset from the top and bottom of the page (≥ 15 px,
  controlled by `EDGE_TOUCH_PX`).
- The first page is a cover page; question boxes start on page 2.

If your paper has multi-column layout, narrower question boxes, or
no boxes at all, the detection approach needs more work. The
geometric detector is in `detect_boxes.py:detect_boxes_on_page`; a
machine-learning detector would slot in there.

---

## 9. Numerical tolerance and unit equivalence

`scripts/grade.py`:

- `ABS_TOLERANCE_PCT` (default 2.0): default percent tolerance for
  numerical comparison. Per-question override via the answer key's
  `tolerance_pct` field.
- `SI_PREFIX` dict: SI prefix multipliers. Add custom prefixes if
  your discipline uses them.
- `UNIT_ALIASES` dict: canonical unit forms. Add aliases for any
  units that appear in your answer key.

Multi-value comparison logic (for questions with multiple labelled
parts, e.g. "V_A = X, V_B = Y") is in the same file.

---

## 10. Extraction prompt

`scripts/extract_answers.py` contains the vision prompt for Pass 1.
It's heavily tuned for the original exam's style (numerical answers
with calculations, MCQ with single-letter choices, multi-value
answers labelled with subscripts).

Re-tuning points:

- The instruction list at the top of the prompt (enumerate every
  visible mark, identify the committed final answer, etc.).
- The expected output JSON shape (matches the schema in
  `docs/PIPELINE.md` Stage 5).
- Few-shot examples if you add any.

Test on a few sample papers before running the full class — a
miscalibrated prompt is expensive to discover at scale.

---

## 11. Dashboard template

`scripts/templates/dashboard.html.j2`. Pure Jinja2. Style + structure
is decoupled from the data, so most changes are visual. To add new
content panels (e.g. show the Pass 2 disagreement explicitly), add
the Jinja markup and ensure `dashboard.py` passes the relevant data
into the template context.

The dashboard is self-contained — all images are base64-embedded so
the HTML can be opened standalone or emailed. If you need lighter
weight HTML with external images, change the embed logic in
`dashboard.py`.

---

## 12. Cost expectations

The cost-per-paper estimates in `scripts/run_pipeline.py:COST_PER_PAPER`
reflect the original exam's vision-pass shape (20 boxes per paper).
If your exam has more questions or larger box images, expect costs
to scale roughly linearly. Update the estimates so the orchestrator's
dry-run cost projection stays accurate.

---

## 13. What you don't need to touch

- The orchestrator (`run_pipeline.py`) is stage-shape-agnostic.
- The recovery flow (`recover_boxes.py`) works on any geometry as
  long as box detection's anomaly schema is preserved.
- The manual surgery helpers (`assign_identity.py`, `edit_boxes.py`,
  `edit_grading.py`) operate on the state JSONs directly and don't
  care about exam-specific constants.
- The class CSV + final Excel build (`grade.py` + `build_results_xlsx.py`)
  is generic across exams.
- The student-view dashboard variant + worked-solution panel
  (`dashboard.py --student-view --show-solutions`,
  `build_student_dashboards.py`) is template-driven and version-
  agnostic. Provided your answer key JSON populates `worked_solution`
  per question, the Solution panel renders against your content
  unchanged.

---

## Smoke-test workflow for a new exam

After porting:

1. Drop one or two sample papers into `inputs/student_papers/version_A/`.
2. `python scripts/extract_answer_keys.py --version A`
3. `python scripts/run_pipeline.py --version A --dry-run` — verify the
   stage plan looks sane.
4. `python scripts/run_pipeline.py --version A` on a single paper
   (you can put just one PDF in the folder, then add more later).
5. Open the rendered HTML dashboard. Check:
   - Identity panel matches the paper.
   - All boxes are detected (no missing-box anomalies).
   - Each box image shows the right question.
   - Extracted answers look like what's actually written.
   - Verdicts make sense.
6. If something looks off, iterate on the relevant stage (most often
   the extraction prompt or the box detection thresholds), then
   `--force` re-run that paper.
7. Once one paper looks clean, add the rest and run the full class.
