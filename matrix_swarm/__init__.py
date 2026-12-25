"""Matrix Swarm open-source package."""

from __future__ import annotations

from typing import Any

__version__ = "0.1.0"

_SUBMODULES = frozenset({"hub", "sdk", "cli", "demo_fixture", "mcp_wire"})


def __getattr__(name: str) -> Any:
    """Lazy compatibility bridge for callers accessing SDK symbols via `matrix_swarm.<Symbol>`."""
    if name in _SUBMODULES or name.startswith("__"):
        raise AttributeError(f"module 'matrix_swarm' has no attribute {name!r}")
    from matrix_swarm.sdk import matrix_swarm as _sdk_ms

    if hasattr(_sdk_ms, name):
        return getattr(_sdk_ms, name)
    raise AttributeError(f"module 'matrix_swarm' has no attribute {name!r}")
