"""``@System`` must be the rpm database of the root the plan is for.

A plan computed for a chroot used to be computed against this machine.
``add_rpmdb`` ignores :meth:`solv.Pool.set_rootdir` unless it is given
``REPO_USE_ROOTDIR``, and the loader written here to work around that
read the headers by hand: it dropped every requirement naming a path and
took provides from ``RPMTAG_PROVIDENAME`` alone, so a file dependency was
invisible at both ends.  rpm enforces those at transaction time, which is
how an install could be refused by rpm after the solver had found no
problem at all.

These tests pin the three properties that cost us that: the flag is
asked for, a path resolves from what a package contains, and a
requirement needed only to *remove* a package still moves the plan.
"""

from __future__ import annotations

from pathlib import Path

import pytest

solv = pytest.importorskip("solv")

MEDIA = Path(__file__).parent / "media" / "ordering-scriptlets"


def _loader():
    """A ``PoolMixin`` with nothing of the resolver attached to it."""
    from urpm.core.resolution.pool import PoolMixin

    return PoolMixin.__new__(PoolMixin)


class TestLaRacineDuPoolEstRespectée:

    def test_le_drapeau_de_racine_est_demandé(self):
        """Sans lui, libsolv ouvre la base de l'hôte quoi qu'on dise."""
        asked = []

        class FakeRepo:
            nsolvables = 7

            def add_rpmdb(self, flags=0):
                asked.append(flags)

        count = _loader()._load_installed(FakeRepo())

        assert count == 7
        assert asked == [solv.Repo.REPO_USE_ROOTDIR]

    def test_le_chargeur_ne_lit_plus_les_en_têtes(self):
        """Le chargeur maison jetait les requires de fichier, ligne à ligne.

        Il n'a pas été corrigé mais remplacé : si quelqu'un le remet,
        c'est le filtre sur ``/`` qui revient avec lui.
        """
        import ast

        src = (Path(__file__).resolve().parents[2]
               / "urpm/core/resolution/pool.py").read_text()
        fn = next(n for n in ast.walk(ast.parse(src))
                  if isinstance(n, ast.FunctionDef)
                  and n.name == "_load_installed")
        body = ast.dump(fn)

        assert "RPMTAG_REQUIRENAME" not in body, (
            "les dépendances des paquets installés sont lues par libsolv")
        assert "dbMatch" not in body


class TestUneDépendanceDeFichierTrouveSonPaquet:
    """Sur cette machine, qui est la machine cible (voir CLAUDE.md)."""

    def test_un_chemin_se_résout_depuis_le_contenu(self):
        """``/bin/sh`` n'est déclaré nulle part, il est juste livré."""
        pool = solv.Pool()
        pool.setdisttype(solv.Pool.DISTTYPE_RPM)
        pool.setarch("x86_64")
        repo = pool.add_repo("@System")
        pool.installed = repo
        _loader()._load_installed(repo)
        pool.createwhatprovides()

        assert [s.name for s in pool.whatprovides(pool.Dep("/bin/sh"))], (
            "aucun paquet ne fournit /bin/sh : les filelists manquent")


class TestUnPrérequisDeRetraitDéplaceLePlan:
    """La situation exacte que rpm refusait après un solve sans problème.

    ``a-1`` fournit ``/bin/a``, ``a-2`` ne le fournit plus, et le
    ``requires_preun-1`` installé en a besoin pour son propre scriptlet
    de retrait.  Monter ``a`` seul est un plan que rpm rejette ; le bon
    plan monte aussi le voisin, et libsolv le trouve dès qu'il lit la
    base lui-même.
    """

    @staticmethod
    def _upgraded_by_the_plan():
        """The names the solver replaces, read while the solver lives.

        A :class:`solv.Transaction` points into the solver that made it:
        returning one and letting the solver fall out of scope is a
        segfault, not a test failure.
        """
        pool = solv.Pool()
        pool.setdisttype(solv.Pool.DISTTYPE_RPM)
        pool.setarch("x86_64")

        installed = pool.add_repo("@System")
        pool.installed = installed
        for name in ("a-1-1.x86_64.rpm", "requires_preun-1-1.x86_64.rpm"):
            installed.add_rpm(str(MEDIA / name))
        installed.internalize()

        available = pool.add_repo("media")
        for name in ("a-2-1.x86_64.rpm", "requires_preun-2-1.x86_64.rpm"):
            available.add_rpm(str(MEDIA / name))
        available.internalize()
        pool.createwhatprovides()

        selection = pool.select("a", solv.Selection.SELECTION_NAME)
        solver = pool.Solver()
        solver.set_flag(solv.Solver.SOLVER_FLAG_ALLOW_UNINSTALL, 1)
        problems = solver.solve(selection.jobs(
            solv.Job.SOLVER_INSTALL | solv.Job.SOLVER_UPDATE))
        assert not problems, [str(p) for p in problems]
        # Bound to a name on purpose: a temporary transaction is freed
        # before ``classify`` walks it, which reads as an empty plan.
        transaction = solver.transaction()
        return {
            s.name
            for cl in transaction.classify()
            if cl.type == solv.Transaction.SOLVER_TRANSACTION_UPGRADED
            for s in cl.solvables()
        }

    def test_le_voisin_monte_avec_le_paquet_demandé(self):
        assert self._upgraded_by_the_plan() == {"a", "requires_preun"}

    def test_le_prérequis_de_retrait_est_bien_dans_la_base(self):
        """Lu avec le mauvais marqueur, il est invisible.

        ``lookup_deparray(SOLVABLE_REQUIRES)`` coupe au marqueur de
        prérequis : tout ce qui porte un drapeau de scriptlet est
        derrière.  C'est ce piège qui a fait croire que libsolv jetait
        ces dépendances.
        """
        pool = solv.Pool()
        pool.setdisttype(solv.Pool.DISTTYPE_RPM)
        pool.setarch("x86_64")
        repo = pool.add_repo("@System")
        repo.add_rpm(str(MEDIA / "requires_preun-1-1.x86_64.rpm"))
        repo.internalize()
        solvable = next(iter(repo.solvables))

        tronqué = [str(d) for d
                   in solvable.lookup_deparray(solv.SOLVABLE_REQUIRES)]
        entier = [str(d) for d
                  in solvable.lookup_deparray(solv.SOLVABLE_REQUIRES, 0)]

        assert "/bin/a" not in tronqué
        assert "/bin/a" in entier
