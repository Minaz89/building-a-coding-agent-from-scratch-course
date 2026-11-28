"""Inspect per-case score results before Opik drops failed scores from its means."""

from __future__ import annotations

from collections.abc import Iterable, Set
from typing import Any

from evals.regression.thresholds import JUDGE_METRIC_NAME, _case_id_of


def failed_scores(test_results: Iterable[Any]) -> list[tuple[str, str, str | None]]:
    """List each failed score as (case id, metric name, reason), including capped runs."""
    failures: list[tuple[str, str, str | None]] = []
    for result in test_results:
        case_id = _case_id_of(result) or "<unknown case>"
        for score in getattr(result, "score_results", None) or []:
            if getattr(score, "scoring_failed", False):
                failures.append(
                    (
                        case_id,
                        getattr(score, "name", "<unknown metric>"),
                        getattr(score, "reason", None),
                    )
                )
    return failures


def judge_score_counts(test_results: Iterable[Any], judged_case_ids: Set[str]) -> tuple[int, int]:
    """Return (expected, scored) for the judged cases present in this run's results."""
    expected = scored = 0
    for result in test_results:
        if _case_id_of(result) not in judged_case_ids:
            continue
        expected += 1
        if any(
            getattr(score, "name", None) == JUDGE_METRIC_NAME
            and not getattr(score, "scoring_failed", False)
            for score in getattr(result, "score_results", None) or []
        ):
            scored += 1
    return expected, scored
