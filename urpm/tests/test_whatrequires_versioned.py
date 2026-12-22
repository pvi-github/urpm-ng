"""The media side must answer like the rpmdb side.

The synthesis keeps a dependency in a single string, constraint
included, ``typelib(GnomeDesktop)[== 4.0]``.  Equality on the bare name
therefore never landed on a versioned entry, that is 22.7% of the
``requires`` rows on a full install.  Measured on the real database
before the fix: ``typelib(GnomeDesktop)`` returned zero consumers where
six existed.
"""

from __future__ import annotations

import pathlib
import tempfile

import pytest

from urpm.core.database import PackageDatabase


@pytest.fixture
def db():
    tmp = tempfile.mkdtemp()
    base = PackageDatabase(str(pathlib.Path(tmp) / "packages.db"))
    conn = base._get_connection()
    conn.execute(
        "INSERT INTO media (id, name, short_name, mageia_version,"
        " architecture, relative_path, enabled, added_timestamp)"
        " VALUES (1,'M','m','10','x86_64','10/x86_64/media/core',1,0)")
    yield base


def _package(db, name, requires=()):
    conn = db._get_connection()
    cur = conn.execute(
        "INSERT INTO packages (media_id, name, name_lower, version, release,"
        " arch, nevra, source, added_timestamp)"
        " VALUES (1,?,?, '1','1.mga10','x86_64',?, 'synthesis', 0)",
        (name, name.lower(), f"{name}-1-1.mga10.x86_64"))
    pkg_id = cur.lastrowid
    for cap in requires:
        conn.execute("INSERT INTO requires (pkg_id, capability) VALUES (?,?)",
                     (pkg_id, cap))
    conn.commit()
    return pkg_id


class TestTheConstraintIsHonoured:

    def test_the_consumer_of_the_right_version_is_returned(self, db):
        _package(db, "gnome-shell", ["typelib(GnomeDesktop)[== 4.0]"])
        _package(db, "lutris", ["typelib(GnomeDesktop)[== 3.0]"])

        found = {r["name"] for r in
                 db.whatrequires("typelib(GnomeDesktop)", "4.0")}

        assert found == {"gnome-shell"}

    def test_the_one_of_the_other_version_is_not(self, db):
        _package(db, "gnome-shell", ["typelib(GnomeDesktop)[== 4.0]"])

        assert db.whatrequires("typelib(GnomeDesktop)", "3.0") == []

    def test_an_unconstrained_require_takes_any_version(self, db):
        # rpm's rule: an unconstrained dependency is satisfied by any
        # provider of the name.
        _package(db, "gjs", ["typelib(GnomeDesktop)"])

        found = {r["name"] for r in
                 db.whatrequires("typelib(GnomeDesktop)", "4.0")}

        assert found == {"gjs"}

    def test_with_no_known_version_only_the_name_counts(self, db):
        # The D-Bus path has no package in hand: it asks by name and
        # gets everything, which is the earlier behaviour.
        _package(db, "gnome-shell", ["typelib(GnomeDesktop)[== 4.0]"])
        _package(db, "lutris", ["typelib(GnomeDesktop)[== 3.0]"])

        found = {r["name"] for r in db.whatrequires("typelib(GnomeDesktop)")}

        assert found == {"gnome-shell", "lutris"}


class TestThePrefixTraps:

    def test_a_name_holding_brackets_is_not_mistaken(self, db):
        # ``python3.13dist(coverage[toml])`` is one whole name, not a
        # name followed by a constraint.  The prefix scan brings it
        # back, and it is the parser's job to decide.
        _package(db, "tox", ["python3.13dist(coverage[toml])"])

        assert db.whatrequires("python3.13dist(coverage") == []
        found = {r["name"] for r in
                 db.whatrequires("python3.13dist(coverage[toml])")}
        assert found == {"tox"}

    def test_the_limit_applies_after_the_filter(self, db):
        """The trap in this fix.

        Applied in SQL, the limit truncates before the version is
        looked at: we would keep rows the filter was about to drop, and
        lose the ones it was about to keep.
        """
        # The rows that do not satisfy sort BEFORE the ones that do:
        # without that, a limit applied in SQL would give the right
        # answer by accident and the test would prove nothing.
        for i in range(5):
            _package(db, f"aaa{i}", ["typelib(X)[== 1.0]"])
        for i in range(3):
            _package(db, f"zzz{i}", ["typelib(X)[== 2.0]"])

        found = {r["name"] for r in
                 db.whatrequires("typelib(X)", "2.0", limit=3)}

        assert found == {"zzz0", "zzz1", "zzz2"}


class TestTheThreeVerbs:

    @pytest.mark.parametrize("table,method", [
        ("recommends", "whatrecommends"),
        ("suggests", "whatsuggests"),
    ])
    def test_the_sisters_follow_the_same_rule(self, db, table, method):
        pkg_id = _package(db, "consumer")
        conn = db._get_connection()
        conn.execute(f"INSERT INTO {table} (pkg_id, capability) VALUES (?,?)",
                     (pkg_id, "typelib(X)[== 2.0]"))
        conn.commit()

        assert getattr(db, method)("typelib(X)", "2.0")
        assert getattr(db, method)("typelib(X)", "1.0") == []


class TestTheCallersPassTheVersion:
    """The fix is worth nothing unless the caller gives the version.

    The layer below may well know how to filter, a call site that asks
    by name alone gets everything, and from where it stands the defect
    is untouched.
    """

    def test_depends_passes_the_version_everywhere(self):
        import ast

        src = (pathlib.Path(__file__).resolve().parents[2]
               / "urpm/cli/commands/depends.py").read_text()
        verbs = {"whatrequires", "whatrecommends", "whatsuggests"}
        bare = [
            node.lineno for node in ast.walk(ast.parse(src))
            if isinstance(node, ast.Call)
            and getattr(node.func, "attr", None) in verbs
            and len(node.args) < 2
        ]

        assert not bare, (
            f"depends.py queries the database by name alone at lines "
            f"{bare}; the provide's version must be passed")
