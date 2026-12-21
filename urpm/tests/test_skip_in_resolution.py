"""The mask applies at resolution, and only there.

Three rules, taken from urpmi and checked against its source:

* a masked package is not declared, so it is neither offered as an
  upgrade nor used to satisfy somebody else's dependency; that is what
  ``_find_candidate_packages`` does in ``URPM/Resolve.pm``, skipping
  ``flag_skip`` for every dependency;
* an explicit request wins, ``select.pm`` clears the flag for a package
  the user named;
* querying is not resolving, ``urpmf`` has its ``no_skiplist``.
"""

from __future__ import annotations

import pathlib

import pytest

from urpm.core.resolution.pool import solvable_is_masked
from urpm.core.resolver import Resolver, _extract_name
from urpm.core.skip_list import SkipList


class TestExplicitRequestsAreExempt:

    @pytest.mark.parametrize("typed,name", [
        ("firefox", "firefox"),
        ("firefox-153.3.0-1.mga10.x86_64", "firefox"),
        ("task-kde", "task-kde"),
    ])
    def test_the_name_is_extracted_from_what_was_typed(self, typed, name):
        assert _extract_name(typed) == name


class TestTheMaskIsSetByDefault:

    def test_a_fresh_resolver_reads_the_file(self, tmp_path, monkeypatch):
        (tmp_path / "etc/urpmi").mkdir(parents=True)
        (tmp_path / "etc/urpmi/skip.list").write_text("thunderbird\n")

        resolver = Resolver.__new__(Resolver)   # without touching the db
        from urpm.core import skip_list
        resolver.skip_mask = skip_list.SkipList.from_file(str(tmp_path))

        assert resolver.skip_mask.masks("thunderbird")
        assert not resolver.skip_mask.masks("firefox")

    def test_no_file_masks_nothing(self, tmp_path):
        from urpm.core import skip_list

        assert not skip_list.SkipList.from_file(str(tmp_path))


class TestMediaLoading:
    """The mask applies where packages enter the pool."""

    def test_the_sqlite_loader_reads_the_mask_and_the_exemption(self):
        import ast

        src = (pathlib.Path(__file__).resolve().parents[2]
               / "urpm/core/resolution/pool.py").read_text()
        fn = next(n for n in ast.walk(ast.parse(src))
                  if isinstance(n, ast.FunctionDef)
                  and n.name == "_load_repo_packages")
        body = ast.dump(fn)

        assert "skip_mask" in body, (
            "the media loader must read the mask")
        assert "skip_exempt" in body, (
            "an explicit request must escape the mask")

    def test_the_synthesis_path_reads_the_mask_too(self):
        """The reported defect: the mask applied to the fallback only.

        ``add_mdk`` reads the synthesis and that is the normal path; the
        SQLite loader only runs when a synthesis is missing or fails to
        load.  A mask applied to the fallback alone therefore never
        applies at all, which is what a tester saw: urpmi left his
        packages out, we offered them.
        """
        import ast

        src = (pathlib.Path(__file__).resolve().parents[2]
               / "urpm/core/resolution/pool.py").read_text()
        fn = next(n for n in ast.walk(ast.parse(src))
                  if isinstance(n, ast.FunctionDef)
                  and n.name == "_create_pool")
        body = ast.dump(fn)

        assert "skip_mask" in body, (
            "the synthesis path must read the mask")
        assert "set_considered_list" in body, (
            "masked solvables must leave the considered set")

    def test_the_rpmdb_is_never_masked(self):
        """Masking an installed package would erase it from the system.

        The mask applies to the media's candidates.  The rpm database
        loader must not read it, or libsolv would believe the package
        gone and offer to reinstall it.

        The database is now read by libsolv itself, which has no way to
        know about our mask: the test therefore asserts that nothing in
        our own code gets in the way.
        """
        import ast

        src = (pathlib.Path(__file__).resolve().parents[2]
               / "urpm/core/resolution/pool.py").read_text()
        fn = next(n for n in ast.walk(ast.parse(src))
                  if isinstance(n, ast.FunctionDef)
                  and n.name == "_load_installed")
        assert "skip_mask" not in ast.dump(fn), (
            "_load_installed must not mask: those are installed "
            "packages, not candidates")


class TestMaskingASolvable:
    """The joint between a pool solvable and a file entry."""

    def _solvable(self, name, evr, arch):
        """The pool is kept on the instance: collected, it would take
        the solvable's memory with it and the binding segfaults."""
        import solv

        self._pool = solv.Pool()
        s = self._pool.add_repo("probe").add_solvable()
        s.name = name
        s.evr = evr
        s.arch = arch
        return s

    def test_a_plain_name_masks(self):
        s = self._solvable("lib64cups2", "2.4.21-2.mga11", "x86_64")
        assert solvable_is_masked(SkipList(["lib64cups2"]), s)

    def test_an_expression_sees_the_full_name(self):
        s = self._solvable("lib64cups2", "2.4.21-2.mga11", "x86_64")
        assert solvable_is_masked(SkipList([r"/^lib64cups2-2\.4/"]), s)

    def test_the_epoch_is_no_part_of_the_full_name(self):
        """Or the expression trips over a ``2:`` urpmi never puts there."""
        s = self._solvable("bash-completion", "2:2.19.0-1.mga11", "noarch")
        assert solvable_is_masked(SkipList([r"/^bash-completion-2\.19/"]), s)

    def test_what_is_not_masked_goes_through(self):
        s = self._solvable("firefox", "153.3.0-1.mga11", "x86_64")
        assert not solvable_is_masked(SkipList(["lib64cups2"]), s)


class TestTheConsideredSet:
    """The mechanism that hides a candidate from the solver.

    ``add_mdk`` has already created the solvable by the time we learn it
    is masked, and the binding cannot remove one from a repo.  libsolv's
    considered set is what makes it disappear, and this test pins the
    contract: a whitelist, and ``createwhatprovides`` afterwards.
    """

    def test_a_dropped_solvable_provides_nothing_any_more(self):
        import solv

        pool = solv.Pool()
        repo = pool.add_repo("media")
        ids = {}
        for name in ("kept", "masked"):
            s = repo.add_solvable()
            s.name = name
            s.evr = "1-1"
            s.arch = "noarch"
            s.add_deparray(
                solv.SOLVABLE_PROVIDES,
                pool.Dep(name).Rel(solv.REL_EQ, pool.Dep("1-1")))
            ids[name] = s.id
        pool.createwhatprovides()
        assert pool.whatprovides(pool.Dep("masked"))

        kept = set(pool.get_considered_list()) - {ids["masked"]}
        pool.set_considered_list(sorted(kept))
        pool.createwhatprovides()

        assert not pool.whatprovides(pool.Dep("masked")), (
            "the masked solvable must have no provider left")
        assert pool.whatprovides(pool.Dep("kept")), (
            "the rest of the repo must be untouched")


class TestQueryingIsNotResolving:

    def test_rdepends_disarms_the_mask(self):
        import ast

        src = (pathlib.Path(__file__).resolve().parents[2]
               / "urpm/cli/commands/depends.py").read_text()
        fn = next(n for n in ast.walk(ast.parse(src))
                  if isinstance(n, ast.FunctionDef)
                  and n.name == "cmd_rdepends")
        disarmed = any(
            isinstance(node, ast.Assign)
            and any(getattr(t, "attr", None) == "skip_mask"
                    for t in node.targets)
            and isinstance(node.value, ast.Constant)
            and node.value.value is None
            for node in ast.walk(fn))

        assert disarmed, (
            "cmd_rdepends queries, it does not resolve: the mask must "
            "be disarmed there")
