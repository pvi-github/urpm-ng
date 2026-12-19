"""A package rpm refused to remove is not a package removed.

``urpm remove`` announced its result from the list of names handed to
the child, not from what the rpm database held afterwards.  A ``%preun``
that exits non-zero makes rpm keep the package: nothing is unregistered,
nothing leaves the disk.  The command still printed « 1 package erased »
and returned 0, so a recipe of the form ``urpm remove foo && next-step``
carried on against a machine that still had ``foo``.

The verdicts were already being computed, and written to the history, by
``record_action_outcomes`` reading the database back.  The command just
threw the answer away: the count was printed before the call, and the
return was an unconditional ``0``.  The install path had been fixed the
same way and is the model followed here, exit code 2 included, which
urpm(1) EXIT CODES defines as « completed, but at least one package was
dropped, listed on stderr with its reason ».
"""

from __future__ import annotations

import argparse
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from urpm.core.database import PackageDatabase
from urpm.core.operations import ActionOutcomes
from urpm.core.resolver import (
    InstallReason,
    PackageAction,
    Resolution,
    TransactionType,
)


class TestLeCompteDesSuppressions:
    """``ActionOutcomes.erased``, le symétrique de ``installed``."""

    def test_une_suppression_effective_est_comptée(self):
        outcomes = ActionOutcomes(
            done=(("nginx-1.2-3.mga10.x86_64", "remove"),), judged=True)

        assert outcomes.erased == 1

    def test_une_suppression_refusée_ne_l_est_pas(self):
        outcomes = ActionOutcomes(
            failed=(("nginx-1.2-3.mga10.x86_64", "remove", "preun"),),
            judged=True)

        assert outcomes.erased == 0
        assert outcomes.incomplete

    def test_une_installation_ne_compte_pas_comme_un_départ(self):
        """Les deux propriétés partagent ``done`` et se répartissent.

        Une mise à jour y pose deux lignes, la nouvelle version et celle
        qu'elle remplace ; aucune des deux propriétés ne doit compter
        les deux.
        """
        outcomes = ActionOutcomes(
            done=(("apache-2-1.mga10.x86_64", "install"),
                  ("apache-1-1.mga10.x86_64", "remove")), judged=True)

        assert (outcomes.installed, outcomes.erased) == (1, 1)


# ---------------------------------------------------------------------------
# Harness for driving ``cmd_erase`` past the transaction
# ---------------------------------------------------------------------------


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr("urpm.core.config.get_system_version",
                        lambda root=None: "10")
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as handle:
        db_path = Path(handle.name)
    database = PackageDatabase(db_path)
    _seed(database)
    yield database
    database.close()
    db_path.unlink(missing_ok=True)


def _seed(database: PackageDatabase) -> None:
    media_id = database.add_media(
        name="Core Release", short_name="core_release",
        mageia_version="10", architecture="x86_64",
        relative_path="core/release",
    )
    database.import_packages(iter([
        {"name": name, "version": "1", "release": "1.mga10", "epoch": 0,
         "arch": "x86_64", "nevra": f"{name}-1-1.mga10.x86_64",
         "provides": [name], "requires": [], "filesize": 1000}
        for name in ("nginx", "apache")
    ]), media_id=media_id)


def _action(name: str) -> PackageAction:
    return PackageAction(
        action=TransactionType.REMOVE, name=name, evr="1-1.mga10",
        arch="x86_64", nevra=f"{name}-1-1.mga10.x86_64", size=1000,
        reason=InstallReason.EXPLICIT,
    )


class _Resolver:
    """Resolves to exactly what the test asks to remove."""

    def __init__(self, actions):
        self._actions = actions

    def resolve_remove(self, package_names, clean_deps=False):
        return Resolution(success=True, actions=list(self._actions),
                          problems=[],
                          remove_size=sum(a.size for a in self._actions))

    def find_erase_orphans(self, erase_names, erase_recommends=False,
                           keep_suggests=False):
        return []

    def unmark_packages(self, names):
        return None


class _Ops:
    """Operations whose transaction succeeds and whose verdict is given.

    Only the post-transaction half matters here: the child is not run,
    and ``record_action_outcomes`` answers whatever the test wants the
    rpm database to have said.
    """

    def __init__(self, outcomes: ActionOutcomes, count: int):
        self._outcomes = outcomes
        self._count = count
        self.completed = False

    def __call__(self, db):  # stands in for the class itself
        return self

    def begin_transaction(self, *args, **kwargs):
        return 1

    def execute_erase(self, packages, options=None, full_sync=False,
                      progress_callback=None):
        return SimpleNamespace(
            success=True,
            operations=[SimpleNamespace(count=self._count,
                                        rpmnew_files=[])],
            collect_errors=lambda: [],
        )

    def record_scriptlet_output(self, transaction_id, queue_result):
        return None

    def record_action_outcomes(self, transaction_id, queue_result, root="/"):
        return self._outcomes

    def complete_transaction(self, transaction_id):
        self.completed = True

    def abort_transaction(self, transaction_id):
        return None


class _Lock:
    def __init__(self, root=None):
        pass

    def acquire(self, blocking=False):
        return True

    def release(self):
        return None


def _args(*packages) -> argparse.Namespace:
    return argparse.Namespace(
        packages=list(packages), auto=True, test=False, allow_no_root=True,
        auto_orphans=False, keep_orphans=True, erase_recommends=False,
        keep_suggests=False, debug=None, urpm_root="/", rpm_root="/",
        root="/", nosignature=True, noscripts=False, nodeps=False,
        force=False, sync=False, verbose=False, check=None,
    )


def _erase(db, outcomes: ActionOutcomes, *names, reported_count=None):
    """Run ``cmd_erase`` over *names* with *outcomes* as the verdict."""
    ops = _Ops(outcomes,
               len(names) if reported_count is None else reported_count)
    with patch("urpm.cli.commands.remove._create_resolver",
               return_value=_Resolver([_action(n) for n in names])), \
            patch("urpm.core.operations.PackageOperations", ops), \
            patch("urpm.core.background_install.InstallLock", _Lock), \
            patch("urpm.cli.commands.remove._display_scriptlet_output",
                  lambda *a, **kw: None):
        from urpm.cli.commands.remove import cmd_erase
        return cmd_erase(_args(*names), db), ops


class TestLaCommandeDitCeQuiEstParti:

    def test_une_suppression_qui_a_eu_lieu(self, db, capsys):
        rc, ops = _erase(db, ActionOutcomes(
            done=(("nginx-1-1.mga10.x86_64", "remove"),), judged=True),
            "nginx")

        assert rc == 0
        assert "1 package erased" in capsys.readouterr().out
        assert ops.completed

    def test_un_preun_qui_échoue_n_est_pas_un_succès(self, db, capsys):
        """rpm garde le paquet : le compte est nul et le code de sortie 2."""
        rc, _ops = _erase(db, ActionOutcomes(
            failed=(("nginx-1-1.mga10.x86_64", "remove",
                     "started-without-finishing"),), judged=True),
            "nginx")

        captured = capsys.readouterr()
        assert rc == 2
        assert "0 packages erased" in captured.out
        assert "nginx-1-1.mga10.x86_64" in captured.err
        assert "started-without-finishing" in captured.err

    def test_la_transaction_reste_validée(self, db):
        """Un paquet refusé n'annule pas ce que les autres ont fait.

        Le code 2 décrit une transaction partielle, pas une transaction
        avortée : l'historique doit garder ce qui est réellement arrivé.
        """
        _rc, ops = _erase(db, ActionOutcomes(
            failed=(("nginx-1-1.mga10.x86_64", "remove", "preun"),),
            judged=True), "nginx")

        assert ops.completed

    def test_un_paquet_sur_deux(self, db, capsys):
        rc, _ops = _erase(db, ActionOutcomes(
            done=(("apache-1-1.mga10.x86_64", "remove"),),
            failed=(("nginx-1-1.mga10.x86_64", "remove", "preun"),),
            judged=True), "nginx", "apache")

        captured = capsys.readouterr()
        assert rc == 2
        assert "1 package erased" in captured.out
        assert "nginx-1-1.mga10.x86_64" in captured.err
        assert "apache-1-1.mga10.x86_64" not in captured.err

    def test_ce_que_rpm_n_a_jamais_commencé_est_signalé_aussi(self, db,
                                                              capsys):
        """``skipped`` compte autant que ``failed`` pour l'opérateur.

        La distinction sert l'historique ; du point de vue de celui qui
        enchaîne une commande derrière, le paquet est toujours là.
        """
        rc, _ops = _erase(db, ActionOutcomes(
            skipped=(("nginx-1-1.mga10.x86_64", "remove",
                      "never-started"),), judged=True), "nginx")

        assert rc == 2
        assert "never-started" in capsys.readouterr().err

    def test_sans_verdict_l_ancien_compte_subsiste(self, db, capsys):
        """Une transaction non jugée garde le compte du fils.

        C'est ce à quoi ressemble, vu d'ici, un fils qui n'a rien tenté.
        Le dire zéro serait aussi faux que de le dire réussi.
        """
        rc, _ops = _erase(db, ActionOutcomes(), "nginx", reported_count=1)

        assert rc == 0
        assert "1 package erased" in capsys.readouterr().out
