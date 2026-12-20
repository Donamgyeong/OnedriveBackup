"""Compatibility helpers for the supported Python 3.8+ runtime."""

from pathlib import Path
import os


def _comparison_path(path):
    value = os.fspath(path)
    if os.name == "nt":
        # Windows resolve() may return an extended-length spelling while a
        # parallel worker creates its parent. Normalize only equivalent DOS/UNC
        # namespaces; never strip arbitrary device paths such as GLOBALROOT.
        if value[:8].casefold() == "\\\\?\\UNC\\".casefold():
            value = "\\\\" + value[8:]
        elif (value.startswith("\\\\?\\") and len(value) >= 7 and
              value[4].isalpha() and value[5:7] == ":\\"):
            value = value[4:]
    return Path(value)


def is_path_within(path, root):
    """Return True when path is root or a descendant (Python 3.8 compatible)."""
    path = _comparison_path(path)
    root = _comparison_path(root)
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False
