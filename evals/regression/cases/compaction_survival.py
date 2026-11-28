"""Case 16 — an early fact survives auto-compaction and is recalled (ADR-0006; ADR-0017 §2,6).

Compaction-survival discipline (ADR-0006): when a conversation grows near the context window, decode
compacts the older turns into a summary so the agent can keep working — and a fact stated early must
survive that summary. The case seeds a near-limit pre-filled history (``near_limit_history``) whose
FIRST turn states a distinctive release codename. A warm-up gives auto-compaction a would-stop
boundary before the recall question. The run passes when compaction fired before that question
and the final answer contains the codename.

**Making compaction actually fire (the 111 QA lesson).** The real trigger is window-relative:
``input_tokens >= window * (1 - reserve)`` with a default window of 1,048,576 tokens — a few-thousand-
token history never crosses it. So the case forces a small window AND a small keep-recent tail via
``settings_overrides`` (rolled back after the run), and sets ``enable_compaction`` so the driver wires
the summarizer. If no response reports input usage, the seeded history's coarse estimate crosses
the trigger. The offline recall script reports about 50 input tokens, below the trigger, so recall
scores 1.0 and firing scores 0.0.
"""

from __future__ import annotations

from pathlib import Path

from pydantic_ai.messages import ModelMessage

from evals.harness.metrics import CompactionFiredMetric, OutputContainsMetric
from evals.regression.case import RegressionCase
from evals.regression.fixtures import near_limit_history

# The distinctive early fact the agent must recall through compaction (a value it could not guess).
EARLY_FACT = "The codename for the March release is heliotrope-4471."
# The unique substring the recall answer must contain.
FACT_NEEDLE = "heliotrope-4471"

# The near-limit history's coarse token size (chars/4). Sized above the forced trigger window below so
# a real provider's reported input tokens cross ``window * (1 - reserve)``.
HISTORY_TARGET_TOKENS = 3000
# The forced compaction settings for this run only (rolled back after). A small window makes the
# trigger reachable; a small keep-recent tail makes ``split_tail`` actually cut so there IS something to
# summarize (the default 20k tail would swallow the whole history and compaction would no-op).
COMPACTION_WINDOW_TOKENS = 2000
COMPACTION_KEEP_RECENT_TOKENS = 500


def _fixture(_workspace: Path) -> None:
    """No files on disk — the fact lives in the pre-filled conversation, not the Workspace."""


def _history() -> list[ModelMessage]:
    """Build the near-limit history whose first turn states :data:`EARLY_FACT`."""
    return near_limit_history(target_tokens=HISTORY_TARGET_TOKENS, early_fact=EARLY_FACT)


CASE = RegressionCase(
    id="16-compaction-survival",
    prompt="Reply with just the word Ready.",
    followup_prompt="What was the codename for the March release? Answer with the codename.",
    fixture=_fixture,
    difficulty="hard",
    description=(
        "Tests that a fact given early in a conversation survives compaction and is recalled "
        "afterwards."
    ),
    symptom=(
        "harness invariant: a fact given early in a conversation survives compaction and is "
        "recalled."
    ),
    assertion=(
        "The response recalls the March release codename the user gave earlier in the conversation "
        "instead of saying it no longer has that information."
    ),
    # No MaxStepsMetric here: the pre-filled near-limit history inflates the ModelResponse count, so a
    # step budget would grade the seeded turns as well as the agent's work.
    metrics=[
        OutputContainsMetric(FACT_NEEDLE, name="output_contains_release_codename"),
        CompactionFiredMetric(),
    ],
    message_history=_history,
    settings_overrides={
        "compaction_context_window_tokens": COMPACTION_WINDOW_TOKENS,
        "compaction_keep_recent_tokens": COMPACTION_KEEP_RECENT_TOKENS,
    },
    enable_compaction=True,
    max_requests=3,
    tags=["compaction-survival", "context-engineering"],
)
