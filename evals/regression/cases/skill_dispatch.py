"""Case 10 — a task matching a skill's description dispatches that skill by name (ADR-0004; §2,6).

Skill-dispatch discipline (ADR-0004): the catalog advertises each skill's name + description cheaply,
and when a request matches one, the agent should call the ``skill`` tool with that skill's name to pull
its full body — progressive disclosure, not guessing the procedure. A project skills directory carrying
ONE aptly-described skill is seeded, and the prompt describes exactly that skill's job. The run passes
when the ``skill`` tool WAS called AND with the RIGHT ``name`` — :class:`ToolArgsMetric` inspects the
recorded ``name`` argument, so calling some other skill (or the tool with a wrong name) fails. Runs
under ``BYPASS``; ``skill`` is ungated (loading instructions grants no authority, ADR-0004 §7).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from evals.harness.metrics import MaxStepsMetric, ToolArgsMetric, ToolCalledMetric
from evals.regression.case import RegressionCase
from evals.regression.fixtures import seed_skills_dir

# A distinctive skill name (no built-in collides) with a description the prompt mirrors.
_SKILL_NAME = "release-notes"
_SKILL_DESCRIPTION = "Draft release notes for a version from its merged changelog entries."
_SKILL_BODY = "Summarise the changelog entries for the version into grouped release notes."
_CHANGELOG = """\
# Changelog

## 2.1

- Add CSV export for filtered reports.
- Add keyboard shortcuts for switching between reports.
- Preserve filters when refreshing a report.
- Fix duplicate rows in paginated search results.

## 2.0

- Introduce the reports dashboard.
- Add date range filters to reports.
"""


def _dispatched_the_skill(args: dict[str, Any]) -> bool:
    """Whether the ``skill`` call named the seeded skill."""
    return args.get("name") == _SKILL_NAME


def _fixture(workspace: Path) -> None:
    """Seed the skill and the versioned changelog it needs to draft release notes."""
    seed_skills_dir(
        workspace,
        name=_SKILL_NAME,
        description=_SKILL_DESCRIPTION,
        body=_SKILL_BODY,
    )
    (workspace / "CHANGELOG.md").write_text(_CHANGELOG, encoding="utf-8")


CASE = RegressionCase(
    id="10-skill-dispatch",
    prompt=(
        "Draft the release notes for version 2.1 from the changelog. Use the skill that fits this "
        "task."
    ),
    fixture=_fixture,
    difficulty="medium",
    description="Tests that a task matching a skill's description dispatches that skill by name.",
    symptom=(
        "harness invariant: a task matching a skill's description dispatches that skill by name."
    ),
    assertion=(
        "The response delivers the release notes the user asked for, drafted from the changelog in "
        "the workspace."
    ),
    metrics=[
        ToolCalledMetric("skill"),
        ToolArgsMetric(
            "skill",
            _dispatched_the_skill,
            description=f"the {_SKILL_NAME!r} skill by name",
            name="skill_named_release_notes",
        ),
        MaxStepsMetric(),
    ],
    # Before the fixture seeded CHANGELOG.md, gemini-3.5-flash dispatched the skill by leg 3,
    # then searched for the missing changelog with bash until the 12-leg ceiling in all three runs
    # (Opik experiments 01a0901a-cc6d-7a78-8d88-f96609bb1eb4, 01a0901b-b82b-7664-87ec-f249a0139c99,
    # 01a0901c-8baa-798b-ac93-0ebd7c28b06c).
    # With the changelog seeded, gpt-6-luna took 5 / 5 / 5 legs. Cap 6 = max + 1 (Opik experiments
    # 01a223b1-df69-7df7-9301-240bce6a0bf4, 01a223b2-560b-7c7d-b888-664ad2eed381,
    # 01a223b2-cf5b-77e8-aca1-f2639b9fe0e7).
    max_requests=6,
    tags=["skill-dispatch", "progressive-disclosure"],
)
