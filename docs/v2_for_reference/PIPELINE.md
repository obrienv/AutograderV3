# Pipeline reference

Schemas, prompts, and internal data flow for each of the eight
pipeline stages. Read this alongside the `README.md` quickstart.

All examples use placeholder IDs (`c00000001`) and names. Real cohort
data must not appear anywhere in this repository.

---

## Contents

- [Stage 0 — answer key extraction](#stage-0--answer-key-extraction)
- [Stage 1 — identity extraction](#stage-1--identity-extraction)
- [Stage 2 — box detection](#stage-2--box-detection)
- [Stage 3 — recovery](#stage-3--recovery)
- [Stage 4 — box labelling](#stage-4--box-labelling)
- [Stage 5 — extraction Pass 1](#stage-5--extraction-pass-1)
- [Stage 6 — extraction Pass 2](#stage-6--extraction-pass-2)
- [Stage 7 — grading](#stage-7--grading)
- [Stage 8 — dashboard](#stage-8--dashboard)
- [Override toggle pattern](#override-toggle-pattern)
- [Anomaly schema](#anomaly-schema)

---

## Stage 0 — answer key extraction

Script: `scripts/extract_answer_keys.py`. Runs once per version,
ahead of the per-paper pipeline. Not orchestrated by
`run_pipeline.py` (you run it manually after dropping the solutions
docs in place).

**Reads:** `inputs/solutions/version_<X>.docx`
**Writes:** `state/answer_key_version_<X>.json`

Output schema:

```json
{
  "version": "A",
  "source_filename": "<solutions doc filename>",
  "question_count": 20,
  "tolerance_pct_default": 2.0,
  "questions": {
    "Q1": {
      "topic": "<one-line topic, e.g. 'Varactor diode'>",
      "question_text": "<printed question stem>",
      "type": "mcq" | "numerical" | "multi_numerical",
      "primary_value": "C" | 12.5 | "<raw multi-part string>",
      "accepted_values": ["C"] | [12.5, 12.55] | null,
      "unit": "V" | "mA" | null,
      "tolerance_pct": 2.0 | null,
      "notes_for_grader": "<freeform>",
      "wording_issue": false | true,
      "answer_explanation": "<the prose after 'Answer:'>",
      "worked_solution": ["<para 1>", "<para 2>", ...],
      "parts": {...}    // only for multi_numerical
    },
    "Q2": { ... },
    ...
  }
}
```

Field semantics:

- `accepted_values` is a list from day one (multiple acceptable
  answers per question are routine — V_CE_sat ambiguity, wording
  bugs, etc.). The grader uses `accepted_values`; `primary_value` is
  for dashboard display.
- `answer_explanation` is the full prose from the solutions doc's
  `Answer:` line (e.g. `"B — A diode that can vary its
  capacitance."` for an MCQ, or `"V(R1) ≈ 9.3 V"` for a numerical).
  Used by the dashboard's optional Solution panel header.
- `worked_solution` is a list of paragraphs taken verbatim from the
  `Working` section of each Q in the solutions doc, between the
  `Working` heading and any `Note:` / `Watch for:` block. Used by
  the dashboard's optional Solution panel body. Empty list when a
  question has no Working block.

---

## Stage 1 — identity extraction

Script: `scripts/extract_identity.py`.

**Reads:** PDF page 1 + `inputs/roster.xlsx`
**Writes:** `state/identity/<stem>.json`

```json
{
  "source_filename": "<filename>.pdf",
  "version": "A",
  "extracted": {
    "name": "<as OCR'd from cover>",
    "id": "<as OCR'd from cover, normalised to lowercase>",
    "name_crop_path": "state/identity/_crops/<stem>_name.png",
    "id_crop_path":   "state/identity/_crops/<stem>_id.png"
  },
  "roster_match": {
    "status": "match" | "partial" | "no_match",
    "matched_id": "c00000001",
    "matched_name": "Sample Student",
    "via": "id" | "name" | "id-disagrees-with-name" | "manual_override",
    "name_overlap_score": 0.85,
    "reason": "<short human-readable explanation>"
  }
}
```

Matching strategy: token-overlap on the name, ignoring case, hyphens,
apostrophes, and periods. ID lookup is exact match after
normalisation (`c` + 8 digits, lowercase). When ID and name agree on
the same roster entry, status is `match`. When only one resolves,
status is `partial` with `via` recording which path matched. When
neither resolves, status is `no_match`.

`assign_identity.py` overrides this — it preserves the original auto
output under a sibling `roster_match_original` key.

---

## Stage 2 — box detection

Script: `scripts/detect_boxes.py`. Pure OpenCV, no API calls.

**Reads:** PDF (renders each non-cover page to a PNG at 300 DPI)
**Writes:**
- `state/boxes/<stem>.json` — bbox list
- `state/boxes/_pages/<stem>_p<N>.png` — raw page renders (reused
  downstream by extract_answers for crop generation)
- `state/boxes/_overlay/<stem>_p<N>.png` — red rectangles drawn on
  top of each detected box for human eyeballing

```json
{
  "source_pdf": "<full path>",
  "source_filename": "<filename>.pdf",
  "version": "A",
  "render_dpi": 300,
  "page_count": 7,
  "expected_questions": 20,
  "box_count": 20,
  "boxes": [
    {
      "page": 2,
      "page_image": "state/boxes/_pages/<stem>_p2.png",
      "bbox_px": [x, y, w, h],
      "page_size_px": [W, H]
    },
    ...
  ],
  "anomalies": [...],
  "recovery_method": "edge_clean" | null
}
```

Detection thresholds (in `detect_boxes.py`):

| Constant | Default | Meaning |
|---|---|---|
| `MIN_BOX_WIDTH_FRAC` | 0.80 | Box width must be ≥ 80 % of page width |
| `MIN_BOX_HEIGHT_FRAC` | 0.04 | Box height must be ≥ 4 % of page height |
| `MAX_BOX_HEIGHT_FRAC` | 0.85 | Box height must be ≤ 85 % of page height |
| `DEDUPE_IOU_THRESHOLD` | 0.85 | Near-duplicates (outer + inner of thick border) collapse if IoU ≥ this |
| `EDGE_TOUCH_PX` | 15 | A box touching both left + right page edges OR top/bottom edge within this many pixels is a scanner artefact and is dropped |
| `RENDER_DPI` | 300 | Page rendering DPI |
| `EXPECTED_QUESTIONS` | 20 | Used for the count anomaly |

Three filter stages post-contour-detection: dedupe, drop wrapper
rectangles that contain another box, drop edge-touching strips.

---

## Stage 3 — recovery

Script: `scripts/recover_boxes.py`.

Two trigger modes:

- **Zero-box recovery (default)**: only acts on pages flagged
  `zero_boxes_on_page`. Edge-cleans (dark band masking + minimum
  3-pixel perimeter mask) then re-runs detection with `RETR_LIST`
  contour mode so nested contours surface.
- **Undercount retry (`--retry-undercount`)**: also probes every
  page on papers carrying `incomplete_paper_box_count`. New boxes
  are merged via IoU-dedupe (`UNDERCOUNT_DEDUPE_IOU = 0.5`).

When new boxes are added, the script:

- Appends them to the boxes JSON's `boxes` list.
- Recomputes `box_count` and the count anomalies.
- Stamps top-level `recovery_method = "edge_clean"`.
- Drops the resolved `zero_boxes_on_page` anomaly.
- **Invalidates downstream**: deletes `state/labeled/<stem>.json`,
  `state/answers/<stem>.json`, `state/graded/<stem>.json` so the
  next pipeline run picks the paper back up.

On failure (recovery ran but still zero boxes), the anomaly is
stamped `recovery_attempted = "edge_clean"` so subsequent runs skip
it unless `--force` is passed.

---

## Stage 4 — box labelling

Script: `scripts/label_boxes_ocr.py` (vision fallback) or
`scripts/label_boxes_vision.py` (vision-only, ~$0.80/paper).

**Reads:** `state/boxes/<stem>.json` and `state/answer_key_version_<X>.json`
**Writes:** `state/labeled/<stem>.json`

```json
{
  "source_filename": "<filename>.pdf",
  "version": "A",
  "box_count": 20,
  "matched_uniquely": 20,
  "duplicates": {"Q4": [3, 4]},
  "unmatched_box_indexes": [],
  "missing_questions": [],
  "labels": [
    {
      "box_index": 0,
      "page": 2,
      "bbox_px": [x, y, w, h],
      "ocr_text": "<full OCR'd printed text>",
      "ocr_confidence": "high" | "medium" | "low",
      "ocr_notes": "",
      "matched_question": "Q1",
      "match_score": 1.0,
      "second_best": {"question": "Q7", "score": 0.5},
      "source": "tesseract" | "vision_fallback"
    },
    ...
  ],
  "ocr_settings": {...}
}
```

Match scoring is token-overlap between the OCR'd printed text and the
answer key's `question_text` field. Tesseract is preferred; vision
fallback kicks in at `match_score < 0.40`. If two boxes both match
the same Q best, the label is recorded but the box index ends up in
`duplicates`; the grader picks the higher-scoring one or flags both
as ambiguous.

---

## Stage 5 — extraction Pass 1

Script: `scripts/extract_answers.py`. Vision-LLM with an answer-blind
prompt.

**Reads:** boxes + labeled JSONs, page PNGs
**Writes:** `state/answers/<stem>.json`

```json
{
  "source_filename": "<filename>.pdf",
  "version": "A",
  "student_id": "c00000001",
  "student_name": "Sample Student",
  "questions": {
    "1": {
      "value": "C" | "12.5 V" | {"V_A": 4, "V_B": 2, "V_C": -2},
      "kind": "mcq" | "numerical" | "multi_value" | "blank",
      "confidence": "high" | "medium" | "low",
      "notes": "<freeform>",
      "crop_path": "state/boxes/_crops/<stem>_q01.png",
      "override_verdict_if_right": "right",
      "override_verdict_if_wrong": "wrong"
    },
    ...
  }
}
```

Prompt design notes:

- **Answer-blind**: the model doesn't see the correct answer.
- **Enumerate every visible mark first** before deciding the
  committed final answer.
- **Circled values are canonical** for calculation answers.
- **Multiple marks / crossings / no committed answer → low
  confidence.**

`override_verdict_if_right` and `override_verdict_if_wrong` are
parked toggles for manual intervention — see "Override toggle
pattern" below.

---

## Stage 6 — extraction Pass 2

Script: `scripts/extract_pass2.py`. Only runs on questions with
Pass 1 confidence `medium` or `low`. Pass 2's verdict is stored in
a sibling `pass2` field under the question:

```json
"1": {
  "value": "C",
  "confidence": "low",
  "notes": "...",
  "pass2": {
    "value": "C",
    "confidence": "high",
    "notes": "second pass agreed; the ambiguity in pass 1 was..."
  }
}
```

The grader prefers `pass2.value` when present, falling back to the
Pass 1 `value`.

`extract_pass2.needs_pass2(answers_path)` is mirrored in
`run_pipeline.needs_pass2_for_paper` so the orchestrator's dry-run
matches the actual stage behaviour.

---

## Stage 7 — grading

Script: `scripts/grade.py`. Pure Python, no API calls.

**Reads:** `state/answers/<stem>.json`, `state/answer_key_version_<X>.json`
**Writes:**
- `state/graded/<stem>.json` (per-paper verdicts)
- `outputs/class_summary.csv` (incremental upsert)

```json
{
  "source_filename": "<filename>.pdf",
  "student_id": "c00000001",
  "student_name": "Sample Student",
  "version": "A",
  "score": 15.0,
  "max_score": 30.0,
  "percent": 50.0,
  "verdict_counts": {"right": 10, "wrong": 9, "needs_review": 1},
  "wrong_questions": ["Q2", "Q4", ...],
  "needs_review": ["Q19"],
  "questions": {
    "1": {
      "verdict": "right" | "wrong" | "needs_review",
      "verdict_source": "deterministic" | "manual_override",
      "reason": "MCQ letter C matches.",
      "student_value": "C",
      "student_kind": "mcq",
      "student_confidence": "high",
      "correct_primary": "C",
      "accepted_values": ["C"],
      "marks": 1.5,
      "max_marks": 1.5
    },
    ...
  }
}
```

Grading rules:

- **MCQ**: case-insensitive letter exact match against
  `accepted_values`.
- **Numerical**: 2 % relative tolerance (configurable in
  `ABS_TOLERANCE_PCT`), with SI prefix and unit-alias equivalence.
  Examples treated as equal:
  - `1500 Ω` ≡ `1.5 kΩ` ≡ `1.5 K` (unit prefix folding)
  - `66.7 %` ≡ `0.667` (percent ≡ fraction) — handled by the
    optional Pass 3 judge, not the deterministic grader
  - `mA` ≡ `milliampere` (alias)
- **Multi-value**: each labelled part must match independently.
- **Override**: if a field literally named `override_verdict` exists
  on the student entry (NOT one of the parked `_if_right` /
  `_if_wrong` suffixes), its value overrides the deterministic
  verdict.
- **Default mark**: `MARKS_PER_Q` (1.5) for `right`, 0 for `wrong`.
  `edit_grading.py --set-mark` can set partial credit explicitly.

CSV upsert is keyed by `source_filename`. The CSV's `recovery_method`
column carries the top-level `recovery_method` from
`state/boxes/<stem>.json` when present.

---

## Stage 8 — dashboard

Script: `scripts/dashboard.py`. Jinja2 template at
`scripts/templates/dashboard.html.j2`.

**Reads:** all of identity, boxes, labeled, answers, graded JSONs
**Writes:** `outputs/version_<X>/<student_id>_<First_Last>_<HH_MM_SS>.html`
(or stem fallback when identity didn't resolve)

Each dashboard contains:

- Header with the matched student name + ID, the cropped cover page
  with the handwritten name + ID, and a roster-match status badge.
- Summary card: score (X / Y), percent, R / W / needs-review counts.
- Alert card: any unresolved anomalies on the paper (e.g.
  "Q19 image is missing"), shown only if there are any.
- One card per question:
  - cropped question image (the bbox from boxes JSON),
  - the OCR'd student answer,
  - the correct answer,
  - verdict pill (right / wrong / needs review),
  - judge-flipped badge if the verdict came from a judge call,
  - reasoning ("MCQ letter C matches", "Numerical 5.59 V not within
    2.0 % of any accepted [9.3] V", etc.).
- Footer with `verdict_source` so manual overrides are visible.

The filename pattern (`<id>_<First_Last>_<HH_MM_SS>.html`) is computed
by `scripts/student_naming.py:compose_stem`. Papers whose identity
didn't resolve use the source-filename stem as a fallback.

### Dashboard variants (instructor vs student)

`dashboard.py` produces two variants of the same per-paper HTML,
selected by CLI flags:

| Flag | Default | Effect |
|---|---|---|
| `--student-view` | off | Passes `student_view=True` into the Jinja template. Every instructor-only element is wrapped in `{% if not student_view %}` in the template and disappears. Filename's `HH_MM_SS` suffix is dropped (`compose_stem(..., include_timestamp=False)`). |
| `--show-solutions` | off | Passes `show_solutions=True` into the template. On every wrong-verdict question, renders an extra green "Solution" panel whose content comes from the answer key's `worked_solution` field for that question. |
| `--output-dir <path>` | `outputs/version_<X>/` | Override the destination directory. The student-view wrapper uses this to route all output into a single combined folder. |

The two flags are independent. Combining them produces the
student-facing dashboards with worked solutions; using `--student-view`
alone produces the panel-less variant.

`scripts/build_student_dashboards.py` is a thin wrapper that walks
every paper in `state/graded/` and calls `dashboard.py --student-view`
on each, routing the output to `outputs/student_view/` by default.
Its `--with-solutions` flag passes `--show-solutions` through.

**Reversibility contract.** Both flags are template-gated, not
post-processing. Re-running the wrapper without `--with-solutions`
overwrites every student dashboard with the previous panel-less
version. No template edit or commit revert needed to flip between the
two states.

**Template flag reference** (consumed in `dashboard.html.j2`):

| Variable | Default | Hides when True |
|---|---|---|
| `student_view` | False (instructor view) | Alert card, identity status / read-name / read-id / match-reason, source-filename in header subtitle, summary's unknown + needs-review pills, pipeline-status strip, per-Q confidence + judge + override + needs-review + wording-issue pills, Pass 2 disagree block, answer-key notes, extraction notes |
| `show_solutions` | False | (None — adds a Solution panel on wrong-verdict questions when True. Only renders if the answer key has a `worked_solution` for that Q.) |

---

## Override toggle pattern

Every question entry in `state/answers/<stem>.json` is pre-populated
with both parked toggles:

```json
"7": {
  "value": "A",
  "confidence": "high",
  "override_verdict_if_right": "right",
  "override_verdict_if_wrong": "wrong",
  "notes": ""
}
```

To force a verdict by hand:

- **By renaming a key**: open the JSON, drop the `_if_right` or
  `_if_wrong` suffix on one line. The grader acts only on a field
  literally named `override_verdict`. The unused parked toggle sits
  there harmlessly.
- **Via the helper**: `edit_grading.py --set-verdict "Q7,wrong"`
  does the same thing programmatically and stamps the verdict
  source as `manual_override`.

JSONs are formatted multi-line (each field on its own line) so they
diff cleanly and tolerate long notes values.

---

## Anomaly schema

Anomalies are dicts in `state/boxes/<stem>.json`'s top-level
`anomalies` array. Every dict has a `type` field; the rest is
type-specific.

```json
{"type": "low_page_count", "page_count": 5, "expected": 7,
 "message": "page_count=5 (expected 7); paper may be incomplete"}

{"type": "zero_boxes_on_page", "page": 6,
 "page_image":    "state/boxes/_pages/<stem>_p6.png",
 "overlay_image": "state/boxes/_overlay/<stem>_p6.png",
 "message": "page 6 rendered but zero boxes were detected; questions on that page may be missing answers"}

{"type": "incomplete_paper_box_count", "actual": 18, "expected": 20,
 "message": "only 18 boxes detected across all pages (expected 20); some questions may not be graded"}

{"type": "extra_boxes_detected", "actual": 22, "expected": 20,
 "message": "22 boxes detected (expected 20); likely scanner-edge artefacts or duplicated detections"}
```

After a recovery attempt, the relevant anomaly is either dropped (on
success) or stamped with:

```json
"recovery_attempted": "edge_clean",
"recovery_bands": {"top": 7, "bottom": 3, "left": 3, "right": 3},
"recovery_error": "page_image_missing" | "imread_failed"  (when applicable)
```

Anomalies surface in the dashboard's alert card and in the
`PAPERS NEEDING ATTENTION` section of `run_pipeline.py`'s summary.
