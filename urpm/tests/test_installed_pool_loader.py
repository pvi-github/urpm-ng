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


class TestThePoolRootIsHonoured:

    def test_the_root_flag_is_asked_for(self):
        """Without it libsolv opens the host's database whatever we say."""
        asked = []

        class FakeRepo:
            nsolvables = 7

            def add_rpmdb(self, flags=0):
                asked.append(flags)

        count = _loader()._load_installed(FakeRepo())

        assert count == 7
        assert asked == [solv.Repo.REPO_USE_ROOTDIR]

    def test_the_loader_no_longer_reads_the_headers(self):
        """The hand-written loader dropped file requires, line by line.

        It was not fixed but replaced: if anybody puts it back, the
        filter on ``/`` comes back with it.
        """
        import ast

        src = (Path(__file__).resolve().parents[2]
               / "urpm/core/resolution/pool.py").read_text()
        fn = next(n for n in ast.walk(ast.parse(src))
                  if isinstance(n, ast.FunctionDef)
                  and n.name == "_load_installed")
        body = ast.dump(fn)

        assert "RPMTAG_REQUIRENAME" not in body, (
            "installed packages' dependencies are read by libsolv")
        assert "dbMatch" not in body


class TestAFileDependencyFindsItsPackage:
    """On this machine, which is the target machine (see CLAUDE.md)."""

    def test_a_path_resolves_from_what_is_shipped(self):
        """``/bin/sh`` is declared nowhere, it is merely shipped."""
        pool = solv.Pool()
        pool.setdisttype(solv.Pool.DISTTYPE_RPM)
        pool.setarch("x86_64")
        repo = pool.add_repo("@System")
        pool.installed = repo
        _loader()._load_installed(repo)
        pool.createwhatprovides()

        assert [s.name for s in pool.whatprovides(pool.Dep("/bin/sh"))], (
            "no package provides /bin/sh: the filelists are missing")


class TestARemovalPrereqMovesThePlan:
    """The exact case rpm refused after a solve that saw no problem.

    ``a-1`` provides ``/bin/a``, ``a-2`` does not any more, and the
    installed ``requires_preun-1`` needs it for its own removal
    scriptlet.  Upgrading ``a`` alone is a plan rpm rejects; the right
    plan upgrades the neighbour too, and libsolv finds it as soon as it
    reads the database itself.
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

    def test_the_neighbour_goes_up_with_the_asked_package(self):
        assert self._upgraded_by_the_plan() == {"a", "requires_preun"}

    def test_the_removal_prereq_is_really_in_the_database(self):
        """Read with the wrong marker, it is invisible.

        ``lookup_deparray(SOLVABLE_REQUIRES)`` stops at the prereq
        marker: everything carrying a scriptlet flag sits behind it.
        That trap is what made us believe libsolv dropped those
        dependencies.
        """
        pool = solv.Pool()
        pool.setdisttype(solv.Pool.DISTTYPE_RPM)
        pool.setarch("x86_64")
        repo = pool.add_repo("@System")
        repo.add_rpm(str(MEDIA / "requires_preun-1-1.x86_64.rpm"))
        repo.internalize()
        solvable = next(iter(repo.solvables))

        truncated = [str(d) for d
                   in solvable.lookup_deparray(solv.SOLVABLE_REQUIRES)]
        whole = [str(d) for d
                  in solvable.lookup_deparray(solv.SOLVABLE_REQUIRES, 0)]

        assert "/bin/a" not in truncated
        assert "/bin/a" in whole
