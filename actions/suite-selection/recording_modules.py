"""The files of the shared CI that shape the result of an entry file on one platform.

They are the files of the recording step's folder and every module outside it that ``recording.py`` loads when it runs.
Two tables leave files of the folder out: ``PLATFORM_FILES`` names what only one platform's recording uses, and
``RESULTLESS_FILES`` what no job uses to run or check an entry file. A new file of the folder counts for both platforms
until a table names it. A platform digest covers the files of its platform (``digests.py``), and in a repository that
holds the recording step itself a change to one of them runs every entry file of that platform (``unrecorded.py``), as
"Unrecorded inputs" in ``docs/maintaining.md`` states. A test of the recording step's commands compares the modules that
they load with these files.

The modules are ``recording.py`` and those it reaches through imports: the module-level imports of each module it
loads, and the imports inside the functions of ``recording.py`` itself. An import inside a function of another
module counts only when the recording step calls that function; ``recording.py`` imports ``suite_list`` rather than
``suite_selection``, so changes to selection code do not count.

Paths are strings with ``/`` separators, so that the same function reads a checkout's files and a revision's.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Collection, Sequence

SCRIPT = "recording.py"
# What only one platform's recording uses, by path or folder in the recording step's folder.
PLATFORM_FILES = {"strace_recording.py": "linux", "etw_recording.py": "windows", "etw-consumer/build/": "windows"}
# What decides no entry file's result: the program of the shared digests, the generator of the module names, and the
# source of the ETW consumer with its build script, of which a recording uses only the committed build.
RESULTLESS_FILES = ("digests.py", "stdlib_names.py", "etw_consumer_build.py", "etw-consumer/")
TYPE_CHECKING_CONDITIONS = ("TYPE_CHECKING", "typing.TYPE_CHECKING")


def imported_names(text: str, *, inside_functions: bool) -> set[str]:
    """The top-level names that a module imports: those of its module-level imports, inside ``if``, ``try`` and
    ``with`` blocks included and outside ``if TYPE_CHECKING:``, and with ``inside_functions`` every import, those inside
    its functions and classes included."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return set()
    if inside_functions:
        nodes = list(ast.walk(tree))
    else:
        nodes, pending = [], list(tree.body)
        while pending:
            node = pending.pop()
            nodes.append(node)
            if isinstance(node, (ast.If, ast.Try, ast.With)):
                # The body of ``if TYPE_CHECKING:`` runs only under a type checker.
                blocks = ("orelse",) if isinstance(node, ast.If) and ast.unparse(node.test) in TYPE_CHECKING_CONDITIONS else ("body", "orelse", "finalbody", "handlers")
                for block in blocks:
                    for child in getattr(node, block, ()):
                        pending.extend(child.body if isinstance(child, ast.ExceptHandler) else [child])
    names: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module.split(".", 1)[0])
    return names


def applies(relative: str, platform: str) -> bool:
    """Whether a file of the recording step's folder shapes the results of the entry files of ``platform``."""
    def named(name: str) -> bool:
        return relative == name or (name.endswith("/") and relative.startswith(name))

    only = next((system for name, system in PLATFORM_FILES.items() if named(name)), None)
    return only == platform if only is not None else not any(named(name) for name in RESULTLESS_FILES)


def platform_files(folder: str, files: Collection[str], read: Callable[[str], str | None], search: Sequence[str], platform: str) -> list[str]:
    """The files among ``files`` that shape the results of the entry files of ``platform``: those of the recording step's
    ``folder`` that apply to it and the modules that ``recording.py`` loads there, found in the folders of ``search``."""
    def read_applying(path: str) -> str | None:
        return read(path) if not path.startswith(folder + "/") or applies(path[len(folder) + 1:], platform) else None

    own = {path for path in files if path.startswith(folder + "/") and applies(path[len(folder) + 1:], platform)}
    return sorted(own | (set(loaded_modules(f"{folder}/{SCRIPT}", read_applying, search)) & set(files)))


def loaded_modules(script: str, read: Callable[[str], str | None], search: Sequence[str]) -> list[str]:
    """``script`` and the modules it loads when it runs, in the order found. A name resolves to the first
    ``<folder>/<name>.py`` of the folders of ``search`` that ``read`` finds; ``read`` gives a file's text, or None."""
    found: list[str] = []
    pending = [script]
    while pending:
        path = pending.pop()
        if path in found:
            continue
        found.append(path)
        for name in sorted(imported_names(read(path) or "", inside_functions=path == script)):
            module = next((candidate for candidate in (f"{folder}/{name}.py" for folder in search) if read(candidate) is not None), None)
            if module is not None:
                pending.append(module)
    return found
