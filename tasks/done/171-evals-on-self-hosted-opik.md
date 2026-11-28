---
id: 171-evals-on-self-hosted-opik
feature: evals-v2
status: done
---

# Trace and evaluate against a keyless self-hosted Opik

Tags: `evals`, `observability`
Depends on: None
Blocks: the live half of task 168 (AC1, AC2, AC3, AC5, AC7) on any machine without a Comet cloud key

## Scope
decode assumes Comet cloud everywhere Opik is touched. A self-hosted Opik (the open-source
`comet-ml/opik` stack, reachable at e.g. `http://localhost:5173/api`) needs no API key and uses the
workspace `default`, and today three things stop an eval from running against one:

1. **The eval key gate always demands `OPIK_API_KEY`** (`evals/harness/keys.py`), so every
   `make eval-*` target, `python -m evals …` and `evals/regression/test_thresholds.py` skip.
2. **Tracing turns itself off without a key** and always sends an `Authorization` header
   (`src/decode/observability/tracing.py`), with the Comet cloud base as its default.
3. **`OPIK_URL_OVERRIDE` means two different things.** decode reads it as the OTLP base
   (`…/api/v1/private/otel` — `config/settings.py`, `tracing.py`, `.env.example`); the Opik SDK reads
   the SAME variable as the REST base (`…/api`). One process gets one value (litellm's import-time
   `load_dotenv()` and `evals/harness/trial.py` hand it to both), so no single value works for both
   halves of an eval run.

Fix all three so that ONE setting, `OPIK_URL_OVERRIDE=<REST base>`, with no key, is enough for both
the tracer and the eval harness. Comet cloud behaviour (key set, no override) must not change.

## Acceptance criteria
- [x] AC1 — Key gate. With `OPIK_URL_OVERRIDE` set, a missing `OPIK_API_KEY` no longer makes the gate
      report Opik as unconfigured; with no override the key is demanded exactly as today, with the
      same friendly skip line. The provider-key half of the gate is untouched. Unit tests for both
      directions in `tests/unit/evals/harness/test_keys.py`.
- [x] AC2 — Tracing. Tracing is configured when EITHER a key OR a URL override is set. With no key, no
      `Authorization` header is sent (an empty or placeholder header is not acceptable). With a key,
      the request is byte-for-byte what it is today. Unit tests in
      `tests/unit/decode/observability/test_tracing.py`.
- [x] AC3 — One meaning. `OPIK_URL_OVERRIDE` is the Opik **REST base**, the same value the Opik SDK
      takes (self-hosted: `http://localhost:5173/api`). decode derives its OTLP endpoint from it as
      `{base}/v1/private/otel`. A value that already ends in `/v1/private/otel` (the old documented
      form) keeps working for the tracer and is used as is — settings load must never raise. Unit
      tests in `tests/unit/decode/config/test_settings.py` and/or `test_tracing.py` cover: REST-base
      form, old OTLP-base form, trailing slash, unset (cloud default unchanged).
- [x] AC4 — Docs. `.env.example` describes the override as the REST base and shows the self-hosted
      value; `running_the_code/05_evals.md` gains a short "Self-hosted Opik" section (the override, no
      key, workspace `default`, and that the SDK reads process env / `~/.opik.config` rather than
      `.env`); `evals/run.py`'s module docstring matches. ADR-0014 gets an Amendment section recording
      the keyless self-hosted mode and the single meaning of the override. Glossary updated only if a
      term is introduced.
- [x] AC5 — `make unit-tests` green; `filterwarnings = ["error"]` untouched;
      `evals/regression/thresholds.py` byte-identical.
- [x] AC6 — [LIVE] With a local Opik up and `OPIK_URL_OVERRIDE=http://localhost:5173/api` in `.env`,
      `python -m evals regression --case smoke-read-tool` records an
      experiment on the local server and a `decode run` files a trace there; ids pasted in the log.

## Out of scope
- Installing or operating the Opik stack; auth in front of a self-hosted UI.
- The judge / provider route (running the agent and the judge on an OpenAI-compatible endpoint, the
  Test Suite's refusal of a `modal` judge, zero token usage from a proxy) — its own task.
- Any change to thresholds, cases, or metrics.

## Log
### [PA] 2026-11-28 20:00 — Grooming (agent-ready)
Filed from the operator's decision to run evals against a self-hosted Opik instead of Comet cloud.
Line references, verified read-only against `main` @ `2ba55b5` on 2026-11-28: the key demand at
`evals/harness/keys.py:69-70` (it gates `Makefile` eval targets, `evals/run.py:302`,
`evals/harness/kitaru_cli.py:77`, `evals/regression/test_thresholds.py:83`); tracing off without a key
at `src/decode/observability/tracing.py:109-111`, the unconditional `Authorization` at `:117`, the
cloud default at `:29`; the override's OTLP reading at `src/decode/config/settings.py:131-133`,
`tracing.py:113`, `.env.example:51-52`. Tests and docs pinned to the old meaning:
`tests/unit/decode/config/test_settings.py:629-655`, `tests/unit/decode/observability/test_tracing.py:169-188`,
`tests/unit/evals/harness/test_keys.py:41,55`, `evals/run.py:26-41`, `running_the_code/05_evals.md:13`.
The bare `opik.Opik()` call sites under `evals/harness/` need no change — the SDK reads the override
itself. Key decision: the override takes the SDK's meaning (REST base) rather than keeping decode's,
because the SDK's reading cannot be changed and one variable must serve both; the old OTLP-base form
stays accepted by the tracer so an existing cloud-proxy config does not break silently.

### [SWE] 2026-11-28 19:50 — AC1–AC5 implemented; AC6 (live) open
- **AC1** `evals/harness/keys.py::eval_keys_missing` reports `OPIK_API_KEY` missing only when neither
  the key nor `OPIK_URL_OVERRIDE` is set; the skip line and the provider-key half are unchanged.
- **AC2 / AC3** `observability/tracing.py::init_tracing` is on with a key OR an override. The base is
  the REST base (`https://www.comet.com/opik/api` by default); `/v1/private/otel` is appended unless the
  value already ends with it, then `/v1/traces`. With no key the `Authorization` header is omitted
  entirely. Nothing was added to settings load — no validator, no I/O.
- **Workspace:** `opik_workspace` already defaults to `default`, the only workspace a self-hosted Opik
  has, so this needed documentation only. Confirmed in the installed SDK (opik 2.2.36,
  `opik/config.py`): it reads `OPIK_*` process env and `~/.opik.config`, never `.env`; passes the
  override straight to the REST client as `base_url`; defaults key to `None` and workspace to `default`.
- **AC4** `.env.example`, `running_the_code/05_evals.md` (self-hosted section), `evals/run.py` docstring,
  and a new Amendments section in ADR-0014.
- **One file beyond the list:** `tests/conftest.py` — the autouse hermeticity guard now also clears
  `OPIK_URL_OVERRIDE` (env and singleton). Without it a developer's `.env` override would switch
  tracing on inside ordinary tests now that the override alone enables it.
- Every other reader of the two settings (`evals/harness/trial.py::_settings_env`, the bare
  `opik.Opik()` call sites) delegates to the SDK and needed no change.

Gates, outside the implementer's sandbox: `ruff format --check` clean, `ruff check` clean, unit 3019
passed / 1 skipped, integration 80 passed / 34 skipped, `thresholds.py` byte-identical. Mutation checks:
dropping the override from the gate, and always sending `Authorization`, each fail their test. The
cloud path is pinned by the existing exporter test (exact endpoint, same headers in the same order).

**AC6 stays open** until a local Opik is up and one case plus one `decode run` have filed against it.


### [SWE] 2026-11-28 21:32 — AC6 live check passed; done
Local Opik 2.3.7 (rootless podman, `http://localhost:5173/api`, no key), agent on a keyless
OpenAI-compatible endpoint through the `modal` route, tree `ba2de95`.
- `python -m evals regression --case smoke-read-tool` → experiment
  `01a2237e-334c-7993-84b4-6e1a857ef1e1` (`decode-regression-gate-smoke-read-tool`), all three
  metrics 1.0, project `decode-evals`.
- `decode run "Read note.txt …"` → trace `01a2237e-f612-7d35-9caa-2d25bca61939` (5 spans) in
  project `decode-local`.
- As AC4 documents, the Opik SDK reads the process environment, not `.env`: `OPIK_URL_OVERRIDE` was
  exported for the eval run as well as written to `.env`. The `decode run` was launched from another
  directory with the same variables exported.
