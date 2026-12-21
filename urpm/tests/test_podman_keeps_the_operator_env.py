"""Podman is not a pipe: it reads its own configuration first.

``podman unshare`` execs its argument with the environment it received,
so handing it the hermetic bootstrap env was the short way to scrub the
child's.  It is not the same thing for podman, which resolves ``HOME``
and the ``XDG_*`` variables into its rootless storage and runtime
directories before it execs anything.  Given the chroot's environment it
looked for them under the chroot, ignored the operator's
``~/.config/containers/storage.conf``, and fell back on the rootful
``/run/libpod``, which it has no right to create::

    Error: default OCI runtime "runc" failed to initialize: creating OCI
    runtime exit files directory: mkdir /run/libpod: permission denied

Reported by a tester on ``urpm image make``, where it stopped the
bootstrap at its very first transaction ("Failed to seed /etc via
setup").

The scrub now happens inside the namespace, through
:func:`~urpm.core.userns_env.env_prefix`.  What is guarded here is the
defect class rather than the two sites: no hermetic env may be handed to
a podman process again.
"""

from __future__ import annotations

import ast
import os
import pathlib
import subprocess
import sys

import pytest

from urpm.core.userns_env import bootstrap_env, env_prefix

REPO = pathlib.Path(__file__).resolve().parents[2]


class TestThePrefix:

    def test_it_starts_with_env_i(self):
        assert env_prefix({"HOME": "/chroot"})[:2] == ["env", "-i"]

    def test_every_variable_is_one_word(self):
        words = env_prefix({"HOME": "/chroot", "TZ": "UTC"})
        assert words[2:] == ["HOME=/chroot", "TZ=UTC"]

    def test_an_empty_env_leaves_only_the_scrub(self):
        """``env -i`` alone is already the clean slate, and that is wanted."""
        assert env_prefix({}) == ["env", "-i"]

    def test_a_value_may_contain_spaces(self):
        words = env_prefix({"X": "a b"})
        assert words[-1] == "X=a b"

    @pytest.mark.skipif(not os.path.exists("/usr/bin/env"),
                        reason="no env(1) to wrap with")
    def test_the_child_gets_exactly_the_dict(self):
        """The end to end contract, without podman: nothing more, nothing less."""
        hermetic = bootstrap_env("/var/tmp/chroot-essai")
        seen = subprocess.run(
            [*env_prefix(hermetic), sys.executable, "-c",
             "import os, json; print(json.dumps(dict(os.environ)))"],
            capture_output=True, text=True, check=True,
        )
        import json
        child = json.loads(seen.stdout)
        # Python reserves the right to add, never to take away.
        for name, value in hermetic.items():
            assert child.get(name) == value
        assert "XDG_CONFIG_HOME" not in child


def _modules():
    for path in (REPO / "urpm").rglob("*.py"):
        if "tests" not in path.parts:
            yield path


def _names_holding_a_hermetic_env(tree: ast.Module) -> set[str]:
    """Variables assigned from a :func:`bootstrap_env` call."""
    return {
        target.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Call)
        and getattr(node.value.func, "id", None) == "bootstrap_env"
        for target in node.targets
        if isinstance(target, ast.Name)
    }


def _podman_calls(tree: ast.Module):
    """Every subprocess call whose argv starts with the literal podman."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if getattr(node.func, "attr", None) not in (
                "run", "Popen", "call", "check_call", "check_output"):
            continue
        if not node.args or not isinstance(node.args[0], ast.List):
            continue
        first = node.args[0].elts[0] if node.args[0].elts else None
        if isinstance(first, ast.Constant) and first.value == "podman":
            yield node


class TestNoPodmanEverGetsTheChrootEnv:
    """The reported defect, pinned on its shape and not on its two sites."""

    def test_the_hermetic_dict_never_reaches_podman(self):
        offenders = []
        for path in _modules():
            tree = ast.parse(path.read_text(encoding="utf-8"))
            hermetic = _names_holding_a_hermetic_env(tree)
            if not hermetic:
                continue
            for call in _podman_calls(tree):
                for keyword in call.keywords:
                    if (keyword.arg == "env"
                            and getattr(keyword.value, "id", None) in hermetic):
                        offenders.append(
                            f"{path.relative_to(REPO)}:{call.lineno}")
        assert not offenders, (
            "podman looks for its own configuration in that environment: "
            + ", ".join(offenders))

    def test_both_fixed_sites_do_go_through_the_prefix(self):
        """Or the rpm child is no longer sealed off at all."""
        for module in ("urpm/core/transaction_queue.py",
                       "urpm/cli/commands/build.py"):
            source = (REPO / module).read_text(encoding="utf-8")
            assert "env_prefix(" in source, module
