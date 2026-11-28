---
id: 173-evals-on-keyless-openai-compatible-endpoint
feature: evals-v2
status: in-progress
---

# Run the Test Suite judge and set reasoning effort on a keyless OpenAI-compatible endpoint

Tags: `evals`, `providers`
Depends on: None (172 is independent)
Blocks: the suite half of task 168's full gate when the judge runs on the `modal` route

## Scope
The `modal` provider route is in practice "any OpenAI-compatible endpoint": the agent and the G-Eval
judges already run against a keyless local one with no code change (`LLM_PROVIDER=modal`,
`MODAL_ENDPOINT_URL=<bare base>`, proxy tokens unset). Two gaps remain:

1. **`make eval-regression-suite` refuses every modal judge** (`evals/harness/test_suite.py`,
   `SuiteJudgeRouteError`). The stated reason — `opik.run_tests` takes a bare model name, so the base
   url and the Modal proxy headers have nowhere to ride — is only half true: the HEADERS have nowhere
   to ride, but LiteLLM's `openai/…` route reads the base url and key from `OPENAI_API_BASE` /
   `OPENAI_API_KEY`. Verified live on 2026-11-28: Opik's own `LLMJudge(model="openai/gpt-6.2-sol")`
   with those two variables set graded a correct and a wrong answer correctly against a keyless
   endpoint. So an UNAUTHENTICATED endpoint (both proxy tokens empty) can serve the suite judge; an
   authenticated one still cannot.
2. **No reasoning-effort knob.** `agent/factory.py::_build_model` sends none on the modal route, so
   a reasoning model runs at whatever the endpoint defaults to and a run cannot be reproduced at a
   stated effort.

## Acceptance criteria
- [x] AC1 — Suite judge on a keyless endpoint. With `judge_provider() == "modal"` and BOTH proxy
      tokens empty, `run_suite` no longer raises: for the duration of the `opik.run_tests` call
      (and only then) the process environment carries `OPENAI_API_BASE={modal_endpoint_url}/v1` and
      a non-empty placeholder `OPENAI_API_KEY`, and `run_tests` receives `model=judge_model()`.
      Both variables are restored to their previous state (value or absence) afterwards, including
      when `run_tests` raises. A pre-existing real `OPENAI_API_KEY` is restored, never logged.
      Unit tests in `tests/unit/evals/harness/test_test_suite.py` with a stubbed `opik.run_tests`
      that records the environment it saw: set-during, restored-after, restored-on-exception,
      pre-existing value preserved.
- [x] AC2 — Authenticated endpoints are still refused, up front. With either proxy token set and a
      modal judge, `SuiteJudgeRouteError` is raised before anything is synced or billed; its message
      and docstring say the real reason (proxy headers cannot ride a model name) and the ways out
      (an unauthenticated endpoint, or `EVAL_JUDGE_PROVIDER=gemini` / `openrouter`). Existing tests
      for the refusal are updated to the narrowed condition, not deleted.
- [x] AC3 — Reasoning effort. New setting `modal_reasoning_effort: str = ""`
      (`MODAL_REASONING_EFFORT`, documented in `.env.example`). Empty (the default): the agent's
      request is byte-for-byte what it is today — no `reasoning_effort` key at all. Non-empty: the
      modal route's agent model sends that value as `reasoning_effort` (pydantic-ai's
      `openai_reasoning_effort` model setting — confirm against the installed version). Gemini and
      OpenRouter routes are untouched. Unit tests in `tests/unit/decode/agent/test_factory.py`
      (unset → absent; set → present; other providers unaffected) and `test_settings.py`.
- [x] AC4 — Docs. `evals/README.md` (the paragraph that says a modal judge cannot run the suite),
      `running_the_code/05_evals.md` and `.env.example` describe: the keyless OpenAI-compatible
      setup (agent + judge env), that the suite judge works only on an unauthenticated endpoint,
      that such an endpoint has no context-window probe so `COMPACTION_CONTEXT_WINDOW_TOKENS` must
      be set explicitly, that the judge model should be a different and stronger model than the
      agent (`EVAL_JUDGE_MODEL`), and that the Qwen-specific `extra_body` / logprob workarounds do
      not ride the suite judge. ADR-0022 gets an Amendment recording the narrowed refusal.
- [x] AC5 — `make unit-tests` green; `filterwarnings = ["error"]` untouched;
      `evals/regression/thresholds.py` byte-identical; `evals/harness/judges.py` behaviour unchanged
      (G-Eval judges keep their pre-built `ModalJudgeModel`).
- [x] AC6 — [LIVE] On a keyless endpoint, `python -m evals suite --case smoke-read-tool` runs to a
      pass/fail verdict (no `SuiteJudgeRouteError`), and one `decode run` with
      `MODAL_REASONING_EFFORT=low` completes; ids in the log.

## Out of scope
- Carrying Modal proxy headers into the suite judge (needs an Opik API that takes a model object).
- A reasoning-effort knob for the JUDGE; schema-enforcing judge JSON (not needed — see the log).
- Rows for GPT models in `MODEL_CONTEXT_WINDOWS`: the table admits only windows READ from the
  serving endpoint, and this endpoint publishes none. The explicit setting is the supported path.
- Renaming the `modal` provider to something endpoint-neutral.
- Zero token usage from such an endpoint (task 172).

## Log
### [PA] 2026-11-28 19:57 — Grooming (agent-ready)
Filed from the operator's decision to run live evals on ChatGPT models through a local keyless
OpenAI-compatible proxy. Verified read-only on `feat/168-regression-gate-green` @ `481441d`:
the refusal at `evals/harness/test_suite.py:145-150` and its docstring at `:74-81`;
`opik.run_tests(model: Optional[str])` → `LLMJudge` → `models_factory.get(model_name=…)` in the
installed SDK (opik 2.2.36: `evaluation/evaluator.py:525-605`,
`evaluation/suite_evaluators/llm_judge/metric.py:176-290`) — a string only, no model object;
`src/decode/agent/factory.py:101-119` (no model settings on the modal route);
`evals/README.md:46-50` (the paragraph to correct).

Judge validation, same day, repo's real `make_judge()` on the modal route against the proxy, real
rubrics of cases 14, 17 and `no_hallucinated_files`, one clearly correct and one clearly wrong answer
each (23 scoring/CoT requests + 2 for the suite `LLMJudge`):

| Judge model | Calls scored | Valid JSON | Correct verdicts | Notes |
|---|---|---|---|---|
| `gpt-6.2-sol` | 8 | 8/8 | 8/8 (10 or 0 each time) | stable across repeats |
| `gpt-6-luna` | 9 | 9/9 | 7/9 | case 17's CORRECT answer scored 0 and 1 out of 10 with a positive reason — its generated rubric step was poisoned ("score cannot be determined") and G-Eval caches that step per judge |

So the JSON itself is reliable without `response_format` enforcement (no malformed or null scores in
17 calls); the failure is the weaker model's scoring, not parsing. Hence no parsing code in this task
and a docs line instead: judge on `gpt-6.2-sol`, not on the agent's model. `EVAL_JUDGE_MODEL`
overriding `MODAL_ENDPOINT_MODEL` on the modal route was confirmed live in both directions.

Key decision: scope the two `OPENAI_*` variables around `run_tests` rather than (a) seeding Opik's
private `models_factory._MODEL_CACHE` with a `ModalJudgeModel` — works today, but couples to a
private cache key — or (b) exporting them process-wide, which would silently redirect any other
`openai/…` LiteLLM call. The agent itself is unaffected by the two variables: it builds an explicit
`AsyncOpenAI(base_url=…)` client.

### [SWE] 2026-11-28 21:30 — AC1–AC5 implemented; AC6 (live) open
- **AC1** `run_test_suite` wraps `opik.run_tests` in `_modal_suite_judge_environment`: for a modal
  judge with both proxy tokens empty it sets `OPENAI_API_BASE`, `OPENAI_BASE_URL` and a placeholder
  `OPENAI_API_KEY` for that call only and restores each to its previous value or absence, also on
  an exception. `OPENAI_BASE_URL` is set too because LiteLLM 1.80.17 reads it BEFORE
  `OPENAI_API_BASE`, so a pre-existing value would have shadowed the route.
- **AC2** either proxy token set → `SuiteJudgeRouteError` before sync, with the real reason. Beyond
  the AC: a blank `MODAL_ENDPOINT_URL` is also refused up front, so LiteLLM never gets a bare `/v1`.
- **AC3** `MODAL_REASONING_EFFORT` (default empty) → `openai_reasoning_effort` on the modal agent
  model only; empty keeps `settings=None`. It is a free string: the endpoint decides what it accepts.
- **AC4** `evals/README.md`, `running_the_code/05_evals.md`, `.env.example`, ADR-0022 amendment.
- **AC5** `ruff format --check` + `ruff check` clean; unit 3051 passed / 1 skipped; integration
  80 passed / 34 skipped; `thresholds.py` and `judges.py` untouched.
- **Mutation check:** no restore of the environment → 4 tests fail; refusal only when BOTH tokens
  are set → 2 fail; effort not passed to the model → 2 fail.
- **Open:** AC6 needs a live suite run and one `decode run` with `MODAL_REASONING_EFFORT=low`.

### [SWE] 2026-11-28 22:36 — AC6 live check ran; a judge-evidence gap found (→ task 176)
Tree `0af9621`, local Opik, keyless endpoint, agent `gpt-6-luna`, judge `openai/gpt-6.2-sol`.
- `python -m evals suite --case smoke-read-tool` ran to a verdict with no `SuiteJudgeRouteError`:
  suite `decode-regression-suite` v2, report `.decode/evals/suite-reports/20261128-190518-v2.json`.
  The verdict was FAIL (1 of 3 assertions passed) although the answer was correct: the suite judge
  sees only the final answer, so it could not confirm the quote matched the file. That is a defect
  of what the judge is shown, not of this task's routing; filed as task 176.
- `MODAL_REASONING_EFFORT=low decode run "Read note.txt …"` completed; trace
  `01a2238c-8900-7aad-b73f-2e1890c49257` in project `decode-local`.
