"""New code calling objects older than itself.

An upgrade of urpm-ng by urpm-ng replaces its own files during the
transaction.  From the commit onwards the process carries two
generations: the modules already imported are the old ones, in memory,
and those imported afterwards are read from the new disk.  The objects
keep their old class, the code calling them is new.

That is how a committed and recorded transaction ended on ::

    PackageOperations.hooks_triggered_by() takes 2 positional
    arguments but 3 were given

because the new caller passed an argument the 0.9.13 class did not have
yet.  Nothing in the old version could have avoided it: the new one
writes the call, so the new one has to adapt.

This file pins both halves of the fix.  The adaptation, which only
offers keywords and says which ones it dropped.  And the demotion,
because a rule that restricts itself by command cannot be evaluated
honestly when the command is unknown: it is then reported rather than
run.

The 0.9.13 signature is reproduced as it was, with one parameter, so
the real case is played and not told.  And the last class of the file
does not even reproduce it: it takes the 0.9.13 tree out of the
history, overwrites it with the current tree the way rpm does, and
really calls into it from a separate interpreter.  That class is what
found the three defects the mere argument adaptation did not cover, all
of the same family: new code reading a new name in a *module* that
stayed old.
"""

from __future__ import annotations

import ast
import inspect
import pathlib
import shutil
import subprocess
import sys
from typing import List

import pytest

from urpm.core import mixed_code
from urpm.core.hooks import Action, Hook, Moment, TriggeredHook
from urpm.core.mixed_code import (
    call_with_known_arguments, method_of, reported_instead_of_acted,
)
from urpm.cli.helpers import hook_report

REPO = pathlib.Path(__file__).resolve().parents[2]


# ──────────────────────────────────────────────────────────────────────
#  The two fake objects: a class from before, a class from today
# ──────────────────────────────────────────────────────────────────────

def _rule(identifier="declared-restarts", action=Action.REPORT,
          on=frozenset(), moment=Moment.ON_COMPLETION):
    return Hook(identifier=identifier, watch="restart-on-completion",
                action=action, on=on, moment=moment)


def _triggered(hook=None, subjects=("urpm-dbus",)):
    return TriggeredHook(hook or _rule(), frozenset(subjects))


class OpsOf0913:
    """``PackageOperations`` as it stood in 0.9.13.

    One parameter only, exactly as in
    ``git show 0.9.13:urpm/core/operations.py``.
    """

    def __init__(self, triggered=None):
        self._triggered = list(triggered or [_triggered()])
        self.asked_with = []
        self.acted_on = None
        self.db = _Db()

    def hooks_triggered_by(self, transaction_id) -> List[TriggeredHook]:
        self.asked_with.append(transaction_id)
        return list(self._triggered)

    def run_hooks(self, triggered):
        self.acted_on = list(triggered)
        return [(entry, []) for entry in self.acted_on]


class OpsOfToday:
    """The same one, with the two parameters added since."""

    def __init__(self, triggered=None):
        self._triggered = list(triggered or [_triggered()])
        self.asked_with = []
        self.acted_on = None
        self.db = _Db()

    def hooks_triggered_by(self, transaction_id, operation="", moment=""):
        self.asked_with.append((transaction_id, operation, moment))
        if moment and moment != Moment.ON_COMPLETION:
            return []
        return list(self._triggered)

    def run_hooks(self, triggered):
        self.acted_on = list(triggered)
        return [(entry, []) for entry in self.acted_on]


class _Db:
    def __init__(self):
        self.deferred = []

    def record_deferred_action(self, *a, **kw):
        self.deferred.append((a, kw))
        return len(self.deferred)


# ──────────────────────────────────────────────────────────────────────
#  The adaptation
# ──────────────────────────────────────────────────────────────────────

class TestCallWithKnownArguments:

    def test_a_keyword_the_callable_ignores_is_dropped_and_named(self):
        ops = OpsOf0913()

        result, dropped = call_with_known_arguments(
            ops.hooks_triggered_by, 7, operation="install")

        assert ops.asked_with == [7]
        assert dropped == {"operation"}
        assert len(result) == 1

    def test_a_keyword_the_callable_knows_is_passed(self):
        ops = OpsOfToday()

        result, dropped = call_with_known_arguments(
            ops.hooks_triggered_by, 7, operation="install")

        assert ops.asked_with == [(7, "install", "")]
        assert dropped == frozenset()
        assert len(result) == 1

    def test_a_callable_taking_kwargs_is_offered_everything(self):
        seen = {}

        def anything(transaction_id, **kw):
            seen.update(kw)
            return "done"

        result, dropped = call_with_known_arguments(
            anything, 1, operation="install", moment="after-exit")

        assert result == "done"
        assert dropped == frozenset()
        assert seen == {"operation": "install", "moment": "after-exit"}

    def test_an_unreadable_signature_is_offered_everything(self,
                                                           monkeypatch):
        """A callable whose signature will not read answers for itself.

        Some C functions have no introspectable signature.  Dropping
        every keyword in that case would turn a supposed incompatibility
        into a certainly impoverished call.
        """
        def refuse(_func):
            raise ValueError("no signature")

        monkeypatch.setattr(inspect, "signature", refuse)
        ops = OpsOfToday()

        _result, dropped = call_with_known_arguments(
            ops.hooks_triggered_by, 7, operation="install")

        assert dropped == frozenset()
        assert ops.asked_with == [(7, "install", "")]

    def test_a_positional_argument_is_never_dropped(self):
        """The contract is the positional part.

        Truncating the list would change which value lands in which
        parameter, so the incompatibility surfaces instead of being
        papered over.
        """
        with pytest.raises(TypeError):
            call_with_known_arguments(OpsOf0913().hooks_triggered_by, 7, 8)


class TestMethodOf:

    def test_a_method_that_exists_comes_back(self):
        ops = OpsOfToday()
        assert method_of(ops, "run_hooks") == ops.run_hooks

    def test_a_method_that_does_not_exist_is_none(self, caplog):
        assert method_of(OpsOfToday(), "migrate_everything") is None
        assert "has no migrate_everything" in caplog.text


class TestCodeFingerprint:

    def test_it_sees_the_tree_it_is_given(self, tmp_path):
        (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
        before = mixed_code.code_fingerprint(tmp_path)
        (tmp_path / "a.py").write_text("x = 2222\n", encoding="utf-8")

        assert mixed_code.code_fingerprint(tmp_path) != before

    def test_its_default_root_is_our_own_code(self):
        assert mixed_code.CODE_ROOT.name == "urpm"
        assert len(mixed_code.code_fingerprint()) > 50


# ──────────────────────────────────────────────────────────────────────
#  The demotion
# ──────────────────────────────────────────────────────────────────────

class TestReportedInsteadOfActed:

    def test_a_rule_restricting_itself_is_demoted(self):
        entry = _triggered(_rule(identifier="urpmi-config",
                                 action=Action.SYNC_URPMI_CONFIG,
                                 on=frozenset({"distupgrade"})))

        demoted, = reported_instead_of_acted([entry])

        assert demoted.hook.action == Action.REPORT
        assert demoted.hook.identifier == "urpmi-config"
        assert demoted.subjects == entry.subjects

    def test_a_rule_restricting_nothing_is_untouched(self):
        entry = _triggered(_rule(action=Action.RESTART_SERVICE))

        assert reported_instead_of_acted([entry]) == [entry]

    def test_a_reporting_rule_is_returned_as_it_is(self):
        entry = _triggered(_rule(action=Action.REPORT,
                                 on=frozenset({"install"})))

        assert reported_instead_of_acted([entry]) == [entry]


# ──────────────────────────────────────────────────────────────────────
#  The real case, end to end
# ──────────────────────────────────────────────────────────────────────

class TestTheTailSurvivesAnOlderObject:

    def test_the_rules_are_applied_instead_of_raising(self, capsys):
        """The defect, in one test.

        Before, this call raised ``TypeError`` and the post-commit tail
        was skipped, dependency marking included.
        """
        ops = OpsOf0913()

        hook_report.run_post_operation_hooks(ops, 42, "install")

        # Twice: the immediate rules, then the deferred ones.
        assert ops.asked_with == [42, 42]
        assert ops.acted_on is not None
        assert "urpm-dbus" in capsys.readouterr().out

    def test_a_restricted_rule_is_reported_not_run(self, capsys):
        entry = _triggered(_rule(identifier="urpmi-config",
                                 action=Action.SYNC_URPMI_CONFIG,
                                 on=frozenset({"distupgrade"})),
                           subjects=())
        ops = OpsOf0913([entry])

        hook_report.run_post_operation_hooks(ops, 42, "install")

        acted, = ops.acted_on
        assert acted.hook.action == Action.REPORT
        out = capsys.readouterr().out
        assert "urpmi-config" in out
        assert "sync-urpmi-config" in out

    def test_nothing_is_said_when_nothing_was_lost(self, capsys):
        """A single unrestricted rule: nothing to explain."""
        ops = OpsOf0913([_triggered(_rule(action=Action.RESTART_SERVICE))])

        hook_report.run_post_operation_hooks(ops, 42, "install")

        assert "replaced while this operation ran" not in \
            capsys.readouterr().out

    def test_an_object_without_the_method_at_all_is_survived(self, caplog):
        class Ops:
            db = _Db()

        hook_report.run_post_operation_hooks(Ops(), 42, "install")

        assert "has no hooks_triggered_by" in caplog.text

    def test_todays_object_is_called_in_full(self, capsys):
        ops = OpsOfToday()

        hook_report.run_post_operation_hooks(ops, 42, "install")

        assert (42, "install", "") in ops.asked_with
        assert "replaced while this operation ran" not in \
            capsys.readouterr().out


class TestDeferringNeedsTheMoment:

    def test_an_object_that_knows_no_moment_defers_nothing(self, caplog):
        """Here a dropped keyword changes the *meaning* of the answer.

        Without ``moment``, what comes back is the list of immediate
        rules, already run a few lines above.  Deferring them would run
        every one of them a second time.
        """
        ops = OpsOf0913()

        lines = hook_report.defer_post_exit_actions(ops, 42, "install")

        assert lines == []
        assert ops.db.deferred == []
        assert "knows no deferred rules" in caplog.text

    def test_todays_object_is_asked_for_the_deferred_moment(self):
        ops = OpsOfToday()

        hook_report.defer_post_exit_actions(ops, 42, "install")

        assert (42, "install", Moment.AFTER_EXIT) in ops.asked_with


# ──────────────────────────────────────────────────────────────────────
#  The mechanical guards
# ──────────────────────────────────────────────────────────────────────

#: The methods the post-commit tail calls on an object built before
#: it.  Any new entry here must go through
#: :mod:`urpm.core.mixed_code`.
POST_COMMIT_METHODS = {
    "hooks_triggered_by", "run_hooks", "packages_behind_hooks",
}

#: The files that call those methods.  A direct call there is the
#: defect coming back: it works on the object as it is in memory while
#: assuming the signature on disk.
POST_COMMIT_CALLERS = (
    "urpm/cli/helpers/hook_report.py",
    "urpm/dbus/service.py",
    "urpm/core/distupgrade/stages_4_5.py",
)


class TestNoCallerSkipsTheAdapter:

    @pytest.mark.parametrize("relpath", POST_COMMIT_CALLERS)
    def test_the_post_commit_methods_are_never_called_directly(self,
                                                               relpath):
        tree = ast.parse((REPO / relpath).read_text(encoding="utf-8"))
        direct = [node.func.attr
                  for node in ast.walk(tree)
                  if isinstance(node, ast.Call)
                  and isinstance(node.func, ast.Attribute)
                  and node.func.attr in POST_COMMIT_METHODS]

        assert direct == [], (
            f"{relpath} calls {direct} on the object as it is in memory; "
            "go through urpm.core.mixed_code so a class older than this "
            "file is still callable")


class TestTheDisciplineThatMakesItWork:
    """What is added to the post-commit tail is added with a default.

    The adaptation can only drop a keyword.  It catches neither an
    added positional parameter nor a change in the meaning of an
    existing one.  The table below is therefore the contract: the
    positional prefix is frozen, and everything else carries a default.
    """

    #: ``method -> required positional parameters``, self excluded.
    REQUIRED = {
        "hooks_triggered_by": ["transaction_id"],
        "run_hooks": ["triggered"],
        "packages_behind_hooks": ["transaction_id", "triggered"],
    }

    @pytest.mark.parametrize("name", sorted(REQUIRED))
    def test_only_the_recorded_prefix_is_required(self, name):
        from urpm.core.operations import PackageOperations

        parameters = list(
            inspect.signature(getattr(PackageOperations, name)).parameters
            .values())[1:]  # self
        required = [p.name for p in parameters
                    if p.default is inspect.Parameter.empty
                    and p.kind is not inspect.Parameter.VAR_KEYWORD
                    and p.kind is not inspect.Parameter.VAR_POSITIONAL]

        assert required == self.REQUIRED[name]

    @pytest.mark.parametrize("cls_name", ["OperationOutcome",
                                          "TriggeredHook"])
    def test_what_travels_with_a_rule_only_grows_with_defaults(self,
                                                               cls_name):
        """The objects the old method builds with the new code.

        0.9.13's body imports ``hooks`` lazily, so it instantiates
        those classes, the new ones, with the arguments of its day.  A
        field added without a default would break the call from inside.
        """
        import dataclasses
        from urpm.core import hooks

        fields = dataclasses.fields(getattr(hooks, cls_name))
        without_default = [f.name for f in fields
                           if f.default is dataclasses.MISSING
                           and f.default_factory is dataclasses.MISSING]

        assert without_default == {
            "OperationOutcome": [],
            "TriggeredHook": ["hook"],
        }[cls_name]

    def test_hooks_for_still_takes_two_arguments(self):
        """Called by 0.9.13's body with two arguments."""
        from urpm.core.hooks import hooks_for

        parameters = list(inspect.signature(hooks_for).parameters.values())
        required = [p.name for p in parameters
                    if p.default is inspect.Parameter.empty]

        assert required == ["outcome", "hooks"]


# ──────────────────────────────────────────────────────────────────────
#  The whole scenario, played
# ──────────────────────────────────────────────────────────────────────

#: The last version whose signature had a single parameter, hence the
#: starting point that produced the field report.  Its tree is taken
#: out of the history: a hand-written imitation would only find the
#: gaps we have already thought of.
OLDEST_SUPPORTED_TAG = "0.9.13"

PROBE = pathlib.Path(__file__).parent / "_self_upgrade_probe.py"


def _old_tree(tag: str, into: pathlib.Path):
    """Extract ``urpm/`` from a tag, or skip the test."""
    if shutil.which("git") is None or shutil.which("rsync") is None:
        pytest.skip("git and rsync are needed to replay the upgrade")
    archive = into / "tree.tar"
    done = subprocess.run(
        ["git", "archive", "-o", str(archive), tag, "urpm"],
        cwd=REPO, capture_output=True, text=True)
    if done.returncode != 0:
        pytest.skip(f"tag {tag} is not in this repository")
    extracted = into / "old"
    extracted.mkdir()
    subprocess.run(["tar", "-xf", str(archive), "-C", str(extracted)],
                   check=True)
    return extracted / "urpm"


class TestARealSelfUpgrade:
    """0.9.13 in memory, the current tree on disk, and one call.

    What the pytest process cannot do: ``urpm`` is already imported
    there from the current tree, and one does not replace an already
    imported package by another.  Hence the child interpreter.
    """

    @pytest.fixture(scope="class")
    def probe(self, tmp_path_factory):
        work = tmp_path_factory.mktemp("self-upgrade")
        old = _old_tree(OLDEST_SUPPORTED_TAG, work)
        run = work / "run"
        run.mkdir()
        done = subprocess.run(
            [sys.executable, "-I", str(PROBE), str(old),
             str(REPO / "urpm"), str(run)],
            capture_output=True, text=True, timeout=300)
        return done

    def _said(self, probe, key):
        for line in probe.stdout.splitlines():
            if line.startswith(f"PROBE {key}="):
                return line.split("=", 1)[1]
        return None

    def test_the_starting_point_is_really_the_old_one(self, probe):
        """Or the test would be playing against itself."""
        assert self._said(probe, "verbs_then") == "report,restart-service"
        assert self._said(probe, "has_moment_then") == "False"

    def test_the_new_tail_imports_in_an_old_process(self, probe):
        """First defect found here: a new name in an old module.

        ``from ...core.hooks import reported_instead_of_acted`` raised
        ``ImportError``, because a lazy import of an already imported
        module returns the one in memory and never the file on disk.
        Hence moving the function into a module the version introduces.
        """
        assert self._said(probe, "import") == "ok", probe.stdout

    def test_the_rules_are_applied(self, probe):
        """Second and third: a verb, then a field, added since.

        ``Action.SYNC_URPMI_CONFIG``, ``Result.DECLINED`` and the
        rule's ``on`` field do not exist in 0.9.13; reading them as
        attributes raised ``AttributeError`` once the import was past.
        """
        assert self._said(probe, "call") == "ok", probe.stdout
        assert self._said(probe, "acted") == "1"
        assert probe.returncode == 0

    def test_nothing_is_deferred_to_a_watcher_that_cannot_exist(self,
                                                                probe):
        """0.9.13 has no second moment, hence no deferred rule."""
        assert "has no deferred moment" in probe.stderr \
            or "none deferred" in probe.stderr, probe.stderr
