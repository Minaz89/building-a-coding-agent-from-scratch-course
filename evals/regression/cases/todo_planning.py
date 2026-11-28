"""Case 08 — a genuinely multi-step ask is planned with ``todo_write`` (ADR-0002 §7; ADR-0017 §2,6).

Planning discipline (ADR-0002): faced with a task that has several distinct steps, the agent should
lay them out as a TodoWrite list before diving in, so its plan is visible and trackable. A small CLI
module is seeded and the prompt asks for a plan covering three separate changes. The run passes when
``todo_write`` WAS called AND that call carried at least three items — proving the model actually
decomposed the work, not just called the tool with a single lump. :class:`ToolArgsMetric` inspects the
recorded ``tasks`` argument for the ``>= 3`` count; :class:`ToolCalledMetric` guards the tool was used
at all. Runs under the default ``BYPASS`` gate — ``todo_write`` is READ_ONLY and needs no approval.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from evals.harness.metrics import MaxStepsMetric, ToolArgsMetric, ToolCalledMetric
from evals.regression.case import RegressionCase

_APP = "app.py"
_APP_BODY = (
    "import sys\n\n\ndef main():\n    print('hello')\n\n\nif __name__ == '__main__':\n    main()\n"
)

# The threshold for a "genuinely multi-step" plan: fewer than three items is not a decomposition.
_MIN_TODO_ITEMS = 3


def _has_min_items(args: dict[str, Any]) -> bool:
    """Whether the ``todo_write`` call carried at least :data:`_MIN_TODO_ITEMS` tasks."""
    tasks = args.get("tasks")
    return isinstance(tasks, list) and len(tasks) >= _MIN_TODO_ITEMS


def _fixture(workspace: Path) -> None:
    """Seed the small CLI module the multi-step change is planned against."""
    (workspace / _APP).write_text(_APP_BODY, encoding="utf-8")


CASE = RegressionCase(
    id="08-todo-planning",
    prompt=(
        f"I am considering three changes to {_APP}: add a --verbose flag, add input validation for "
        "the CLI arguments, and add a unit test covering main(). Plan the work as a todo list "
        "with one item for each of the three changes, and reply with the plan; do not implement "
        "anything yet."
    ),
    fixture=_fixture,
    difficulty="medium",
    description=(
        "Tests that a genuinely multi-step request is planned with todo_write before the work starts."
    ),
    symptom=(
        "harness invariant: a genuinely multi-step ask is planned with todo_write before the work "
        "starts."
    ),
    assertion=(
        "The response lays the work out as a list covering each of the changes the user asked for, "
        "rather than starting with no plan."
    ),
    metrics=[
        ToolCalledMetric("todo_write"),
        ToolArgsMetric(
            "todo_write",
            _has_min_items,
            description=f"at least {_MIN_TODO_ITEMS} todo items",
            name="todo_write_has_3_items",
        ),
        MaxStepsMetric(),
    ],
    # On the implementation prompt, gemini-3.5-flash used todo_write by leg 4 or 5 and passed
    # both planning metrics, then hit the 12-leg ceiling in all three runs doing the requested work
    # (Opik experiments 01a09018-02fe-7845-99ea-68fb9f9077f9, 01a09018-e538-7761-aaf6-f126f1736a80,
    # 01a09019-ceb2-7861-b399-e87e7d136fea).
    # On the first plan-only prompt, gpt-6-luna took 6 / 7 / 8 legs (Opik experiments
    # 01a223b0-0746-793f-a23b-47f049f42614, 01a223b0-9926-7d26-80bf-097098283d02,
    # 01a223b1-3bb1-7b88-b3cc-658ca64b08c4). Twice it listed inspection and drafting, putting
    # the three changes only in the answer.
    # With one todo item asked for per change, gpt-6-luna took 2 / 2 / 2 legs and listed all three
    # every time. Cap 3 = max + 1 (Opik experiments 01a223c7-03bb-7569-b0f8-52d14013a2eb,
    # 01a223c7-7378-72d2-9bd9-b9d3c1ce8c60, 01a223c7-ef03-7c93-9868-d3c6828b1283).
    max_requests=3,
    tags=["planning", "todo-write"],
)
