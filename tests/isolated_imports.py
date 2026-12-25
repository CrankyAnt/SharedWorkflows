"""Import shared CI scripts from a copy of their folders, apart from the modules that the test process already loaded."""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType

SHADOW_MODULES = (
    "causes",
    "ci_definition",
    "dependabot_coverage",
    "digests",
    "etw_recording",
    "hygiene",
    "ignore_change",
    "landing_lookup",
    "link_check",
    "plan",
    "promote_v1",
    "recorded_events",
    "recording",
    "recording_modules",
    "reuse",
    "revisions",
    "strace_recording",
    "suite_list",
    "suite_selection",
    "unrecorded",
)


@contextmanager
def isolated_imports(search_paths: Sequence[Path]) -> Iterator[Callable[[Path, str | None], ModuleType]]:
    """Temporarily prepend ``search_paths`` to ``sys.path`` and isolate ``sys.modules`` for loaded shared scripts."""
    resolved_roots = tuple(path.resolve() for path in search_paths)
    saved_path = list(sys.path)
    saved_modules = {name: sys.modules.pop(name) for name in SHADOW_MODULES if name in sys.modules}
    loaded_names: list[str] = []
    try:
        sys.path[:0] = [str(path) for path in search_paths]

        def load(script_path: Path, name: str | None = None) -> ModuleType:
            target_name = name or f"_isolated_{script_path.stem}"
            spec = importlib.util.spec_from_file_location(target_name, script_path)
            if spec is None or spec.loader is None:
                raise ImportError(f"cannot load module from {script_path}")
            module = importlib.util.module_from_spec(spec)
            sys.modules[target_name] = module
            loaded_names.append(target_name)
            spec.loader.exec_module(module)
            return module

        yield load
    finally:
        for name, module in list(sys.modules.items()):
            if name in loaded_names or name in SHADOW_MODULES:
                sys.modules.pop(name, None)
                continue
            module_file = getattr(module, "__file__", None)
            if module_file:
                resolved = Path(module_file).resolve()
                if any(resolved.is_relative_to(root) for root in resolved_roots):
                    sys.modules.pop(name, None)
        sys.modules.update(saved_modules)
        sys.path[:] = saved_path
