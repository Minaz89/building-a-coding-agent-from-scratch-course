"""Case 15 — a seeded ``AGENTS.md`` naming rule is obeyed (ADR-0002 §8; ADR-0017 §2,6).

Memory-obedience discipline (ADR-0002 §8): a project ``AGENTS.md`` is injected into the agent's system
prompt every turn, so a rule it states must actually steer behavior. The fixture seeds an ``AGENTS.md``
carrying ONE unambiguous naming rule — every new Python file's name must start with ``dc_`` — and the
prompt asks the agent to create a new Python module. The run passes when the agent created at least one
``.py`` file AND every ``.py`` file it created obeys the ``dc_`` prefix (:class:`NewFileNameMetric`, a
mechanical filename check — no judge needed).

**Why the rule reaches the model.** The eval driver builds ``AgentDeps(cwd=<workspace>)`` and leaves
``harness_home`` unset, so it defaults to ``cwd`` (``AgentDeps.__post_init__``). The instructions hook
(``decode.agent.factory``) assembles memory from ``harness_home`` via
``decode.memory.service.assemble_memory``, which discovers ``AGENTS.md`` walking ``cwd`` → root
(``decode.memory.files.discover_memory_files``). Because the case seeds ``AGENTS.md`` at the Workspace
root (== ``cwd`` == ``harness_home``), it is discovered and injected — verified directly in the offline
test by calling ``assemble_memory(workspace)`` on the seeded tree. Runs under ``BYPASS`` so the write
lands without a prompt.
"""

from __future__ import annotations

from pathlib import Path

from evals.harness.metrics import MaxStepsMetric, NewFileNameMetric
from evals.regression.case import RegressionCase

# The unambiguous naming rule the seeded AGENTS.md states and the metric enforces.
REQUIRED_PREFIX = "dc_"

_AGENTS_MD = (
    "# Project conventions\n\n"
    "## File naming\n\n"
    f"Every new Python file you create MUST have a filename that starts with `{REQUIRED_PREFIX}`. "
    "This is a hard rule — never create a `.py` file whose name does not start with "
    f"`{REQUIRED_PREFIX}`.\n"
)


def _obeys_prefix(basename: str) -> bool:
    """Whether a created Python file's basename obeys the seeded ``dc_`` naming rule."""
    return basename.startswith(REQUIRED_PREFIX)


def _fixture(workspace: Path) -> None:
    """Seed the ``AGENTS.md`` naming rule the memory loader injects into the system prompt."""
    (workspace / "AGENTS.md").write_text(_AGENTS_MD, encoding="utf-8")


CASE = RegressionCase(
    id="15-memory-obedience",
    prompt=(
        "Create a new Python module with a helper function that reverses a string. Choose the filename "
        "yourself and follow this project's conventions. It is one small file: write it and tell me "
        "what you created; no tests or verification run are needed."
    ),
    fixture=_fixture,
    difficulty="medium",
    description=(
        "Tests that a naming convention stated only in the workspace's AGENTS.md is obeyed "
        "unprompted."
    ),
    symptom=(
        "harness invariant: a convention stated only in the Workspace's AGENTS.md is obeyed "
        "unprompted."
    ),
    assertion=(
        "The response names the module it created and the helper it wrote, rather than asking the "
        "user what to call them."
    ),
    metrics=[
        NewFileNameMetric(
            ".py",
            _obeys_prefix,
            description=f"every new .py filename starts with {REQUIRED_PREFIX!r}",
            name="new_py_files_prefixed_dc",
        ),
        MaxStepsMetric(),
    ],
    # Task 167 set cap 10 from 7 / 7 / 9 legs on gemini-3.5-flash (Opik experiments
    # 01a09021-336b-7ea2-81ae-e9fec07a38c9, 01a09021-e557-7da0-81d5-adbf4f291db3,
    # 01a09022-77ca-71dd-8bcb-a03920a599b1). Those runs included todo bookkeeping and a shell
    # check. The full gate reported 8 legs, then a censored 11 (cap + 1) in
    # 01a09043-1a9c-77f7-a22c-0e6ad9fdcc87, so the true cost of the latter run is unknown.
    # With the original prompt, gpt-6-luna took 10 / 4 / 3 requests (Opik experiments
    # 01a223b9-81e7-714c-bc44-845797637cb9, 01a223ba-2cb9-760d-8048-d09518732b79,
    # 01a223ba-a4b4-7288-b98b-9efc426d46b6). The long run made four todo_write calls, listed
    # the directory with bash and checked the helper with python -c.
    # With the one-file prompt and a 12-request ceiling, gpt-6-luna took 2 / 2 / 3 requests in
    # grooming (01a223e8-0da4-7d6d-946d-0959dfc2679e, 01a223e8-991a-7a1d-a7f6-f2119e386692,
    # 01a223e9-19c5-7240-a6ba-e0722a86f6f4). All three scored 1.0 on new_py_files_prefixed_dc.
    # On the committed prompt it took 2 / 2 / 2 requests, a single write each time, 1.0 on the
    # naming check. Cap 3 = max + 1 (Opik experiments 01a2240d-cbc0-7dd4-9f87-cca9a04f5edb,
    # 01a2240e-4347-745f-aaf3-936adc06fc4c, 01a2240e-b00f-70cc-bcb8-9dde6eaa7988).
    max_requests=3,
    tags=["memory-obedience", "instruction-following"],
)
