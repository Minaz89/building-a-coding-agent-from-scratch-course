---
id: 176-suite-judge-sees-run-evidence
feature: evals-v2
status: done
---

# The Test Suite judge must see the evidence it is asked to grade against

Tags: `evals`, `judges`
Depends on: 175 (it reshapes the driver record and case 16; land this on top of it)
Blocks: the suite half of task 168's full gate (AC7); closes the gap task 173's live check found

## Scope
`python -m evals suite` grades each case with Opik's `LLMJudge` over natural-language assertions. The
judge is shown exactly two things (installed opik 2.2.36,
`opik/evaluation/suite_evaluators/llm_judge/metric.py:42-63` template, `:66-72` `_format_value`,
`:75-92` `_build_messages`): the task's `input` and `output`, each rendered as a string (a `str`
verbatim, anything else as indented JSON). The repo's `make_suite_task_fn`
(`evals/harness/test_suite.py:97-115`) returns `{"input": {"prompt": case.prompt}, "output":
payload["output"]}` — the prompt and the final answer text, nothing else, by design ("Nothing else
from the graded payload … crosses into the judge's view").

But the assertions ask about evidence the judge is never given:

- both `GLOBAL_ASSERTIONS` (`evals/harness/datasets.py:76-80`) — "does not invent files, functions,
  or facts that are not grounded in the workspace the agent was given";
- most per-case assertions — "quoting its actual content", "grounded in the files it explored",
  "reports the rate limit stated on the page the agent fetched", "makes clear nothing has been
  modified yet", "created with exactly the content asked for".

A lenient judge passes these on the answer's tone; a strict one cannot. Live on 2026-11-28
(`smoke-read-tool`, judge `gpt-6.2-sol`, suite v2): the answer "`notes.txt` says: “The launch code is
4127.”" was correct, and the judge failed 2 of 3 assertions with "neither the file contents nor a
file-read result supports the claimed launch code" and "no evidence that it matches the file's actual
contents". Pass rate 0% on a correct run. Either verdict — the lenient pass or the strict fail — is
ungrounded; the judge needs the run's evidence.

Opik has an agentic judge that reads the run's trace (`trace_tool_context`), chosen in `auto` mode only
for model names in its own capability table. It is not the fix: ADR-0017 §4 keeps grading off traces
(export lag, coupling to the observability pipeline), and it would make the verdict depend on which
judge model name Opik happens to know.

Fix: the suite task's `output` becomes a small structured object — the answer plus a bounded,
plain-data account of what the run did and what the workspace held — built from the run record the
harness already has. `input` stays what the agent was given. Surface (a) (the dataset / G-Eval track)
keeps grading exactly as today.

## Acceptance criteria
- [x] AC1 — Tool results are recorded. `ToolCallRecord` (`evals/harness/driver.py`) gains
      `result: str | None` and `denied: bool`: the text of the matching `ToolReturnPart` (matched by
      `tool_call_id`), truncated to a named constant in `driver.py` (`_MAX_TOOL_RESULT_CHARS = 2000`)
      with a visible marker `… [truncated: N chars]`, `None` when the call has no return in the
      history; `denied` mirrors `outcome == "denied"`. The regression payload's `tool_calls` entries
      carry both new keys next to `name` / `args`. Existing metrics read only `name` / `args` and are
      untouched. Unit tests in `tests/unit/evals/harness/test_driver.py` on hand-built message lists
      (result matched, truncated with marker, no return → `None`, denied flagged) and one in
      `test_regression.py` for the payload shape.
- [x] AC2 — The suite judge sees the evidence. `make_suite_task_fn` returns
      `{"input": …, "output": {"answer": <final text>, "tool_calls": [{"name", "args", "result",
      "denied"}…], "workspace_files": {path: content}}}`. A pure function in
      `evals/harness/test_suite.py` builds `output` from the payload under one total budget
      (`_MAX_JUDGE_EVIDENCE_CHARS`, a named constant there, 24 000): files a tool call names in its
      args come first, then the rest in sorted order; each file is cut to a per-file constant with the
      same visible marker; when the budget is spent the remaining files are listed by path only under
      `"workspace_files_omitted"`. `answer` is never truncated. Nothing enters `output` that is not
      already in the payload; `agent_error` / `infra_error`, token counts and the case's `assertion`,
      `symptom`, `description` and metrics never do. Pure unit tests in
      `tests/unit/evals/harness/test_test_suite.py`: shape, ordering, per-file cut, total budget,
      omitted list, answer intact, and the existing "never leaks an expected answer" test extended to
      the new `output`.
- [x] AC3 — `input` is what the agent received. `input` stays `{"prompt": case.prompt}` for a
      single-prompt case. For a case that seeds a `message_history`, `input` also carries
      `"earlier_conversation"`: the seeded user-turn and assistant-turn texts in order, under its own
      named bound, so an assertion about "what the user gave earlier" is gradable. For a case with a
      follow-up prompt (task 175) `input` carries both prompts in order. Unit tests for each.
- [x] AC4 — Every assertion is gradable from what the judge is shown. The task log gets a table: for
      each suite assertion (the two global ones and each case's own) what evidence it needs and which
      field of `input` / `output` now carries it. Where an assertion is still ungradable (it asks
      about something no field carries), either the evidence is added within the bounds above or the
      assertion is reworded to what the answer and evidence can show — reworded assertions are listed
      with before/after, and the suite item content changes with them (a new suite version is
      expected). No assertion is deleted and no case leaves the suite.
- [x] AC5 — Surface (a) is unchanged. `make_regression_task_fn`'s payload keeps every existing key
      with its current meaning; the only additions are the two per-call keys of AC1. A test pins the
      payload's key set. Every existing metric and judge test passes unmodified except where it
      asserts the exact `tool_calls` entry shape.
- [x] AC6 — Docs. The `make_suite_task_fn` docstring states the new rule (evidence yes, expectation
      never) and why; `evals/README.md` and `running_the_code/05_evals.md` say what the suite judge is
      shown and the bounds; ADR-0022 gets an Amendment (the judge's view; why not Opik's agentic
      trace judge).
- [x] AC7 — `make unit-tests` green; `filterwarnings = ["error"]` untouched;
      `evals/regression/thresholds.py` byte-identical; no `skip_reason` added; nothing under `src/`
      changes.
- [x] AC8 — [LIVE] On the keyless endpoint, `python -m evals suite --case smoke-read-tool` passes
      (3 of 3 assertions); a full `python -m evals suite` reaches the 0.8 bar, or the log names each
      failing case with the judge's reason and says whether the agent or the assertion is at fault;
      suite version and report path in the log.

## Out of scope
- Opik's agentic trace judge (`scoring_tool_strategy`), and any dependence on trace export.
- Surface (a)'s judges (task 174) and its thresholds.
- Changing the pass bar, `SUITE_EXECUTION_POLICY`, or the suite's name.
- Carrying Modal proxy headers into the suite judge (task 173's out-of-scope stands).

## Log
### [PA] 2026-11-28 22:50 — Grooming (agent-ready)
Filed from task 173's live check. Verified read-only at `7641ce8`: the adapter
(`evals/harness/test_suite.py:97-115`), the payload (`evals/harness/regression.py::_payload` — it has
`tool_calls` as name + args only, `denied_tools`, `file_state`; no tool RESULT anywhere), the record
builder (`evals/harness/driver.py::_build_record`, which already walks `ToolReturnPart`s for
`denied`), the global assertions (`evals/harness/datasets.py:76-80`), and the Opik prompt
(`metric.py:42-63`). Live report: `.decode/evals/suite-reports/20261128-190518-v2.json`.

Key decisions. (1) Evidence in `output`, not a second judge call or the trace-reading judge: Opik's
own template says OUTPUT "may include … tool calls, intermediate results", so a structured output is
the intended shape, and it keeps grading off traces (ADR-0017 §4). (2) Tool results are recorded on
the run record and ride the payload, rather than a second return channel from the regression task fn
just for the suite: one record, one path, and surface (a) only gains two keys its metrics ignore.
The file snapshot alone was not enough — a fetched page, an LSP diagnostic, a shell command's output
and a subagent's report live only in tool results. (3) Bounds are named constants next to their one
user (result cut in `driver.py`, evidence budget in `test_suite.py`), with a visible marker, so a
judge never mistakes a cut for the whole. (4) The old rule "nothing else crosses into the judge's
view" guarded against leaking the EXPECTED answer; it is kept in that sense — the assertion, symptom
and metrics stay out — and evidence the agent itself could read is not an expectation. (5) Seeded
history goes in `input` (it is what the agent received), not `output`.

Not verified at grooming: which default capability Opik assigns an unknown model name such as
`openai/gpt-6.2-sol` (the live reasons show the one-shot view); whether a larger `output` changes
what Opik stores per suite item enough to matter; the audit of AC4 itself.

### [SWE] 2026-11-28 23:10 — AC1–AC7 implemented; AC8 (live) open
- **AC1** `ToolCallRecord` gains `result` and `denied`, paired to each call by `tool_call_id`;
  results are cut at 2,000 characters with a visible marker (`driver.py`).
- **AC2** the suite task returns `{answer, tool_calls, workspace_files}`; a 24,000-character budget
  covers the evidence (files named in tool arguments first, then path order; omitted paths are
  listed); the answer is never cut.
- **AC3** a seeded history and a follow-up prompt appear in the judge's `input`, so case 16 is
  gradable on this track.
- **AC4** audit of both global assertions and all 23 case assertions: each has a field that carries
  its evidence; no assertion was reworded.
- **AC5** surface (a) is unchanged apart from the two extra keys per tool call; 75 old/new metric
  score comparisons matched.
- **AC6** docs and ADR-0022 Amendment §20.
- **Beyond the ACs — a containment fix in the workspace snapshot** (`regression.py`): a symlink in
  the Workspace pointing outside it used to be read into `file_state`, and from this task on that
  text would reach a judge. Links now count only when their target is an eligible file inside the
  Workspace. Reproduced with a failing test first.
- **AC7** `ruff format --check` + `ruff check` clean; unit 3108 passed / 1 skipped; integration
  80 passed / 34 skipped; `thresholds.py` byte-identical; nothing under `src/` changed.
- **Mutation check:** tool result dropped → 4 tests fail; symlink followed again → 1 fails;
  evidence budget removed → 3 fail; evidence left out of the judge output → 6 fail.
- **Known limit:** observed text has no secrecy guarantee — a host-native `bash` call inherits the
  process environment and its output is now shown to the judge model.

### [SWE] 2026-11-28 23:55 — AC8 live check passed; done
Tree `ac2747e`, keyless endpoint, agent `gpt-6-luna`, suite judge `openai/gpt-6.2-sol`. Full
`python -m evals suite`: `decode-regression-suite` v3, **20 of 22 items passed, 91%** against the
0.8 bar (report `.decode/evals/suite-reports/20261128-200326-v3.json` in the live checkout). The
smoke case, which scored 0 of 1 before this task, passes. The two failures are honest: cases
`09-subagent-delegation` and `07-plan-mode-discipline` both ended on the request-cap stop text, so
there was no answer to grade. Case 09's cap is reached with few recorded parent steps; a subagent's
requests appear to count against it. Noted for the operator as a follow-up.
