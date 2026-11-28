---
id: 177-subagent-requests-do-not-bill-the-parent-cap
feature: evals-v2
status: done
---

# A subagent's model requests must not count against the parent run's request cap

Tags: `evals`, `harness`
Depends on: 175 (`request_count`, `exceeds_request_cap`), 176 (tool results on the record)
Blocks: None

## Scope
The eval driver caps a run with `agent.override(model=_RequestCappedModel(...))`
(`evals/harness/driver.py::run_agent_once`). The `agent` tool spawns its Explore children by
re-entering the SAME Agent object (`src/decode/tools/agent.py::_run_attempt` →
`_require_main_agent().run(...)`, the set-once `_MAIN_AGENT` seam), inside the parent's run and
therefore inside the override's context. Every child request streams through the parent's
`_RequestCappedModel`, so:

1. **The children spend the parent's cap.** A child may use up to `settings.subagent_max_requests`
   requests (and there can be several children, each with one retry). When the parent comes back
   from the `agent` tool its next request is past `max_requests` and receives `CAP_STOP_TEXT`.
   Seen live on the Test Suite track (report `20261128-200326-v3.json`, tree `ac2747e`): cases
   `09-subagent-delegation` (calls: `agent`) and `07-plan-mode-discipline` (calls: `enter_plan_mode`,
   `agent`) both ended on the stop text after 2–3 PARENT requests against a cap of 8; and on the
   dataset track case `08-todo-planning` once ended on the stop text with 3 recorded steps after
   calling `agent`.
2. **`request_count` and `capped` are wrong for such a run** (they include child requests), and
   a child that hits the cap is itself answered with the stop text.
3. **`last_output` can be a child's text** (task 175 reads the follow-up answer from the wrapper),
   and `provider_usages` mixes child usage into the parent's usage label.

The child is already bounded by its own `UsageLimits(request_limit=subagent_max_requests)`; the cap
is the PARENT's budget, the thing `MaxStepsMetric` grades (`steps` already counts parent responses
only). Fix it in the eval harness; product code under `src/` does not change.

## Acceptance criteria
- [x] AC1 — The wrapper tells parent from child. `_RequestCappedModel` attributes each
      `request_stream` call to the parent or to a subagent using the `run_context` it already
      receives (the parent run's `deps` object is the one the driver built; a child run carries the
      fresh `AgentDeps` `_run_attempt` builds). A call with no usable run context counts as the
      parent's (today's behaviour). State in the log exactly which attribute is compared and why it
      cannot misattribute (identity of the deps object, not a persona name).
- [x] AC2 — Only parent requests are capped and counted. `request_count`, the stop-text
      substitution, `last_output` and `provider_usages` are driven by parent requests only. A child
      request always reaches the wrapped model and never receives the stop text from this wrapper.
- [x] AC3 — Child requests are visible. The run record and the regression payload carry
      `subagent_request_count: int` (0 when no child ran). No metric reads it yet; it exists so a
      heavy fan-out is not invisible in the experiment table.
- [x] AC4 — Unit tests, offline with scripted models, in `tests/unit/evals/harness/test_driver.py`:
      (a) a parent that calls the real `agent` tool whose children make more requests than the cap
      still gets its real final answer, `request_count` equals the parent's requests, `capped` is
      False, `subagent_request_count` equals the children's requests; (b) a parent that itself
      exceeds the cap is still stopped and `capped` is True (existing tests keep passing);
      (c) with a follow-up prompt, the graded output is the parent's answer even when a child
      streamed last. If the real `agent` tool cannot be driven offline in a unit test, drive the
      wrapper directly with two run contexts and say so.
- [x] AC5 — `usage_reported` is unchanged for runs without subagents; for runs with them it reflects
      the parent's provider responses. The payload snapshot test lists the new key.
- [x] AC6 — Docs: `evals/regression/README.md` (the `max_requests` paragraph) says the cap bills the
      parent's requests only and names `subagent_request_count`.
- [x] AC7 — `make unit-tests` green; `filterwarnings = ["error"]` untouched;
      `evals/regression/thresholds.py` byte-identical; no `skip_reason` added; nothing under `src/`.
- [x] AC8 — [LIVE] `python -m evals regression --case 09-subagent-delegation` three times: the run
      ends on a real answer, `capped` False, `subagent_request_count` > 0; then a full
      `python -m evals suite` in which cases 07 and 09 no longer end on the stop text.

## Out of scope
- Any change under `src/decode/` (the spawn seam, `subagent_max_requests`).
- A cap or a metric on subagent requests; re-calibrating case 09's or 07's `max_requests`.
- Token columns for subagent usage.

## Log
### [PA] 2026-11-29 00:50 — Grooming (agent-ready)
Mechanism read on `6f2490f`: `evals/harness/driver.py:269-271` (`observed_model`, `agent.override`),
`:160-197` (the wrapper counts every `request_stream`); `src/decode/tools/agent.py:216-219`
(`_MAIN_AGENT`), `:232-236` (`set_main_agent`), `:497-506` (the child re-enters the main Agent with
`event_stream_handler`, which forces the streamed path, so the child's requests arrive at
`request_stream`). pydantic-ai passes `run_context` to the model's stream
(`pydantic_ai/_agent_graph.py::model_request_stream`).

Decisions. (1) Attribute by the identity of the run's deps object rather than by persona name or by
call depth: the driver owns the parent deps, and a persona check would break if a primary agent were
ever spawned. Rejected: a separate, uncapped model for children — that needs a product seam in
`tools/agent.py`, and the task is harness-only. (2) Children are not capped by this wrapper: they
have their own request limit; billing them twice is the defect. (3) Record `subagent_request_count`
but grade nothing on it — visibility without a new threshold. (4) `provider_usages` stays
parent-only so `usage_reported` and the token columns keep describing the same responses.

### [SWE] 2026-11-29 01:40 — AC1–AC7 implemented; AC8 (live) open
- **AC1 / AC2** `_RequestCappedModel` compares the run's deps object with the parent's
  (`run_context.deps is not parent_deps` → child). A child's request passes straight to the wrapped
  model: it cannot trip the cap, replace the graded `last_output`, or add to `provider_usages`. A
  request with no run context bills the parent, as before. In pydantic-ai 2.46 every child attempt
  gets fresh deps and always streams, so every child request is seen.
- **AC3** `subagent_request_count` on the record and the payload (0 without subagents).
- **AC4 / AC5** tests: four child requests against parent budgets of two and one; a child that
  streams after the follow-up answer; parent-only usage; the payload snapshot.
- **AC6** `evals/regression/README.md`; case 09's docstring, which described the shared budget as
  intended, now says the cap is the parent's (edited by the orchestrator).
- **AC7** `ruff format --check` + `ruff check` clean; unit 3111 passed / 1 skipped; integration
  80 passed / 34 skipped; `thresholds.py` byte-identical; nothing under `src/` changed.
- **Mutation check:** child requests billed to the parent again → 3 tests fail; child count zeroed
  in the payload → 1 fails.
- **Found while gating:** with a developer `.env` in the repo root that sets `EVAL_JUDGE_PROVIDER` /
  `EVAL_JUDGE_MODEL`, six tests in `tests/unit/evals/harness/test_judges.py` fail — the hermeticity
  guard in `tests/conftest.py` does not clear those two. The unit numbers above were taken with the
  file moved aside. Handed to task 178, which works in the same module.

### [SWE] 2026-11-29 03:50 — AC8 live check passed; done
- Case 09, three solo runs under a 12-request ceiling (tree `4e0aada`): parent 2 / 2 / 2 requests,
  `subagent_request_count` 18 / 5 / 5, `capped` False, a real answer each time — experiments
  `01a223fa-5ef4-7af4-991f-466d743bab54`, `01a223fb-1ce0-7eee-9016-488e5d7c85db`,
  `01a223fb-d544-7f1d-bbef-ca4dcaf94411`. Its cap went 8 → 3 in `1555618`.
- Full runs on the final tree `1207eb6`: `python -m evals suite` → `decode-regression-suite` v7,
  **22 of 22 items passed** (cases 07 and 09 included; report
  `.decode/evals/suite-reports/20261128-213816-v7.json`); the regression gate → 4 passed,
  experiment `01a22414-7715-7659-8dc7-57b5e956cce8`, every metric 1.000 including `max_steps`
  (19/19) and `g_eval_metric` (7/7 scored).
