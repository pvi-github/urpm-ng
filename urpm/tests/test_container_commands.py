"""Every ``urpm`` line built for a container must be accepted.

Two invented commands lived in the repository for months, each failing
on every run with nothing saying so.

``urpm q --qf '%{V}-%{R}' urpm-ng-core``, to ask an image which version
of urpm-ng-core its media offer: ``q`` is the alias of ``search``,
which has no ``--qf``.  Exit code 2, the answer read as "no medium
provides it", and an image whose medium did carry the package was told
there was nothing to install.

``urpm media add --custom <name> <name> file://...``, to declare the
local medium a build chain drops its packages into: ``media add`` takes
a single positional argument, the URL.  Three for one, argparse answers
"unrecognized arguments" and exits before acting, so the medium never
existed and a package built at step N stayed invisible at step N+1.

Both show up in one line of test: put every argv through the real
argument parser.  That is what this file does, over every line the
repository builds, found in the sources rather than listed by hand, so
the next one does not escape it.

It also checks that a command launched with nobody at the keyboard is
given its non-interactive flag when it has one, since ours, the one for
the local medium, did not pass it either.
"""

from __future__ import annotations

import ast
import contextlib
import io
import pathlib
from typing import List, Optional, Tuple

import pytest

REPO = pathlib.Path(__file__).resolve().parents[2]

#: What runs a command line in a container.  Both methods of
#: :class:`~urpm.core.container.Container`, one returning the output,
#: the other letting it through to the screen.
RUNNERS = ("exec", "exec_stream")

#: Stands in for an argument the source computes.  Media names, paths
#: and packages are such, and their value changes nothing in what the
#: parser accepts.
PLACEHOLDER = "PLACEHOLDER"


def _container_argvs() -> List[Tuple[str, List[Optional[str]]]]:
    """Every ``urpm`` line handed to a container.

    Looked for in the source tree: a list written by hand would let the
    next one through, which is precisely the case this file exists to
    catch.
    """
    found = []
    for path in sorted((REPO / "urpm").rglob("*.py")):
        if path.name.startswith("test_") or path.name.startswith("_self_"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not (isinstance(func, ast.Attribute)
                    and func.attr in RUNNERS):
                continue
            for arg in node.args:
                if not (isinstance(arg, ast.List) and arg.elts):
                    continue
                first = arg.elts[0]
                if not (isinstance(first, ast.Constant)
                        and first.value == "urpm"):
                    continue
                # A ``*expansion`` stands for zero or more arguments
                # the source computes, so it is left out rather than
                # stood in for: what matters is that everything spelled
                # out around it still parses.  ``media add`` with its
                # ``--version`` expanded away is exactly that case.
                items = [e.value if isinstance(e, ast.Constant) else None
                         for e in arg.elts
                         if not isinstance(e, ast.Starred)]
                where = f"{path.relative_to(REPO)}:{node.lineno}"
                found.append((where, items))
    return found


def _label(case) -> str:
    where, items = case
    return f"{where} {' '.join(i or '…' for i in items[1:])}"


ARGVS = _container_argvs()
IDS = [_label(c) for c in ARGVS]


def _parse(argv: List[str]):
    """Parse *argv* silently, returning ``(namespace, exit_code, text)``."""
    from urpm.cli.main import create_parser

    buffer = io.StringIO()
    try:
        with contextlib.redirect_stderr(buffer), \
                contextlib.redirect_stdout(buffer):
            return create_parser().parse_args(argv), None, ""
    except SystemExit as exit_:
        return None, exit_.code, buffer.getvalue().strip()


def _concrete(items: List[Optional[str]]) -> List[str]:
    """``argv`` with every computed argument replaced."""
    return [PLACEHOLDER if item is None else item for item in items]


def _verb_is_computed(items: List[Optional[str]]) -> bool:
    """Is one of the words naming the command itself computed?

    ``urpm media <verb> <name>`` is built from a loop over ``enable``
    and ``disable``: a placeholder there is refused for being a
    placeholder, not for being wrong, and only a refusal tells the two
    apart.  So this is asked after the parse, never before, and it is
    the only case allowed to go unchecked.
    """
    return any(item is None for item in items[1:3])


def test_the_repository_really_builds_some() -> None:
    """Guard the guard: an empty sweep would pass in silence."""
    assert len(ARGVS) >= 10


@pytest.mark.parametrize("case", ARGVS, ids=IDS)
def test_every_command_handed_to_a_container_parses(case) -> None:
    where, items = case
    argv = _concrete(items)

    namespace, code, text = _parse(argv[1:])

    # ``--help`` exits 0 on purpose: it is how the build chain asks an
    # older urpm whether it knows a flag before passing it.
    if "--help" in argv:
        assert code == 0, f"{where}: {text}"
        return
    if namespace is None and _verb_is_computed(items):
        pytest.skip(f"{where}: the verb itself is computed")
    assert namespace is not None, f"{where}: {text}"


@pytest.mark.parametrize("case", ARGVS, ids=IDS)
def test_a_command_with_a_non_interactive_switch_is_given_it(case) -> None:
    """Nobody is at the keyboard of a container.

    The rule is read off the parser rather than off a list kept here:
    a command that defines ``--auto`` is one that can stop and ask, so
    it gets it.  A command that defines none cannot, and is left alone.
    """
    where, items = case
    argv = _concrete(items)
    if "--help" in argv:
        return

    namespace, _code, _text = _parse(argv[1:])
    if namespace is None or not hasattr(namespace, "auto"):
        return

    assert namespace.auto is True, (
        f"{where}: this command can prompt, and nothing in a container "
        "will answer it; pass --auto")


class TestOurLinesStayInOrderWithOurChildrens:
    """A log read through ``| tee`` told the story backwards.

    Python block-buffers a redirected output, where a container or an
    rpm scriptlet writes to the same descriptor directly.  Everything
    urpm said therefore landed in one block at the end of the file,
    after output that had happened much later: in an image build log,
    the two phases and their warnings arrived after the 1265 container
    lines they were announcing.
    """

    def test_a_redirected_stdout_is_line_buffered(self, tmp_path):
        """Measured end to end: a child in the middle stays in the middle."""
        import subprocess
        import sys

        program = tmp_path / "ordered.py"
        program.write_text(
            "import subprocess, sys\n"
            "if not sys.stdout.isatty():\n"
            "    sys.stdout.reconfigure(line_buffering=True)\n"
            "print('ours: before')\n"
            "subprocess.run(['sh', '-c', 'echo childs: between'])\n"
            "print('ours: after')\n",
            encoding="utf-8")

        done = subprocess.run([sys.executable, "-I", str(program)],
                              capture_output=True, text=True, timeout=60)

        assert done.stdout.splitlines() == [
            "ours: before", "childs: between", "ours: after"]

    def test_the_cli_asks_for_it_before_it_says_anything(self):
        """Pinned on the code: after the first ``print`` it is too late.

        And kept inside a ``try``, because a replaced standard output,
        which the test suite does, does not always have a
        ``reconfigure``, and no command is worth failing over that.
        """
        import ast
        import pathlib

        source = (REPO / "urpm/cli/main.py").read_text(encoding="utf-8")
        assert "line_buffering=True" in source

        tree = ast.parse(source)
        guarded = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Try)
            and "line_buffering" in ast.unparse(node)
        ]
        assert guarded, "the reconfigure call is not guarded"
