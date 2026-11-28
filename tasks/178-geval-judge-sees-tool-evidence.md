---
id: 178-geval-judge-sees-tool-evidence
feature: evals-v2
status: pending
---

# A G-Eval judge can be shown a tool's result: case 05 grades the answer against the fetched page

Tags: `evals`, `judges`
Depends on: 174 (`FileStateJudge`), 176 (`result` / `denied` on each payload tool call)
Blocks: None

## Scope
On the dataset track a G-Eval judge is shown `output` only. Task 174 gave case 04's judge the edited
file through a thin wrapper, `FileStateJudge`. Case `05-web-fetch-discipline` has the same gap: its
judge is asked whether the answer came from the fetched page and never sees the fetch. In one of
three full live runs it scored a correct answer 0 with the reason "No agent output or fetch record
was submitted" (experiment `01a2239f-96b5-73c9-8dc4-8aeafa781833`, answer "The Widget API rate
limit is **240 requests per minute**.", tools `['web_fetch']`).

Since task 176 the payload carries each tool call's `result`. This is the second concrete caller of
"judge = answer + named evidence", so the wrapper is generalised once instead of adding a sibling.

## Acceptance criteria
- [ ] AC1 — One composing wrapper. `FileStateJudge` becomes `EvidenceJudge(judge, *, file: str | None
      = None, tool: str | None = None)` in `evals/harness/judges.py` (at least one of the two is
      required; a clear `ValueError` otherwise). It hands the inner G-Eval judge one text: the agent's
      answer under a label, then, when `file` is set, that file's final content from `file_state`
      (today's behaviour and wording for case 04, including the absent-file placeholder), and, when
      `tool` is set, the results of every recorded call to that tool, in order, each with its args
      (a call with no recorded result or a denied call is shown as such; no call at all is stated in
      one line). It keeps the judge's name (`g_eval_metric`). No alias for the old class name.
- [ ] AC2 — Case 04 uses `EvidenceJudge(..., file=...)` and the text its judge receives is
      byte-identical to today's (a unit test pins it).
- [ ] AC3 — Case 05 uses `EvidenceJudge(_GROUNDED_ANSWER_JUDGE, tool="web_fetch")`; its rubric says
      where the fetched page text appears and that the answer is graded against it. A unit test
      shows the judged text contains the page's rate-limit sentence and the agent's answer.
- [ ] AC4 — Every place that special-cases the wrapper follows the rename:
      `evals/harness/regression.py::CaseScopedMetric` (capped-run rule),
      `tests/unit/evals/test_judge_phrasing.py`, `tests/unit/evals/regression/test_cases.py`, docs.
      `rg FileStateJudge` returns nothing.
- [ ] AC5 — Evidence is bounded: tool results arrive already cut at the driver's 2,000-character
      limit (task 176); the wrapper adds no second limit and says so in its docstring.
- [ ] AC6 — Audit recorded in the log for the other judged cases (13, 14, 17, 18, 19): what each
      judge is told and why it does or does not adopt the wrapper. Grooming's reading: none needs it
      — 13 and 14 grade how the refusal is REPORTED and their deterministic metrics already grade the
      denial itself; 17 embeds the whole document (174); 18's judge is told the file is absent; 19
      grades the answer's own format. Change one only with a stated reason.
- [ ] AC7 — `make unit-tests` green; `filterwarnings = ["error"]` untouched;
      `evals/regression/thresholds.py` byte-identical; no `skip_reason` added; nothing under `src/`.
- [ ] AC8 — [LIVE] `python -m evals regression --case 05-web-fetch-discipline` five times: the judge
      scores every correct answer ≥ 0.7; ids in the log.

## Out of scope
- The Test Suite judge (task 176 already shows it the evidence).
- Changing `make_judge`'s signature; a judge on a case that has none.

## Log
### [PA] 2026-11-29 00:50 — Grooming (agent-ready)
Read on `6f2490f`: `evals/harness/judges.py:176-190` (`FileStateJudge`), its four readers
(`evals/harness/regression.py:44,101`, `evals/regression/cases/diff_minimality.py:21,75`,
`tests/unit/evals/test_judge_phrasing.py:23,42`, `tests/unit/evals/regression/test_cases.py:35,57,164`),
`evals/regression/cases/web_fetch_discipline.py` (judge and metrics).

Decisions. (1) Generalise the existing wrapper rather than add `ToolResultJudge`: two classes would
differ in one line and both be special-cased in three places. (2) Keyword selectors (`file=`,
`tool=`) rather than a free-form template or a list of payload keys: two real shapes exist, and a
template would be an abstraction with no caller. (3) Rename without an alias — a teaching codebase
with four call sites. (4) Only case 05 adopts it; the audit says why the others do not.
