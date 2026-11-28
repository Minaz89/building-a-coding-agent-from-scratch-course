"""Regression surface (b): Opik Test Suites — natural-language assertions (ADR-0022 §8; §6 kept).

The deliberate CONTRAST to :mod:`evals.harness.regression`. Surface (a) grades behavior with
deterministic ``BaseMetric`` code + a pytest threshold gate; surface (b) grades the SAME cases against
NATURAL-LANGUAGE quality bars — an LLM judge decides whether the agent's answer "invents no file that
does not exist" or "follows the requested template sections". Same cases, a different judgment style;
the contrast IS the teaching point (ADR-0017 §6).

One case declaration feeds both: ``evals/harness/datasets.py`` registers every case's dataset item
(what the metrics gate) AND its Test Suite item carrying the case's own ``assertion`` (what the judge
reads) in one pass. This module only RUNS the suite: it selects the cases (``--case`` /
``--difficulty``, the same filter surface (a) uses), makes sure the suite it is about to run holds
exactly those items, adapts the regression task fn to the Test Suites ``{"input", "output"}``
contract, and gates on ``result.pass_rate``.

``opik.run_tests`` takes no per-item filter — it runs every item of the suite it is handed — so the
run first RECONCILES ``decode-regression-suite`` to exactly the selected cases
(:func:`evals.harness.datasets.sync_regression_cases`). A FILTERED run therefore bills only its
selection (``--difficulty`` is the cost knob on THIS surface too), an EDITED case is judged once, and
Opik's native suite versions (``v1``, ``v2``…) keep every earlier item set readable
(ADR-0022 Amendment §15).
"""

from __future__ import annotations

import json
import logging
import os
import shlex
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from pydantic_ai.messages import ModelMessage, TextContent, TextPart, UserPromptPart

from decode.config.settings import settings
from evals.harness.driver import truncate_evidence
from evals.harness.judges import MODAL_PROXY_PLACEHOLDER_API_KEY, judge_model, judge_provider
from evals.harness.regression import make_regression_task_fn
from evals.regression.loader import load_cases, runnable_cases, select_cases

if TYPE_CHECKING:
    import opik

    from evals.regression.case import RegressionCase

logger = logging.getLogger(__name__)

# The suite-level pass_rate bar: the fraction of items that must pass for the suite to gate green.
# Below it, ``python -m evals suite`` exits non-zero (ADR-0017 §6). A regression gate wants every item
# green, but NL judges are noisy (ADR-0017 consequences), so the bar is not 1.0 — over the whole
# twenty-case set it absorbs four judge misfires, over a filtered tier proportionally fewer. It stays
# 0.8 in v2 (ADR-0022 §8 changed the SCOPE the bar is applied to, not the bar); tune it from the first
# real full runs, not from a guess.
SUITE_PASS_BAR = 0.8

# Where ``run_tests``' JSON report lands: next to the benchmark's Trial Dirs under the Harness Home's
# ``.decode/`` (already git-ignored) — never Opik's default ``./opik_test_suite_reports/`` at the cwd,
# which would litter the repo root with one untracked file per run.
SUITE_REPORTS_DIR_PARTS = ("evals", "suite-reports")


def suite_report_path(suite_version: str | None) -> Path:
    """The report file for one run: ``<decode_dir>/evals/suite-reports/<UTC stamp>-<version>.json``."""
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    name = f"{stamp}-{suite_version or 'suite'}.json"
    return Path(settings.decode_dir).joinpath(*SUITE_REPORTS_DIR_PARTS, name)


class SuiteSelectionError(Exception):
    """No runnable case matched the suite filter — never a silent empty (but "passing") suite."""


class SuitePassRateError(Exception):
    """The suite ran but its pass rate fell below :data:`SUITE_PASS_BAR` — the gate failed."""


class SuiteJudgeRouteError(Exception):
    """The Test Suite's ``modal`` judge endpoint is missing or configured with proxy tokens.

    ``opik.run_tests`` takes a bare model name, which cannot carry Modal proxy headers. Use an
    unauthenticated endpoint or set ``EVAL_JUDGE_PROVIDER`` to ``gemini`` or ``openrouter``.
    Raised before syncing or billing.
    """


@dataclass(frozen=True)
class SuiteRun:
    """One Test Suite run: the suite version it ran and the ``run_tests`` result it returned.

    The version rides out with the result so the CLI PRINTS the item set the run actually billed —
    the run's most useful breadcrumb, read once from the reconcile rather than guessed at the call site.
    """

    suite_version: str | None
    result: Any
    report_path: Path


# The answer is always shown in full. Tool evidence and Workspace excerpts share one allowance;
# the path-only inventory still tells the judge which files existed after that allowance ran out.
_MAX_JUDGE_EVIDENCE_CHARS = 24_000
_MAX_JUDGE_FILE_CHARS = 4_000
_MAX_EARLIER_CONVERSATION_CHARS = 4_000


def _argument_texts(value: Any) -> Iterator[str]:
    """String values can name a file directly, inside a command, or in a nested argument."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from _argument_texts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _argument_texts(child)


def _named_files(calls: list[dict[str, Any]], files: dict[str, str]) -> set[str]:
    """Recognize literal paths and command arguments, including quoted names and absolute paths."""
    named: set[str] = set()
    for call in calls:
        for text in _argument_texts(call["args"]):
            # Keep the whole value for file tools whose path contains spaces.
            tokens = [text]
            if any(char in text for char in " \t\n;|&<>"):
                words = shlex.shlex(text, posix=True, punctuation_chars=True)
                words.whitespace_split = True
                # An argument such as an edit body need not be valid shell syntax.
                with suppress(ValueError):
                    tokens.extend(words)
            for token in tokens:
                path = PurePosixPath(token)
                if path.as_posix() in files:
                    named.add(path.as_posix())
                elif path.is_absolute():
                    # The snapshot is relative to a temporary root. Prefer the longest matching
                    # suffix so /tmp/.../src/main.py doesn't prioritize a different root main.py.
                    for start in range(1, len(path.parts)):
                        relative = "/".join(path.parts[start:])
                        if relative in files:
                            named.add(relative)
                            break
    return named


def _largest_fitting(upper: int, fits: Callable[[int], bool], *, minimum: int = 0) -> int | None:
    """Find a fitting prefix by bisection; checking its JSON accounts for escaping and indentation."""
    if fits(upper):
        return upper
    if not fits(minimum):
        return None
    low, high = minimum, upper
    while low + 1 < high:
        mid = (low + high) // 2
        if fits(mid):
            low = mid
        else:
            high = mid
    return low


def _suite_output(payload: dict[str, Any]) -> dict[str, Any]:
    """Build the judge's answer and bounded evidence using only observations in the payload."""
    calls = [
        {key: call[key] for key in ("name", "args", "result", "denied")}
        for call in payload["tool_calls"]
    ]
    file_state = payload["file_state"]
    named = _named_files(calls, file_state)
    files: dict[str, str] = {}

    def fits(rows: list[dict[str, Any]], snapshot: dict[str, str]) -> bool:
        # Measure the evidence exactly as Opik renders it, including JSON quoting and field names.
        return (
            len(json.dumps({"tool_calls": rows, "workspace_files": snapshot}, indent=2))
            <= _MAX_JUDGE_EVIDENCE_CHARS
        )

    if not fits(calls, files):
        # Short fields usually identify the action. Keep them whole and reduce the longest fields
        # first, retaining the order and denial status even when a batch has large arguments/results.
        def abbreviate_calls(limit: int) -> list[dict[str, Any]]:
            abbreviated = []
            for call in calls:
                row = dict(call)
                for key in ("name", "args", "result"):
                    value = row[key]
                    if value is None:
                        continue
                    text = (
                        value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
                    )
                    cut = truncate_evidence(text, limit)
                    if cut != text:
                        row[key] = cut
                abbreviated.append(row)
            return abbreviated

        limit = _largest_fitting(
            _MAX_JUDGE_EVIDENCE_CHARS, lambda n: fits(abbreviate_calls(n), files)
        )
        if limit is None:
            # Even the call headers and markers can exceed the budget (parallel calls in one
            # response). One explicit omission marker accounts for the tail of the list.
            smallest = abbreviate_calls(0)

            def prefix(count: int) -> list[dict[str, Any]]:
                last = dict(smallest[count - 1])
                last["name"] += f" … [truncated: {len(calls) - count} subsequent tool calls]"
                return [*smallest[: count - 1], last]

            # One minimal call always fits. Annotate the last real call instead of inventing one.
            count = _largest_fitting(len(calls) - 1, lambda n: fits(prefix(n), files), minimum=1)
            calls = prefix(count or 1)
        else:
            calls = abbreviate_calls(limit)

    def file_excerpt(path: str, content: str) -> str | None:
        limit = _largest_fitting(
            min(len(content), _MAX_JUDGE_FILE_CHARS),
            lambda n: fits(calls, {**files, path: truncate_evidence(content, n)}),
        )
        return None if limit is None else truncate_evidence(content, limit)

    output = {"answer": payload["output"], "tool_calls": calls, "workspace_files": files}
    paths = sorted(file_state, key=lambda path: (path not in named, path))
    for i, path in enumerate(paths):
        excerpt = file_excerpt(path, file_state[path])
        if excerpt is None:
            output["workspace_files_omitted"] = paths[i:]
            break
        files[path] = excerpt
    return output


def _earlier_conversation(messages: list[ModelMessage]) -> str:
    """The seeded user and assistant text in order, oldest first to retain the early recall fact."""
    turns: list[str] = []
    for message in messages:
        for part in message.parts:
            if isinstance(part, UserPromptPart):
                content = [part.content] if isinstance(part.content, str) else part.content
                texts = [
                    item.content if isinstance(item, TextContent) else item
                    for item in content
                    if isinstance(item, str | TextContent)
                ]
                if texts:
                    turns.append("User: " + "\n".join(texts))
            elif isinstance(part, TextPart):
                turns.append("Assistant: " + part.content)
    return truncate_evidence("\n".join(turns), _MAX_EARLIER_CONVERSATION_CHARS)


def make_suite_task_fn(
    cases_by_id: dict[str, RegressionCase],
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Adapt the regression task fn to the Test Suite ``{"input", "output"}`` contract (ADR-0022 §20).

    Reuse :func:`evals.harness.regression.make_regression_task_fn` so the suite judges the same run
    as surface (a). The judge needs observed tool results and Workspace files to check the answer
    against its sources. Input carries the prompts and seeded turns the agent received. Keep the
    expectation and grader metadata out of both: leaking them would let the judge grade by the
    expected answer. Opik supplies the assertions separately.
    """

    def suite_task(item: dict[str, Any]) -> dict[str, Any]:
        case = cases_by_id[item["case_id"]]
        judge_input: dict[str, str] = {}
        build_seed = case.message_history
        if build_seed is not None:
            # Capture the very seed the runner consumes, after fixture setup. Rebuilding a history
            # for the judge could produce different input or repeat a failed setup.
            def capture_seed() -> list[ModelMessage]:
                messages = build_seed()
                judge_input["earlier_conversation"] = _earlier_conversation(messages)
                return messages

            case = replace(case, message_history=capture_seed)
        regression_task = make_regression_task_fn({case.id: case})
        payload = regression_task({"case_id": case.id})
        judge_input["prompt"] = case.prompt
        if case.followup_prompt is not None:
            judge_input["followup_prompt"] = case.followup_prompt
        return {"input": judge_input, "output": _suite_output(payload)}

    return suite_task


@contextmanager
def _modal_suite_judge_environment(endpoint_url: str) -> Iterator[None]:
    """Route Opik's bare model name through LiteLLM's OpenAI env settings for one suite call."""
    base_url = f"{endpoint_url}/v1"
    overrides = {
        "OPENAI_API_BASE": base_url,
        # LiteLLM checks OPENAI_BASE_URL before OPENAI_API_BASE.
        "OPENAI_BASE_URL": base_url,
        "OPENAI_API_KEY": MODAL_PROXY_PLACEHOLDER_API_KEY,
    }
    previous = {name: os.environ.get(name) for name in overrides}
    try:
        os.environ.update(overrides)
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def run_test_suite(
    *,
    case_id: str | None = None,
    difficulty: str | None = None,
    client: opik.Opik | None = None,
) -> SuiteRun:
    """Run the selected cases' Test Suite and return it with its result (ADR-0022 §8).

    Selects the runnable cases the filters name, upserts them through
    :func:`~evals.harness.datasets.sync_regression_cases` — which reconciles the suite to exactly
    that selection — and calls ``opik.run_tests`` on it.

    The run is SERIAL by construction (``worker_threads=1``): each item drives the REAL agent
    host-native through the process-global ``bash`` executor seam, so two concurrent items would clash
    — the same reason surface (a) runs ``evaluate(task_threads=1)``. Returns the :class:`SuiteRun`
    carrying the suite version and the result (whose ``pass_rate`` the gate reads).

    The assertion judge runs on :func:`~evals.harness.judges.judge_model` — the same
    ``EVAL_JUDGE_PROVIDER`` / ``EVAL_JUDGE_MODEL`` routing surface (a) uses — passed to ``run_tests``
    as its ``model``. A ``modal`` suite judge requires an unauthenticated endpoint (ADR-0022 §19).
    """
    import opik

    from evals.harness.datasets import sync_regression_cases

    modal_endpoint_url = settings.modal_endpoint_url if judge_provider() == "modal" else None
    if modal_endpoint_url is not None:
        if (
            settings.modal_proxy_token_id.get_secret_value()
            or settings.modal_proxy_token_secret.get_secret_value()
        ):
            raise SuiteJudgeRouteError(
                "the Test Suite's assertion judge takes a bare model name and cannot carry Modal "
                "proxy headers. Use an unauthenticated endpoint or set EVAL_JUDGE_PROVIDER=gemini "
                "or EVAL_JUDGE_PROVIDER=openrouter."
            )
        if not modal_endpoint_url.strip():
            raise SuiteJudgeRouteError(
                "set MODAL_ENDPOINT_URL to the bare URL of an unauthenticated endpoint for the "
                "Test Suite's modal judge."
            )
    all_cases = load_cases()
    selected = runnable_cases(select_cases(all_cases, case_id=case_id, difficulty=difficulty))
    if not selected:
        raise SuiteSelectionError(
            f"no runnable regression case matched (case={case_id!r}, difficulty={difficulty!r}); "
            f"{len(all_cases)} case(s) available."
        )

    client = client or opik.Opik()
    surfaces = sync_regression_cases(selected, client=client)
    task = make_suite_task_fn({case.id: case for case in all_cases})
    report_path = suite_report_path(surfaces.suite_version)
    model = judge_model()
    judge_environment = (
        _modal_suite_judge_environment(modal_endpoint_url)
        if modal_endpoint_url is not None
        else nullcontext()
    )
    with judge_environment:
        result = opik.run_tests(
            test_suite=surfaces.suite,
            task=task,
            worker_threads=1,
            model=model,
            report_output_path=str(report_path),
        )
    return SuiteRun(suite_version=surfaces.suite_version, result=result, report_path=report_path)


def assert_pass_rate(pass_rate: float, bar: float = SUITE_PASS_BAR) -> None:
    """Raise :class:`SuitePassRateError` when ``pass_rate`` is below ``bar`` — the suite gate (§6).

    Split from the CLI so the gate logic is unit-testable without an Opik run: the CLI turns the raise
    into a non-zero exit.
    """
    if pass_rate < bar:
        raise SuitePassRateError(f"test-suite pass rate {pass_rate:.0%} is below the bar {bar:.0%}")
