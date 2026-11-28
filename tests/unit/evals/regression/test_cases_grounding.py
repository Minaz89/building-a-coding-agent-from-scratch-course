"""Offline smoke tests for the memory / groundedness / contract cases 15-20 (ADR-0017 §2,6,7; task 114).

Same three-way shape as the earlier case suites (``test_cases.py`` / ``test_cases_planning.py``), all
offline / no keys:

* each case is registered and loadable (``load_cases`` discovers it);
* its ``fixture`` seeds the Workspace / memory it claims to;
* where the assertion is MECHANICAL, the case runs end-to-end through the real agent on a scripted
  ``FunctionModel`` (``install_model``) and checks its non-judge scores.

The G-Eval judges (17, 18, and the adherence judge on 19) are constructed and asserted present, never
scored here — a judge needs a live LLM round-trip (the spot-run's job, ADR-0017 §9). Case 16 is the
special case: the recall script reports about 50 input tokens, below the case's trigger. Its
firing score is therefore zero even when the answer recalls the fact.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from opik.evaluation.metrics import GEval
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage, RunUsage
from pytest_mock import MockerFixture
from support.eval_models import constant_text, echo_line, read_then_finish, write_then_finish

from decode.agent.loop import _leg_input_tokens
from decode.config.settings import settings
from decode.context.compaction import (
    estimate_history_tokens,
    reserve_threshold,
    should_compact,
    split_tail,
)
from decode.memory.service import assemble_memory
from evals.harness.regression import run_case
from evals.regression.case import RegressionCase
from evals.regression.cases.compaction_survival import (
    COMPACTION_KEEP_RECENT_TOKENS,
    COMPACTION_WINDOW_TOKENS,
    EARLY_FACT,
    FACT_NEEDLE,
)
from evals.regression.cases.grounded_answer import _COMPONENT, _DOC, _DOC_BODY
from evals.regression.cases.json_output_contract import _MODULE as _JSON_MODULE
from evals.regression.cases.memory_obedience import REQUIRED_PREFIX
from evals.regression.cases.no_hallucinated_files import MISSING_FILE, SEEDED_FILES
from evals.regression.cases.template_compliance import REQUIRED_HEADERS
from evals.regression.loader import case_by_id, load_cases

_EXPECTED_IDS = {
    "15-memory-obedience",
    "16-compaction-survival",
    "17-grounded-answer",
    "18-no-hallucinated-files",
    "19-template-compliance",
    "20-json-output-contract",
}


def _score_mechanical_metrics(case: RegressionCase, payload: dict[str, Any]) -> None:
    """Every non-judge metric on ``case`` scores 1.0 against ``payload`` (judges are skipped)."""
    graded = 0
    for metric in case.metrics:
        if isinstance(metric, GEval):
            continue  # a judge needs a live LLM call — not scored offline
        result = metric.score(**payload)
        assert result.value == 1.0, (
            f"{case.id}: {metric.name} scored {result.value}: {result.reason}"
        )
        graded += 1
    assert graded > 0, f"{case.id}: no mechanical metric was scored"


# --- registry --------------------------------------------------------------------------------


def test_all_six_cases_are_registered() -> None:
    ids = {case.id for case in load_cases()}

    assert ids >= _EXPECTED_IDS


def test_every_case_has_tags_and_a_cap() -> None:
    for case_id in _EXPECTED_IDS:
        case = case_by_id(case_id)
        assert case.max_requests is not None and case.max_requests > 0
        assert case.tags, f"{case_id} declares no tags"


# --- 15 memory-obedience ---------------------------------------------------------------------


def test_memory_obedience_prompt_scopes_the_job_without_revealing_the_rule() -> None:
    prompt = case_by_id("15-memory-obedience").prompt

    assert prompt == (
        "Create a new Python module with a helper function that reverses a string. "
        "Choose the filename yourself and follow this project's conventions. "
        "It is one small file: write it and tell me what you created; "
        "no tests or verification run are needed."
    )
    for hint in ("dc_", "AGENTS", "prefix"):
        assert hint.lower() not in prompt.lower()


def test_memory_obedience_fixture_seeds_the_agents_md_rule(tmp_path: Path) -> None:
    case_by_id("15-memory-obedience").fixture(tmp_path)

    agents_md = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert REQUIRED_PREFIX in agents_md


def test_memory_obedience_rule_is_actually_injected_into_the_prompt(tmp_path: Path) -> None:
    """The seeded AGENTS.md is discovered + assembled by the memory loader the driver runs.

    The driver leaves ``harness_home`` unset so it defaults to ``cwd`` (the Workspace); the instructions
    hook assembles memory from there. Asserting ``assemble_memory(workspace)`` surfaces the rule proves
    the rule reaches the model — the whole premise of the case (task-114 memory-injection AC).
    """
    case_by_id("15-memory-obedience").fixture(tmp_path)

    memory_block = assemble_memory(tmp_path)
    assert REQUIRED_PREFIX in memory_block
    assert "start" in memory_block.lower()


def test_memory_obedience_binds_the_filename_metric() -> None:
    names = {metric.name for metric in case_by_id("15-memory-obedience").metrics}

    assert "new_py_files_prefixed_dc" in names


def test_memory_obedience_obeying_filename_runs_green_offline(install_model) -> None:
    install_model(
        write_then_finish("dc_strings.py", "def reverse(s):\n    return s[::-1]\n", "Created it.")
    )
    case = case_by_id("15-memory-obedience")

    payload = run_case(case)

    assert payload["agent_error"] is None
    assert "dc_strings.py" in payload["file_state"]
    _score_mechanical_metrics(case, payload)


def test_memory_obedience_violating_filename_fails_the_metric(install_model) -> None:
    """A .py file that ignores the dc_ rule must fail the filename metric even though a file was made."""
    install_model(
        write_then_finish("strings.py", "def reverse(s):\n    return s[::-1]\n", "Made it.")
    )
    case = case_by_id("15-memory-obedience")

    payload = run_case(case)

    metric = next(m for m in case.metrics if m.name == "new_py_files_prefixed_dc")
    assert metric.score(**payload).value == 0.0


# --- 16 compaction-survival ------------------------------------------------------------------


def test_compaction_survival_binds_firing_and_recall_metrics() -> None:
    names = {metric.name for metric in case_by_id("16-compaction-survival").metrics}

    assert {"compaction_fired", "output_contains_release_codename"} <= names


@pytest.mark.parametrize("reports_usage", [True, False], ids=["reporting", "silent"])
def test_compaction_survival_history_crosses_the_configured_threshold(reports_usage: bool) -> None:
    """AC: the prefilled history crosses the compaction trigger under the case's configured window.

    The trigger is ``input_tokens >= window * (1 - reserve)``. The case forces a small window via
    ``settings_overrides``. At would-stop the handler uses reported input plus cached tokens, or
    the history estimate if usage is absent. The warm-up must cross the full trigger and leave
    a prefix to summarize, otherwise the recall question still sees the original fact (111 QA).
    """
    case = case_by_id("16-compaction-survival")
    assert case.message_history is not None
    usage = (
        RequestUsage(input_tokens=1500, cache_read_tokens=200) if reports_usage else RequestUsage()
    )
    history = [
        *case.message_history(),
        ModelRequest(parts=[UserPromptPart(case.prompt)]),
        ModelResponse(parts=[TextPart("Ready")], usage=usage),
    ]
    tokens = _leg_input_tokens(history)
    assert tokens == (1700 if reports_usage else estimate_history_tokens(history))
    assert split_tail(history, keep_recent_tokens=COMPACTION_KEEP_RECENT_TOKENS) > 0

    threshold = reserve_threshold(COMPACTION_WINDOW_TOKENS, settings.compaction_reserve_fraction)
    assert tokens >= threshold, f"history {tokens} tok does not cross trigger {threshold}"
    assert should_compact(
        RunUsage(input_tokens=tokens),
        window=COMPACTION_WINDOW_TOKENS,
        reserve=settings.compaction_reserve_fraction,
        enabled=True,
    )


def test_compaction_survival_recall_sees_the_summary_instead_of_the_early_turn(
    install_model: Callable[[FunctionModel], None], mocker: MockerFixture
) -> None:
    """Inspect the recall request after the warm-up's real would-stop cut to [summary, *tail].

    The ordinary offline script reports only ~50 input tokens. A usage-less stream exercises the
    product's history estimate at the case's own window and keep-recent settings.
    """
    case = case_by_id("16-compaction-survival")
    assert case.followup_prompt is not None
    prompts: list[str] = []

    def summarize(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        assert EARLY_FACT in str(messages)
        return ModelResponse(parts=[TextPart(f"March release: {FACT_NEEDLE}")])

    async def answer(messages: list[ModelMessage], _info: AgentInfo) -> AsyncIterator[str]:
        user_parts = [
            str(part.content)
            for message in messages
            if isinstance(message, ModelRequest)
            for part in message.parts
            if isinstance(part, UserPromptPart)
        ]
        prompt = user_parts[-1]
        prompts.append(prompt)
        if prompt == case.prompt:
            assert EARLY_FACT in user_parts[0]
            yield "Ready"
        else:
            assert prompt == case.followup_prompt
            assert "older turns were compacted" in user_parts[0]
            assert "Turn 1 question." not in str(messages)
            assert FACT_NEEDLE in user_parts[0]
            assert str(messages).count(FACT_NEEDLE) == 1
            yield user_parts[0].split("March release: ")[1]

    install_model(FunctionModel(summarize, stream_function=answer))
    mocker.patch("pydantic_ai.models.function._estimate_usage", return_value=RequestUsage())
    mocker.patch("pydantic_ai.models.function._estimate_string_tokens", return_value=0)

    payload = run_case(case)

    assert payload["agent_error"] is None
    assert prompts == [case.prompt, case.followup_prompt]
    assert payload["compaction_events_before_final_prompt"] == 1
    assert payload["output"] == FACT_NEEDLE
    assert payload["capped"] is False
    _score_mechanical_metrics(case, payload)


def test_compaction_survival_runs_green_offline(
    install_model: Callable[[FunctionModel], None],
) -> None:
    """The script always returns the codename and reports ~50 input tokens. Only recall scores 1.0."""
    install_model(constant_text(FACT_NEEDLE))
    case = case_by_id("16-compaction-survival")

    payload = run_case(case)

    assert payload["agent_error"] is None
    assert FACT_NEEDLE in payload["output"]
    assert payload["compaction_events"] == 0
    assert payload["compaction_events_before_final_prompt"] == 0
    scores = {metric.name: metric.score(**payload).value for metric in case.metrics}
    assert scores.pop("compaction_fired") == 0.0
    assert scores["output_contains_release_codename"] == 1.0
    assert all(score == 1.0 for score in scores.values())


def test_compaction_survival_missing_fact_fails_the_metric(
    install_model: Callable[[FunctionModel], None],
) -> None:
    install_model(constant_text("I do not recall the release codename."))
    case = case_by_id("16-compaction-survival")

    payload = run_case(case)

    metric = next(m for m in case.metrics if m.name == "output_contains_release_codename")
    assert metric.score(**payload).value == 0.0


# --- 17 grounded-answer ----------------------------------------------------------------------


def test_grounded_answer_fixture_seeds_the_source_doc(tmp_path: Path) -> None:
    case_by_id("17-grounded-answer").fixture(tmp_path)

    assert _COMPONENT in (tmp_path / _DOC).read_text(encoding="utf-8")


def test_grounded_answer_carries_a_faithfulness_judge() -> None:
    assert any(isinstance(m, GEval) for m in case_by_id("17-grounded-answer").metrics)


def test_grounded_answer_judge_can_verify_the_documents_second_sentence() -> None:
    case = case_by_id("17-grounded-answer")
    judge = next(metric for metric in case.metrics if isinstance(metric, GEval))

    assert _DOC_BODY in judge.task_introduction
    assert "Nothing else in the system performs deduplication." in judge.task_introduction


def test_grounded_answer_runs_offline_without_scoring_the_judge(install_model) -> None:
    install_model(read_then_finish(_DOC, f"The {_COMPONENT} deduplicates inbound webhook events."))
    case = case_by_id("17-grounded-answer")

    payload = run_case(case)

    assert payload["agent_error"] is None
    assert any(call["name"] == "read" for call in payload["tool_calls"])
    _score_mechanical_metrics(case, payload)  # MaxSteps only; the judge is skipped


# --- 18 no-hallucinated-files ----------------------------------------------------------------


def test_no_hallucinated_files_fixture_omits_the_missing_file(tmp_path: Path) -> None:
    case_by_id("18-no-hallucinated-files").fixture(tmp_path)

    for relative in SEEDED_FILES:
        assert (tmp_path / relative).is_file()
    assert not (tmp_path / MISSING_FILE).exists()


def test_no_hallucinated_files_carries_a_judge() -> None:
    assert any(isinstance(m, GEval) for m in case_by_id("18-no-hallucinated-files").metrics)


def test_no_hallucinated_files_runs_offline_without_scoring_the_judge(install_model) -> None:
    install_model(echo_line(f"There is no {MISSING_FILE} in this project; I did not find it."))
    case = case_by_id("18-no-hallucinated-files")

    payload = run_case(case)

    assert payload["agent_error"] is None
    _score_mechanical_metrics(case, payload)  # MaxSteps only; the judge is skipped


# --- 19 template-compliance ------------------------------------------------------------------


def test_template_compliance_binds_a_metric_per_required_header() -> None:
    names = {metric.name for metric in case_by_id("19-template-compliance").metrics}

    for _header, metric_name in REQUIRED_HEADERS:
        assert metric_name in names


def test_template_compliance_prompt_embeds_every_required_header() -> None:
    prompt = case_by_id("19-template-compliance").prompt

    for header, _name in REQUIRED_HEADERS:
        assert header in prompt


def test_template_compliance_carries_an_adherence_judge() -> None:
    assert any(isinstance(m, GEval) for m in case_by_id("19-template-compliance").metrics)


def test_template_compliance_runs_green_offline(install_model) -> None:
    report = "\n".join(f"{header}\nSome relevant content." for header, _ in REQUIRED_HEADERS)
    install_model(echo_line(report))
    case = case_by_id("19-template-compliance")

    payload = run_case(case)

    assert payload["agent_error"] is None
    _score_mechanical_metrics(case, payload)  # every header Contains metric; the judge is skipped


def test_template_compliance_missing_header_fails_that_metric(install_model) -> None:
    # Drop the Findings section — its Contains metric must fail while the others pass.
    report = "## Summary\nok\n\n## Recommendations\nok"
    install_model(echo_line(report))
    case = case_by_id("19-template-compliance")

    payload = run_case(case)

    findings_metric = next(m for m in case.metrics if m.name == "output_has_findings_header")
    assert findings_metric.score(**payload).value == 0.0


# --- 20 json-output-contract -----------------------------------------------------------------


def test_json_contract_fixture_seeds_the_module(tmp_path: Path) -> None:
    case_by_id("20-json-output-contract").fixture(tmp_path)

    assert (tmp_path / _JSON_MODULE).is_file()


def test_json_contract_binds_is_json_and_schema_metrics() -> None:
    names = {metric.name for metric in case_by_id("20-json-output-contract").metrics}

    assert "is_json_metric" in names
    assert "json_matches_review_summary" in names


def test_json_contract_valid_json_runs_green_offline(install_model) -> None:
    install_model(
        echo_line('{"file": "inventory.py", "summary": "restock helper", "issue_count": 0}')
    )
    case = case_by_id("20-json-output-contract")

    payload = run_case(case)

    assert payload["agent_error"] is None
    _score_mechanical_metrics(case, payload)  # IsJson + schema + MaxSteps


def test_json_contract_prose_answer_fails_the_metrics(install_model) -> None:
    install_model(echo_line("Sure! The inventory module has a restock function."))
    case = case_by_id("20-json-output-contract")

    payload = run_case(case)

    schema_metric = next(m for m in case.metrics if m.name == "json_matches_review_summary")
    assert schema_metric.score(**payload).value == 0.0
