"""An empty plan over a newer build is not « Nothing to do ».

The solver may answer a request by dropping it, and dropping a request
is not a problem it reports: it hands back an empty plan and no
explanation.  Measured on the ordering-scriptlets fixtures, that is
exactly what happens when installing the newer build would leave an
installed package's removal-time scriptlet requirement unmet and no
replacement for that package exists in the medium.

``cmd_install`` used to reach its no-op branch there and print
« Nothing to do » with exit 0, telling the operator their system was
current while a newer build sat in the medium and their request had
been silently abandoned.
"""

from __future__ import annotations

import argparse
import tempfile
from pathlib import Path

import pytest

from urpm.cli.commands.install import (
    _newer_in_media_than_installed,
    cmd_install,
)
from urpm.core.database import PackageDatabase
from urpm.core.rpmdb import InstalledPkg

solv = pytest.importorskip("solv")

FIXTURES = Path(__file__).parent / "media" / "ordering-scriptlets"


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr("urpm.core.config.get_system_version",
                        lambda root=None: "10")
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as handle:
        db_path = Path(handle.name)
    database = PackageDatabase(db_path)
    yield database
    database.close()
    db_path.unlink(missing_ok=True)


def _args(**overrides) -> argparse.Namespace:
    base = dict(
        arch=None, packages=[], nodeps=False, download_only=False,
        nosignature=True, debug=None, watched=None, buildrequires=None,
        install_src=False, without_recommends=True, with_suggests=False,
        prefer=None, no_atomic=False, reinstall=False, show_all=False,
        allow_no_root=True, auto=False,
    )
    base.update(overrides)
    return argparse.Namespace(**base)


def _seed(database: PackageDatabase, *, version: str, release: str,
          name: str = "a") -> None:
    media_id = database.add_media(
        name="Core Release", short_name="core_release_x86_64",
        mageia_version="10", architecture="x86_64",
        relative_path="10/x86_64/media/core/release",
    )
    database.import_packages(iter([{
        "name": name, "version": version, "release": release, "epoch": 0,
        "arch": "x86_64",
        "nevra": f"{name}-{version}-{release}.x86_64",
        "summary": "a package that stopped providing a file",
        "provides": [name], "requires": [], "filesize": 1000,
    }]), media_id=media_id)


def _empty_plan(monkeypatch):
    """Make the resolver answer what it answers when it drops a request."""
    from urpm.cli.commands import install as install_mod
    from urpm.core.resolver import Resolution

    monkeypatch.setattr(
        install_mod, "_resolve_with_alternatives",
        lambda *a, **kw: (
            Resolution(success=True, actions=[], problems=[]), False),
    )


def _installed(monkeypatch, *evrs, name="a", arch="x86_64"):
    packages = []
    for evr in evrs:
        epoch, _, rest = evr.rpartition(":")
        version, _, release = rest.partition("-")
        packages.append(InstalledPkg(name=name, epoch=epoch, version=version,
                                     release=release, arch=arch))
    monkeypatch.setattr("urpm.core.rpmdb.query_by_name",
                        lambda n, root="/": packages if n == name else [])


class TestTheCommandSaysSo:

    def test_a_held_back_package_is_not_a_success(self, db, capsys,
                                                  monkeypatch):
        _seed(db, version="2", release="1")
        _empty_plan(monkeypatch)
        _installed(monkeypatch, "1-1")

        rc = cmd_install(_args(packages=["a"], auto=True), db)

        out = capsys.readouterr().out
        assert "Nothing to do" not in out
        assert rc == 1
        assert "1-1" in out
        assert "2-1" in out

    def test_a_real_no_op_keeps_its_message(self, db, capsys, monkeypatch):
        """Installed at the version the medium offers: nothing to do."""
        _seed(db, version="2", release="1")
        _empty_plan(monkeypatch)
        _installed(monkeypatch, "2-1")

        rc = cmd_install(_args(packages=["a"], auto=True), db)

        assert "Nothing to do" in capsys.readouterr().out
        assert rc == 0

    def test_a_package_absent_from_the_machine_keeps_its_message(
            self, db, capsys, monkeypatch):
        """Not installed at all: that is not a hold back."""
        _seed(db, version="2", release="1")
        _empty_plan(monkeypatch)
        _installed(monkeypatch)

        rc = cmd_install(_args(packages=["a"], auto=True), db)

        assert "Nothing to do" in capsys.readouterr().out
        assert rc == 0


class TestTheComparisonFollowsRpm:

    @staticmethod
    def _candidate(version, release="1"):
        return {"name": "a", "version": version, "release": release,
                "epoch": 0, "arch": "x86_64"}

    def test_ten_is_above_nine(self, monkeypatch):
        """The classic trap: in string order, 1.10 sorts below 1.9."""
        _installed(monkeypatch, "1.9-1")

        assert _newer_in_media_than_installed(
            self._candidate("1.10"), "/") == ("1.9-1", "1.10-1")

    def test_nine_is_not_above_ten(self, monkeypatch):
        _installed(monkeypatch, "1.10-1")

        assert _newer_in_media_than_installed(
            self._candidate("1.9"), "/") is None

    def test_the_highest_copy_is_what_counts(self, monkeypatch):
        """Installed twice, one of them old: that is no hold back.

        A package present for two architectures must not look held
        back because one of the two lags behind.
        """
        _installed(monkeypatch, "1-1", "2-1")

        assert _newer_in_media_than_installed(
            self._candidate("2"), "/") is None

    def test_an_epoch_wins_over_the_version(self, monkeypatch):
        _installed(monkeypatch, "1:3-1")

        assert _newer_in_media_than_installed(
            self._candidate("9"), "/") is None


class _MediaDbWithoutFiles:
    """What a media database answers: the synthesis lists no path.

    A media index declares a file as a provide only when something
    required it, so the question "who provides /bin/a" comes back empty
    there even when the file is on the machine.  It is the pool, which
    reads what the packages really hold, that decides.
    """

    def whatprovides(self, capability):
        if capability.startswith("/"):
            return []
        return [{"name": "a", "version": "2", "release": "1",
                 "arch": "x86_64", "nevra": "a-2-1.x86_64"}]


def _fixture_pool():
    """``a-1`` and ``requires_preun-1`` installed, ``a-2`` alone in the medium."""
    pool = solv.Pool()
    pool.setdisttype(solv.Pool.DISTTYPE_RPM)
    pool.setarch("x86_64")
    installed = pool.add_repo("@System")
    pool.installed = installed
    for name in ("a-1-1.x86_64.rpm", "requires_preun-1-1.x86_64.rpm"):
        installed.add_rpm(str(FIXTURES / name))
    installed.internalize()
    available = pool.add_repo("media")
    available.add_rpm(str(FIXTURES / "a-2-1.x86_64.rpm"))
    available.internalize()
    pool.createwhatprovides()
    return pool


class TestTheSolverIsCalledToAccount:
    """The diagnosis must name the blocking package, not apologise."""

    @staticmethod
    def _resolver(pool):
        from urpm.core.resolver import Resolver

        resolver = Resolver.__new__(Resolver)
        resolver.pool = pool
        resolver.db = _MediaDbWithoutFiles()
        resolver.install_recommends = False
        return resolver

    def test_the_reason_names_the_asker_and_the_capability(self):
        reasons = self._resolver(_fixture_pool()).explain_held_back(
            "a", arch="x86_64")

        assert len(reasons) == 1
        assert "requires_preun-1-1.x86_64" in reasons[0]
        assert "/bin/a" in reasons[0]
        assert "would remove" in reasons[0], (
            "the capability is still provided, by a package that leaves: "
            "this is not 'no medium carries it'")

    def test_with_no_candidate_in_the_medium_there_is_nothing_to_explain(self):
        pool = _fixture_pool()
        reasons = self._resolver(pool).explain_held_back("nonexistent")

        assert reasons == []


class TestTheCommandRelaysTheReason:

    def test_the_solvers_sentence_is_printed(self, db, capsys,
                                             monkeypatch):
        _seed(db, version="2", release="1")
        _empty_plan(monkeypatch)
        _installed(monkeypatch, "1-1")
        monkeypatch.setattr(
            "urpm.core.resolver.Resolver.explain_held_back",
            lambda self, name, arch=None: ["b-1-1.x86_64 requires /bin/a, "
                                           "which this operation would remove"],
        )

        rc = cmd_install(_args(packages=["a"], auto=True), db)

        out = capsys.readouterr().out
        assert rc == 1
        assert "b-1-1.x86_64" in out
        assert "/bin/a" in out
        assert "No plan reaches it" not in out, (
            "the generic sentence is a fallback, not a duplicate")

    def test_without_a_reason_the_generic_sentence_stays(self, db, capsys,
                                                         monkeypatch):
        _seed(db, version="2", release="1")
        _empty_plan(monkeypatch)
        _installed(monkeypatch, "1-1")
        monkeypatch.setattr(
            "urpm.core.resolver.Resolver.explain_held_back",
            lambda self, name, arch=None: [],
        )

        rc = cmd_install(_args(packages=["a"], auto=True), db)

        assert rc == 1
        assert "No plan reaches it" in capsys.readouterr().out
