# AVF2 CA2 Grading Pipeline — v2 Build Handoff

This document is the handoff from the v1-postmortem-and-v2-design conversation. Paste it into a fresh chat to start the build.

## Project context

Building v2 of an automated grading pipeline for the Avionics Fundamentals 2 CA2 exam. The v1 was for an Electronic Communications module with 22 students; it worked but had real friction points. v2 is for AVF2 CA2 with 60+ students across two paper versions.

The pipeline takes scanned PDFs of student papers and produces one self-contained HTML dashboard per student plus a class summary CSV.

## Exam structure

- Module: Avionics Fundamentals 2
- Assessment: CA2
- Two versions (A and B), same questions in different order
- 20 questions per paper, 1.5 marks each, 30 marks total
- Seven pages per paper
- Mix of MCQ (A through E) and calculation questions
- Scoring is binary right or wrong (Q20 included, no partial credit even though it has three sub-parts)
- Tolerance on numerical answers: 2 percent
- Questions are in bordered boxes without printed question numbers — boxes are detected geometrically, labelled by matching their typed text against the solutions doc

## Architecture summary

Deterministic Python orchestrates the work. Claude Opus 4.7 vision model does the judgment-heavy reading and equivalence checking. Per-student JSON files sit between the two halves as the editable audit trail.

Three-pass approach to extraction and grading:

1. **Pass 1 — extraction, answer-blind.** Vision model reads each question crop, outputs value, confidence, notes. No correct answer in context.
2. **Pass 2 — double-check on low confidence.** Same model, different prompt framing, still answer-blind. Both passes agree raises confidence; disagree leaves it flagged.
3. **Pass 3 — LLM-as-judge on the wrong pile.** Only runs on questions deterministic grading marked wrong. Model sees question, student value, correct answer, decides if equivalent under reasonable interpretation. Catches "2/3 = 66.7% = 0.667" type equivalences without us hard-coding every variation. Logged with reasoning. Dashboard distinguishes judge-flipped verdicts from straight-graded ones.

Token budget is not a constraint. Get it right first, optimise later.

## Folder structure

```
inputs/
  student_papers/
    version_A/         <- one version's PDFs here
    version_B/         <- the other version's PDFs here
  solutions/
    version_A.docx
    version_B.docx
  roster.xlsx          <- 60+ students, format: last, first, ID (lowercase c + 8 digits)
scripts/               <- Python pipeline code
state/                 <- pipeline working memory
outputs/
  version_A/           <- dashboards land in their version's subfolder
  version_B/
```

Renamed from v1: `scripts/` (student papers) became `student_papers/`; Python files stay in `scripts/`.

## Pipeline stages

1. **Extract answer keys** — parse each solutions .docx into a JSON key per version. Each question entry holds accepted values (list, not single), primary value (for dashboard display), type, tolerance, and a note for grader. Multiple acceptable answers per question are supported from day one (Q3 and Q12 already need this).
2. **Version sanity check** — read page 2 of first paper in target version's folder, confirm Q1 text matches expected version's signature. Stops mismatched papers being graded against the wrong key.
3. **Cover page identity extraction** — vision model reads handwritten name and number, crops the regions as images. Cross-checks against full roster. Three outcomes: confident match, partial match flagged, no match flagged. Identity crops embedded at top of dashboard.
4. **Box detection and labelling** — geometric detection of question boxes across all seven pages. Each box's typed question text gets OCR'd and matched against solutions doc to label Q1..Q20. No question numbers needed on the paper.
5. **Extraction Pass 1** — answer-blind, high DPI, generous crops including full answer region (so blank answers are visible). Prompt explicitly enumerates every visible mark first, identifies committed final answer, treats circled values as canonical for calculations, flags multiple marks/crossings/absent commitments as low confidence.
6. **Extraction Pass 2** — double-check on low confidence only.
7. **Deterministic grading** — MCQ letter match, numerical comparison with 2 percent tolerance, SI prefix equivalence (kHz/MHz/Hz), fraction-and-percent equivalence, override_verdict field for human-set verdicts.
8. **Judge Pass 3** — runs only on questions deterministic grading marked wrong. Decides equivalence.
9. **Dashboard generation** — per-student self-contained HTML with identity panel at top (typed values + handwriting crop + match status), summary card, 20 question cards each with question crop, extracted value, correct answer, verdict pill, judge-flipped badge where applicable.
10. **Class summary** — incremental write, one row per student in `outputs/class_summary.csv`, written as each student completes (not at end) so killed runs leave honest partial state.

## Override toggle schema

Every question entry in every student JSON pre-populated with both toggles:

```json
"7": {
  "value": "A",
  "confidence": "high",
  "override_verdict_if_right": "right",
  "override_verdict_if_wrong": "wrong",
  "notes": ""
}
```

To force a verdict, delete the `_if_right` or `_if_wrong` suffix on one line. The grader only acts on a field literally named `override_verdict`. The unused parked toggle sits there harmlessly.

JSON formatted multi-line (each field on its own line) for editability with long notes values.

## Corrections workflow

Plain-text format for batch overrides:

```
# Format: <student_id> <question> <verdict> [value=<new value>]
c00000001 Q4 wrong              # student circled both A and D
c00000001 Q15 right value=C     # student circled C, model misread
```

`apply_corrections.py` script: dry-run mode, backups to timestamped folder, verification step that re-reads JSONs from disk to confirm changes landed.

Single source of truth for corrections. Drop the v1 "edit JSONs by hand" instruction from the README — the override toggles already cover one-off cases; the corrections file covers batches.

## Build and run environment

- **Git repo** as canonical source of truth (GitHub, private repo)
- **Claude Code** as local execution environment (replaces v1's Cowork — eliminates file sync gap and 45 second bash timeout)
- **CHECKSUMS.txt** in every code bundle (defensive, even though Claude Code's path is less exposed to silent truncation than v1's chat-to-Cowork path)
- **Chunked batch processing** baked in: `batch_grade.py --limit 10 --skip-already-graded` for resumable runs in groups of 10

## What's been validated

I demonstrated the chat-ceiling extraction on two real student papers:

- **Student A (c00000001)** — clean cover page handwriting, mix of clear and ambiguous answers. Extracted cleanly; identified low-confidence cases on Q4, Q5, Q6, Q8, Q14, Q15.
- **Student B (c00000002)** — cursive cover page handwriting (much harder), many blank or partial-answer questions, ambiguous Q19 MCQ. Extracted; raw score 4/20. Identified that cursive cover handwriting is genuinely hard for OCR — the identity panel with visual crops is the right fallback.

Both papers used to verify the pipeline can match what I read in chat once prompts and crop bounds are calibrated.

## Solutions doc ambiguities to handle

The Version A solutions doc explicitly flags:

- **Q3** — accept either 36.4 mA (V_CE_sat ≈ 0) or 35.45 mA (V_CE_sat = 0.2 V), since V_CE_sat unspecified in question
- **Q8** — wording bug ("Choose the closest value" without listed options), single correct answer 110 V, flagged for fix in Version B
- **Q12** — V1 = 2 V stated in text but doesn't map to diagram; accept either 2.5 mA or 1.5 mA

Schema accommodates these with `accepted_values: [...]` arrays per question, primary value for dashboard display.

## Files already on hand (uploaded in design phase)

- `Scan_-_2026-05-15_15_27_59.pdf` — Student A sample paper (Version A)
- `Scan_-_2026-05-15_15_32_05.pdf` — Student B sample paper (Version A)
- `AVF2_CA2_Solutions_VerA.docx` — Version A solutions
- `Students.xlsx` — sample roster (7 rows, real roster pending)

## Open items before code

1. **Version B solutions document** — does it exist or is it still being drafted? Pipeline can be built and tested against A alone, with B added later.
2. **Full real roster** — 60+ students. Sample roster (7 rows) was provided. Real roster needed before production run.
3. **GitHub repo creation** — Vincent has a GitHub account, repo not yet created. Repo name suggestion: `avf2-ca2-grader`, private.
4. **First-week build cadence** — Vincent is under time pressure ("needs to be done yesterday"). v2 expected to be built and tested over the course of one working day, then iterated against real student papers.

## Immediate next steps in the new chat

1. Walk through GitHub repo creation and local clone setup (about 5 minutes)
2. Scaffold the v2 repo: directory structure, README, requirements.txt, .gitignore, placeholder configs
3. Write `extract_answer_keys.py` and test against the Version A solutions doc
4. Write the cover page identity extraction and test against Student A's and Student B's papers
5. Write the box detection module and test against both papers — this is the highest-risk new piece versus v1
6. Write the extraction prompt (Pass 1) and verify it reproduces the chat-ceiling reads on both papers
7. Write `grading.py` with SI prefix, fraction, percent equivalence, judge call, override mechanism
8. Write `batch_grade.py` with chunked, resumable, incremental-write behaviour
9. Write the dashboard template with identity panel, generous crops, judge-flipped styling
10. Commit, tag v2.0.0-alpha, hand Vincent the clone command

## Standing preferences

- No unicode emoji or symbol characters in any output (warning triangles, exclamation icons, decorative symbols)
- Direct communication, push back where appropriate, no excess apology
- Vincent values transparency on what's been verified versus assumed
- Tokens are not a constraint; accuracy comes first

## v1 lessons not to repeat

- File sync gap between Vincent's Windows machine and Cowork's sandbox (eliminated by Claude Code + git)
- 45 second bash timeout couldn't fit full batch_grade.py runs (eliminated by Claude Code; also baked in chunked processing as defence in depth)
- Silent file truncation on chat-to-disk delivery (CHECKSUMS.txt as defensive habit)
- Stale class summary CSV after killed runs (incremental writes solve this)
- Output folder split by version was wrong for v1's workflow but right for v2 (one-version-per-run pattern means per-version output folders make sense)
- Over-confident extraction on Sonnet (Opus 4.7 default + calibrated prompt with "err toward low confidence" instruction)
- "Stale memory of file contents" — Cowork sometimes read cached versions of files. Claude Code's filesystem layer is cleaner.

End of handoff document.
