"""Logging helpers used by command-line entrypoints and workload modules."""

from __future__ import annotations

import logging
import os


LOG_FORMAT = "%(message)s"
DEFAULT_LOG_LEVEL = "INFO"


def _resolve_level(level: str | int | None) -> int:
    if isinstance(level, int):
        return level
    name = (level or os.getenv("EXT4_TUNER_LOG_LEVEL") or DEFAULT_LOG_LEVEL).upper()
    return getattr(logging, name, logging.INFO)


def configure_logging(level: str | int | None = None) -> None:
    """Configure process-wide logging for CLI usage."""
    resolved = _resolve_level(level)
    root = logging.getLogger()
    if root.handlers:
        root.setLevel(resolved)
        return
    logging.basicConfig(level=resolved, format=LOG_FORMAT)


def get_logger(name: str) -> logging.Logger:
    """Return a module logger without changing global logging configuration."""
    return logging.getLogger(name)
