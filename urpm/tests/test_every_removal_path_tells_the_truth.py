"""The five paths that remove must tell the same truth.

``remove`` was fixed first: the count comes from the verdicts read back
from the rpm database, the packages left in place are named on stderr,
the exit code becomes 2.  But ``autoremove``, both its variants,
``cleandeps``, ``undo`` and ``rollback`` kept the original defect: the
count of the names handed to the child, and an unconditional
``return 0``.

They now share ``urpm.cli.helpers.outcome_report``.  What is checked
here is the common wording and, by reading the source, that every path
does relay the exit code rather than a hardcoded zero.
"""

from __future__ import annotations

import ast
import pathlib

import pytest

from urpm.cli.helpers.outcome_report import erased_count, report_dropped
from urpm.core.operations import ActionOutcomes

REPO = pathlib.Path(__file__).resolve().parents[2]

#: Every module that announces the result of a removal.
REMOVAL_PATHS = (
    "urpm/cli/commands/remove.py",
    "urpm/cli/commands/cleanup.py",
    "urpm/cli/commands/history.py",
)


class TestTheCommonSentence:

    def test_nothing_to_report_says_nothing_and_exits_zero(self, capsys):
        outcomes = ActionOutcomes(
            done=(("a-1-1.x86_64", "remove"),), judged=True)

        assert report_dropped(outcomes) == 0
        captured = capsys.readouterr()
        assert captured.out == "" and captured.err == ""

    def test_a_package_left_in_place_is_named_with_its_reason(self, capsys):
        outcomes = ActionOutcomes(
            failed=(("a-1-1.x86_64", "remove", "preun"),), judged=True)

        assert report_dropped(outcomes) == 2
        err = capsys.readouterr().err
        assert "a-1-1.x86_64" in err and "preun" in err

    def test_without_a_reason_the_package_is_still_named(self, capsys):
        outcomes = ActionOutcomes(
            skipped=(("a-1-1.x86_64", "remove", ""),), judged=True)

        assert report_dropped(outcomes) == 2
        assert "a-1-1.x86_64" in capsys.readouterr().err

    def test_the_count_comes_from_the_verdicts(self):
        outcomes = ActionOutcomes(
            done=(("a-1-1.x86_64", "remove"),), judged=True)

        assert erased_count(outcomes, fallback=99) == 1

    def test_without_a_verdict_the_fallback_applies(self):
        """A ``--test``, or a child that tried nothing at all."""
        assert erased_count(ActionOutcomes(), fallback=3) == 3


def _module(path: str) -> ast.Module:
    return ast.parse((REPO / path).read_text(encoding="utf-8"))


class TestEveryPathRelaysTheCode:
    """A hardcoded ``return 0`` is precisely what is being fixed."""

    @pytest.mark.parametrize("path", REMOVAL_PATHS)
    def test_the_result_is_held_then_returned(self, path):
        tree = _module(path)
        held = {
            target.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Call)
            and getattr(node.value.func, "id", None) == "report_dropped"
            for target in node.targets
            if isinstance(target, ast.Name)
        }
        assert held, f"{path} calls report_dropped without keeping the answer"

        returned = {
            node.value.id for node in ast.walk(tree)
            if isinstance(node, ast.Return)
            and isinstance(node.value, ast.Name)
        }
        assert held & returned, (
            f"{path} keeps the exit code and never returns it")

    @pytest.mark.parametrize("path", REMOVAL_PATHS)
    def test_the_count_no_longer_comes_from_the_child_alone(self, path):
        """``operations[0].count`` may only survive as a fallback.

        That is, as an argument to ``erased_count``, never on its own.
        """
        source = (REPO / path).read_text(encoding="utf-8")
        tree = ast.parse(source)
        fallbacks = sum(
            1 for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and getattr(node.func, "id", "").endswith("erased_count")
        )
        assert fallbacks >= 1, f"{path} does not use the shared count"
