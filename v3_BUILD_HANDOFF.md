# AutoGrader v3 — Build Handoff

## Project context

This is the v3 build of an automated grading pipeline for university CA exams. v2 lives in a separate repo on Vincent's machine and on GitHub, and stays where it is as a working production tool.

v3 is a fresh repo with v2's code copied in as the starting baseline. From that baseline, v3 evolves through the chunks in the master roadmap — replacing what genuinely changes, extending what adds, and leaving in place what doesn't change. The clean separation from v2 is deliberate (v2 keeps working untouched as a production tool, v3's git history starts fresh) but v2's working code is the foundation v3 builds on, not a reference to be rewritten.

This handoff is what every new Claude Code session reads first. Detailed planning is in `docs/v3_design_plan.html` (the full design) and `docs/v3_master_roadmap.html` (the build sequence of twenty chunks across four versions).

## What v3 is, in five principles

The first principle is the headline change from v2; the others were partly true in v2 already and v3 makes them explicit.

**Principle 1 — Vision extracts a rich text digest. Everything else reasons over the text.** The vision model is called once per question with the job of converting one image into a rich textual description: the value, the unit (separately), the working the student showed, a verbatim copy of the answer region, the model's read of which question it is, anything weird. Every step after that — deterministic grading, equivalence judgment, partial credit, feedback, rubric scoring — operates on the digest, never on the image. The vision cost is paid once; the digest can be reasoned over many times for the cost of small text-only calls. The digest is also a stable audit artefact you can read and edit and replay reasoning over later. v2's judge already worked this way; v3 makes it the universal pattern.

**Principle 2 — The digital exam paper is the source of structure, key, and layout.** v2's source of truth was a separately-authored solutions doc. v3 reads the blank exam paper itself (Word or PDF original) and uses it three ways: it tells the pipeline how the exam is structured (sections, questions, marks); it is the source the answer key is generated from; and it is the layout template used to find boxes on scanned student papers.

**Principle 3 — Human ratification is built into the pipeline, not bolted on.** Vincent already runs a manual review on v2's solutions before they're loaded. v3 brings that review inside the system: the model generates the key, critiques it adversarially, flags ambiguities, and waits. Nothing grades until Vincent signs off. Automation makes it easy to skip a discipline you used to run by hand, so it has to be enforced explicitly.

**Principle 4 — Identity stays on Vincent's machine.** In v2 the cover page goes to the cloud vision model, so the student name and number leave the machine. v3 moves identity local: a digit-focused OCR reads the student number, text OCR cross-checks the name, fuzzy-matched against the local roster, and Vincent confirms ambiguous cases. The cloud model only ever sees anonymous answer crops. Hard invariant: no name or number leaves the machine, ever.

**Principle 5 — Deterministic where possible, judgmental where necessary.** Comparison arithmetic — numerical tolerance, unit equivalence, SI prefix conversion — is Python code: exact, free, unhallucinatable. Equivalence judgment, partial-credit reasoning, descriptive scoring — these are LLM text reasoning over the captured digest. The deterministic side is the grading authority; the LLM side is a careful overlay that handles the cases the deterministic side cannot, with a recorded reason in the audit trail whenever it overrides.

## How v3 relates to v2's code

v3 starts from a copy of v2's working code in this repo. The chunks then evolve specific parts of that baseline:

- **Replace** — for the pieces where v3's design genuinely differs from v2's:
  - The identity stage (was vision-based, becomes local OCR) — Chunk 04
  - Box location (was blind geometric detection, becomes template registration with v2's detector as fallback) — Chunk 05
  - The extraction schema (gains unit, working, verbatim, parts, question_match) — Chunk 06
- **Extend** — for the pieces where v3 adds capability on top of v2's:
  - `extract_answer_keys.py` gains dual-draft generation, critic, reconciliation — Chunk 02
  - The deterministic grader gains policy reading and tier-1 deductions — Chunk 03
  - The dashboard templates gain the redesigned hierarchy and gate integration — Chunk 08
- **Add new** — for the pieces v2 doesn't have at all:
  - Digital paper ingestion and the sectioned manifest — Chunk 01
  - The marking policy file and its UI — Chunk 03
  - Document-integrity QA — Chunk 07
  - The web UI Flask app — Chunk 09
  - The formatting check-and-advise tool — Chunk 10 (parallel)
- **Keep** — for the v2 pieces that don't change in v3.0:
  - The deterministic grading core (numerical tolerance, MCQ match, SI prefix equivalence)
  - The judge pass logic (Chunk A1 generalises it in v3.1, but the v2 version stays in place through v3.0)
  - Per-stage JSON audit-trail patterns
  - Resumable, idempotent, incremental batch processing
  - The `apply_corrections.py` workflow

The principle is: don't recreate working code, modify it. Chunks should touch the files they need to touch and leave the rest alone.

The original v2 README and v2 build handoff live in `docs/v2_for_reference/` as background — they explain how v2 was built and tested, which helps when reading v2 code.

## Repo layout

```
autograder-v3/
├── README.md
├── v3_BUILD_HANDOFF.md           # this file
├── v3_BUILD_LOG.md               # running notes per chunk
├── .gitignore
├── docs/
│   ├── v3_design_plan.html       # full v3 design
│   ├── v3_master_roadmap.html    # build sequence, twenty chunks
│   └── v2_for_reference/
│       ├── v2_readme.md
│       └── v2_handoff.md
├── [v2 code copied here — scripts/, modules, templates, requirements.txt]
├── inputs/                       # gitignored — exam papers, solutions, roster, student scans
├── state/                        # gitignored — pipeline working memory
└── outputs/                      # gitignored — dashboards, CSVs, generated files
```

The `inputs/`, `state/`, and `outputs/` folders contain student data and generated working state — all gitignored. They will hold v3-specific data, not v2's old data. A small sample dataset for testing should live under `tests/fixtures/` or `samples/` (not gitignored) so it can be committed.

## Standing preferences

- **No emoji or decorative unicode symbols in any output.** This is Vincent's hard rule. Warning triangles, exclamation icons, decorative arrows, checkmarks — none of them, anywhere, unless Vincent explicitly asks.
- **Direct communication.** Push back where appropriate. No excessive apology. Vincent values transparency on what's been verified versus assumed.
- **Tokens are not a constraint.** Accuracy comes first.
- **The build log at the root is updated at the end of every chunk** — a few lines noting what was done, anything tricky encountered, anything deferred.
- **Verify before claiming.** Don't say "this works" without a passing test.

## Current state

Fresh v3 repo. The scaffold is in place (this handoff, README, gitignore, planning docs in `docs/`). v2 code has been copied in selectively (Python modules, templates, requirements — not student data, not stale state, not v2's git history). No v3-specific code written yet.

The first chunk to implement is **Chunk 00 — verify the copied v2 baseline still runs end-to-end against a small sample dataset**. This establishes the regression baseline. Only once that passes do we move to Chunk 01.

## The chunk workflow

For each chunk:

1. Read the chunk's prose and the formal contract (What / Tests / Depends on / Produces) from `docs/v3_master_roadmap.html`.
2. For chunks with real complexity — Chunk 05 (template registration), Chunk A1 (the text-reasoning pass) — propose an implementation plan first before any code. Wait for Vincent's confirmation before writing.
3. Implement. Touch only the files needed for the chunk; leave the rest alone. Review diffs with Vincent as they appear.
4. Run the tests listed in the chunk's contract. Don't accept "looks fine" without a passing test.
5. Commit as a single coherent change.
6. Append a short entry to `v3_BUILD_LOG.md`: what was done, anything tricky, anything deferred.
7. Move to the next chunk in dependency order. Resist combining chunks — that's where the rhythm breaks.

If a chunk surfaces a design question that wasn't anticipated, stop and resolve it with Vincent rather than letting the answer drift into the implementation. If a chunk turns out larger than planned, split it cleanly rather than widening it. If smaller, fold the next one into it.

## First session checklist

1. Read this handoff.
2. Read `docs/v3_master_roadmap.html` — skim the arc; read Chunk 00 and Chunk 01 in detail.
3. Confirm v2 code has been copied into the repo and a small test dataset is in place.
4. Run Chunk 00: verify the copied v2 pipeline runs end-to-end against the sample.
5. Only once the baseline passes, move to Chunk 01.
