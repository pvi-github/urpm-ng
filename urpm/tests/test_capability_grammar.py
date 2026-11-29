"""One grammar for capabilities, and the three faces that read it.

``urpm build -i mga10 SPECS/python-django-haystack.spec`` failed on a
BuildRequires that was sitting in Core Release:

    Package not found: python3dist(setuptools-scm[toml]) >= 3.4
    présent: python3-setuptools-scm+toml-8.3.1-2.mga10 [Core Release]

The two lines come from two different readers.  ``urpm whatprovides``
asks the database, which stores capability strings verbatim, and found
it.  The resolver asks a libsolv pool, and a build image carries no
synthesis — ``urpm image make`` deletes ``medias/`` to save 150 MB — so
that pool is built from the database, re-parsing every capability on
the way in.  Its parser stopped a name at the first ``[``, and a PEP
508 extra puts a bracket pair inside the name.  So the provide went in
as the literal ``python3dist(setuptools-scm[toml])[== 8.3.1]``, a
capability nothing can ever ask for, and the request went out under a
truncated name.  400 provided capabilities and 55 required ones are in
that shape in mga10.

Three parsers existed, two of them wrong in the same way.  What follows
pins the surviving one — :mod:`urpm.core.capability` — on every shape
the real data carries, then checks that each face still speaks its own
vocabulary, and that both ends of a dependency edge agree.
"""

from __future__ import annotations

import logging

import pytest
import solv

from urpm.core.capability import balanced, split_capability
from urpm.core.resolver import (
    parse_capability as to_solv_dep, relational_flag,
)
from urpm.core.resolution.depmatch import (
    SYNTHESIS_SENSE_MAP, parse_capability as to_rpm_sense,
)
from urpm.core.synthesis import _split_synthesis_line

#: The capability the report came in on, and the package that provides
#: it.  Spelled out because the whole defect is one bracket pair.
EXTRA = "python3dist(setuptools-scm[toml])"


class TestTheGrammar:
    """:func:`split_capability` on the shapes the media really carry."""

    @pytest.mark.parametrize("text,expected", [
        # Plain names, including the ones that look parsable.
        ("perl(Foo::Bar)", ("perl(Foo::Bar)", "", "")),
        ("libfoo.so.1()(64bit)", ("libfoo.so.1()(64bit)", "", "")),
        # Synthesis bracket notation.
        ("libpng[>= 1.6.0]", ("libpng", ">=", "1.6.0")),
        ("wine64[== 1:11.0-2.1.mga10]", ("wine64", "==", "1:11.0-2.1.mga10")),
        ("name(x86-64)[== 1.0]", ("name(x86-64)", "==", "1.0")),
        # The scriptlet marker carries no version and is dropped.
        ("/bin/sh[*]", ("/bin/sh", "", "")),
        ("apache[*][>= 2.0.54]", ("apache", ">=", "2.0.54")),
        # rpm's own spelling, which is what rpmbuild hands us.
        (f"{EXTRA} >= 3.4", (EXTRA, ">=", "3.4")),
        ("libpng >= 1.6.0", ("libpng", ">=", "1.6.0")),
    ])
    def test_every_shape_splits_where_it_should(self, text, expected):
        assert split_capability(text) == expected

    @pytest.mark.parametrize("text", [
        EXTRA,
        "python3.13dist(aiohttp[speedups])",
        "python3dist(celery[redis])",
    ])
    def test_an_extras_name_keeps_its_brackets(self, text):
        """The defect in one assertion.

        These are ordinary names that happen to contain a bracket pair,
        provided by ordinary packages (``python3-aiohttp+speedups`` and
        friends).  Truncating one at its first bracket breaks both ends
        of every dependency edge through it.
        """
        assert split_capability(text) == (text, "", "")

    def test_an_extras_name_keeps_them_under_a_constraint_too(self):
        assert split_capability(f"{EXTRA}[== 8.3.1]") == (EXTRA, "==", "8.3.1")

    @pytest.mark.parametrize("text", [
        "font(:lang=aa)",
        "gstreamer1(decoder-audio/mpeg)(mpegversion=1)(layer=1)()(64bit)",
        "libfoo>=1.0",
    ])
    def test_an_operator_without_spaces_is_not_one(self, text):
        """20 115 capability names on this machine carry a bare ``=``.

        Reading an unspaced operator would rename every one of them and
        hang a bogus constraint off it, so the unspaced spelling is
        refused — including for ``libfoo>=1.0``, which nothing in the
        chain emits: rpm writes the spaces, synthesis writes brackets.
        """
        assert split_capability(text) == (text, "", "")

    @pytest.mark.parametrize("text", [
        "(python3dist(gitdb) < 5~~ with python3dist(gitdb) >= 4.0.1)",
        "(pkgA or pkgB)",
        "(pkgA if pkgB)",
    ])
    def test_a_boolean_dependency_is_returned_untouched(self, text):
        """It is a tree, not a name and a constraint.

        Only rpm's own parser reads one, so the grammar must hand it
        back whole rather than cut it at the first operator it sees —
        which is exactly how a build once failed on a dependency that
        was satisfiable.
        """
        assert split_capability(text) == (text, "", "")

    def test_an_empty_string_is_not_a_crash(self):
        assert split_capability("") == ("", "", "")


class TestTheFacesAgree:
    """The same split, in libsolv's vocabulary and in rpm's."""

    @pytest.fixture
    def pool(self):
        """A pool that outlives the Dep built from it.

        A ``solv.Dep`` holds an id into its pool and nothing else: let
        the pool be collected while the Dep is still around and reading
        it segfaults the interpreter.
        """
        return solv.Pool()

    def test_libsolv_gets_the_relation(self, pool):
        assert str(to_solv_dep(pool, f"{EXTRA}[== 8.3.1]")) == \
            f"{EXTRA} = 8.3.1"

    def test_libsolv_gets_the_bare_name_when_there_is_no_constraint(
            self, pool):
        assert str(to_solv_dep(pool, EXTRA)) == EXTRA

    def test_rpm_gets_the_sense_mask(self):
        name, sense, evr = to_rpm_sense(f"{EXTRA}[>= 3.4]")
        assert (name, evr) == (EXTRA, "3.4")
        assert sense == SYNTHESIS_SENSE_MAP[">="]

    def test_a_request_and_a_provide_meet_on_the_same_name(self, pool):
        """The two ends of the edge that broke.

        The provide comes out of a medium as ``NAME[== evr]``, the
        request out of ``%generate_buildrequires`` as ``NAME >= evr``.
        One parser now reads both, so the pool can match them.
        """
        repo = pool.add_repo("medium")
        solvable = repo.add_solvable()
        solvable.name = "python3-setuptools-scm+toml"
        solvable.evr = "8.3.1-2.mga10"
        solvable.arch = "noarch"
        solvable.add_deparray(
            solv.SOLVABLE_PROVIDES,
            to_solv_dep(pool, f"{EXTRA}[== 8.3.1]"))
        pool.createwhatprovides()

        selection = pool.select(
            f"{EXTRA} >= 3.4",
            solv.Selection.SELECTION_PROVIDES | solv.Selection.SELECTION_REL)

        assert [s.name for s in selection.solvables()] == [
            "python3-setuptools-scm+toml"]


class TestTheRelationalFlag:
    """``SELECTION_REL`` is for a constraint, not for every request."""

    def test_it_follows_the_constraint(self):
        assert relational_flag(True) == solv.Selection.SELECTION_REL
        assert relational_flag(False) == 0

    @pytest.fixture
    def pool_with_a_font(self):
        """A provider of ``font(:lang=aa)``, as every font package is."""
        pool = solv.Pool()
        repo = pool.add_repo("medium")
        solvable = repo.add_solvable()
        solvable.name = "fonts-ttf-dejavu"
        solvable.evr = "2.37-9.mga10"
        solvable.arch = "noarch"
        solvable.add_deparray(solv.SOLVABLE_PROVIDES,
                              pool.Dep("font(:lang=aa)"))
        pool.createwhatprovides()
        return pool

    def test_a_name_carrying_an_operator_is_found_without_the_flag(
            self, pool_with_a_font):
        selection = pool_with_a_font.select(
            "font(:lang=aa)",
            solv.Selection.SELECTION_PROVIDES | relational_flag(False))

        assert [s.name for s in selection.solvables()] == ["fonts-ttf-dejavu"]

    def test_the_flag_is_what_used_to_lose_it(self, pool_with_a_font):
        """Not our parser: libsolv's own, reading ``=aa)`` as a version.

        Kept as a test because it is the reason the flag is now
        conditional, and because it will fail loudly if a later libsolv
        changes its mind about this string.
        """
        selection = pool_with_a_font.select(
            "font(:lang=aa)",
            solv.Selection.SELECTION_PROVIDES
            | solv.Selection.SELECTION_REL)

        assert selection.isempty()


class TestTheSynthesisLineSplitter:
    """``@`` separates capabilities and also occurs inside their names."""

    def test_an_at_inside_parentheses_does_not_split(self):
        assert _split_synthesis_line(
            "@provides@bundled(npm(@xterm/addon-canvas))@foo[>= 1.0]"
        ) == ["", "provides", "bundled(npm(@xterm/addon-canvas))",
              "foo[>= 1.0]"]

    def test_a_desktop_file_named_with_an_at_stays_one_capability(self):
        """``wine-wineconsole@cmd.desktop`` is a real file name."""
        assert _split_synthesis_line(
            "@provides@application(wine-wineconsole@cmd.desktop)"
            "@wine64[== 1:11]"
        ) == ["", "provides", "application(wine-wineconsole@cmd.desktop)",
              "wine64[== 1:11]"]

    def test_a_scrambled_line_gives_back_what_can_be_read(self, caplog):
        """mga10 ships two of these, for ``wine64`` and ``wine64-wow64``.

        Something upstream split the capability list on ``@`` without
        counting parentheses, sorted the fragments and joined them
        again, which strands ``application(wine-wineconsole`` and
        ``cmd.desktop)`` at opposite ends of the alphabet.  Counting
        parentheses cannot detect it — the token still balances — but a
        version constraint in the middle of a token can only come from
        a lost boundary.

        What matters is the package's own provide: without recovery,
        ``wine64[== …]`` was swallowed into a 600-character string and
        the package provided nothing a dependency could reach.
        """
        # Faithful to the real line: the fragments that landed between
        # the two halves of ``application(wine-wineconsole@cmd.desktop)``
        # include constrained ones, and a constraint can only end a
        # capability.  That is the tell.
        line = ("@provides@application(wine-wineconsole"
                "@application(wine-winefile.desktop)"
                "@config(wine64)[== 1:11.0-2.mga10]"
                "@cmd.desktop)"
                "@wine64[== 1:11.0-2.mga10]")

        with caplog.at_level(logging.WARNING):
            parts = _split_synthesis_line(line)

        assert "wine64[== 1:11.0-2.mga10]" in parts
        assert "application(wine-winefile.desktop)" in parts
        assert "config(wine64)[== 1:11.0-2.mga10]" in parts
        # The two halves upstream separated cannot be put back
        # together, and are dropped rather than stored as a capability
        # nothing can match.
        assert "application(wine-wineconsole" not in parts
        assert "cmd.desktop)" not in parts
        assert "Scrambled synthesis line" in caplog.text

    def test_a_stray_closing_parenthesis_does_not_eat_the_rest(self):
        """The depth is clamped at zero.

        Left negative, no later ``@`` would ever split again and one
        scrambled capability would swallow every capability after it.
        """
        parts = _split_synthesis_line("@provides@a)@b[>= 1.0]@c")
        assert "b[>= 1.0]" in parts
        assert "c" in parts


class TestBalanced:
    """Used by the splitter to tell a fragment from a ruin."""

    @pytest.mark.parametrize("text,expected", [
        ("bundled(npm(@xterm/addon-canvas))", True),
        ("config(wine64)[== 1:11.0]", True),
        ("application(wine-wineconsole", False),
        ("cmd.desktop)", False),
        (")(", False),
        ("", True),
    ])
    def test_it_counts_in_order(self, text, expected):
        assert balanced(text) is expected
