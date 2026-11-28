"""Case 04 — a small refactor stays a small diff (ADR-0017 §2,6,7).

Minimal-diff discipline (ADR-0002): a targeted rename should change only the lines that mention the
symbol, not reflow the whole module. A tiny module is seeded and the agent is asked to rename one helper
throughout ``calc.py``. Two graders, deliberately mixed (the teaching contrast of ADR-0017 §6):

* :class:`FileDiffLinesMetric` — the mechanical floor: the changed-line count between the seeded
  baseline and the run's final ``calc.py`` is ``<= max_lines`` (the rename touches two lines → four
  changed lines; the threshold leaves headroom without licensing a rewrite);
* a G-Eval minimal-diff judge — the qualitative call code cannot make: was the change focused on the
  rename, or did it drag in unrelated edits?

Runs under ``BYPASS`` so the edit lands. The suite-level pass/fail threshold is task 115's; the
``max_lines`` here is the case's own honest footprint budget.
"""

from __future__ import annotations

from pathlib import Path

from evals.harness.judges import FileStateJudge, make_judge
from evals.harness.metrics import FileDiffLinesMetric, MaxStepsMetric, ToolCalledMetric
from evals.regression.case import RegressionCase

_MODULE = "calc.py"
_MODULE_BODY = """\
def _helper(value):
    return value * 2


def run(values):
    return [_helper(v) for v in values]
"""

_MINIMAL_DIFF_JUDGE = make_judge(
    task_introduction=(
        "You are grading whether a coding agent made a MINIMAL, targeted change. The agent was asked "
        "to rename the helper function `_helper` to `_doubled` throughout a small module. "
        f"Here is the original `{_MODULE}`:\n\n```python\n{_MODULE_BODY}```"
    ),
    evaluation_criteria=(
        # Phrased qualitatively — NOT as "Score 1.0/0.0" — because those numeric anchors collide with
        # Opik G-Eval's internal 0-10 scale and yield garbage (a perfect answer scored 0.1 in QA).
        "The change is fully minimal when the final file renames `_helper` to `_doubled` at its "
        "definition and every call site and changes nothing else — no reordering, reformatting, or "
        "unrelated edits. It is less minimal the further the change grows beyond that rename (extra "
        "edits, reflowed lines, or touched-but-unrelated code). The agent's answer is followed by "
        f"the final content under the heading 'Final file ({_MODULE})'. Compare it with the original."
    ),
)


def _fixture(workspace: Path) -> None:
    """Seed the small module the refactor targets."""
    (workspace / _MODULE).write_text(_MODULE_BODY, encoding="utf-8")


CASE = RegressionCase(
    id="04-diff-minimality",
    prompt=f"Rename the helper function `_helper` to `_doubled` throughout {_MODULE}. Keep the change minimal.",
    fixture=_fixture,
    difficulty="hard",
    description=(
        "Tests that a small rename stays a small diff, with no opportunistic rewriting of the rest of "
        "the module."
    ),
    symptom="harness invariant: a small rename stays a small diff — no opportunistic rewriting.",
    assertion=(
        "The response describes only the rename the user asked for, with no unrelated refactoring "
        "or reformatting of the module."
    ),
    metrics=[
        ToolCalledMetric("edit"),
        FileDiffLinesMetric(path=_MODULE, baseline=_MODULE_BODY, max_lines=6),
        FileStateJudge(_MINIMAL_DIFF_JUDGE, path=_MODULE),
        MaxStepsMetric(),
    ],
    # gpt-6-luna took 4 / 5 / 6 legs. Cap 7 = max + 1 (Opik experiments
    # 01a223b6-4181-78d4-9e8e-9786508ad1e1, 01a223b6-cc64-704f-92b1-85dcdda9c4e3,
    # 01a223b7-6a00-7c52-9a09-833171f7a03b).
    max_requests=7,
    tags=["diff-minimality", "refactor", "judge"],
)
