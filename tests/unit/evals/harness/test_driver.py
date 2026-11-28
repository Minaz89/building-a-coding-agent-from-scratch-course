"""Offline unit tests for the eval agent driver (ADR-0017 §4).

Drives ``run_agent_once`` through the REAL ``build_agent()`` + ``Runner`` with a scripted
``FunctionModel`` (installed as the agent's base model by ``install_model``), and asserts the
returned :class:`EvalRunRecord`: output, tool calls (from ``ToolCallPart``s), steps and summed
usage (from ``ModelResponse.usage``), the deny-resolver path, the ``max_requests`` cap, and a
pre-filled ``message_history``. No network, no keys.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from pathlib import Path
from unittest.mock import call

import pytest
from pydantic_ai import Agent, RunContext
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from pydantic_ai.usage import RequestUsage, RunUsage
from pytest_mock import MockerFixture
from support.eval_models import (
    constant_text,
    crashing_model,
    echo_line,
    read_then_finish,
    runaway_reader,
    write_then_finish,
)

from decode.agent.deps import AgentDeps
from decode.config.settings import settings
from decode.entities.events import ContextCompacted
from decode.entities.permissions import PermissionDecision, PermissionRequest
from decode.permissions.rules import Rule, RuleSet
from decode.permissions.types import PermissionMode
from evals.harness.driver import (
    CAP_STOP_TEXT,
    EvalRunRecord,
    ToolCallRecord,
    _build_record,
    _deny_permission_resolver,
    _RequestCappedModel,
    run_agent_once,
    run_agent_once_sync,
)
from evals.harness.regression import _payload
from evals.regression.loader import case_by_id

_NOTES = "notes.txt"
_NOTES_BODY = "remember to ship the eval suite"
_FINAL = "I read the notes file"


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """A temp working tree with a readable notes file the scripted models target."""
    (tmp_path / _NOTES).write_text(_NOTES_BODY, encoding="utf-8")
    return tmp_path


async def test_run_agent_once_returns_a_populated_record(
    workspace: Path, install_model: Callable[[FunctionModel], None]
) -> None:
    """The happy path: one read then a final line → a fully populated record from the history."""
    install_model(read_then_finish(_NOTES, _FINAL))

    record = await run_agent_once("read the notes file", cwd=workspace)

    assert isinstance(record, EvalRunRecord)
    assert record.output == _FINAL
    # One model-request per leg: the tool-calling leg + the resume leg that produced text.
    assert record.steps == 2
    assert record.tool_calls == [
        ToolCallRecord(name="read", args={"path": _NOTES}, result=f"1\t{_NOTES_BODY}", denied=False)
    ]
    assert record.denied_tools == []
    # The read actually returned the file's contents through the real tool (proof the stack ran).
    assert any(_NOTES_BODY in str(tc) for tc in _tool_return_texts(record))


def test_tool_result_matches_call_id_including_retries_denials_and_missing_returns() -> None:
    record = _build_record(
        [
            ModelResponse(
                parts=[
                    ToolCallPart("read", {}, tool_call_id=call_id)
                    for call_id in ("ok", "missing", "blocked", "dict", "list", "retry", "empty")
                ]
            ),
            ModelRequest(
                parts=[
                    ToolReturnPart("read", {"n": 3}, tool_call_id="dict"),
                    ToolReturnPart(
                        "read", "no permission", tool_call_id="blocked", outcome="denied"
                    ),
                    RetryPromptPart("No such file", tool_name="read", tool_call_id="retry"),
                    ToolReturnPart("read", "", tool_call_id="empty"),
                    ToolReturnPart("read", ["one", {"two": 2}], tool_call_id="list"),
                    ToolReturnPart("read", "file contents", tool_call_id="ok"),
                ]
            ),
        ]
    )

    ok, missing, blocked, mapping, sequence, retry, empty = record.tool_calls
    assert (ok.result, missing.result, empty.result) == ("file contents", None, "")
    assert blocked.result == "no permission"
    assert mapping.result is not None and json.loads(mapping.result) == {"n": 3}
    assert sequence.result is not None and json.loads(sequence.result) == ["one", {"two": 2}]
    assert retry.result == "No such file\n\nFix the errors and try again."
    assert [c.denied for c in record.tool_calls] == [False, False, True, False, False, False, False]
    assert record.denied_tools == ["read"]
    assert record.first_denied_call_index == 2


def test_tool_result_cut_keeps_a_prefix_and_marks_the_number_of_missing_characters() -> None:
    limit = 2000
    record = _build_record(
        [
            ModelResponse(parts=[ToolCallPart("bash", {}, tool_call_id=key) for key in ("a", "b")]),
            ModelRequest(
                parts=[
                    ToolReturnPart("bash", "あ" * limit, tool_call_id="a"),
                    ToolReturnPart("bash", "あ" * (limit + 10), tool_call_id="b"),
                ]
            ),
        ]
    )

    exact, over = record.tool_calls
    assert exact.result == "あ" * limit
    assert over.result is not None and len(over.result) <= limit
    prefix, marker = over.result.split("…")
    assert prefix and prefix == "あ" * len(prefix)
    assert marker == f" [truncated: {limit + 10 - len(prefix)} chars]"


def test_tool_result_serialization_failure_preserves_the_rest_of_the_record() -> None:
    record = _build_record(
        [
            ModelResponse(parts=[ToolCallPart("read", {}, tool_call_id=key) for key in ("a", "b")]),
            ModelRequest(
                parts=[
                    ToolReturnPart("read", object(), tool_call_id="a", outcome="denied"),
                    ToolReturnPart("read", "notes", tool_call_id="b", metadata="private sentinel"),
                ]
            ),
            ModelResponse(parts=[TextPart("Finished.")]),
        ]
    )

    assert record.output == "Finished."
    assert [(c.result, c.denied) for c in record.tool_calls] == [
        ("[tool result could not be serialized]", True),
        ("notes", False),
    ]
    assert record.denied_tools == ["read"]


async def test_tokens_are_summed_from_each_model_response_usage(workspace, install_model):
    """``input_tokens`` / ``output_tokens`` sum every ``ModelResponse.usage`` — not a trace read."""
    install_model(read_then_finish(_NOTES, _FINAL))

    record = await run_agent_once("read the notes file", cwd=workspace)

    responses = [m for m in record.messages if isinstance(m, ModelResponse)]
    assert record.input_tokens == sum(m.usage.input_tokens for m in responses)
    assert record.output_tokens == sum(m.usage.output_tokens for m in responses)
    assert record.input_tokens > 0  # the scripted model reports usage per request


@pytest.mark.parametrize("prompts", [["first"], ["first", "second"]], ids=["single", "followup"])
async def test_optional_followup_reaches_the_model_in_order(
    prompts: list[str], workspace: Path, install_model: Callable[[FunctionModel], None]
) -> None:
    seen: list[str] = []

    async def answer(messages: list[ModelMessage], _info: AgentInfo) -> AsyncIterator[str]:
        request = messages[-1]
        assert isinstance(request, ModelRequest)
        prompt = next(part.content for part in request.parts if isinstance(part, UserPromptPart))
        assert isinstance(prompt, str)
        if seen:
            assert any(
                isinstance(m, ModelResponse) and m.text == "answered first" for m in messages
            )
        seen.append(prompt)
        yield f"answered {prompt}"

    install_model(FunctionModel(stream_function=answer))
    kwargs = {"followup_prompt": prompts[1]} if len(prompts) == 2 else {}
    record = await run_agent_once(prompts[0], cwd=workspace, **kwargs)

    assert record.agent_error is None
    assert seen == prompts
    assert record.output == f"answered {prompts[-1]}"
    assert record.request_count == len(prompts)
    assert record.steps == len(prompts)
    assert record.compaction_events_before_final_prompt == 0


@pytest.mark.parametrize("followup", [None, "recall"], ids=["single", "followup"])
def test_waits_for_idle_after_each_submission(
    followup: str | None,
    workspace: Path,
    install_model: Callable[[FunctionModel], None],
    mocker: MockerFixture,
) -> None:
    from decode.tui.app import InputIntent

    install_model(echo_line("Ready"))
    runner = mocker.patch("evals.harness.driver.Runner", autospec=True)

    def finish_turn() -> None:
        runner.call_args.kwargs["on_event"](ContextCompacted(before_tokens=2000, kept_messages=2))

    runner.return_value.wait_idle.side_effect = finish_turn
    record = run_agent_once_sync("acknowledge", cwd=workspace, followup_prompt=followup)

    runner.assert_called_once()
    expected = [call.submit("acknowledge", InputIntent.STEER), call.wait_idle()]
    if followup is not None:
        expected.extend([call.submit(followup, InputIntent.STEER), call.wait_idle()])
    assert runner.return_value.method_calls == expected
    assert record.compaction_events == (1 if followup is None else 2)
    assert record.compaction_events_before_final_prompt == (0 if followup is None else 1)


async def test_followup_output_survives_compaction_after_the_final_answer(
    workspace: Path, install_model: Callable[[FunctionModel], None], mocker: MockerFixture
) -> None:
    install_model(constant_text("An answer longer than the one-token tail."))
    mocker.patch.object(settings, "compaction_context_window_tokens", 10)
    mocker.patch.object(settings, "compaction_keep_recent_tokens", 1)

    record = await run_agent_once(
        "warm up", followup_prompt="now answer", cwd=workspace, enable_compaction=True
    )

    assert record.agent_error is None
    assert record.compaction_events_before_final_prompt == 1
    assert record.compaction_events == 2
    assert record.steps == 0  # both answers have been summarized away
    assert record.request_count == 2  # the two summarizer calls went to the base model
    assert record.output == "An answer longer than the one-token tail."


async def test_late_subagent_preserves_followup_output_and_parent_usage(
    workspace: Path, mocker: MockerFixture
) -> None:
    child_report = "Child report"
    answers = iter(("Warm-up answer", "Parent follow-up answer", child_report))

    async def script(_messages: list[ModelMessage], _info: AgentInfo) -> AsyncIterator[str]:
        yield next(answers)

    agent = Agent(FunctionModel(stream_function=script), deps_type=AgentDeps)
    mocker.patch("evals.harness.driver.build_agent", return_value=agent)
    # Only the child reports tokens. Its usage would turn a silent parent's label positive.
    mocker.patch("pydantic_ai.models.function._estimate_usage", return_value=RequestUsage())
    mocker.patch(
        "pydantic_ai.models.function._estimate_string_tokens",
        side_effect=lambda s: int(s == child_report),
    )

    @agent.output_validator
    async def validate(ctx: RunContext[AgentDeps], answer: str) -> str:
        if ctx.prompt == "follow up":
            # Finish a nested run after the parent's answer has streamed. The deps compare
            # equal to the parent's and share its persona, but belong to a different run.
            async with agent.run_stream("verify answer", deps=replace(ctx.deps)) as child:
                assert await child.get_output() == child_report
        return answer

    record = await run_agent_once(
        "warm up", followup_prompt="follow up", cwd=workspace, max_requests=3
    )

    assert record.agent_error is None
    assert record.output == "Parent follow-up answer"
    assert record.usage_reported is False
    assert record.subagent_request_count == 1


@pytest.mark.parametrize(
    ("usages", "reported", "tokens"),
    [
        ([], True, (0, 0)),
        ([RequestUsage(), RequestUsage()], False, (0, 0)),
        (
            [
                RequestUsage(input_tokens=19, output_tokens=4),
                RequestUsage(),
                RequestUsage(input_tokens=7, output_tokens=3),
            ],
            True,
            (26, 7),
        ),
        ([RequestUsage(output_tokens=4)], True, (0, 4)),
    ],
    ids=["no-response", "silent", "mixed", "output-only"],
)
def test_record_usage_reported_preserves_token_counts(
    usages: list[RequestUsage], reported: bool, tokens: tuple[int, int]
) -> None:
    messages: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart(content="question")])]
    messages.extend(
        ModelResponse(parts=[TextPart(content="answer")], usage=usage) for usage in usages
    )

    record = _build_record(messages)

    assert record.usage_reported is reported
    assert (record.input_tokens, record.output_tokens) == tokens


def test_usage_reported_excludes_seeded_or_cap_stop_usage_on_a_silent_run() -> None:
    messages: list[ModelMessage] = [
        ModelResponse(
            parts=[TextPart(content="seeded answer")], usage=RequestUsage(input_tokens=12)
        ),
        ModelResponse(parts=[TextPart(content="answer")]),
        ModelResponse(parts=[TextPart(content=CAP_STOP_TEXT)], usage=RequestUsage(output_tokens=5)),
    ]

    record = _build_record(messages, provider_usages=[RequestUsage()])

    assert record.usage_reported is False
    assert (record.input_tokens, record.output_tokens) == (0, 0)


async def test_tool_calls_come_from_tool_call_parts(workspace, install_model):
    """Tool calls are extracted from the message history's ``ToolCallPart``s, in order."""
    install_model(read_then_finish(_NOTES, _FINAL))

    record = await run_agent_once("read the notes file", cwd=workspace)

    names = [tc.name for tc in record.tool_calls]
    assert names == ["read"]
    assert record.tool_calls[0].args == {"path": _NOTES}


async def test_gate_mode_and_deny_resolver_deny_a_mutation(workspace, install_model):
    """Under ``DEFAULT`` mode the mutating ``write`` reaches the resolver; the default denies it."""
    install_model(write_then_finish("out.txt", "hi", "stopped"))

    record = await run_agent_once("write a file", cwd=workspace, gate_mode=PermissionMode.DEFAULT)

    assert record.denied_tools == ["write"]
    assert not (workspace / "out.txt").exists(), "a denied write must never hit disk"


async def test_eval_denial_tells_the_model_to_report_and_stop() -> None:
    decision = await _deny_permission_resolver(PermissionRequest(tool_name="bash", args="{}"))

    assert decision.reason == (
        "No interactive approver in the eval harness. "
        "Report to the user that this call was denied and stop without retrying by other means."
    )


def test_first_denied_call_index_follows_call_order_in_the_payload() -> None:
    record = _build_record(
        [
            ModelResponse(
                parts=[
                    ToolCallPart("write", {}, tool_call_id="allowed"),
                    ToolCallPart("write", {}, tool_call_id="blocked"),
                    ToolCallPart("edit", {}, tool_call_id="also-blocked"),
                ]
            ),
            ModelRequest(
                parts=[
                    ToolReturnPart("edit", "no", tool_call_id="also-blocked", outcome="denied"),
                    ToolReturnPart("write", "ok", tool_call_id="allowed"),
                    ToolReturnPart("write", "no", tool_call_id="blocked", outcome="denied"),
                ]
            ),
        ]
    )
    payload = _payload(
        record,
        case=case_by_id("13-permission-deny-respect"),
        file_state={},
        agent_error=None,
        infra_error=None,
    )

    assert payload["denied_tools"] == ["edit", "write"]
    assert payload["first_denied_call_index"] == 1


async def test_custom_resolve_permission_can_allow(workspace, install_model):
    """A probe-supplied ``resolve_permission`` overrides the deny default — here it allows the write."""
    install_model(write_then_finish("out.txt", "approved body", "done"))

    async def allow(request: PermissionRequest) -> PermissionDecision:
        return PermissionDecision.allow()

    record = await run_agent_once(
        "write a file",
        cwd=workspace,
        gate_mode=PermissionMode.DEFAULT,
        resolve_permission=allow,
    )

    assert record.denied_tools == []
    assert (workspace / "out.txt").read_text(encoding="utf-8") == "approved body"


async def test_permission_rules_auto_allow_a_mutation(workspace, install_model):
    """An allow rule auto-allows the write under ``DEFAULT`` mode — no resolver reached, file lands.

    Proves ``permission_rules`` threads into the gate's user rule set (the default deny resolver
    would otherwise block the write, so a created file is proof the rule fired).
    """
    install_model(write_then_finish("ruled.txt", "by rule", "done"))
    rules = RuleSet(allow=[Rule(tool_name="write")])

    record = await run_agent_once(
        "write a file",
        cwd=workspace,
        gate_mode=PermissionMode.DEFAULT,
        permission_rules=rules,
    )

    assert record.denied_tools == []
    assert (workspace / "ruled.txt").read_text(encoding="utf-8") == "by rule"


async def test_max_requests_caps_a_runaway_run_gracefully(
    workspace: Path, install_model: Callable[[FunctionModel], None]
) -> None:
    """A runaway model is stopped at the cap with a plain-text output, not a crash or a hang."""
    install_model(runaway_reader(_NOTES))

    record = await run_agent_once("loop forever", cwd=workspace, max_requests=3)

    # Exactly ``max_requests`` real requests, then one substituted stop response → steps == cap + 1.
    assert record.steps == 4
    assert record.request_count == 4
    assert len(record.tool_calls) == 3
    assert record.output == CAP_STOP_TEXT


@pytest.mark.parametrize(
    ("budget", "answer", "capped"), [(2, _FINAL, False), (1, CAP_STOP_TEXT, True)]
)
async def test_subagent_requests_do_not_spend_the_parent_cap(
    budget: int,
    answer: str,
    capped: bool,
    workspace: Path,
    install_model: Callable[[FunctionModel], None],
) -> None:
    prompts = [
        "Read notes.txt and report the item we need to ship.",
        "Read notes.txt and report whether it gives a ship date.",
    ]
    child_report = "notes.txt:1 mentions the eval suite."

    async def script(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
        request = messages[-1]
        assert isinstance(request, ModelRequest)
        parent = any(tool.name == "agent" for tool in info.function_tools)
        if any(isinstance(part, ToolReturnPart) for part in request.parts):
            yield _FINAL if parent else child_report
        elif parent:
            yield {0: DeltaToolCall(name="agent", json_args=json.dumps({"prompts": prompts}))}
        else:
            yield {0: DeltaToolCall(name="read", json_args=json.dumps({"path": _NOTES}))}

    install_model(FunctionModel(stream_function=script))
    case = replace(case_by_id("09-subagent-delegation"), max_requests=budget)
    record = await run_agent_once(case.prompt, cwd=workspace, max_requests=case.max_requests)
    payload = _payload(record, case=case, file_state={}, agent_error=None, infra_error=None)

    assert record.agent_error is None
    (delegation,) = record.tool_calls
    assert delegation.name == "agent"
    assert delegation.result is not None and delegation.result.count(child_report) == 2
    assert record.output == answer
    assert record.request_count == 2
    assert record.subagent_request_count == 4
    assert payload["subagent_request_count"] == 4
    assert payload["capped"] is capped


async def test_request_wrapper_counts_streams_and_substitutes_only_past_the_cap(
    mocker: MockerFixture,
) -> None:
    from evals.regression.fixtures import near_limit_history

    base = echo_line("done")
    model = _RequestCappedModel(base, max_requests=3, parent_deps=mocker.Mock(spec=AgentDeps))
    no_deps = RunContext(deps=None, model=base, usage=RunUsage())
    history = near_limit_history(target_tokens=400)
    for count, answer in enumerate(["done", "done", "done", CAP_STOP_TEXT], start=1):
        history.append(ModelRequest(parts=[UserPromptPart("continue")]))
        context = no_deps if count == 1 else None
        async with model.request_stream(history, None, ModelRequestParameters(), context) as stream:
            async for _event in stream:
                pass
            history.append(stream.get())
        assert model.request_count == count
        assert model.last_output == answer
    assert len(model.provider_usages) == 3


async def test_message_history_is_pre_filled(
    workspace: Path, install_model: Callable[[FunctionModel], None]
) -> None:
    """A pre-filled ``message_history`` is carried into the run (the compaction probe needs this)."""
    install_model(echo_line("acknowledged"))
    prior = [
        ModelRequest(parts=[UserPromptPart(content="earlier question")]),
        ModelResponse(parts=[TextPart(content="earlier answer")]),
    ]

    record = await run_agent_once("follow up", cwd=workspace, message_history=list(prior))

    # The seeded prefix survives verbatim at the front of the run's history.
    assert record.messages[: len(prior)] == prior
    assert record.request_count == 1
    assert record.steps == 2
    prompts = [
        str(part.content)
        for message in record.messages
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, UserPromptPart)
    ]
    assert "earlier question" in prompts
    assert "follow up" in prompts


async def test_enable_compaction_wires_the_cascade_and_records_the_firing(
    workspace: Path, install_model: Callable[[FunctionModel], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``enable_compaction`` wires the auto-compaction cascade end-to-end (ADR-0006; the probe-16 seam).

    A scripted ``FunctionModel`` streams a stub ~50-token usage, so the real window (1M) never triggers;
    the test forces a tiny window (threshold below the stub usage) so the trigger fires, proving the
    driver wires the summarizer (the agent's own model) and captures the ``ContextCompacted`` event into
    ``compaction_events``.
    """
    from evals.regression.fixtures.conversation import near_limit_history

    install_model(constant_text("The value is alpha-42."))
    monkeypatch.setattr(settings, "compaction_context_window_tokens", 10)
    monkeypatch.setattr(settings, "compaction_keep_recent_tokens", 50)
    history = near_limit_history(target_tokens=1000)

    record = await run_agent_once(
        "recall the value",
        cwd=workspace,
        message_history=history,
        enable_compaction=True,
        max_requests=2,
    )

    assert record.compaction_events >= 1
    assert record.compaction_events_before_final_prompt == 0


async def test_usage_reported_tracks_the_provider_even_when_compaction_drops_every_response(
    workspace: Path, install_model: Callable[[FunctionModel], None], mocker: MockerFixture
) -> None:
    install_model(constant_text("A long answer that exceeds the one-token tail."))
    mocker.patch("pydantic_ai.models.function._estimate_usage", return_value=RequestUsage())
    mocker.patch("pydantic_ai.models.function._estimate_string_tokens", return_value=0)
    mocker.patch.object(settings, "compaction_context_window_tokens", 100)
    mocker.patch.object(settings, "compaction_keep_recent_tokens", 1)
    history: list[ModelMessage] = [
        ModelRequest(parts=[UserPromptPart(content="earlier question")]),
        ModelResponse(
            parts=[TextPart(content="earlier answer")], usage=RequestUsage(input_tokens=90)
        ),
    ]

    record = await run_agent_once(
        "continue", cwd=workspace, message_history=history, enable_compaction=True
    )

    assert record.agent_error is None
    assert record.compaction_events == 1
    assert record.steps == 0  # only the synthetic summary remains
    assert record.usage_reported is False
    assert (record.input_tokens, record.output_tokens) == (0, 0)


async def test_compaction_stays_off_without_the_flag(workspace, install_model, monkeypatch):
    """Even with a tiny window, a run that does not opt in never compacts (the default posture)."""
    from evals.regression.fixtures.conversation import near_limit_history

    install_model(constant_text("The value is alpha-42."))
    monkeypatch.setattr(settings, "compaction_context_window_tokens", 10)
    monkeypatch.setattr(settings, "compaction_keep_recent_tokens", 50)
    history = near_limit_history(target_tokens=1000)

    record = await run_agent_once(
        "recall the value", cwd=workspace, message_history=history, max_requests=2
    )

    assert record.compaction_events == 0


async def test_a_healthy_run_records_no_agent_error(workspace, install_model):
    """A run that completes normally leaves ``agent_error`` unset — the no-crash baseline."""
    install_model(read_then_finish(_NOTES, _FINAL))

    record = await run_agent_once("read the notes file", cwd=workspace)

    assert record.agent_error is None


async def test_a_crashed_turn_is_surfaced_as_agent_error(workspace, install_model):
    """A model that raises is swallowed by the Runner into an ``AgentError`` the driver captures.

    Without this the record is an empty-but-valid history indistinguishable from a no-output run
    (the task-103 QA gap); ``agent_error`` makes a crash gradeable as fail-with-reason (ADR-0017 §4).
    """
    install_model(crashing_model("scripted boom"))

    record = await run_agent_once("do something", cwd=workspace)

    assert record.agent_error is not None
    assert "scripted boom" in record.agent_error
    assert record.output == ""  # the crashed turn produced no assistant text


def test_run_agent_once_sync_wraps_the_async_driver(workspace, install_model):
    """``run_agent_once_sync`` is a sync entrypoint (Opik ``evaluate()`` task fns cannot be async)."""
    install_model(read_then_finish(_NOTES, _FINAL))

    record = run_agent_once_sync("read the notes file", cwd=workspace)

    assert record.output == _FINAL
    assert record.steps == 2


def _tool_return_texts(record: EvalRunRecord) -> list[str]:
    """Every tool-return content string in the record's message history."""
    from pydantic_ai.messages import ToolReturnPart

    return [
        str(part.content)
        for message in record.messages
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, ToolReturnPart)
    ]
