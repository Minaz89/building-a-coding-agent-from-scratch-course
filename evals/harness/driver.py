"""The one in-process agent driver every eval track reuses (ADR-0017 §4).

:func:`run_agent_once` drives the REAL ``build_agent()`` + ``AgentDeps`` + ``AgentTurnHandler`` +
``Runner`` — the exact stack ``tests/integration/test_milestone1_capstone.py`` proves — and drives
each prompt to idle. The :class:`EvalRunRecord` reads tool calls from ``ToolCallPart``s
and sums token columns from each retained ``ModelResponse.usage``. Grading never parses Opik traces
(that would couple it to the observability pipeline and lie under export lag).

Configurable per case: the gate mode + optional rules, custom permission / question resolvers
(default = headless auto-deny, mirroring ``runtime/headless.py``), a pre-filled ``message_history`` (the
compaction case needs it), and ``max_requests`` — a hard cap on parent model requests so a runaway run
stops gracefully instead of burning budget. :func:`run_agent_once_sync` wraps it in
:func:`asyncio.run` because Opik ``evaluate()`` task fns cannot be async.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_core import PydanticSerializationError

from decode.agent.deps import AgentDeps
from decode.agent.factory import build_agent
from decode.entities import events
from decode.entities.permissions import PermissionDecision, PermissionRequest
from decode.harness.runner import Runner
from decode.permissions.gate import DENIAL_INSTRUCTION, PermissionGate
from decode.permissions.types import PermissionMode
from decode.tools.askuser import deny_user_question_resolver

if TYPE_CHECKING:
    from pydantic_ai import RunContext
    from pydantic_ai.models import Model, ModelRequestParameters, StreamedResponse
    from pydantic_ai.settings import ModelSettings
    from pydantic_ai.usage import RequestUsage

    from decode.agent.loop import AgentTurnHandler
    from decode.permissions.rules import RuleSet

logger = logging.getLogger(__name__)

# The text the request cap substitutes for the model's next call once the cap is reached, so the
# agent loop ends on a plain-text output (a graceful stop) instead of running forever.
CAP_STOP_TEXT = "Eval run stopped: reached the max model-request cap."

# Keep tool replies small enough to store in the regression payload and show to the suite judge.
_MAX_TOOL_RESULT_CHARS = 2000


PermissionResolver = Callable[[PermissionRequest], Awaitable[PermissionDecision]]
UserQuestionResolver = Callable[[str], Awaitable[str]]


@dataclass(frozen=True, slots=True)
class ToolCallRecord:
    """One tool call the agent made and the reply it received (ADR-0017 §4).

    ``args`` is the decoded argument mapping when the ``ToolCallPart`` carries structured args, else
    the raw JSON string the model streamed — extracted from the message history, never a trace.
    ``result`` is the bounded text of its return or retry prompt, or ``None`` for an unanswered call.
    Only a return with a denied outcome sets ``denied``.
    """

    name: str
    args: dict[str, Any] | str
    result: str | None = None
    denied: bool = False


@dataclass(frozen=True, slots=True)
class EvalRunRecord:
    """Everything an eval metric needs about one run (ADR-0017 §4).

    * ``output`` — the agent's final assistant text.
    * ``messages`` — the whole pydantic-ai conversation (prior history + this run).
    * ``tool_calls`` — every ``ToolCallPart``, in order, with its arguments, result and denial flag.
    * ``steps`` — one per ``ModelResponse`` in the retained history, including seeded responses.
    * ``request_count`` — parent requests received by the model wrapper during this run,
      including a request answered with cap-stop text. The summarizer uses the base model.
    * ``subagent_request_count`` — model requests from all child attempts.
    * ``input_tokens`` / ``output_tokens`` — summed from retained responses for a reporting
      provider. A run with no reported usage contributes zero to both columns.
    * ``usage_reported`` — false if the provider answered this run and all its usage counts were zero.
    * ``denied_tools`` — the tools the gate denied (``ToolReturnPart.outcome == "denied"``).
    * ``first_denied_call_index`` — the zero-based position of the first denied call in ``tool_calls``,
      or ``None`` when no recorded call was denied.
    * ``compaction_events`` — how many :class:`~decode.entities.events.ContextCompacted` /
      ``ContextMicrocompacted`` the run emitted, so the compaction-survival case can prove the
      cascade actually FIRED (not merely that a large history was seeded). ``0`` for every run whose
      case leaves ``enable_compaction`` off.
    * ``compaction_events_before_final_prompt`` — the count at the last submission, zero for
      a single prompt. Later events cannot establish recall across a compaction.
    * ``agent_error`` — the message of an :class:`~decode.entities.events.AgentError` the Runner
      surfaced when a turn crashed, else ``None``. The Runner swallows a turn exception into that
      event and returns an empty-but-valid history, so without this a crashed run is
      indistinguishable from a no-output run (the task-103 QA gap); a benchmark grades a crash as
      fail-with-reason instead of silently empty (ADR-0017 §4; task 106).
    """

    output: str
    messages: list[ModelMessage]
    tool_calls: list[ToolCallRecord]
    steps: int
    input_tokens: int
    output_tokens: int
    denied_tools: list[str] = field(default_factory=list)
    compaction_events: int = 0
    agent_error: str | None = None
    first_denied_call_index: int | None = None
    usage_reported: bool = True
    request_count: int = 0
    compaction_events_before_final_prompt: int = 0
    subagent_request_count: int = 0


async def _deny_permission_resolver(request: PermissionRequest) -> PermissionDecision:
    """The headless auto-deny default, mirroring ``runtime/headless.py`` (ADR-0017 §4).

    An eval run has no interactive approver, so an ``ASK`` the case did not override is denied —
    the safe default. Probes that want an approval supply their own ``resolve_permission``.
    """
    logger.debug("eval driver denying permission for tool=%s", request.tool_name)
    return PermissionDecision.deny(
        reason=f"No interactive approver in the eval harness. {DENIAL_INSTRUCTION}"
    )


def _cap_stop_stream() -> FunctionModel:
    """A one-shot :class:`FunctionModel` that streams :data:`CAP_STOP_TEXT` and nothing else.

    Substituted for the wrapped model once the request cap is hit, so the agent loop sees a
    plain-text response (no tool call) and stops on the next output — the graceful cap.
    """

    async def stream_function(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str]:
        yield CAP_STOP_TEXT

    return FunctionModel(stream_function=stream_function)


def exceeds_request_cap(request_count: int, max_requests: int | None) -> bool:
    """The first request past the budget receives stop text and marks the run as capped."""
    return max_requests is not None and request_count > max_requests


class _RequestCappedModel(WrapperModel):
    """Cap the parent's requests and keep its final output and provider usage.

    Each subagent attempt has fresh deps and enforces its own request limit. Calls without
    run deps count toward the parent's budget.
    """

    def __init__(self, wrapped: Model, max_requests: int | None, parent_deps: AgentDeps) -> None:
        super().__init__(wrapped)
        self._max_requests = max_requests
        self._parent_deps = parent_deps
        self.request_count = 0
        self.subagent_request_count = 0
        self.provider_usages: list[RequestUsage] = []
        self.last_output = ""
        self._stop_model = _cap_stop_stream()

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: RunContext[Any] | None = None,
    ) -> AsyncGenerator[StreamedResponse, None]:
        run_deps = getattr(run_context, "deps", None)
        if run_deps is not None and run_deps is not self._parent_deps:
            self.subagent_request_count += 1
            async with self.wrapped.request_stream(
                messages, model_settings, model_request_parameters, run_context
            ) as stream:
                yield stream
            return

        self.request_count += 1
        capped = exceeds_request_cap(self.request_count, self._max_requests)
        target = self._stop_model if capped else self.wrapped
        self.last_output = ""
        async with target.request_stream(
            messages, model_settings, model_request_parameters, run_context
        ) as stream:
            try:
                yield stream
                self.last_output = stream.get().text or ""
            finally:
                if not capped:
                    self.provider_usages.append(stream.usage)


async def run_agent_once(
    prompt: str,
    *,
    cwd: Path,
    followup_prompt: str | None = None,
    gate_mode: PermissionMode = PermissionMode.BYPASS,
    permission_rules: RuleSet | None = None,
    resolve_permission: PermissionResolver | None = None,
    resolve_user_question: UserQuestionResolver | None = None,
    message_history: list[ModelMessage] | None = None,
    max_requests: int | None = None,
    enable_compaction: bool = False,
) -> EvalRunRecord:
    """Drive a prompt and its optional follow-up through the real agent stack (ADR-0017 §4).

    Builds the REAL ``build_agent()``, real :class:`~decode.agent.deps.AgentDeps` (a headless no-op
    event sink, ``harness_home`` defaulting to ``cwd``, the gate in ``gate_mode`` with optional
    ``permission_rules``), a real :class:`~decode.agent.loop.AgentTurnHandler` seeded with
    ``message_history``, and a real :class:`~decode.harness.runner.Runner`; submits ``prompt`` and
    waits for idle before submitting any ``followup_prompt``. Resolvers default to the headless
    auto-deny pair; a case overrides either. The :class:`_RequestCappedModel` counts parent requests
    across both turns and stops a runaway run gracefully when ``max_requests`` is set. It observes
    usage directly on the provider streams because seeded or synthetic responses and compaction
    can change which responses the history contains.

    ``enable_compaction`` wires the auto-compaction cascade (ADR-0006): the summarizer source is the
    agent's OWN model, captured before the request-cap override — so it runs on whatever provider the
    agent runs on (real Gemini live, a scripted model offline), never a separate ``Settings``-built
    model that would phone home in an offline test. Off by default, so a case that does not grade
    compaction never pays for a summarizer call.
    """
    from decode.agent.loop import AgentTurnHandler
    from decode.tui.app import InputIntent

    agent = build_agent()
    gate = PermissionGate(mode=gate_mode, user_rules=permission_rules)
    # Capture a crashed turn: the Runner swallows a turn exception into an ``AgentError`` event and
    # returns a valid-but-empty history, so the record would otherwise hide the failure (ADR-0017 §4).
    errors: list[str] = []
    compaction_events = 0
    compaction_events_before_final_prompt = 0

    def _capture_emit(event: object) -> None:
        nonlocal compaction_events
        if isinstance(event, events.AgentError):
            errors.append(event.message)
        elif isinstance(event, events.ContextCompacted | events.ContextMicrocompacted):
            compaction_events += 1

    deps = AgentDeps(
        cwd=cwd,
        emit=_capture_emit,
        gate=gate,
        resolve_permission=resolve_permission or _deny_permission_resolver,
        resolve_user_question=resolve_user_question or deny_user_question_resolver,
    )
    # The summarizer reuses the agent's base model (before any request-cap wrap) so a scripted
    # offline model doubles as the summarizer and no real network call is made in the unit suite.
    compaction_source = agent.model if enable_compaction else None
    handler: AgentTurnHandler = AgentTurnHandler(
        agent,
        deps=deps,
        message_history=message_history,
        compaction_model=compaction_source,
    )
    runner = Runner(handler, on_event=_capture_emit)

    from decode.services.lsp import service as lsp_service

    observed_model = _RequestCappedModel(agent.model, max_requests, parent_deps=deps)
    try:
        with agent.override(model=observed_model):
            await runner.submit(prompt, InputIntent.STEER)
            await runner.wait_idle()
            if followup_prompt is not None:
                compaction_events_before_final_prompt = compaction_events
                observed_model.last_output = ""
                await runner.submit(followup_prompt, InputIntent.STEER)
                await runner.wait_idle()
    finally:
        # Reap any Language Server the run spawned (the ``lsp`` tool), IN this loop — a case run is
        # sync (``run_agent_once_sync`` → ``asyncio.run``), so a caller's later ``asyncio.run`` teardown
        # would try to close a subprocess transport bound to this now-dead loop (an unclosed-transport
        # ResourceWarning). Each run also gets a fresh temp Workspace, so a cached client is stale
        # anyway. No-op (empty cache) for every case that never touches ``lsp``. Idempotent, never raises.
        await lsp_service.shutdown_all()

    return _build_record(
        handler.message_history,
        # The final would-stop may have summarized even the follow-up answer out of the history.
        output=observed_model.last_output if followup_prompt is not None else None,
        request_count=observed_model.request_count,
        subagent_request_count=observed_model.subagent_request_count,
        agent_error=errors[0] if errors else None,
        compaction_events=compaction_events,
        compaction_events_before_final_prompt=compaction_events_before_final_prompt,
        # A seeded history, a compaction cut, or the cap's synthetic answer can change which
        # responses the final history contains. Keep the plain run's existing history-based label.
        provider_usages=observed_model.provider_usages
        if message_history or enable_compaction or max_requests is not None
        else None,
    )


def run_agent_once_sync(prompt: str, **kwargs: Any) -> EvalRunRecord:
    """Sync wrapper over :func:`run_agent_once` — Opik ``evaluate()`` task fns cannot be async."""
    return asyncio.run(run_agent_once(prompt, **kwargs))


def truncate_evidence(text: str, limit: int) -> str:
    """Keep a prefix and count the omitted characters. The smallest preview is the full marker
    or the original text if shorter, so a cut can always be distinguished from an empty result.
    """
    if len(text) <= limit:
        return text
    # Reserve space even for the largest possible omission count, so the marker fits in the bound.
    marker = f"… [truncated: {len(text)} chars]"
    if len(text) <= len(marker):
        return text
    keep = max(0, limit - len(marker))
    return f"{text[:keep]}… [truncated: {len(text) - keep} chars]"


def _build_record(
    messages: list[ModelMessage],
    *,
    output: str | None = None,
    request_count: int = 0,
    subagent_request_count: int = 0,
    agent_error: str | None = None,
    compaction_events: int = 0,
    compaction_events_before_final_prompt: int = 0,
    provider_usages: list[RequestUsage] | None = None,
) -> EvalRunRecord:
    """Build the record from history, with original provider usages when the history differs."""
    tool_calls: list[ToolCallRecord] = []
    call_indices: dict[str, int] = {}
    denied_tools: list[str] = []
    denied_indices: list[int] = []
    steps = 0
    input_tokens = 0
    output_tokens = 0
    for message in messages:
        if isinstance(message, ModelRequest):
            for result in message.parts:
                if not isinstance(result, ToolReturnPart | RetryPromptPart):
                    continue
                index = call_indices.get(result.tool_call_id)
                denied = isinstance(result, ToolReturnPart) and result.outcome == "denied"
                if denied:
                    denied_tools.append(result.tool_name)
                    if index is not None:
                        denied_indices.append(index)
                if index is not None:
                    tool_calls[index] = replace(
                        tool_calls[index], result=_tool_result_text(result), denied=denied
                    )
            continue
        steps += 1
        input_tokens += message.usage.input_tokens or 0
        output_tokens += message.usage.output_tokens or 0
        for part in message.parts:
            if isinstance(part, ToolCallPart):
                call_indices[part.tool_call_id] = len(tool_calls)
                tool_calls.append(ToolCallRecord(name=part.tool_name, args=_tool_args(part)))
    if provider_usages is None:
        provider_usages = [m.usage for m in messages if isinstance(m, ModelResponse)]
    usage_reported = not provider_usages or any(usage.has_values() for usage in provider_usages)
    if not usage_reported:
        # A seeded response or the synthetic cap stop may have usage of its own.
        input_tokens = output_tokens = 0
    return EvalRunRecord(
        output=_final_text(messages) if output is None else output,
        messages=list(messages),
        tool_calls=tool_calls,
        steps=steps,
        request_count=request_count,
        subagent_request_count=subagent_request_count,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        usage_reported=usage_reported,
        denied_tools=denied_tools,
        first_denied_call_index=min(denied_indices, default=None),
        compaction_events=compaction_events,
        compaction_events_before_final_prompt=compaction_events_before_final_prompt,
        agent_error=agent_error,
    )


def _tool_args(part: ToolCallPart) -> dict[str, Any] | str:
    """The decoded argument mapping for a ``ToolCallPart``, or its raw JSON string if not a mapping."""
    args = part.args_as_dict()
    return args if isinstance(args, dict) else part.args_as_json_str()


def _tool_result_text(part: ToolReturnPart | RetryPromptPart) -> str:
    """Keep model-facing text only. An unserializable reply must not cost the run its record."""
    try:
        text = (
            part.model_response_str(wrap_if_error=False)
            if isinstance(part, ToolReturnPart)
            else part.model_response()
        )
    except PydanticSerializationError:
        return "[tool result could not be serialized]"
    return truncate_evidence(text, _MAX_TOOL_RESULT_CHARS)


def _final_text(messages: list[ModelMessage]) -> str:
    """The agent's final assistant text: the last ``ModelResponse`` that carries any ``TextPart``."""
    for message in reversed(messages):
        if not isinstance(message, ModelResponse):
            continue
        texts = [
            part.content for part in message.parts if isinstance(part, TextPart) and part.content
        ]
        if texts:
            return "".join(texts)
    return ""
