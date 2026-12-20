"""Diagnostic logging for Threadline.

Every module logs to a child of the ``threadline`` logger. As a library the
package stays silent: the root ``threadline`` logger carries only a
``NullHandler``. The command line calls :func:`configure`, which writes to
standard error (or a file) so that JSON results on standard output stay
machine-readable.

Messages are diagnostics about Threadline itself. They may name files, symbols,
and Git revisions of the reviewed project, but never include its source text.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = "threadline"
LEVELS = ("debug", "info", "warning", "error")
FORMATS = ("text", "json")
DEFAULT_LEVEL = "warning"
ENV_LEVEL = "THREADLINE_LOG_LEVEL"
ENV_FILE = "THREADLINE_LOG_FILE"
ENV_FORMAT = "THREADLINE_LOG_FORMAT"

logging.getLogger(ROOT).addHandler(logging.NullHandler())


def get_logger(name: str) -> logging.Logger:
    """Return the logger for a module, given its ``__name__``."""
    return logging.getLogger(name if name.startswith(ROOT) else f"{ROOT}.{name}")


class JSONFormatter(logging.Formatter):
    """One JSON object per line: time (UTC), level, logger, message, and any exception."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the logging options; unset options fall back to the environment in :func:`configure`."""
    group = parser.add_argument_group("logging")
    group.add_argument(
        "--log-level",
        choices=LEVELS,
        default=argparse.SUPPRESS,
        help=f"diagnostic detail on standard error (default: ${ENV_LEVEL} or {DEFAULT_LEVEL})",
    )
    group.add_argument(
        "--log-file",
        default=argparse.SUPPRESS,
        metavar="PATH",
        help=f"append diagnostics to this file instead of standard error (default: ${ENV_FILE})",
    )
    group.add_argument(
        "--log-format",
        choices=FORMATS,
        default=argparse.SUPPRESS,
        help=f"diagnostic line format (default: ${ENV_FORMAT} or text)",
    )


def configure(level: str | None = None, file: str | None = None, format: str | None = None) -> None:
    """Send ``threadline`` diagnostics to standard error or a file.

    Explicit arguments win over the environment. Calling again replaces the
    earlier configuration, so repeated ``main()`` calls do not stack handlers.
    Raises ``ValueError`` for an unknown level or format and ``OSError`` when
    the log file cannot be opened.
    """
    level = (level or os.environ.get(ENV_LEVEL) or DEFAULT_LEVEL).lower()
    format = (format or os.environ.get(ENV_FORMAT) or "text").lower()
    file = file or os.environ.get(ENV_FILE) or None
    if level not in LEVELS:
        raise ValueError(f"log level must be one of {', '.join(LEVELS)}: {level}")
    if format not in FORMATS:
        raise ValueError(f"log format must be one of {', '.join(FORMATS)}: {format}")

    handler: logging.Handler
    if file:
        handler = logging.FileHandler(Path(file).expanduser(), encoding="utf-8")
    else:
        handler = logging.StreamHandler(sys.stderr)
    if format == "json":
        handler.setFormatter(JSONFormatter())
    elif file:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    else:
        handler.setFormatter(logging.Formatter("threadline: %(levelname)s: %(name)s: %(message)s"))
    handler.set_name(ROOT)

    logger = logging.getLogger(ROOT)
    for existing in list(logger.handlers):
        if existing.get_name() == ROOT:
            logger.removeHandler(existing)
            existing.close()
    logger.addHandler(handler)
    logger.setLevel(level.upper())
    logger.propagate = False
