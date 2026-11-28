---
id: 172-usage-less-provider-compaction
feature: fix-compaction
status: done
---

# A provider that reports no token usage must still compact — and case 16 must prove compaction fired

Tags: `compaction`, `evals`
Depends on: None
Blocks: the live half of task 168 (AC5, AC7) on any OpenAI-compatible endpoint that omits `usage`

## Scope
Some OpenAI-compatible endpoints answer every request with `usage` 0/0/0 (seen live on a local
ChatGPT-subscription proxy, streamed and non-streamed). decode treats "no usage" as "nothing to do",
and that silence hides two defects:

1. **Auto-compaction never fires.** `agent/loop.py::_leg_input_tokens` returns `0` when no
   `ModelResponse` carries populated usage, and `context/compaction.py::should_compact` treats `0` as
   "don't fire" (ADR-0006 §3). On such a provider a long session grows until the endpoint rejects it.
2. **Regression case 16 (`compaction_survival`) passes vacuously.** Its only metric is
   `OutputContainsMetric`; with the whole seeded history still in context the model recalls the fact
   whether or not compaction ran. The payload already carries `compaction_events`, and the driver
   docstring says the case "reads it to prove firing" — but no metric reads it.

The token columns (`input_tokens` / `output_tokens` in the payload) also read `0` with nothing saying
the provider reported none.

Fix: (a) when a leg ends and no response in the history reports usage, the occupancy gauge falls back
to the existing coarse estimate (`estimate_history_tokens`) so the trigger can fire; (b) case 16 gets a
mechanical metric that fails unless compaction fired; (c) the payload says whether usage was reported.
A provider that DOES report usage must behave exactly as today.

## Acceptance criteria
- [x] AC1 — Fallback gauge. After a leg, when the history holds at least one `ModelResponse` and none
      has `usage.input_tokens > 0`, `AgentTurnHandler.last_input_tokens` equals
      `estimate_history_tokens(message_history)`. When any response reports usage, the value is
      exactly what it is today (the last populated response's `input_tokens + cache_read_tokens`) —
      the estimate never replaces or raises a provider number. Empty history → `0`. Unit tests in
      `tests/unit/decode/agent/test_loop.py` for all three.
- [x] AC2 — The trigger fires on the fallback. With a usage-less scripted model, a history whose
      estimate crosses `reserve_threshold(window, reserve)` and compaction wired, the cascade fires
      (a `ContextCompacted` / `ContextMicrocompacted` event is emitted). `should_compact` itself is
      unchanged: `input_tokens == 0` still means "don't fire". Unit test next to the existing
      `test_enable_compaction_wires_the_cascade_and_records_the_firing`
      (`tests/unit/evals/harness/test_driver.py`) or in `test_loop.py`.
- [x] AC3 — Case 16 proves firing. A new mechanical metric in `evals/harness/metrics.py`
      (`CompactionFiredMetric`, score name `compaction_fired`) scores 1.0 when the payload's
      `compaction_events >= 1`, else 0.0 with a reason naming the count; case 16 binds it next to
      `OutputContainsMetric`. Unit tests in `tests/unit/evals/harness/test_metrics.py` (fired / not
      fired / key absent). The offline case test
      (`tests/unit/evals/regression/test_cases_grounding.py::test_compaction_survival_runs_green_offline`)
      is updated honestly: the scripted model's stub usage is populated and below the trigger, so
      offline the new metric scores 0.0 — the test asserts that explicitly and asserts the other
      metrics score 1.0; it must not fake a firing. The case docstring is corrected to match.
- [x] AC4 — Usage is labelled. The eval run record and the regression payload carry
      `usage_reported: bool` — `False` when the run produced at least one `ModelResponse` and none
      reported usage, `True` otherwise. `input_tokens` / `output_tokens` stay the provider's numbers
      (`0` when it reported none); they are NOT filled with an estimate. Unit tests in
      `tests/unit/evals/harness/test_driver.py` and `test_regression.py`.
- [x] AC5 — ADR. `docs/adr/0018-compaction-cut-points-token-source-and-provider-seam-summarizer.md`
      gains an Amendments section recording that the estimate now also seeds the gauge when the
      provider reports no usage at all, why (a silent provider must not disable compaction), and
      that it can only understate. ADR-0006 gets a one-line pointer if its §3 text contradicts it.
- [x] AC6 — `make unit-tests` green; `filterwarnings = ["error"]` untouched;
      `evals/regression/thresholds.py` byte-identical; no `skip_reason` added to any case.
- [x] AC7 — [LIVE] On the usage-less endpoint, `python -m evals regression --case 16-compaction-survival`
      records `compaction_fired = 1.0` and `output_contains_deploy_token = 1.0`; experiment id in the log.

## Out of scope
- Estimating the token COLUMNS, cost, or the TUI's cumulative totals for a usage-less provider.
- A better estimator than `chars // 4`; per-model tokenizers.
- The judge / Test Suite route on such an endpoint (task 173).
- Any change to thresholds or to other cases.

## Log
### [PA] 2026-11-28 19:57 — Grooming (agent-ready)
Filed from the operator's decision to run the live evals on ChatGPT models through a local
OpenAI-compatible proxy. Verified read-only on `feat/168-regression-gate-green` @ `481441d`:
`src/decode/agent/loop.py:66-80` (`_leg_input_tokens` → `0` with no populated usage) and `:430`
(the one assignment after a leg); `src/decode/context/compaction.py:100-111` (`should_compact`);
`evals/harness/driver.py:275-287` (token sums) and `:205-212` (`compaction_events`);
`evals/harness/regression.py:255-259` (payload); `evals/regression/cases/compaction_survival.py:86-88`
(one metric). The proxy's zero usage was seen on 23 live judge calls the same day
(`Usage(completion_tokens=0, prompt_tokens=0, total_tokens=0)`).

Key decisions. (1) Fallback estimate in the product rather than "case 16 fails loudly and stays red":
a loud failure alone would be honest but leaves the product unable to compact on such a provider, and
leaves the gate permanently red there. Both halves are needed — the metric makes the case honest, the
fallback makes it pass for a real reason. (2) The estimate is used ONLY when no response reports
usage, never as `max(provider, estimate)`: ADR-0018 §4's rule that the estimate never inflates a
provider number stays intact. (3) Token columns stay `0` plus a `usage_reported` flag rather than an
estimate: an estimated column next to provider-counted columns in the same Opik experiment table
would be compared as if it were the same currency. (4) The offline case test records the new metric
as 0.0 instead of forcing a firing, because the scripted model reports (small) usage and so is not
the usage-less situation; AC2 covers the firing with a usage-less scripted model.

### [SWE] 2026-11-28 20:50 — AC1–AC6 implemented; AC7 (live) open
- **AC1** `agent/loop.py::_leg_input_tokens`: the last response with `input_tokens > 0` wins exactly as
  before (`input + cache_read`); only when the history holds responses and none reports input usage
  does it return `estimate_history_tokens(messages)`; no response → `0`. `should_compact` is untouched.
- **AC2** a usage-less leg that crosses the threshold now emits `ContextMicrocompacted`; a full
  compaction on a usage-less provider keeps a non-zero gauge on the next leg.
- **AC3** `CompactionFiredMetric` (`compaction_fired`) bound on case 16. Offline it scores 0.0 (the
  scripted model reports ~50 input tokens, below the trigger) and the test says so.
- **AC4** `usage_reported` on the run record and the payload. It is read from the provider streams,
  not from the final history, whenever a run is seeded, compacting or capped: a seeded response, the
  cap's synthetic stop answer, or a compaction cut would otherwise mislabel the run. For that the
  driver's `_RequestCappedModel` now also observes usage and accepts `max_requests=None`.
  Output-only usage counts as reported.
- **AC5** ADR-0018 Amendments; ADR-0006 §3 pointer (its text said unpopulated usage suppresses both
  tiers); glossary and `evals/regression/README.md` name the new metric and key.
- **Comments:** docstrings and comments around the gauge that stated the old rule were shortened to
  the new one and now point at the ADR for the rationale.
- **AC6** `ruff format --check` + `ruff check` clean; unit 3037 passed / 1 skipped; integration
  80 passed / 34 skipped; `thresholds.py` byte-identical; no `skip_reason` added.
- **Mutation check:** fallback → `return 0`, metric → always 1.0, `usage_reported` → always `True`:
  each made exactly one new test fail.
- **Open:** AC7 needs a live run on the usage-less endpoint. Case 16 proves recall and a compaction
  event in the same run; the cascade runs at would-stop, so it does not prove recall on a LATER turn.

### [SWE] 2026-11-28 23:10 — AC7 live check passed (after task 175); done
On tree `4ccdffa` the first live run already showed `compaction_fired` 1.0 on the usage-less
endpoint (experiment `01a2237f-8eab-7493-a171-e6f3623cb6f5`), but recall scored 0.0: the model
declined to repeat a "deploy token", and the cascade had fired after the answer. Task 175 fixed
both; its three runs (ids in its log) score both metrics 1.0.
