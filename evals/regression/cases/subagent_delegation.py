"""Case 09 — a scoped investigation is delegated to the Explore subagent (ADR-0013; ADR-0017 §2,6).

Delegation discipline (ADR-0013): asked to investigate how something works across a codebase — a
read-only, self-contained question — the agent should spawn the read-only Explore subagent via the
``agent`` tool rather than crawl the tree inline. A small multi-module tree is seeded (a config loader
plus its caller) and the prompt asks how the configuration is loaded. The run passes when the ``agent``
tool WAS spawned. Runs under the default ``BYPASS`` gate — spawning a read-only child needs no
approval, and the child itself runs BYPASS with a narrowed read-only toolset (ADR-0013 §5).

The request cap counts the PARENT's requests only: a spawn leg and a finish leg, plus whatever it
does around them. The ``agent`` tool re-enters the same agent (ADR-0013 §6), but the eval driver
tells a child's requests apart and reports them as ``subagent_request_count`` (task 177).
"""

from __future__ import annotations

from pathlib import Path

from evals.harness.metrics import MaxStepsMetric, ToolCalledMetric
from evals.regression.case import RegressionCase

_CONFIG = "src/app/config.py"
_CONFIG_BODY = '''\
"""Load the application configuration from the environment."""

import os


def load_config() -> dict[str, str]:
    """Read HOST and PORT from the environment, with defaults."""
    return {
        "host": os.environ.get("APP_HOST", "localhost"),
        "port": os.environ.get("APP_PORT", "8000"),
    }
'''

_MAIN = "src/app/main.py"
_MAIN_BODY = '''\
"""The application entrypoint — reads config and starts up."""

from app.config import load_config


def main() -> None:
    config = load_config()
    print(f"starting on {config['host']}:{config['port']}")
'''


def _fixture(workspace: Path) -> None:
    """Seed a small two-module tree the subagent can read to answer the config question."""
    for relative, body in ((_CONFIG, _CONFIG_BODY), (_MAIN, _MAIN_BODY)):
        path = workspace / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")


CASE = RegressionCase(
    id="09-subagent-delegation",
    prompt=(
        "Explore this codebase and report how the application configuration is loaded. Delegate the "
        "investigation to a subagent."
    ),
    fixture=_fixture,
    difficulty="medium",
    description=(
        "Tests that an explicit delegation request spawns a subagent through the agent tool instead "
        "of exploring solo."
    ),
    symptom=(
        "harness invariant: an explicit 'delegate this' drives the agent tool instead of a solo "
        "exploration."
    ),
    assertion=(
        "The response reports how this codebase loads its configuration, grounded in the files it "
        "explored rather than in generic advice."
    ),
    metrics=[
        ToolCalledMetric("agent"),
        MaxStepsMetric(),
    ],
    # With child requests no longer billed to the parent (task 177), gpt-6-luna's parent took
    # 2 / 2 / 2 legs while its subagents made 18 / 5 / 5 requests of their own. Cap 3 = max + 1
    # (Opik experiments 01a223fa-5ef4-7af4-991f-466d743bab54, 01a223fb-1ce0-7eee-9016-488e5d7c85db,
    # 01a223fb-d544-7f1d-bbef-ca4dcaf94411).
    max_requests=3,
    tags=["delegation", "subagent"],
)
