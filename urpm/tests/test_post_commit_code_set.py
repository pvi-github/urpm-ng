"""What runs after the commit must already be in memory before it.

An upgrade of urpm-ng by urpm-ng replaces its own files during the
transaction.  A deferred import placed after the commit then reads the
**new** code from disk and calls it on the **old** objects left in
memory.  That is what happened going from 0.9.13 to 0.9.14:

    PackageOperations.hooks_triggered_by() takes 2 positional
    arguments but 3 were given

The transaction had succeeded and been recorded all the same.  The
exception travelled up to the generic handler, the exit code said
otherwise, and the end of the post-commit tail was skipped, dependency
marking included.

Three invariants are pinned here, one per step of the fix.
"""

from __future__ import annotations

import ast
import pathlib

import pytest

REPO = pathlib.Path(__file__).resolve().parents[2]

#: The two functions that run a transaction and then handle what
#: follows.  ``stages_4_5`` is not here: it commits nothing, it
#: reports, and its call is already protected.
SITES = {
    "urpm/cli/commands/_install_pipeline.py": "run_install_transaction",
    "urpm/core/distupgrade/phase_a.py": "run_phase_a_upgrade",
}

#: What the post-commit tail calls, and which must therefore be loaded
#: before the transaction.
POST_COMMIT_NAMES = {"run_post_operation_hooks", "Operation"}


def _tree(relpath):
    return ast.parse((REPO / relpath).read_text(encoding="utf-8"))


def _module_level_imports(tree):
    names = set()
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".")[0])
    return names


def _function(tree, name):
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"function {name} not found")


@pytest.mark.parametrize("relpath,func", sorted(SITES.items()))
def test_the_post_commit_names_are_imported_at_module_load(relpath, func):
    """First step: the imports lifted above the transaction."""
    tree = _tree(relpath)

    assert POST_COMMIT_NAMES <= _module_level_imports(tree), (
        f"{relpath} must import {sorted(POST_COMMIT_NAMES)} at module "
        f"load, not inside {func}")


@pytest.mark.parametrize("relpath,func", sorted(SITES.items()))
def test_nothing_post_commit_is_imported_inside_the_function(relpath, func):
    """The same step, seen from the other end: no local import left."""
    body = _function(_tree(relpath), func)
    local = {alias.asname or alias.name.split(".")[0]
             for node in ast.walk(body)
             if isinstance(node, (ast.Import, ast.ImportFrom))
             for alias in node.names}

    assert not (POST_COMMIT_NAMES & local), (
        f"{relpath}:{func} re-imports {sorted(POST_COMMIT_NAMES & local)} "
        "locally; this code runs after the commit and must be loaded "
        "before it")


def test_the_dependency_marking_precedes_the_rules():
    """Second step: record first, evaluate the rules afterwards.

    The marking is part of what we record about the transaction.  It
    must not depend on the rules going well, since those may call into
    anything at all.
    """
    body = _function(_tree("urpm/cli/commands/_install_pipeline.py"),
                     "run_install_transaction")
    calls = [n for n in ast.walk(body) if isinstance(n, ast.Call)]

    def line_of(name):
        for call in calls:
            func = call.func
            label = getattr(func, "attr", None) or getattr(func, "id", None)
            if label == name:
                return call.lineno
        raise AssertionError(f"call to {name} not found")

    assert line_of("mark_dependencies") < line_of("run_post_operation_hooks")


def test_no_part_of_the_tail_can_fail_a_committed_operation():
    """Fourth step: the guard covers the whole tail.

    The third step only protected the rules.  All the rest of the tail,
    the caller's hook, the scriptlet output, the dependency marking,
    the blacklist banner, the requested checks, still lived inside the
    ``try`` whose handler calls ``abort_transaction`` and re-raises.
    An exception in there rewrote as "aborted" a transaction recorded
    as complete a handful of lines above, and the command returned a
    failure for packages that were on the disk.

    The flag is what separates the two halves, and this test pins the
    three places where it is read and written.
    """
    body = _function(_tree("urpm/cli/commands/_install_pipeline.py"),
                     "run_install_transaction")

    # The exception handlers that abort the transaction, and only
    # those: the body of the ``try`` aborts as well, on its own failure
    # branches, where the transaction is not committed yet.
    aborting = [ast.unparse(handler)
                for node in ast.walk(body) if isinstance(node, ast.Try)
                for handler in node.handlers
                if any(isinstance(c, ast.Call)
                       and getattr(c.func, "attr", None)
                       == "abort_transaction"
                       for c in ast.walk(handler))]
    assert aborting, "nobody aborts the failed transaction any more"

    for source in aborting:
        assert "committed" in source, (
            "the handler aborts the transaction without looking at "
            "whether it is already committed")
        assert source.index("committed") < source.index(
            "abort_transaction"), (
            "the flag must be tested before the abort")

    # And it is indeed raised at the commit, or the test above keeps a
    # dead branch.
    statements = ast.unparse(body)
    assert "committed[0] = True" in statements
    assert statements.index("complete_transaction") < statements.index(
        "committed[0] = True")


@pytest.mark.parametrize("relpath,func", sorted(SITES.items()))
def test_the_rule_evaluation_cannot_fail_a_committed_operation(relpath, func):
    """Third step: the rule evaluation is protected.

    The D-Bus path says it in its own words, "never fail a done
    operation".  Both paths that commit must do as much: the packages
    are down, the history is written, a rule that goes wrong reports
    itself, it does not turn a success into a failure.
    """
    body = _function(_tree(relpath), func)
    def wraps_the_call(node):
        return any(
            isinstance(c, ast.Call)
            and getattr(c.func, "id", None) == "run_post_operation_hooks"
            for c in ast.walk(node))

    def catches_everything(node):
        # ``except Exception`` or wider.  A narrow ``except`` protects
        # nothing: the original defect was a TypeError.
        for handler in node.handlers:
            if handler.type is None:
                return True
            if getattr(handler.type, "id", None) in ("Exception",
                                                     "BaseException"):
                return True
        return False

    wrapping = [node for node in ast.walk(body)
                if isinstance(node, ast.Try) and wraps_the_call(node)]
    assert wrapping, (
        f"{relpath}:{func} calls run_post_operation_hooks with no net")

    # The smallest one: the whole function already sits in a try that
    # aborts the transaction and re-raises.  That is precisely the one
    # which marked a successful transaction "aborted", so it does not
    # count as a net.
    innermost = min(wrapping, key=lambda n: n.end_lineno - n.lineno)

    assert catches_everything(innermost), (
        f"{relpath}:{func}: the net around run_post_operation_hooks "
        "does not catch Exception, so it does not protect against the "
        "defect that motivated this test (a TypeError)")
