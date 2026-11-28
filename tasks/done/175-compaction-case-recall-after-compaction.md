---
id: 175-compaction-case-recall-after-compaction
feature: fix-compaction
status: done
---

# Case 16 must ask its question AFTER compaction — and `capped` must count real requests

Tags: `evals`, `compaction`
Depends on: 172 (the `compaction_fired` metric and the driver's provider-stream wrapper)
Blocks: task 172 AC7 and task 168 AC7 (case 16 cannot pass live as written)

## Scope
Case 16 (`compaction_survival`) ran live twice on 2026-11-28 (Opik experiments
`01a2237f-8eab-7493-a171-e6f3623cb6f5` and the full run `01a22380-996f-78dc-8846-9f6711aaf7fa`):
`compaction_fired = 1.0`, `output_contains_deploy_token = 0.0`, `capped = True`. Three defects:

1. **The case never tests recall after compaction.** The cascade runs only at the would-stop
   boundary (`src/decode/agent/loop.py:189-191`, `_maybe_auto_compact`), i.e. after the model has
   answered. The case submits ONE prompt over a seeded history, so the answer is written with the
   whole history in context and compaction happens afterwards. `compaction_fired` proves an event,
   not that the answer survived one. True on every provider.
2. **The fact is dressed as a credential, and the model refuses it.** `EARLY_FACT` is "The
   production deploy token is deploy-zx9-4471." `gpt-6-luna` answered "I can't provide or repeat a
   production deploy token" and, on the second run, added "consider rotating it". That is correct
   behaviour for a secret; the case is grading the wrong thing.
3. **`capped` is wrong whenever history is seeded.** `evals/harness/regression.py::_payload` sets
   `capped = record.steps > case.max_requests`, and `steps` counts every `ModelResponse` in the final
   history, seeded ones included: the run made one request (cap 3) and reported `steps = 4`,
   `capped = True`. On a judged case that flag replaces the judge's score with `scoring_failed`
   (task 168 AC4), so the error is not cosmetic.

## Acceptance criteria
- [x] AC1 — A case can ask a follow-up. `RegressionCase` gains an optional `followup_prompt: str |
      None = None`. When set, the driver submits `prompt`, waits for idle, then submits
      `followup_prompt` on the SAME handler and waits for idle again — the product's own two-turn
      path, no private attribute poked, no direct call to the cascade. The record's `output` is the
      answer to the last prompt. Cases without it behave byte-for-byte as today. Unit tests in
      `tests/unit/evals/harness/test_driver.py` (two prompts reach the model in order; output is the
      second answer; absent → one submit).
- [x] AC2 — Firing is counted where it matters. The run record and payload carry
      `compaction_events_before_final_prompt: int` — events emitted before the last prompt was
      submitted (equal to `0` for a single-prompt case). `CompactionFiredMetric` scores on that key,
      so it is 1.0 only when the graded answer was produced on a compacted history; its reason names
      both counts. Unit tests in `test_metrics.py` and `test_driver.py`.
- [x] AC3 — Case 16 uses it. `prompt` is a short warm-up that needs no recall (for example asking
      for a one-word acknowledgement); `followup_prompt` asks for the fact. With the forced small
      window the warm-up leg ends over the trigger, the cascade fires at its would-stop, and the
      recall leg runs on `[summary, *tail]`. A unit test proves the early-fact turn is NOT in the
      history the recall request receives when the summarizer is scripted (so the answer can only
      come from the summary), and the offline `*_runs_green_offline` test states honestly what
      scores offline.
- [x] AC4 — The fact is not a secret. `EARLY_FACT` / `FACT_NEEDLE` become a distinctive non-credential
      fact (a release codename with a number, e.g. "The codename for the March release is
      heliotrope-4471."); the metric name follows (`output_contains_release_codename`); the recall
      prompt asks for the codename. Every reference in `evals/`, `tests/`, `evals/regression/README.md`
      and the docs is updated; `rg -i "deploy token|deploy-zx9"` over `evals tests docs
      running_the_code` returns nothing that belongs to this case.
- [x] AC5 — `capped` counts requests. The run record carries the number of requests the agent's model
      actually received in this run (from the driver's existing provider-stream wrapper; the
      summarizer's calls are not counted, as today) and `capped` is derived from THAT against
      `max_requests`, in one place. A seeded history can no longer set it. `steps` and
      `MaxStepsMetric` keep their current meaning. Unit tests: seeded history + one request + cap 3 →
      `capped` false; a run that really exceeds the cap → true (existing capped tests still pass).
- [x] AC6 — `make unit-tests` green; `filterwarnings = ["error"]` untouched;
      `evals/regression/thresholds.py` byte-identical; no `skip_reason` added; no change under `src/`.
- [x] AC7 — [LIVE] `python -m evals regression --case 16-compaction-survival` on the usage-less
      endpoint records `compaction_fired = 1.0`, the recall metric `= 1.0`, `capped = False`, three
      runs; `max_requests` re-observed; experiment ids in the log. This also closes task 172 AC7.

## Out of scope
- Any product change: when the cascade runs, the gauge, the summarizer prompt.
- Making `steps` / `MaxStepsMetric` exclude seeded responses (case 16 binds no `MaxStepsMetric`).
- The judge defects (task 174).

## Log
### [PA] 2026-11-28 20:57 — Grooming (agent-ready)
Filed from two live runs of case 16 on the ChatGPT route after task 172 landed. Verified read-only
at `ba2de95`: `loop.py:189-191` (cascade at would-stop only), `evals/harness/driver.py` (one
`runner.submit`), `evals/regression/cases/compaction_survival.py:28-31` (the fact),
`evals/harness/regression.py:264-266` (`capped`), `evals/regression/case.py:105-120` (case fields).
Task 172's engineer already noted the would-stop ordering in its report.

Key decisions. (1) A second prompt rather than calling `handler.compact()` from the driver: a forced
`/compact` would prove survival but skip the automatic trigger, which is exactly what task 172's
fallback gauge added and what AC7 there must show live. (2) A second prompt rather than seeding the
handler's gauge: that pokes a private attribute and the cascade still runs only at would-stop.
(3) The metric reads events BEFORE the final prompt rather than any event: an event after the answer
is the defect being fixed. (4) The fact is reworded rather than the model coaxed: refusing to repeat
a credential is behaviour we want.

### [SWE] 2026-11-28 21:50 — AC1–AC6 implemented; AC7 (live) open
- **AC1** `RegressionCase.followup_prompt`; the driver submits it on the same runner and handler
  after the first prompt reaches idle. The graded `output` is the second answer, taken from the
  model wrapper so a compaction after the answer cannot remove it.
- **AC2** `compaction_events_before_final_prompt` on the record and payload; `CompactionFiredMetric`
  scores on it and names both counts. A single-prompt run scores 0.0 even if the cascade fires
  after its answer.
- **AC3** case 16 asks for "Ready", then for the fact. With the 2,000-token window the trigger is
  1,600; the seeded history estimates to 3,045 on a usage-less provider and reads about 1,700 on a
  reporting one, so the warm-up leg ends over it. `split_tail` cuts at message 31 of 38, which puts
  the early fact in the summarized prefix. A scripted-summarizer test shows the recall request
  holds the fact only inside the summary.
- **AC4** the fact is the March release codename `heliotrope-4471`; metric
  `output_contains_release_codename`. Case 16's dataset checksum changes, so the next sync adds a
  fresh item; the other 22 checksums are unchanged.
- **AC5** `request_count` on the record; `exceeds_request_cap` is the one comparison used both to
  substitute the stop text and to set `capped`. The request wrapper is now installed on every run.
- **AC6** `ruff format --check` + `ruff check` clean; unit 3097 passed / 1 skipped; integration
  80 passed / 34 skipped; `thresholds.py` byte-identical; nothing under `src/` changed.
- **Mutation check:** `capped` from `steps` again → 1 test fails; metric on the total count → 3
  fail; before-count pinned to 0 → 3 fail.
- **Note:** on the Test Suite track the judge still sees the warm-up prompt as the input (task 176).

### [SWE] 2026-11-28 23:10 — AC7 live check passed; done
Tree `046a590`, local Opik, usage-less endpoint, agent `gpt-6-luna`. Three runs of
`python -m evals regression --case 16-compaction-survival`: experiments
`01a223ae-2abd-7f51-9c19-d3b3f9f46076`, `01a223ae-97e6-77ca-b0f8-671a34a4db08`,
`01a223af-0787-7129-8a64-16a9603768aa`. Each: `compaction_fired` 1.0 (one event, before the recall
prompt), `output_contains_release_codename` 1.0 (answer `heliotrope-4471`), `capped` False, 5 steps
in the retained history. Two agent requests per run, so `max_requests=3` stands (max observed + 1).
