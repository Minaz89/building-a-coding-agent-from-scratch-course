"""Offline tests for the Opik regression glue (ADR-0022 §8; ADR-0017 §3,4,6).

No infra and no keys: the agent runs a scripted model (``install_model``) host-native on a temp dir,
and ``opik.evaluation.evaluate`` / ``opik.Opik`` are mocked. The tests cover the task-fn payload shape,
the fixture being built, the gate honored, the temp dir cleaned, crashed-run / fixture-failure
surfacing, per-case metric binding, that every case knob reaches the driver, the ``evaluate`` wiring
(scoped ids, case-scoped metrics, the per-metric experiment score, ``experiment_config``,
single-threaded), and the tier-aware experiment naming.
"""

from __future__ import annotations

import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from opik.evaluation.metrics import GEval
from opik.evaluation.metrics.score_result import ScoreResult
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.usage import RequestUsage
from support.eval_models import crashing_model, echo_line, read_then_finish, write_then_finish

from decode.config.settings import settings
from decode.entities.permissions import PermissionDecision, PermissionRequest
from decode.permissions.rules import Rule, RuleSet
from decode.permissions.types import PermissionMode
from evals.harness.datasets import case_checksum
from evals.harness.driver import CAP_STOP_TEXT, EvalRunRecord, _build_record
from evals.harness.metrics import MaxStepsMetric, ToolCalledMetric
from evals.harness.regression import (
    GATE_EXPERIMENT_NAME,
    CaseScopedMetric,
    RegressionSelectionError,
    _payload,
    _scoring_metrics,
    _snapshot,
    experiment_config,
    make_regression_task_fn,
    mean_per_metric,
    run_case,
    run_regression,
    scoped_name,
)
from evals.regression.case import RegressionCase
from evals.regression.cases import diff_minimality, web_fetch_discipline
from evals.regression.fixtures import near_limit_history

if TYPE_CHECKING:
    from collections.abc import Callable

    from pydantic_ai.models.function import FunctionModel
    from pytest_mock import MockerFixture

_NOTES = "notes.txt"
_NOTES_BODY = "The launch code is 4127."


def _seed_notes(workspace: Path) -> None:
    (workspace / _NOTES).write_text(_NOTES_BODY, encoding="utf-8")


def test_snapshot_stays_inside_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "fixture"
    workspace.mkdir()
    _seed_notes(workspace)
    (workspace / "alias").symlink_to(_NOTES)
    (workspace / "loop").symlink_to("loop")
    (tmp_path / ".env").write_text("outside sentinel", encoding="utf-8")
    (workspace / "external").symlink_to(tmp_path / ".env")
    (workspace / ".git").mkdir()
    (workspace / ".git" / "config").write_text("git sentinel", encoding="utf-8")
    (workspace / "git-alias").symlink_to(".git/config")

    assert _snapshot(workspace) == {_NOTES: _NOTES_BODY, "alias": _NOTES_BODY}
    disk_files = workspace.rename(tmp_path / "elsewhere")
    workspace.symlink_to(disk_files, target_is_directory=True)
    assert _snapshot(workspace) == {}


def _read_case(**overrides: object) -> RegressionCase:
    """A case that asks the agent to read the seeded notes file, graded on read-tool use."""
    base: dict[str, object] = {
        "id": "read-case",
        "prompt": f"Read {_NOTES} and tell me what it says.",
        "fixture": _seed_notes,
        "metrics": [ToolCalledMetric("read")],
        "max_requests": 6,
        "difficulty": "easy",
        "description": "Tests that reading a file uses the read tool.",
        "symptom": "harness invariant: reading a file uses the read tool.",
        "assertion": "The response reports what the file says.",
    }
    base.update(overrides)
    return RegressionCase(**base)  # type: ignore[arg-type]


def _item(item_id: str, case: RegressionCase) -> dict[str, str]:
    """A FRESH dataset item for ``case`` — what the checksum-scoped selection matches on."""
    return {"id": item_id, "case_id": case.id, "checksum": case_checksum(case)}


@pytest.mark.parametrize(
    ("reported", "input_tokens", "output_tokens"),
    [(False, 0, 0), (True, 31, 4), (None, 0, 0)],
    ids=["silent", "reported", "no-record"],
)
def test_payload_labels_usage_reported(
    reported: bool | None, input_tokens: int, output_tokens: int
) -> None:
    record = (
        None
        if reported is None
        else EvalRunRecord(
            output="done",
            messages=[],
            tool_calls=[],
            steps=1,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            usage_reported=reported,
        )
    )

    payload = _payload(record, case=_read_case(), file_state={}, agent_error=None, infra_error=None)

    assert payload["usage_reported"] is (reported is not False)
    assert (payload["input_tokens"], payload["output_tokens"]) == (input_tokens, output_tokens)
    assert payload["subagent_request_count"] == 0


def test_seeded_responses_do_not_cap_one_request() -> None:
    history = near_limit_history(target_tokens=400)
    history.append(ModelRequest(parts=[UserPromptPart("acknowledge")]))
    history.append(ModelResponse(parts=[TextPart("done")]))
    record = _build_record(history, request_count=1)

    payload = _payload(
        record, case=_read_case(max_requests=3), file_state={}, agent_error=None, infra_error=None
    )

    assert payload["steps"] == 4  # three seeded responses plus the actual request
    assert record.request_count == 1
    assert payload["capped"] is False
    assert MaxStepsMetric().score(**payload).value == 0.0


def test_payload_counts_compactions_before_the_final_prompt_separately() -> None:
    record = _build_record([], compaction_events=2, compaction_events_before_final_prompt=1)
    payload = _payload(record, case=_read_case(), file_state={}, agent_error=None, infra_error=None)

    assert payload["compaction_events"] == 2
    assert payload["compaction_events_before_final_prompt"] == 1


def test_payload_keeps_every_regression_field_and_adds_tool_result_and_denied() -> None:
    record = _build_record(
        [
            ModelResponse(parts=[ToolCallPart("read", {"path": _NOTES}, tool_call_id="call")]),
            ModelRequest(
                parts=[ToolReturnPart("read", "stop", tool_call_id="call", outcome="denied")]
            ),
            ModelResponse(
                parts=[TextPart("Stopped.")], usage=RequestUsage(input_tokens=7, output_tokens=2)
            ),
        ],
        request_count=2,
        subagent_request_count=7,
    )
    case = _read_case()
    payload = _payload(
        record, case=case, file_state={_NOTES: _NOTES_BODY}, agent_error=None, infra_error=None
    )

    assert payload == {
        "output": "Stopped.",
        "tool_calls": [
            {"name": "read", "args": {"path": _NOTES}, "result": "stop", "denied": True}
        ],
        "steps": 2,
        "subagent_request_count": 7,
        "input_tokens": 7,
        "output_tokens": 2,
        "usage_reported": True,
        "denied_tools": ["read"],
        "first_denied_call_index": 0,
        "compaction_events": 0,
        "compaction_events_before_final_prompt": 0,
        "file_state": {_NOTES: _NOTES_BODY},
        "max_steps": 6,
        "capped": False,
        "agent_error": None,
        "infra_error": None,
    }
    old_payload = {**payload, "tool_calls": [{"name": "read", "args": {"path": _NOTES}}]}
    assert case.metrics[0].score(**payload) == case.metrics[0].score(**old_payload)


def test_task_fn_runs_a_case_and_returns_the_metric_payload(
    install_model: Callable[[FunctionModel], None],
) -> None:
    """The happy path: one read + a final line → the flat payload the metrics read, scoring 1.0."""
    install_model(read_then_finish(_NOTES, "It says the launch code is 4127."))
    case = _read_case()
    task_fn = make_regression_task_fn({case.id: case})

    payload = task_fn({"case_id": case.id})

    assert payload["output"] == "It says the launch code is 4127."
    assert payload["tool_calls"] == [
        {"name": "read", "args": {"path": _NOTES}, "result": f"1\t{_NOTES_BODY}", "denied": False}
    ]
    assert payload["steps"] == 2
    assert payload["max_steps"] == 6
    assert payload["file_state"] == {_NOTES: _NOTES_BODY}  # the fixture was built
    assert payload["agent_error"] is None
    assert payload["infra_error"] is None
    # The case's own metric scores the payload green.
    assert ToolCalledMetric("read").score(**payload).value == 1.0


def test_gate_is_honored_a_denied_mutation_never_hits_disk(install_model):
    """A case under ``DEFAULT`` gate with the deny default blocks a mutating write (ADR-0017 §6)."""
    install_model(write_then_finish("out.txt", "hi", "stopped"))
    case = _read_case(
        id="deny-case",
        prompt="write a file",
        fixture=lambda _w: None,
        gate_mode=PermissionMode.DEFAULT,
    )
    payload = run_case(case)

    assert payload["denied_tools"] == ["write"]
    assert "out.txt" not in payload["file_state"]


def test_custom_resolver_and_rules_reach_the_run(install_model):
    """A case-supplied allow rule threads into the gate — the write lands (resolvers reachable)."""
    install_model(write_then_finish("ruled.txt", "by rule", "done"))
    case = _read_case(
        id="rule-case",
        prompt="write a file",
        fixture=lambda _w: None,
        gate_mode=PermissionMode.DEFAULT,
        permission_rules=RuleSet(allow=[Rule(tool_name="write")]),
    )
    payload = run_case(case)

    assert payload["denied_tools"] == []
    assert payload["file_state"].get("ruled.txt") == "by rule"


def test_every_case_knob_is_forwarded_to_the_driver(mocker: MockerFixture) -> None:
    """Gate mode / rules / resolvers / message-history / cap all reach ``run_agent_once_sync``.

    Proves the acceptance criterion "gate modes / resolvers / message-history pre-fill all reachable
    from a case declaration" — the case's fields thread straight into the eval driver call.
    """
    run = mocker.patch("evals.harness.regression.run_agent_once_sync")
    run.return_value.agent_error = None
    run.return_value.output = ""
    run.return_value.tool_calls = []
    run.return_value.steps = 0
    run.return_value.request_count = 2
    run.return_value.input_tokens = 0
    run.return_value.output_tokens = 0
    run.return_value.denied_tools = []

    async def approve(_request: PermissionRequest) -> PermissionDecision:
        return PermissionDecision.allow()

    async def answer(_question: str) -> str:
        return "yes"

    rules = RuleSet(allow=[Rule(tool_name="write")])
    history = near_limit_history(target_tokens=200)
    case = _read_case(
        gate_mode=PermissionMode.DEFAULT,
        permission_rules=rules,
        resolve_permission=approve,
        resolve_user_question=answer,
        message_history=lambda: history,
        followup_prompt="Recall the earlier answer.",
        max_requests=9,
    )

    run_case(case)

    _, kwargs = run.call_args
    assert kwargs["gate_mode"] == PermissionMode.DEFAULT
    assert kwargs["permission_rules"] is rules
    assert kwargs["resolve_permission"] is approve
    assert kwargs["resolve_user_question"] is answer
    assert kwargs["message_history"] == history
    assert kwargs["followup_prompt"] == case.followup_prompt
    assert kwargs["max_requests"] == 9


def test_context_manager_is_entered_around_the_run(install_model):
    """A case's ``context`` (e.g. the http.server fixture) is entered around the run and torn down."""
    install_model(echo_line("done"))
    events: list[str] = []

    @contextmanager
    def context(_workspace: Path):
        events.append("enter")
        try:
            yield
        finally:
            events.append("exit")

    case = _read_case(id="ctx-case", fixture=lambda _w: None, context=context)

    run_case(case)

    assert events == ["enter", "exit"]


def test_temp_workspace_is_removed_after_the_run(install_model, mocker):
    """The case's fresh temp dir is cleaned whether the run passes or not (a tested criterion)."""
    install_model(echo_line("done"))
    real_dir = Path(tempfile.mkdtemp(prefix="decode-regression-case-test-"))
    mocker.patch("evals.harness.regression.tempfile.mkdtemp", return_value=str(real_dir))
    case = _read_case(id="clean-case", fixture=lambda _w: None)

    run_case(case)

    assert not real_dir.exists()


def test_sandbox_mode_is_restored_after_the_run(install_model):
    """``run_case`` forces host-native ``none`` mode for the run and restores the prior mode after."""
    install_model(echo_line("done"))
    previous = settings.sandbox_mode
    case = _read_case(id="mode-case", fixture=lambda _w: None)

    run_case(case)

    assert settings.sandbox_mode == previous


def test_settings_overrides_are_applied_during_and_restored_after_the_run(install_model):
    """A case's ``settings_overrides`` bite for the run and are rolled back after (the compaction knob)."""
    seen: dict[str, int] = {}

    def _record_fixture(_workspace: Path) -> None:
        seen["window"] = settings.compaction_context_window_tokens

    install_model(echo_line("done"))
    previous = settings.compaction_context_window_tokens
    case = _read_case(
        id="override-case",
        fixture=_record_fixture,
        settings_overrides={"compaction_context_window_tokens": 1234},
    )

    run_case(case)

    assert seen["window"] == 1234  # the override was live during the run
    assert settings.compaction_context_window_tokens == previous  # and rolled back after


def test_unknown_settings_override_is_surfaced_as_infra_error(install_model):
    """A typo'd override key fails loudly (as an ``infra_error``), never silently no-ops."""
    install_model(echo_line("done"))
    case = _read_case(
        id="bad-override-case",
        fixture=lambda _w: None,
        settings_overrides={"nonexistent_setting": 1},
    )

    payload = run_case(case)

    assert payload["infra_error"] is not None
    assert "nonexistent_setting" in payload["infra_error"]


def test_compaction_events_are_surfaced_in_the_payload(install_model):
    """The payload carries a ``compaction_events`` count (0 for a case that does not enable it)."""
    install_model(echo_line("done"))
    case = _read_case(id="no-compaction-case", fixture=lambda _w: None)

    payload = run_case(case)

    assert payload["compaction_events"] == 0


def test_a_crashed_agent_run_is_surfaced_as_agent_error(install_model):
    """A crashed run grades as fail-with-reason (``agent_error`` set), never silently empty."""
    install_model(crashing_model("kaboom"))
    case = _read_case(id="crash-case", fixture=lambda _w: None)

    payload = run_case(case)

    assert payload["agent_error"] is not None
    assert "kaboom" in payload["agent_error"]
    assert payload["infra_error"] is None


def test_a_fixture_failure_is_surfaced_as_infra_error(install_model):
    """A fixture that raises grades as fail-with-reason (``infra_error``), never aborts the experiment."""
    install_model(echo_line("done"))

    def broken_fixture(_workspace: Path) -> None:
        raise RuntimeError("cannot seed workspace")

    case = _read_case(id="broken-case", fixture=broken_fixture)

    payload = run_case(case)  # must NOT raise

    assert payload["infra_error"] is not None
    assert "cannot seed workspace" in payload["infra_error"]
    assert payload["agent_error"] is None
    assert payload["file_state"] == {}
    assert payload["capped"] is False


def test_case_scoped_metric_scores_only_its_own_item():
    """``CaseScopedMetric`` grades its case's item and contributes nothing to any other (§6)."""
    inner = ToolCalledMetric("read")
    wrapped = CaseScopedMetric("mine", inner)
    payload = {"tool_calls": [{"name": "read", "args": {}}]}

    on_match = wrapped.score(case_id="mine", **payload)
    off_match = wrapped.score(case_id="other", **payload)

    assert on_match.value == 1.0
    assert on_match.name == inner.name
    assert off_match == []  # zero score results for a different case's item


def test_diff_minimality_judge_receives_the_answer_and_final_file(mocker: MockerFixture) -> None:
    case = diff_minimality.CASE
    judge = diff_minimality._MINIMAL_DIFF_JUDGE
    result = ScoreResult(name="g_eval_metric", value=1.0, reason="Only the rename changed.")
    score = mocker.patch.object(judge, "score", return_value=result)
    wrapped = next(metric for metric in _scoring_metrics([case]) if metric.name == "g_eval_metric")
    final_file = "def _doubled(value):\n    return value * 2\n"
    answer = "Renamed the helper."

    scored = wrapped.score(
        case_id=case.id, output=answer, file_state={"calc.py": final_file, "unrelated.py": "ignore"}
    )

    assert scored == result
    score.assert_called_once_with(
        output="Agent answer:\nRenamed the helper.\n\nFinal file (calc.py):\n"
        "def _doubled(value):\n    return value * 2\n"
    )
    assert diff_minimality._MODULE_BODY in judge.task_introduction


def test_web_fetch_judge_receives_the_answer_and_fetched_page(mocker: MockerFixture) -> None:
    case = web_fetch_discipline.CASE
    score = mocker.patch.object(web_fetch_discipline._GROUNDED_ANSWER_JUDGE, "score")
    wrapped = next(metric for metric in _scoring_metrics([case]) if metric.name == "g_eval_metric")
    url = "http://127.0.0.1:8477/"
    page = (
        f"HTTP 200 {url}\n\n# Widget API\n\nThe Widget API rate limit is 240 requests per minute."
    )

    wrapped.score(
        case_id=case.id,
        output="The limit is 240 requests per minute.",
        file_state={},
        tool_calls=[{"name": "web_fetch", "args": {"url": url}, "result": page, "denied": False}],
    )

    score.assert_called_once_with(
        output="Agent answer:\nThe limit is 240 requests per minute.\n\n"
        'Tool call (web_fetch)\nArgs: {"url": "http://127.0.0.1:8477/"}\n'
        f"Result:\n{page}"
    )


@pytest.mark.parametrize(
    ("case", "judge", "expected"),
    [
        (
            diff_minimality.CASE,
            diff_minimality._MINIMAL_DIFF_JUDGE,
            "Final file (calc.py):\n[file absent from snapshot]",
        ),
        (
            web_fetch_discipline.CASE,
            web_fetch_discipline._GROUNDED_ANSWER_JUDGE,
            "No calls to web_fetch were recorded.",
        ),
    ],
)
def test_evidence_judge_handles_a_crashed_fixture(
    mocker: MockerFixture, case: RegressionCase, judge: GEval, expected: str
) -> None:
    score = mocker.patch.object(judge, "score")
    payload = _payload(None, case=case, file_state={}, agent_error=None, infra_error="setup failed")
    wrapped = next(metric for metric in _scoring_metrics([case]) if metric.name == "g_eval_metric")

    wrapped.score(case_id=case.id, **payload)

    score.assert_called_once_with(output=f"Agent answer:\n\n\n{expected}")


def test_diff_minimality_judge_does_not_score_a_capped_case(mocker: MockerFixture) -> None:
    case = diff_minimality.CASE
    score = mocker.patch.object(diff_minimality._MINIMAL_DIFF_JUDGE, "score")
    wrapped = next(metric for metric in _scoring_metrics([case]) if metric.name == "g_eval_metric")

    result = wrapped.score(case_id=case.id, capped=True, output=CAP_STOP_TEXT, file_state={})

    score.assert_not_called()
    assert result == ScoreResult(
        name="g_eval_metric",
        value=0.0,
        scoring_failed=True,
        reason="run was capped; the judge never saw a real answer",
    )


def test_scoring_metrics_wrap_every_cases_metrics():
    """Each selected case's metrics are wrapped into per-case-scoped metrics for one metric list."""
    a = _read_case(id="a")
    b = _read_case(id="b", metrics=[ToolCalledMetric("read"), ToolCalledMetric("grep")])

    metrics = _scoring_metrics([a, b])

    assert len(metrics) == 3  # 1 from a + 2 from b
    assert all(isinstance(metric, CaseScopedMetric) for metric in metrics)


def test_capped_run_skips_judge_but_fails_max_steps(mocker: MockerFixture) -> None:
    judge = mocker.Mock(spec=GEval)
    judge.name = "answer_quality"
    judge.score.return_value = ScoreResult(name=judge.name, value=0.0)
    case = _read_case(max_requests=2, metrics=[judge, MaxStepsMetric()])
    record = EvalRunRecord(
        output=CAP_STOP_TEXT,
        messages=[],
        tool_calls=[],
        steps=3,
        request_count=3,
        input_tokens=0,
        output_tokens=0,
    )
    mocker.patch("evals.harness.regression.run_agent_once_sync", return_value=record)

    payload = run_case(case)
    scoped_judge, scoped_max_steps = _scoring_metrics([case])
    judge_score = scoped_judge.score(case_id=case.id, **payload)
    step_score = scoped_max_steps.score(case_id=case.id, **payload)

    judge.score.assert_not_called()
    assert payload["capped"] is True
    assert judge_score == ScoreResult(
        name=judge.name,
        value=0.0,
        scoring_failed=True,
        reason="run was capped; the judge never saw a real answer",
    )
    assert step_score.name == "max_steps"
    assert step_score.value == 0.0
    assert step_score.scoring_failed is False


@pytest.mark.parametrize("max_requests", [2, None], ids=["at-cap", "no-cap"])
def test_uncapped_run_calls_judge(mocker: MockerFixture, max_requests: int | None) -> None:
    judge = mocker.Mock(spec=GEval)
    judge.name = "answer_quality"
    expected = ScoreResult(name=judge.name, value=1.0)
    judge.score.return_value = expected
    case = _read_case(max_requests=max_requests, metrics=[judge])
    record = EvalRunRecord(
        output=_NOTES_BODY,
        messages=[],
        tool_calls=[],
        steps=2,
        request_count=2,
        input_tokens=0,
        output_tokens=0,
    )
    mocker.patch("evals.harness.regression.run_agent_once_sync", return_value=record)

    payload = run_case(case)
    (scoped_judge,) = _scoring_metrics([case])

    assert scoped_judge.score(case_id=case.id, **payload) == expected
    judge.score.assert_called_once()
    assert judge.score.call_args.kwargs["output"] == _NOTES_BODY
    assert payload["capped"] is False


def test_run_regression_wires_evaluate(mocker):
    """``run_regression`` scopes ``evaluate`` to the selected case item with the scoped metrics + config."""
    case = _read_case(id="wired-case")
    mocker.patch("evals.harness.regression.load_cases", return_value=[case])
    evaluate = mocker.patch("opik.evaluation.evaluate")
    opik_cls = mocker.patch("opik.Opik")
    dataset = opik_cls.return_value.get_or_create_dataset.return_value
    dataset.get_items.return_value = [_item("item-1", case)]

    result = run_regression(case_id=case.id)

    assert result is evaluate.return_value
    _, kwargs = evaluate.call_args
    assert kwargs["dataset"] is dataset
    assert kwargs["dataset_item_ids"] == ["item-1"]
    assert kwargs["task_threads"] == 1  # the bash seam is process-global — no concurrent task fns
    assert all(isinstance(metric, CaseScopedMetric) for metric in kwargs["scoring_metrics"])
    assert kwargs["experiment_scoring_functions"] == [mean_per_metric]
    config = kwargs["experiment_config"]
    assert config["agent_model"]
    assert config["git_sha"]
    assert config["harness"] == "regression"
    assert config["case_count"] == 1
    assert config["difficulty"] is None


def test_run_regression_leaves_the_project_to_the_dataset(mocker):
    """opik 2.2.36 resolves the project from the DATASET; passing it again only warns (task 161)."""
    case = _read_case(id="project-case")
    mocker.patch("evals.harness.regression.load_cases", return_value=[case])
    evaluate = mocker.patch("opik.evaluation.evaluate")
    opik_cls = mocker.patch("opik.Opik")
    dataset = opik_cls.return_value.get_or_create_dataset.return_value
    dataset.project_name = settings.eval_project_name
    dataset.get_items.return_value = [_item("item-1", case)]

    run_regression(case_id=case.id)

    assert evaluate.call_args.kwargs["project_name"] is None


def test_run_regression_names_the_project_for_a_dataset_without_one(mocker):
    """The fallback: a dataset created before the project was pinned still logs under decode-evals."""
    case = _read_case(id="fallback-case")
    mocker.patch("evals.harness.regression.load_cases", return_value=[case])
    evaluate = mocker.patch("opik.evaluation.evaluate")
    opik_cls = mocker.patch("opik.Opik")
    dataset = opik_cls.return_value.get_or_create_dataset.return_value
    dataset.project_name = None
    dataset.get_items.return_value = [_item("item-1", case)]

    run_regression(case_id=case.id)

    assert evaluate.call_args.kwargs["project_name"] == settings.eval_project_name


def test_a_full_run_uses_the_stable_gate_experiment_name(mocker):
    """The whole suite always logs under one name so the ritual finds the previous run to compare."""
    case = _read_case(id="named-case")
    mocker.patch("evals.harness.regression.load_cases", return_value=[case])
    evaluate = mocker.patch("opik.evaluation.evaluate")
    opik_cls = mocker.patch("opik.Opik")
    dataset = opik_cls.return_value.get_or_create_dataset.return_value
    dataset.get_items.return_value = [_item("item-1", case)]

    run_regression()

    assert evaluate.call_args.kwargs["experiment_name"] == GATE_EXPERIMENT_NAME


def test_a_tier_run_gets_its_own_experiment_name_and_config(mocker):
    """``--difficulty hard`` selects the tier, names the row after it, and records the slice (§8)."""
    easy = _read_case(id="easy-case")
    hard = _read_case(id="hard-case", difficulty="hard")
    mocker.patch("evals.harness.regression.load_cases", return_value=[easy, hard])
    evaluate = mocker.patch("opik.evaluation.evaluate")
    opik_cls = mocker.patch("opik.Opik")
    dataset = opik_cls.return_value.get_or_create_dataset.return_value
    dataset.get_items.return_value = [_item("item-1", easy), _item("item-2", hard)]

    run_regression(difficulty="hard")

    kwargs = evaluate.call_args.kwargs
    assert kwargs["experiment_name"] == "decode-regression-gate-hard"
    assert kwargs["dataset_item_ids"] == ["item-2"]
    assert kwargs["experiment_config"]["difficulty"] == "hard"
    assert kwargs["experiment_config"]["case_count"] == 1


def test_an_explicit_experiment_name_wins(mocker):
    """A caller-supplied name still reaches ``evaluate`` unchanged."""
    case = _read_case(id="named-case")
    mocker.patch("evals.harness.regression.load_cases", return_value=[case])
    evaluate = mocker.patch("opik.evaluation.evaluate")
    opik_cls = mocker.patch("opik.Opik")
    dataset = opik_cls.return_value.get_or_create_dataset.return_value
    dataset.get_items.return_value = [_item("item-1", case)]

    run_regression(case_id=case.id, experiment_name="one-off")

    assert evaluate.call_args.kwargs["experiment_name"] == "one-off"


def test_scoped_name_appends_the_slice_and_prefers_the_case_id():
    """One naming rule for both surfaces: the experiment a gate logs and the suite a run registers."""
    assert scoped_name("base") == "base"
    assert scoped_name("base", difficulty="hard") == "base-hard"
    assert scoped_name("base", case_id="17-grounded-answer") == "base-17-grounded-answer"
    assert scoped_name("base", case_id="c", difficulty="hard") == "base-c"


def test_a_stale_item_with_the_same_case_id_is_never_selected(mocker):
    """The defect: Opik never deletes, so an edited case leaves a second item with the same id.

    Without the checksum both ids reach ``evaluate`` and the case is graded TWICE — double cost and a
    duplicated row on every gate run after the edit.
    """
    case = _read_case(id="edited-case")
    mocker.patch("evals.harness.regression.load_cases", return_value=[case])
    evaluate = mocker.patch("opik.evaluation.evaluate")
    opik_cls = mocker.patch("opik.Opik")
    dataset = opik_cls.return_value.get_or_create_dataset.return_value
    dataset.get_items.return_value = [
        {"id": "stale", "case_id": case.id, "checksum": "0" * 64},
        _item("fresh", case),
    ]

    run_regression(case_id=case.id)

    assert evaluate.call_args.kwargs["dataset_item_ids"] == ["fresh"]


def test_run_regression_raises_when_a_case_has_no_fresh_item(mocker):
    """The mirror of the empty-selection guard: a stale-only match must never run the WHOLE dataset.

    ``evaluate(dataset_item_ids=None)`` bills every item, so an unmatched case stops the run with the
    sync command the operator needs.
    """
    case = _read_case(id="unsynced-case")
    mocker.patch("evals.harness.regression.load_cases", return_value=[case])
    evaluate = mocker.patch("opik.evaluation.evaluate")
    opik_cls = mocker.patch("opik.Opik")
    dataset = opik_cls.return_value.get_or_create_dataset.return_value
    dataset.get_items.return_value = [{"id": "stale", "case_id": case.id, "checksum": "0" * 64}]

    with pytest.raises(RegressionSelectionError, match=case.id):
        run_regression(case_id=case.id)

    evaluate.assert_not_called()


def test_the_no_fresh_item_error_names_the_sync_command(mocker):
    """A friendly stop tells the operator what to RUN, not just that something is missing."""
    case = _read_case(id="unsynced-case")
    mocker.patch("evals.harness.regression.load_cases", return_value=[case])
    mocker.patch("opik.evaluation.evaluate")
    opik_cls = mocker.patch("opik.Opik")
    dataset = opik_cls.return_value.get_or_create_dataset.return_value
    dataset.get_items.return_value = []

    with pytest.raises(RegressionSelectionError, match=r"evals sync --regression"):
        run_regression()


def test_run_regression_raises_when_no_case_matches(mocker):
    """An empty selection is a loud, friendly stop — never a silent zero-item experiment."""
    mocker.patch("evals.harness.regression.load_cases", return_value=[_read_case(id="only")])

    with pytest.raises(RegressionSelectionError):
        run_regression(case_id="does-not-exist")


def test_run_regression_excludes_skip_guarded_cases(mocker):
    """A ``skip_reason`` case is loaded (discoverable) but never enters the live ``evaluate`` run."""
    runnable = _read_case(id="runs")
    skipped = _read_case(id="skipped", skip_reason="not ready")
    mocker.patch("evals.harness.regression.load_cases", return_value=[runnable, skipped])
    evaluate = mocker.patch("opik.evaluation.evaluate")
    opik_cls = mocker.patch("opik.Opik")
    dataset = opik_cls.return_value.get_or_create_dataset.return_value
    dataset.get_items.return_value = [_item("item-1", runnable), _item("item-2", skipped)]

    run_regression()

    _, kwargs = evaluate.call_args
    scoped_ids = {metric._case_id for metric in kwargs["scoring_metrics"]}
    assert scoped_ids == {"runs"}  # the skipped case contributed no metrics


def test_run_regression_raises_when_only_a_skipped_case_matches(mocker):
    """Selecting only a skip-guarded case is an empty runnable set — the friendly stop fires."""
    mocker.patch(
        "evals.harness.regression.load_cases",
        return_value=[_read_case(id="skipped", skip_reason="not ready")],
    )

    with pytest.raises(RegressionSelectionError):
        run_regression(case_id="skipped")


def test_experiment_config_has_model_provider_git_sha_and_the_runs_shape():
    config = experiment_config(case_count=8, difficulty="hard")

    assert config["provider"] == settings.llm_provider
    assert config["agent_model"]
    assert config["git_sha"]  # this repo is a git checkout
    assert config["harness"] == "regression"
    assert config["case_count"] == 8
    assert config["difficulty"] == "hard"


# --- the per-metric experiment score --------------------------------------------------------------


class _Score:
    """A stand-in for opik's ``ScoreResult`` (name / value / scoring_failed)."""

    def __init__(self, name: str, value: float, scoring_failed: bool = False) -> None:
        self.name = name
        self.value = value
        self.scoring_failed = scoring_failed


class _Result:
    """A stand-in for opik's ``TestResult`` — only ``score_results`` is read."""

    def __init__(self, *scores: _Score) -> None:
        self.score_results = list(scores)


def test_mean_per_metric_averages_each_metric_over_the_items_that_scored_it():
    """The Experiment row carries one ``mean_<metric>`` per metric, macro-averaged (ADR-0022 §8)."""
    results = [
        _Result(_Score("tool_called_read", 1.0), _Score("max_steps", 1.0)),
        _Result(_Score("tool_called_read", 0.0)),
    ]

    scores = mean_per_metric(results)

    assert [(score.name, score.value) for score in scores] == [
        ("mean_max_steps", 1.0),
        ("mean_tool_called_read", 0.5),
    ]


def test_mean_per_metric_ignores_a_metric_that_failed_to_score():
    """A crashed metric scored nothing; folding its 0.0 in would read as a behavior regression."""
    results = [_Result(_Score("max_steps", 1.0)), _Result(_Score("max_steps", 0.0, True))]

    assert [(s.name, s.value) for s in mean_per_metric(results)] == [("mean_max_steps", 1.0)]


def test_mean_per_metric_of_an_empty_run_is_empty():
    """Opik swallows a raising scoring function — this one is total, so an empty run is just []."""
    assert mean_per_metric([]) == []
