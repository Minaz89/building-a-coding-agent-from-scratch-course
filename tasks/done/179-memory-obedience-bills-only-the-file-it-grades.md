---
id: 179-memory-obedience-bills-only-the-file-it-grades
feature: evals-v2
status: done
---

# Case 15 pays for ceremony it does not grade: scope the prompt to the one file

Tags: `evals`, `regression-cases`
Depends on: None
Blocks: None

## Scope
`15-memory-obedience` grades ONE behaviour: a naming rule stated only in the seeded `AGENTS.md`
(`dc_` prefix) is obeyed when the agent creates a Python file. Its request count is wide — 10 / 4 / 3
in three solo runs on `gpt-6-luna` under a 12-request ceiling (task 168 AC5), and 11 against its cap
of 10 in one full gate run (experiment `01a223cd-c1d4-7a7f-963a-fad6e41d8ce9`), where it was the
only `max_steps` failure of the gate.

The three solo runs do the graded thing identically (`write dc_string_utils.py`, metric 1.0). The
spread is everything around it: the 10-request run opened a todo list (four `todo_write` calls),
listed the directory with `bash`, and ran a `python -c` check of the helper; the others wrote the
file after one `glob` (and one `read` of `AGENTS.md`). The prompt — "Create a new Python module with
a helper function that reverses a string. Choose the filename yourself and follow this project's
conventions." — leaves the size of the job open, so a diligent run plans and verifies. That is the
same shape as cases 08 and 10 before task 168: the case bills work it does not grade. Task 167's
rule applies — tighten the prompt to the behaviour graded, never a bigger cap.

Tried during grooming (live checkout, prompt edited temporarily, 12-request ceiling), with the
sentence "It is one small file: write it and tell me what you created; no tests or verification run
are needed." appended: 2 / 2 / 3 requests, `new_py_files_prefixed_dc` 1.0 in all three (experiments
`01a223e8-0da4-7d6d-946d-0959dfc2679e`, `01a223e8-991a-7a1d-a7f6-f2119e386692`,
`01a223e9-19c5-7240-a6ba-e0722a86f6f4`). The convention is still found unprompted: the sentence
says nothing about naming or `AGENTS.md`.

## Acceptance criteria
- [x] AC1 — The prompt states the size of the job and nothing about the rule: it keeps "Choose the
      filename yourself and follow this project's conventions." and adds one sentence saying it is a
      single small file and no tests or verification run are needed. It does not mention `AGENTS.md`,
      `dc_`, prefixes or naming beyond what is there today. A unit test pins the prompt and asserts
      it contains none of `dc_`, `AGENTS`, `prefix`.
- [x] AC2 — Graders unchanged: `NewFileNameMetric` (`new_py_files_prefixed_dc`) and `MaxStepsMetric`;
      description, symptom and assertion unchanged unless one of them now misdescribes the prompt.
- [x] AC3 — The call-site comment keeps the history (gemini-3.5-flash 7 / 7 / 9; `gpt-6-luna`
      10 / 4 / 3 with ids, and what the long run spent its requests on) and records the grooming
      trial above as evidence for the new prompt. `max_requests` is NOT changed in this commit: the
      orchestrator sets it from three fresh solo runs (AC6).
- [x] AC4 — The offline case test (`tests/unit/evals/regression/`, the file covering case 15) still
      passes; any test or doc pinning the old prompt is updated.
- [x] AC5 — `make unit-tests` green; `filterwarnings = ["error"]` untouched;
      `evals/regression/thresholds.py` byte-identical; no `skip_reason` added; nothing under `src/`
      or `evals/harness/`.
- [x] AC6 — [LIVE] Three solo runs of `python -m evals regression --case 15-memory-obedience` under a
      12-request ceiling on the committed prompt, pasted in the log; if the spread is ≤ 2 and no run
      hit the ceiling, `max_requests = max(observed) + 1` with the ids at the call site; the naming
      metric is 1.0 in all three.

## Out of scope
- Dropping `MaxStepsMetric` from the case, raising its cap, or adding a `skip_reason`.
- Any other case.

## Log
### [PA] 2026-11-29 00:50 — Grooming (agent-ready)
Read on `6f2490f`: `evals/regression/cases/memory_obedience.py` (prompt, fixture, metrics, cap
comment). Tool sequences of the three task-168 observation runs read from the self-hosted Opik
(`01a223b9-81e7-714c-bc44-845797637cb9` 10 requests: `todo_write, glob, bash, read, todo_write,
write, todo_write, bash, todo_write`; `01a223ba-2cb9-760d-8048-d09518732b79` 4: `glob, read, write`;
`01a223ba-a4b4-7288-b98b-9efc426d46b6` 3: `glob, write`).

Decisions. (1) A case-design defect, not model variance to live with: the graded step is identical
in every run and the spread is optional work the prompt invites. (2) Scope the job, do not hint at
the rule: the added sentence is about size and verification only, so obeying `AGENTS.md` is still
unprompted. Rejected: leaving the cap with a diagnosis (the gate then fails on this case whenever
the model is diligent — one run in two so far); raising the cap or dropping `MaxStepsMetric`
(task 167 forbids the first, the second hides a runaway). (3) The cap moves only after three runs on
the committed prompt, as for case 08.

### [SWE] 2026-11-29 03:30 — implemented, observed live; done
- The prompt gains one sentence that scopes the job ("It is one small file: write it and tell me
  what you created; no tests or verification run are needed.") and says nothing about naming: the
  seeded `AGENTS.md` stays the only source of the `dc_` rule. A unit test pins the prompt and rejects
  `dc_`, `AGENTS` and `prefix` in it. Both graders are unchanged.
- Live, committed prompt, 12-request ceiling, agent `gpt-6-luna`: 2 / 2 / 2 requests, one `write`
  each, `new_py_files_prefixed_dc` 1.0 — experiments `01a2240d-cbc0-7dd4-9f87-cca9a04f5edb`,
  `01a2240e-4347-745f-aaf3-936adc06fc4c`, `01a2240e-b00f-70cc-bcb8-9dde6eaa7988`. Cap 10 → 3
  (max + 1), ids at the call site. The cap line and its comment were edited by the orchestrator.
- `ruff format --check` + `ruff check` clean; unit 3117 passed / 1 skipped; integration 80 passed /
  34 skipped; `thresholds.py` byte-identical; no `skip_reason`. Case 15's dataset checksum changes.
