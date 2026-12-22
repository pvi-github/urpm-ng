"""Children the parent does not wait for must end up reaped.

Smart sync hands control back to the parent as soon as extraction ends,
while the child goes on running the triggers.  Not waiting for it is
deliberate, it is what gives the user two minutes back.  But nobody
reaps it afterwards: harmless for the CLI, whose parent exits and whose
orphan init adopts, and one lost process table entry per transaction in
a service that lives for days.

Seen on the development machine: PID 2931114, state ``ZNs``, parent the
D-Bus service itself, born during a reinstall.
"""

from __future__ import annotations

import ast
import os
import pathlib
import subprocess
import time

import pytest

from urpm.core import transaction_queue as tq

REPO = pathlib.Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _clean_registry():
    """The registry is module level: hand it to the tests empty."""
    with tq._UNREAPED_LOCK:
        tq._UNREAPED_CHILDREN.clear()
    yield
    with tq._UNREAPED_LOCK:
        tq._UNREAPED_CHILDREN.clear()


def _spawn(exit_after: float = 0.0) -> int:
    """A real child, so the reaping is not proven on a mock-up."""
    pid = os.fork()
    if pid == 0:                                  # pragma: no cover - child
        if exit_after:
            time.sleep(exit_after)
        os._exit(0)
    return pid


class TestTheReaping:

    def test_a_finished_child_is_reaped(self):
        pid = _spawn()
        with tq._UNREAPED_LOCK:
            tq._UNREAPED_CHILDREN.add(pid)
        # Give the child time to die before reaping it.
        for _ in range(200):
            if os.path.exists(f"/proc/{pid}"):
                with open(f"/proc/{pid}/stat") as fh:
                    if " Z " in fh.read():
                        break
            time.sleep(0.01)

        assert tq.reap_finished_children() == 1
        assert pid not in tq._UNREAPED_CHILDREN

    def test_a_live_child_is_left_for_the_next_sweep(self):
        pid = _spawn(exit_after=30)
        with tq._UNREAPED_LOCK:
            tq._UNREAPED_CHILDREN.add(pid)
        try:
            assert tq.reap_finished_children() == 0
            assert pid in tq._UNREAPED_CHILDREN
        finally:
            os.kill(pid, 9)
            os.waitpid(pid, 0)

    def test_a_pid_that_is_not_ours_leaves_the_registry(self):
        # This process's parent is not its child: waitpid raises
        # ChildProcessError, and we keep no dead entry.
        with tq._UNREAPED_LOCK:
            tq._UNREAPED_CHILDREN.add(os.getppid())

        assert tq.reap_finished_children() == 1
        assert not tq._UNREAPED_CHILDREN

    def test_a_sibling_subprocess_status_is_not_stolen(self):
        """The sweep never waits on ``-1``.

        The same process runs rpm and podman through ``subprocess``.  A
        ``waitpid(-1)`` would collect their status on the way and their
        own ``wait`` would raise or lie.
        """
        # ``/bin/false`` and not ``/bin/true``: when its status is
        # stolen, CPython swallows the ECHILD and returns 0.  Only a
        # non-zero exit code tells theft from a normal wait.
        proc = subprocess.Popen(["/bin/false"])
        pid = _spawn()
        with tq._UNREAPED_LOCK:
            tq._UNREAPED_CHILDREN.add(pid)
        time.sleep(0.2)

        tq.reap_finished_children()

        assert proc.wait(timeout=5) == 1


class TestTheWiring:
    """The two call sites, pinned on the source."""

    def test_the_fork_sweeps_before_splitting_in_two(self):
        src = (REPO / "urpm/core/transaction_queue.py").read_text()
        tree = ast.parse(src)
        fork_line = next(
            node.lineno for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and getattr(node.func, "attr", None) == "fork")
        sweep_lines = [
            node.lineno for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and getattr(node.func, "id", None) == "reap_finished_children"]

        assert any(line < fork_line for line in sweep_lines), (
            "the sweep must come before the fork, or the previous child "
            "waits for the transaction after the next one")

    def test_the_branch_that_does_not_wait_registers_the_child(self):
        src = (REPO / "urpm/core/transaction_queue.py").read_text()

        assert "_UNREAPED_CHILDREN.add(child_pid)" in src, (
            "the smart sync branch must register the child it gives up "
            "waiting for")

    @pytest.mark.parametrize("relpath", [
        "urpm/daemon/scheduler.py",
        "urpm/dbus/service.py",
    ])
    def test_long_lived_processes_sweep_when_idle(self, relpath):
        tree = ast.parse((REPO / relpath).read_text())
        called = any(
            isinstance(node, ast.Call)
            and getattr(node.func, "id", None) == "reap_finished_children"
            for node in ast.walk(tree))

        assert called, (
            f"{relpath} lives for days: it must call "
            "reap_finished_children, not merely import it")
