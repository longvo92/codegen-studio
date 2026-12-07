"""Path helpers that behave the same on every supported Python version."""

from __future__ import annotations

from pathlib import Path


def is_within(path: Path | str, root: Path | str) -> bool:
    """Test lexical containment, including equality, without Path.is_relative_to (Python 3.8)."""
    # Coerce str like Path.is_relative_to does, but keep pure paths in their own flavour.
    path = Path(path) if isinstance(path, str) else path
    root = Path(root) if isinstance(root, str) else root
    return path == root or root in path.parents
