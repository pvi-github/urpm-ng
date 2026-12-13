"""Rejoue une auto-mise à jour d'urpm-ng, dans un interpréteur à part.

Appelé par ``test_calling_replaced_code.py``, qui lui donne deux
arbres : celui d'avant et celui d'après.  Le scénario est celui du
rapport de terrain, et il ne peut pas se jouer dans le processus de
pytest, où ``urpm`` est déjà importé depuis l'arbre courant.

Le nom commence par un tiret bas pour que pytest ne le collecte pas :
c'est un programme, pas un fichier de tests.

    python3 -I _self_upgrade_probe.py <arbre-ancien> <arbre-neuf>

Déroulé, dans l'ordre où un vrai processus le vit :

1. l'arbre ancien est recopié dans un répertoire de travail ;
2. on importe ce qu'un processus a en mémoire avant le commit ;
3. les fichiers sont écrasés par l'arbre neuf, ce que fait rpm ;
4. on importe ce que la queue post-commit importe paresseusement,
   lu sur le disque neuf, dans un processus dont ``urpm.core.hooks``
   reste l'ancien ;
5. on appelle.

Chaque étape franchie s'annonce sur la sortie standard par une ligne
``PROBE <clé>=<valeur>``, que le test lit.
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

    # ── Avant le commit : ce que le processus porte en mémoire ──
    import urpm.core.hooks as hooks_then
    import urpm.core.init_system as init_then

    say("verbs_then", ",".join(hooks_then.Action.ALL))
    say("has_moment_then", hasattr(hooks_then, "Moment"))

    restart = hooks_then.Hook(identifier="declared-restarts",
                              watch="restart-on-completion",
                              action=hooks_then.Action.RESTART_SERVICE)
    entries = [hooks_then.TriggeredHook(restart, frozenset({"urpm-dbus"}))]

    class OpsOfThen:
        """La signature d'alors, à un seul paramètre."""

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

    # ── Après le commit : importé maintenant, donc lu sur le neuf ──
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
