"""Shared exceptions for the on-demand analysis workflow."""

from __future__ import annotations


class AnalysisCancelled(RuntimeError):
    """Raised at a checkpoint when the user cancelled an active job."""
