"""Replays an urpm-ng self-upgrade, in a separate interpreter.

Called by ``test_calling_replaced_code.py``, which hands it two trees:
the one from before and the one from after.  The scenario is the one
from the field report, and it cannot be played inside the pytest
process, where ``urpm`` is already imported from the current tree.

The name starts with an underscore so pytest does not collect it: this
is a program, not a test file.

    python3 -I _self_upgrade_probe.py <old-tree> <new-tree>

The sequence, in the order a real process lives it:

1. the old tree is copied into a working directory;
2. we import what a process holds in memory before the commit;
3. the files are overwritten by the new tree, which is what rpm does;
4. we import what the post-commit tail imports lazily, read from the
   new disk, in a process whose ``urpm.core.hooks`` stays the old one;
5. we call.

Every step reached announces itself on standard output with a
``PROBE <key>=<value>`` line, which the test reads.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path


def say(key, value):
    print(f"PROBE {key}={value}", flush=True)


def main(old_tree: Path, new_tree: Path, workdir: Path) -> int:
    staged = workdir / "urpm"
    shutil.copytree(old_tree, staged)
    sys.path.insert(0, str(workdir))

    # -- Before the commit: what the process holds in memory --
    import urpm.core.hooks as hooks_then
    import urpm.core.init_system as init_then

    say("verbs_then", ",".join(hooks_then.Action.ALL))
    say("has_moment_then", hasattr(hooks_then, "Moment"))

    restart = hooks_then.Hook(identifier="declared-restarts",
                              watch="restart-on-completion",
                              action=hooks_then.Action.RESTART_SERVICE)
    entries = [hooks_then.TriggeredHook(restart, frozenset({"urpm-dbus"}))]

    class OpsOfThen:
        """The signature of the day, with a single parameter."""

        def __init__(self):
            self.acted = None
            self.db = None

        def hooks_triggered_by(self, transaction_id):
            return list(entries)

        def run_hooks(self, triggered):
            self.acted = list(triggered)
            return [(entry,
                     [init_then.ServiceOutcome(service,
                                               init_then.Result.RESTARTED)
                      for service in sorted(entry.subjects)])
                    for entry in triggered]

    ops = OpsOfThen()

    # ── rpm remplace les fichiers ──
    subprocess.run(["rsync", "-a", "--delete",
                    f"{new_tree}/", f"{staged}/"], check=True)
    say("replaced", "ok")

    # -- After the commit: imported now, so read from the new tree --
    try:
        from urpm.cli.helpers import hook_report
    except Exception as exc:  # noqa: BLE001 - c'est ce qu'on mesure
        say("import", f"{type(exc).__name__}: {exc}")
        return 1
    say("import", "ok")

    try:
        hook_report.run_post_operation_hooks(ops, 42, "install")
    except Exception as exc:  # noqa: BLE001 - c'est ce qu'on mesure
        say("call", f"{type(exc).__name__}: {exc}")
        return 1
    say("call", "ok")
    say("acted", len(ops.acted or []))
    return 0


if __name__ == "__main__":
    root = Path(sys.argv[1])
    new = Path(sys.argv[2])
    work = Path(sys.argv[3])
    sys.exit(main(root, new, work))
