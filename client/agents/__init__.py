"""Per-agent configuration: each module owns one agent's settings file format.

Every module exposes ``configure(target, logs_endpoint, token) -> int`` and
``disable(target, expected_endpoint) -> int`` returning ``DONE`` (configured or
removed), ``SKIPPED`` (nothing to do or not ours) or ``FAILED``.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

from client.prompts import is_terminal

DONE, FAILED, SKIPPED = 0, 1, 2

_GRAY = "\033[38;2;102;102;102m" if is_terminal(sys.stdout) else ""
_RESET = "\033[0m" if is_terminal(sys.stdout) else ""


def info(msg: str) -> None:
    print(f"  {_GRAY}{msg}{_RESET}")


def write_private(path: Path, content: str) -> None:
    """Write ``content`` 0600 through a temporary file and a rename, so a crash
    or a full disk never leaves an agent's config half-written (the service
    rewrites them unattended). A symlinked config is written at its target."""
    target = path.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
