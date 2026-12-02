"""Shared setup for the slow suite.

The tool-use eval lives under ``eval/tool_use``. Unlike ``tests/``, this
directory is not a package, so pytest does not put the repository root on
``sys.path`` for it; this does.

``server_command`` runs a test once against the released server (the console
script installed next to the interpreter) and, when ``TOOL_USE_EVAL_SERVER_V1``
names a second server, once more against that one.
"""

from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path

import pytest

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

RELEASED = Path(sys.executable).parent / "umbryn-mcp"
SECOND_SERVER_ENV = "TOOL_USE_EVAL_SERVER_V1"


def _servers() -> list[object]:
    second = os.environ.get(SECOND_SERVER_ENV, "").strip()
    return [
        pytest.param(
            None,
            id="released",
            marks=pytest.mark.skipif(
                not RELEASED.exists(),
                reason="umbryn-mcp console script not installed (pip install -e .)",
            ),
        ),
        pytest.param(
            shlex.split(second) or None,
            id="v1",
            marks=pytest.mark.skipif(
                not second, reason=f"set {SECOND_SERVER_ENV} to a second server's command"
            ),
        ),
    ]


@pytest.fixture(params=_servers())
def server_command(request: pytest.FixtureRequest) -> list[str] | None:
    """The command of the server under test; None means the default one."""
    return request.param  # type: ignore[no-any-return]
