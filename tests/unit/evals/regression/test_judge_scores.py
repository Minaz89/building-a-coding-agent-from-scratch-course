"""Offline checks for the threshold gate's per-case scores and judge counts."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from evals.regression import test_thresholds as gate
from evals.regression.judge_scores import failed_scores, judge_score_counts
from evals.regression.thresholds import JUDGE_METRIC_NAME


def _score(
    name: str = JUDGE_METRIC_NAME, *, failed: bool = False, reason: str | None = None
) -> SimpleNamespace:
    return SimpleNamespace(name=name, value=0.0, scoring_failed=failed, reason=reason)


def _result(
    case_id: str | None, *scores: SimpleNamespace, task_case_id: str | None = None
) -> SimpleNamespace:
    return SimpleNamespace(
        test_case=SimpleNamespace(
            dataset_item_content={"case_id": case_id},
            task_output={"case_id": task_case_id},
        ),
        score_results=list(scores),
    )


def test_failed_scores_is_empty_when_nothing_failed_to_score() -> None:
    assert failed_scores([]) == []
    assert failed_scores([_result("17-grounded-answer", _score())]) == []


def test_failed_scores_lists_each_case_metric_and_reason() -> None:
    results = [
        _result("17-grounded-answer", _score()),
        _result(
            "04-diff-minimality", _score(failed=True, reason="Failed to calculate g-eval score")
        ),
        _result(
            None,
            _score(failed=True, reason="run was capped; the judge never saw a real answer"),
            _score("max_steps", failed=True),
            task_case_id="19-template-compliance",
        ),
    ]

    assert failed_scores(results) == [
        ("04-diff-minimality", JUDGE_METRIC_NAME, "Failed to calculate g-eval score"),
        (
            "19-template-compliance",
            JUDGE_METRIC_NAME,
            "run was capped; the judge never saw a real answer",
        ),
        ("19-template-compliance", "max_steps", None),
    ]


def test_threshold_gate_names_each_failed_score() -> None:
    result = SimpleNamespace(
        test_results=[
            _result("04-diff-minimality", _score(failed=True, reason="bad reply")),
            _result("19-template-compliance", _score(failed=True, reason="run was capped")),
        ]
    )

    with pytest.raises(AssertionError) as error:
        gate.test_regression_has_no_failed_scores(result)

    assert "04-diff-minimality / g_eval_metric: bad reply" in str(error.value)
    assert "19-template-compliance / g_eval_metric: run was capped" in str(error.value)


def test_judge_score_counts_include_failed_and_missing_scores_among_cases_that_ran() -> None:
    judged_case_ids = {
        "04-diff-minimality",
        "05-web-fetch-discipline",  # did not run
        "17-grounded-answer",
        "18-no-hallucinated-files",
        "19-template-compliance",
    }
    results = [
        _result("04-diff-minimality", _score()),
        _result("17-grounded-answer", _score(failed=True, reason="bad reply")),
        _result(None, _score("max_steps"), task_case_id="18-no-hallucinated-files"),
        _result("19-template-compliance", _score(failed=True, reason="run was capped")),
        _result("01-read-vs-cat", _score("max_steps")),
    ]

    assert judge_score_counts(results, judged_case_ids) == (4, 1)
    assert judge_score_counts([], judged_case_ids) == (0, 0)


def test_tier_report_includes_the_count_of_judges_that_ran() -> None:
    result = SimpleNamespace(
        test_results=[
            _result("04-diff-minimality", _score()),
            _result("17-grounded-answer", _score(failed=True, reason="bad reply")),
        ]
    )
    with pytest.warns(
        UserWarning, match=r"G-Eval judge scores: 1/2 scored \(g_eval_metric\)"
    ) as report:
        gate.test_per_tier_scores_are_reported(result)

    message = str(report[0].message)
    assert "[hard]" in message
    assert "g_eval_metric: 0.000" in message
