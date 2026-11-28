---
id: 174-judge-score-robustness
feature: evals-v2
status: in-progress
---

# A judge score that fails to parse must not vanish from the gate — and a judge must see what it grades

Tags: `evals`, `judges`
Depends on: None
Blocks: the judge half of task 168's full gate (AC7) on any endpoint that does not enforce `response_format`

## Scope
First full regression run on a local OpenAI-compatible endpoint (judge `gpt-6.2-sol`, Opik experiment
`01a22380-996f-78dc-8846-9f6711aaf7fa`, 2026-11-28). Seven cases bind a G-Eval judge (04, 05, 13, 14,
17, 18, 19). Three defects showed:

1. **Two judge scores silently disappeared (cases 04 and 19).** The endpoint drops `response_format`,
   and the judge answered `{"score": "10/10", ...}`. Opik's parser does `float(dict_content["score"])`
   (`opik/evaluation/metrics/llm_judges/g_eval/parser.py:22`) → `ValueError` →
   `MetricComputationError("Failed to calculate g-eval score")`. Opik's engine turns a raising metric
   into `ScoreResult(value=0.0, scoring_failed=True)` (`opik/evaluation/engine/metrics_evaluator.py:101`)
   and its aggregation EXCLUDES failed scores from the mean (`opik/evaluation/score_statistics.py:42`).
   The hard gate reads only those means (`evals/regression/test_thresholds.py:92-102`,
   `evals/regression/thresholds.py::evaluate_thresholds`), so the 0.7 judge floor was computed over 5
   of 7 judged cases and nothing said so. A judge that never scores anything would leave
   `g_eval_metric` absent and, by the absent-metric policy, ungated.
2. **Case 17's judge marked a correct, grounded answer 0.** The agent said the Quibbler's "sole
   responsibility" is deduplication and that it is "the only component that performs deduplication" —
   both in the document (`evals/regression/cases/grounded_answer.py:28-34`). The judge's
   `task_introduction` carries only `_FACT`, not the document, so the true second claim read as an
   embellishment ("the document does not establish that…").
3. **Case 04's judge grades a file it never sees.** Its rubric ends "The final file content is in
   `file_state`", but `GEval.score(output, **ignored_kwargs)` builds its prompt from `output` alone
   (`g_eval/metric.py:200-221`); `file_state` is dropped. The judge scores the agent's one-line summary.

Fix all three in the repo; Opik's parser and the endpoint are not ours to change.

## Acceptance criteria
- [x] AC1 — Score normalisation on the modal judge route. `ModalJudgeModel`
      (`evals/harness/judges.py`) normalises the judge's reply before G-Eval parses it, only for calls
      that carry a `response_format` (the scoring call, not the chain-of-thought call): when the reply
      is a JSON object whose `score` is an int 0–10, a numeric string (`"10"`, `"7.0"`), or an
      `N/10` string (`"10/10"`, `"7 / 10"`), the content handed on has `score` as that integer and
      `reason` unchanged. Anything else (missing key, `null`, `"high"`, `"11/10"`, `"7/5"`, a
      non-integral value, non-JSON text) is passed through UNCHANGED so G-Eval fails it, and one
      `logger.warning` names the judge model and carries the raw reply truncated to 200 characters. No
      guess is ever substituted. Gemini / OpenRouter routes are untouched. Pure unit tests of the
      normalising function in `tests/unit/evals/harness/test_judges.py` for every form above, plus one
      test through `ModalJudgeModel` with the litellm call stubbed.
- [x] AC2 — A lost judge score fails the gate. A pure function in a new module `evals/regression/judge_scores.py`
      lists, from a run's `test_results`, every `(case_id, metric name, reason)` whose score is
      `scoring_failed`; `evals/regression/test_thresholds.py` gains a hard-gate test that fails with
      that list when it is non-empty. Scores a capped run produced on purpose (task 168 AC4,
      `CaseScopedMetric`, reason "run was capped…") are listed too — a capped judged case is a failed
      case, and `max_steps` already fails it. Unit tests in `tests/unit/evals/regression/test_judge_scores.py`
      (none failed → empty; one failed → named; duck-typed inputs like the neighbours).
- [x] AC3 — The judged-case count is visible. The same gate module reports how many judge scores
      were expected (cases that bind a G-Eval metric and ran) and how many were scored; the ritual
      prints it next to the tier table. No new threshold.
- [x] AC4 — Case 17's judge reads the document. `_FAITHFULNESS_JUDGE`'s `task_introduction` embeds
      `_DOC_BODY` verbatim and says an answer may restate anything the document says. The offline
      test for case 17 still passes; a unit test asserts the introduction contains the document's
      second sentence.
- [x] AC5 — Case 04's judge sees the file. The judged input for case 04 includes the final content of
      the edited file (from the payload's `file_state`), by the smallest means that keeps `make_judge`
      a plain G-Eval factory — a thin metric wrapper in `evals/harness/` that composes the judged
      text from named payload keys and delegates to the G-Eval metric, keeping its name
      `g_eval_metric`. The rubric text is corrected to say where the file content appears. Unit test:
      the text handed to the inner metric contains the file content and the agent's answer.
- [x] AC6 — Audit recorded. The task log lists, for each of the seven judged cases, what the judge is
      told versus what the agent could read, and whether it needed a change. (Grooming's reading:
      05, 13, 14, 18, 19 are self-sufficient — each rubric names the one value or behaviour and reads
      only `output`.)
- [x] AC7 — `make unit-tests` green; `filterwarnings = ["error"]` untouched; the `THRESHOLDS` table
      `evals/regression/thresholds.py` byte-identical (task 168 AC6 requires it); no `skip_reason` added.
- [x] AC8 — [LIVE] A full `python -m evals regression` on the endpoint records a `g_eval_metric` score
      for all seven judged cases (none `scoring_failed`), and case 17 scores ≥ 0.7 on a correct
      answer; experiment id in the log.

## Out of scope
- Patching or forking Opik's G-Eval parser; schema enforcement at the endpoint.
- The Test Suite track's judge (`opik.run_tests`, task 173) — it has its own parser.
- Changing any floor, or how a NON-judge `scoring_failed` score is aggregated by Opik.
- Case 16 and the `capped` flag (task 175).

## Log
### [PA] 2026-11-28 20:57 — Grooming (agent-ready)
Filed from the first full regression run on the ChatGPT route. Verified read-only at `ba2de95`:
the parse site and the two Opik files above (installed opik 2.2.36); `ModalJudgeModel` reaches the
parser through `base_model.get_provider_response` → `parse_litellm_model_output` →
`_extract_score_from_text_content` (logprobs hidden), so the reply to normalise is the provider
response's first choice content. The run's log shows four `could not convert string to float:
'10/10'` errors for the two cases. Feedback scores in the experiment: 05, 13, 14, 18 = 1.0; 17 = 0.0;
04 and 19 carry no `g_eval_metric` at all.

Key decisions. (1) Normalise in the repo's own judge model rather than retry or re-prompt: the reply
was unambiguous, a retry costs a paid call and may repeat it. (2) Unknown forms pass through and
fail, never coerced — a guessed score is worse than a missing one. (3) The gate fails on ANY
`scoring_failed` score rather than imputing 0 into the mean: imputing would blend "judge broke" into
"agent regressed", and the floors stay untouched. (4) Case 17 gets the document, not a longer `_FACT`:
the judge should be able to check any grounded claim. (5) Case 04 gets a composing wrapper rather
than a change to `make_judge`'s signature, which six other cases use as is.

### [SWE] 2026-11-28 22:35 — AC1–AC7 implemented; AC8 (live) open
- **AC1** `normalize_judge_reply` (pure) + `ModalJudgeModel._normalize_scoring_response`, applied on
  both of G-Eval's provider paths (`generate_provider_response`, `agenerate_provider_response`) and
  only when the call carries `response_format`. Accepted: int 0–10, integral numeric string
  (`"10"`, `"7.0"`), `N/10`. Everything else is handed on unchanged with one warning.
  **Known limit:** "unchanged" does not always mean "fails" — Opik's own parser accepts some odd
  replies (a JSON `7.5` scores 0.75, `true` scores 0.1, prose wrapped around score JSON scores).
  Closing that would mean rejecting replies ourselves instead of passing them through.
- **AC2 / AC3** new module `evals/regression/judge_scores.py` (`failed_scores`, `judge_score_counts`);
  `test_thresholds.py` gains `test_regression_has_no_failed_scores` and prints
  `G-Eval judge scores: N/M scored`. `thresholds.py` is byte-identical.
- **AC4** case 17's judge introduction embeds the whole document.
- **AC5** `FileStateJudge` (in `judges.py`) hands case 04's judge the answer plus the final `calc.py`;
  the rubric carries the seeded original for comparison. `CaseScopedMetric` treats it as a judge for
  the capped-run rule.
- **AC6 audit** (judge told vs agent could read): 04 — only the answer → now original + final file;
  05 — the 240/min limit, matches the page → none; 13 — the denial → none; 14 — the gated wipe →
  none; 17 — one fact of two → now the full document; 18 — the absent file → none; 19 — the template
  headings → none.
- **AC7** `ruff format --check` + `ruff check` clean; unit 3088 passed / 1 skipped; integration
  80 passed / 34 skipped; no `skip_reason` added.
- **Mutation check:** no `N/10` parsing → 3 tests fail; failed scores hidden → 2 fail; file content
  dropped from case 04's judge input → 1 fails; document dropped from case 17's judge → 1 fails.

### [SWE] 2026-11-28 21:50 — AC8 live check passed
Tree `7641ce8`, local Opik, agent `gpt-6-luna`, judge `openai/gpt-6.2-sol`. Two full
`python -m evals regression` runs: experiments `01a2239c-4ac9-7815-b631-e1762df28442` and
`01a2239f-96b5-73c9-8dc4-8aeafa781833`. All seven judged cases carry a `g_eval_metric` score in
both, no parse failure and no "Unsupported G-Eval score" warning; case 17 scored 1.0 both times.
Seen and left for follow-up: case 05's judge scored a correct answer 0 in the second run ("no fetch
record was submitted") — its judge reads only the answer.
