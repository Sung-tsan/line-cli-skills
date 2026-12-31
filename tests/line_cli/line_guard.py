"""Keep tests away from a real `line`: discovery may only return files under the test's tmp dir.

runner.find_line() falls back to absolute install paths (/opt/homebrew/bin/line, ...), so
isolating PATH and HOME is not enough. conftest.py applies this guard in-process and, through a
generated `sitecustomize`, in every Python subprocess a test spawns.

Limit: a spawned script is guarded only if it inherits PYTHONPATH. Pass `os.environ.copy()` (plus
changes), never a hand-built env, and do not run Python with -I, -E or -S.
"""

from __future__ import annotations

import importlib.abc
import importlib.machinery
import sys
from collections.abc import Callable
from pathlib import Path


def guarded(find_line: Callable, root: Path) -> Callable:
    root = Path(root).resolve()

    def find_line_in_sandbox(*args, **kwargs):
        located = find_line(*args, **kwargs)
        if located and not Path(located.path).resolve().is_relative_to(root):
            return None
        return located

    return find_line_in_sandbox


class _RunnerGuard(importlib.abc.MetaPathFinder):
    """Patches linecore.runner right after a subprocess imports it."""

    def __init__(self, root: str):
        self.root = root

    def find_spec(self, name, path=None, target=None):
        if name != "linecore.runner":
            return None
        spec = importlib.machinery.PathFinder.find_spec(name, path)
        if spec is None or spec.loader is None:
            return None
        exec_module = spec.loader.exec_module

        def exec_then_guard(module):
            exec_module(module)
            module.find_line = guarded(module.find_line, self.root)

        spec.loader.exec_module = exec_then_guard
        return spec


def install(root: str) -> None:
    sys.meta_path.insert(0, _RunnerGuard(root))
