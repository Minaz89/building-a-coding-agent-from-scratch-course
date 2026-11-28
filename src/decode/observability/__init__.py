"""Observability — decode's Opik tracing surface (ADR-0014).

A key (``OPIK_API_KEY``) or a REST base (``OPIK_URL_OVERRIDE``) enables tracing.
Re-exports the public surface so callers write ``observability.init_tracing()``. Importing
this package is cheap and side-effect-free — nothing is configured until :func:`init_tracing` runs.
"""

from __future__ import annotations

from decode.observability.metadata import git_sha, trace_metadata
from decode.observability.tracing import (
    init_tracing,
    is_tracing_active,
    record_output,
    reset_tracing,
    root_span,
)

__all__ = [
    "git_sha",
    "init_tracing",
    "is_tracing_active",
    "record_output",
    "reset_tracing",
    "root_span",
    "trace_metadata",
]
