"""Offline tests for the Opik Test Suites regression surface (ADR-0022 §8; ADR-0017 §6).

No infra, no keys: ``opik.run_tests`` and the client's ``get_or_create_test_suite`` are mocked. The
tests cover the case selection (``--case`` / ``--difficulty``, skip-guarded cases excluded), the
content-versioned suite name a run registers (the same one ``sync --regression`` resolves), the
``{"input", "output"}`` adapter (and that it never
leaks an expected answer into the judge's input or output), the serial run wiring, and the pass-rate gate.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import pytest
from pydantic import SecretStr
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    SystemPromptPart,
    TextContent,
    TextPart,
    ToolReturnPart,
    UserPromptPart,
)
from pytest_mock import MockerFixture

from decode.config.settings import settings
from evals.harness import test_suite
from evals.harness.datasets import REGRESSION_SUITE_NAME
from evals.harness.test_suite import (
    SUITE_PASS_BAR,
    SuiteJudgeRouteError,
    SuitePassRateError,
    SuiteSelectionError,
    assert_pass_rate,
    make_suite_task_fn,
    run_test_suite,
)
from evals.regression.case import RegressionCase

_OPENAI_ENV_VARS = ("OPENAI_API_BASE", "OPENAI_BASE_URL", "OPENAI_API_KEY")


@pytest.fixture(autouse=True)
def _gemini_judge(mocker):
    """Pin the judge route to gemini: a developer's ``.env`` (``LLM_PROVIDER=modal``) must not decide
    whether ``run_test_suite`` refuses to run — the modal-route test flips it explicitly."""
    mocker.patch("evals.harness.test_suite.judge_provider", return_value="gemini")
    mocker.patch("evals.harness.test_suite.judge_model", return_value="gemini/gemini-3.8-flash")


def _case(case_id: str, prompt: str = "do the thing", **overrides: object) -> RegressionCase:
    """A minimal case standing in for a real one — the suite surface reads id / prompt / tier."""
    fields: dict[str, object] = {
        "id": case_id,
        "prompt": prompt,
        "fixture": lambda _w: None,
        # the suite surface never scores with these; one is enough to construct
        "metrics": [object()],
        "difficulty": "easy",
        "description": "Tests that it behaves.",
        "symptom": "harness invariant: it behaves.",
        "assertion": "The response behaves.",
    }
    fields.update(overrides)
    return RegressionCase(**fields)  # type: ignore[arg-type]


# --- the {"input", "output"} adapter ----------------------------------------------------------------


def test_suite_task_fn_shapes_input_and_output_from_the_regression_payload(
    mocker: MockerFixture,
) -> None:
    """The adapter reuses the regression task fn and returns the ``{input, output}`` Test Suite contract."""
    case = _case("smoke-read-tool", prompt="What does notes.txt say?")
    call = {"name": "read", "args": {"path": "notes.txt"}, "result": "1\tHello", "denied": False}
    fake_regression = mocker.Mock(
        return_value={
            "output": "It says Hello.",
            "tool_calls": [call],
            "file_state": {"notes.txt": "Hello"},
        }
    )
    mocker.patch("evals.harness.test_suite.make_regression_task_fn", return_value=fake_regression)

    result = make_suite_task_fn({case.id: case})({"case_id": case.id})

    fake_regression.assert_called_once_with({"case_id": case.id})
    assert result == {
        "input": {"prompt": case.prompt},
        "output": {
            "answer": "It says Hello.",
            "tool_calls": [call],
            "workspace_files": {"notes.txt": "Hello"},
        },
    }


def test_suite_task_fn_input_never_leaks_an_expected_answer(mocker: MockerFixture) -> None:
    """Opik supplies assertions separately. Neither side of the example may reveal how it was graded."""
    case = _case("18-no-hallucinated-files", prompt="what does does_not_exist.py do?")
    private = {
        "assertion": case.assertion,
        "symptom": case.symptom,
        "description": case.description,
        "metrics": ["GOLD"],
        "agent_error": "private error",
        "infra_error": "private infra",
        "input_tokens": 123,
        "output_tokens": 456,
    }
    call = {"name": "read", "args": {"path": "does_not_exist.py"}, "result": None, "denied": False}
    payload = {
        **private,
        "output": "No such file.",
        "tool_calls": [{**call, **private}],
        "file_state": {"README.md": "# Sample"},
    }
    mocker.patch(
        "evals.harness.test_suite.make_regression_task_fn", return_value=lambda _item: payload
    )

    result = make_suite_task_fn({case.id: case})({"case_id": case.id, **private})

    assert result == {
        "input": {"prompt": case.prompt},
        "output": {
            "answer": "No such file.",
            "tool_calls": [call],
            "workspace_files": {"README.md": "# Sample"},
        },
    }


def test_suite_evidence_prioritizes_named_files_and_marks_per_file_cuts() -> None:
    limit = test_suite._MAX_JUDGE_FILE_CHARS
    content = "x" * (limit + 311)
    payload = {
        "output": "done",
        "tool_calls": [
            {"name": "read", "args": {"path": "./src/data.txt"}, "result": None, "denied": False},
            {
                "name": "bash",
                "args": {"command": "cat 'z file'; echo done"},
                "result": "z",
                "denied": False,
            },
        ],
        "file_state": {
            "data.txt": "other file",
            "unused": "u",
            "z file": "z",
            "src/data.txt": content,
            "src/data": "d",
            "a": "a",
        },
    }

    files = test_suite._suite_output(payload)["workspace_files"]

    assert list(files) == ["src/data.txt", "z file", "a", "data.txt", "src/data", "unused"]
    prefix, marker = files["src/data.txt"].split("… ")
    assert prefix and content.startswith(prefix)
    assert marker == f"[truncated: {len(content) - len(prefix)} chars]"
    assert len(files["src/data.txt"]) <= limit
    assert payload["file_state"]["src/data.txt"] == content


def test_suite_evidence_budget_is_shared_with_tools_and_keeps_the_answer() -> None:
    limit = test_suite._MAX_JUDGE_EVIDENCE_CHARS
    calls = [{"name": "read", "args": {"path": "z"}, "result": "r" * 1900, "denied": False}] * 8
    content = "w" * test_suite._MAX_JUDGE_FILE_CHARS
    files = {p: content for p in "abcdefz"}
    files["a"] = "雪" * len(content)  # Opik escapes this in its indented JSON.
    answer = "A" * (limit + 1)

    output = test_suite._suite_output({"tool_calls": calls, "output": answer, "file_state": files})

    assert output["answer"] == answer
    assert output["tool_calls"] == calls
    shown = output["workspace_files"]
    assert next(iter(shown)) == "z"
    assert shown["z"] == content
    assert "… [truncated:" in list(shown.values())[-1]
    assert output["workspace_files_omitted"] == sorted(files.keys() - shown.keys())
    assert output["workspace_files_omitted"]
    assert len(json.dumps({"tool_calls": calls, "workspace_files": shown}, indent=2)) <= limit


def test_oversized_tool_evidence_preserves_calls_and_marks_cuts() -> None:
    limit = test_suite._MAX_JUDGE_EVIDENCE_CHARS
    calls = [
        {
            "name": "write",
            "args": {"path": "z", "content": "X" * limit},
            "result": "ok",
            "denied": False,
        },
        *[{"name": "read", "args": {"path": "z"}, "result": "Y" * 2000, "denied": False}] * 14,
        {"name": "read", "args": {"path": "z"}, "result": None, "denied": False},
    ]
    output = test_suite._suite_output(
        {"output": "", "tool_calls": calls, "file_state": {"z": "file" * 1000}}
    )

    bounded = output["tool_calls"]
    assert [call["name"] for call in bounded] == [call["name"] for call in calls]
    assert "… [truncated:" in bounded[0]["args"]
    assert bounded[-1]["result"] is None
    assert any("… [truncated:" in call["result"] for call in bounded[1:-1])
    assert all(call["result"] for call in bounded[:-1])
    assert len(json.dumps({"tool_calls": bounded, "workspace_files": {}}, indent=2)) <= limit
    assert output["workspace_files_omitted"] == ["z"]


def test_parallel_tool_calls_cannot_exhaust_the_budget_with_markers_alone() -> None:
    limit = test_suite._MAX_JUDGE_EVIDENCE_CHARS
    call = {"name": "read", "args": {"path": "z"}, "result": "X" * 2000, "denied": False}
    calls = [call] * 1200
    output = test_suite._suite_output(
        {"output": "", "tool_calls": calls, "file_state": {"long-name" * 40: "file"}}
    )

    evidence = output["tool_calls"]
    assert len(evidence) < len(calls)
    assert (
        evidence[-1]["name"]
        == f"read … [truncated: {len(calls) - len(evidence)} subsequent tool calls]"
    )
    assert (
        len(
            json.dumps(
                {"tool_calls": evidence, "workspace_files": output["workspace_files"]}, indent=2
            )
        )
        <= limit
    )
    assert output["workspace_files_omitted"] == ["long-name" * 40]


def test_suite_input_captures_the_actual_seed_once_in_turn_order(mocker: MockerFixture) -> None:
    first, second = "The release is heliotrope.", "Understood."
    history = [
        ModelRequest(
            parts=[
                SystemPromptPart("private system text"),
                UserPromptPart([TextContent(first, metadata={"private": "private metadata"})]),
            ]
        ),
        ModelResponse(parts=[TextPart(second)]),
        ModelRequest(
            parts=[ToolReturnPart("read", "private tool text"), UserPromptPart("padding " * 9000)]
        ),
    ]
    seed = mocker.Mock(return_value=history)
    case = _case(
        "recall", prompt="Say Ready.", followup_prompt="Which release?", message_history=seed
    )

    def run_case(actual: RegressionCase) -> dict[str, object]:
        assert actual.message_history is not None
        assert actual.message_history() is history
        return {"output": "heliotrope", "tool_calls": [], "file_state": {}}

    mocker.patch("evals.harness.regression.run_case", side_effect=run_case)

    result = make_suite_task_fn({case.id: case})({"case_id": case.id})

    seed.assert_called_once_with()
    earlier = result["input"]["earlier_conversation"]
    assert earlier.startswith(f"User: {first}\nAssistant: {second}\nUser: padding")
    assert len(earlier) <= test_suite._MAX_EARLIER_CONVERSATION_CHARS
    assert (
        "… [truncated:" in earlier
        and "private system text" not in earlier
        and "private tool text" not in earlier
        and "private metadata" not in earlier
    )
    assert result["input"] == {
        "earlier_conversation": earlier,
        "prompt": "Say Ready.",
        "followup_prompt": "Which release?",
    }


def test_suite_input_shows_both_prompts_without_a_seed(mocker: MockerFixture) -> None:
    case = _case("two-prompts", prompt="Say Ready.", followup_prompt="Now answer.")
    mocker.patch(
        "evals.harness.regression.run_case",
        return_value={"output": "done", "tool_calls": [], "file_state": {}},
    )

    result = make_suite_task_fn({case.id: case})({"case_id": case.id})

    assert list(result["input"].items()) == [
        ("prompt", "Say Ready."),
        ("followup_prompt", "Now answer."),
    ]


# --- selection + run wiring -------------------------------------------------------------------------


def test_run_test_suite_registers_the_cases_and_runs_the_suite_serially(mocker):
    """The happy path: sync both surfaces → ``opik.run_tests`` with the adapter, one item at a time."""
    run_tests = mocker.patch("opik.run_tests", create=True)
    sync = mocker.patch("evals.harness.datasets.sync_regression_cases")
    mocker.patch("evals.harness.test_suite.load_cases", return_value=[_case("a"), _case("b")])
    client = mocker.Mock()

    run = run_test_suite(client=client)

    assert run.result is run_tests.return_value
    assert run.suite_version is sync.return_value.suite_version
    assert [case.id for case in sync.call_args.args[0]] == ["a", "b"]
    kwargs = run_tests.call_args.kwargs
    assert kwargs["test_suite"] is sync.return_value.suite
    assert callable(kwargs["task"])
    # The agent runs host-native through the process-global bash seam — two items at once would clash.
    assert kwargs["worker_threads"] == 1
    # The assertion judge is OUR judge route, never Opik's silent default (gpt-5-nano, no key here).
    assert kwargs["model"] == "gemini/gemini-3.8-flash"
    # The JSON report lands under the git-ignored ``.decode/``, never Opik's ``./opik_test_suite_reports/``.
    report = Path(kwargs["report_output_path"])
    assert report == run.report_path
    assert report.parent == Path(settings.decode_dir) / "evals" / "suite-reports"
    assert report.suffix == ".json"
    assert "opik_test_suite_reports" not in report.parts


@pytest.mark.parametrize(
    ("provider", "model"),
    [("gemini", "gemini/gemini-3.8-flash"), ("openrouter", "openrouter/some/judge")],
)
def test_the_suite_judge_follows_the_eval_judge_model_route(
    mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch, provider: str, model: str
) -> None:
    """Hosted judges pass their model name through without changing OpenAI routing."""
    for name in _OPENAI_ENV_VARS:
        monkeypatch.setenv(name, f"existing-{name}")

    def check_env(**kwargs: object) -> None:
        assert {name: os.environ[name] for name in _OPENAI_ENV_VARS} == {
            name: f"existing-{name}" for name in _OPENAI_ENV_VARS
        }

    run_tests = mocker.patch("opik.run_tests", create=True)
    run_tests.side_effect = check_env
    mocker.patch("evals.harness.datasets.sync_regression_cases")
    mocker.patch("evals.harness.test_suite.load_cases", return_value=[_case("a")])
    mocker.patch("evals.harness.test_suite.judge_provider", return_value=provider)
    mocker.patch("evals.harness.test_suite.judge_model", return_value=model)

    run_test_suite(client=mocker.Mock())

    assert run_tests.call_args.kwargs["model"] == model


@pytest.fixture
def modal_judge(mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    mocker.patch("evals.harness.test_suite.judge_provider", return_value="modal")
    mocker.patch("evals.harness.test_suite.judge_model", return_value="openai/example-judge")
    monkeypatch.setattr(settings, "modal_endpoint_url", "http://judge.example:8000")
    monkeypatch.setattr(settings, "modal_proxy_token_id", SecretStr(""))
    monkeypatch.setattr(settings, "modal_proxy_token_secret", SecretStr(""))


@pytest.mark.parametrize("preconfigured", [False, True], ids=["absent", "preconfigured"])
@pytest.mark.parametrize("raises", [False, True], ids=["returns", "raises"])
def test_keyless_modal_judge_scopes_openai_environment_to_run_tests(
    mocker: MockerFixture,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    modal_judge: None,
    preconfigured: bool,
    raises: bool,
) -> None:
    caplog.set_level(logging.DEBUG)
    original_key = "test-existing-openai-key"
    original = {
        "OPENAI_API_BASE": "https://original.example/v1",
        "OPENAI_BASE_URL": "https://higher-priority.example/v1",
        "OPENAI_API_KEY": original_key,
    }
    if preconfigured:
        for name, value in original.items():
            monkeypatch.setenv(name, value)
    else:
        for name in original:
            monkeypatch.delenv(name, raising=False)

    before = {name: os.environ.get(name) for name in original}
    seen: dict[str, str | None] = {}
    surfaces = mocker.Mock()
    result = mocker.Mock()

    def sync_cases(*args: object, **kwargs: object) -> object:
        assert {name: os.environ.get(name) for name in original} == before
        return surfaces

    def call_run_tests(**kwargs: object) -> object:
        seen.update({name: os.environ.get(name) for name in original})
        if raises:
            raise RuntimeError("Opik failed")
        return result

    run_tests = mocker.patch("opik.run_tests", side_effect=call_run_tests)
    mocker.patch("evals.harness.datasets.sync_regression_cases", side_effect=sync_cases)
    mocker.patch("evals.harness.test_suite.load_cases", return_value=[_case("a")])
    client = mocker.Mock()

    if raises:
        with pytest.raises(RuntimeError, match="Opik failed"):
            run_test_suite(client=client)
    else:
        assert run_test_suite(client=client).result is result

    assert run_tests.call_args.kwargs["model"] == "openai/example-judge"
    assert seen == {
        "OPENAI_API_BASE": "http://judge.example:8000/v1",
        "OPENAI_BASE_URL": "http://judge.example:8000/v1",
        "OPENAI_API_KEY": "modal-proxy",
    }
    assert {name: os.environ.get(name) for name in original} == before
    assert original_key not in caplog.text


@pytest.mark.parametrize(
    ("token_id", "token_secret"), [("wk-id", ""), ("", "ws-secret"), ("wk-id", "ws-secret")]
)
def test_a_modal_judge_with_proxy_tokens_is_refused_before_anything_is_synced_or_billed(
    mocker: MockerFixture,
    monkeypatch: pytest.MonkeyPatch,
    modal_judge: None,
    token_id: str,
    token_secret: str,
) -> None:
    """Either token requires proxy headers, which a bare model name cannot carry."""
    run_tests = mocker.patch("opik.run_tests", create=True)
    sync = mocker.patch("evals.harness.datasets.sync_regression_cases")
    mocker.patch("evals.harness.test_suite.load_cases", return_value=[_case("a")])
    monkeypatch.setattr(settings, "modal_proxy_token_id", SecretStr(token_id))
    monkeypatch.setattr(settings, "modal_proxy_token_secret", SecretStr(token_secret))

    with pytest.raises(SuiteJudgeRouteError, match="EVAL_JUDGE_PROVIDER=gemini") as excinfo:
        run_test_suite(client=mocker.Mock())

    message = str(excinfo.value)
    assert "proxy headers" in message
    assert "base url" not in message
    assert "unauthenticated endpoint" in message
    assert "EVAL_JUDGE_PROVIDER=openrouter" in message
    sync.assert_not_called()
    run_tests.assert_not_called()


def test_a_keyless_modal_judge_requires_an_endpoint_before_sync(
    mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch, modal_judge: None
) -> None:
    run_tests = mocker.patch("opik.run_tests")
    sync = mocker.patch("evals.harness.datasets.sync_regression_cases")
    monkeypatch.setattr(settings, "modal_endpoint_url", "")

    with pytest.raises(SuiteJudgeRouteError, match="set MODAL_ENDPOINT_URL"):
        run_test_suite(client=mocker.Mock())

    sync.assert_not_called()
    run_tests.assert_not_called()


def test_a_filtered_run_reconciles_the_suite_to_its_slice(mocker):
    """``run_tests`` has no item filter, so a tier run hands ``sync`` ONLY its cases — the reconcile
    narrows the one suite to them instead of billing them all."""
    mocker.patch("opik.run_tests", create=True)
    sync = mocker.patch("evals.harness.datasets.sync_regression_cases")
    mocker.patch(
        "evals.harness.test_suite.load_cases",
        return_value=[_case("a"), _case("b", difficulty="hard")],
    )

    run_test_suite(difficulty="hard", client=mocker.Mock())

    assert [case.id for case in sync.call_args.args[0]] == ["b"]


def test_the_run_registers_the_suite_with_one_item_per_case(mocker):
    """End to end through the REAL sync: the one clean-named suite holds one item per runnable case.

    Only ``opik.run_tests`` is mocked; the fake client records what ``sync_regression_cases`` asked
    Opik for — the same call ``python -m evals sync --regression`` makes.
    """
    mocker.patch("opik.run_tests", create=True)
    cases = [_case("a"), _case("b"), _case("skipped", skip_reason="MCP has not shipped")]
    mocker.patch("evals.harness.test_suite.load_cases", return_value=cases)
    client = mocker.Mock()
    suite = client.get_or_create_test_suite.return_value
    suite.get_items.return_value = []
    suite.get_current_version_name.return_value = "v1"

    run = run_test_suite(client=client)

    assert run.suite_version == "v1"
    assert client.get_or_create_test_suite.call_args.kwargs["name"] == REGRESSION_SUITE_NAME
    inserted = suite.insert.call_args.args[0]
    assert [item["data"]["case_id"] for item in inserted] == ["a", "b"]


def test_a_skip_guarded_case_is_never_registered_or_run(mocker):
    """A declared-but-blocked case (MCP) stays in the registry and out of the judged suite."""
    mocker.patch("opik.run_tests", create=True)
    sync = mocker.patch("evals.harness.datasets.sync_regression_cases")
    mocker.patch(
        "evals.harness.test_suite.load_cases",
        return_value=[_case("a"), _case("skipped", skip_reason="MCP has not shipped")],
    )

    run_test_suite(client=mocker.Mock())

    assert [case.id for case in sync.call_args.args[0]] == ["a"]


def test_run_test_suite_raises_when_the_filter_matches_nothing(mocker):
    """An empty selection is a friendly stop, never a silent zero-item (vacuously green) suite run."""
    mocker.patch("opik.run_tests", create=True)
    mocker.patch("evals.harness.test_suite.load_cases", return_value=[_case("a")])

    with pytest.raises(SuiteSelectionError):
        run_test_suite(case_id="nope", client=mocker.Mock())


# --- the pass-rate gate -----------------------------------------------------------------------------


def test_assert_pass_rate_passes_at_and_above_the_bar():
    """A pass rate at or above the bar clears the gate (no raise)."""
    assert_pass_rate(SUITE_PASS_BAR)
    assert_pass_rate(1.0)


def test_assert_pass_rate_raises_below_the_bar():
    """A pass rate below the bar fails the gate loudly — the CLI turns this into a non-zero exit."""
    with pytest.raises(SuitePassRateError) as excinfo:
        assert_pass_rate(SUITE_PASS_BAR - 0.01)

    assert "below" in str(excinfo.value)
