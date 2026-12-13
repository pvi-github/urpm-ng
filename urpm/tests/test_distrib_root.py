"""A distribution tree named outright, for a release the API dropped.

Mageia 9 left ``mirrors.mageia.org/api/mageia.9.x86_64.list`` when it was
archived: the list is served, empty.  Every path that discovers mirrors
went through it, so ``urpm init --release 9`` ended on « no server could
be added », and ``urpm image make -r 9`` died in phase 1 — the one phase
``--addmedia`` cannot reach, since it only runs in phase 2.

The way out is to let the operator name the tree, which they know, and
skip discovery entirely.  What follows holds that route together at its
three joints: the URL becomes a typed mirror, the discovery function
honours it without touching the network, and the two commands that
bootstrap a root actually offer it.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from urpm.core.mirrorlist import mirror_from_distrib_url

#: The tree the report came in on, minus the host, which is one archive
#: among several and has no business being a fixture's subject.
ARCHIVE = "https://mirror.example/pub/Mageia-archive/distrib/9/x86_64"


# ── The URL becomes a mirror ────────────────────────────────────────────


class TestTheUrlBecomesAMirror:
    """:func:`mirror_from_distrib_url`, the one new piece of parsing."""

    def test_the_tree_is_split_into_host_and_path(self):
        mirror = mirror_from_distrib_url(ARCHIVE)

        assert mirror.scheme == "https"
        assert mirror.host == "mirror.example"
        assert mirror.base_path == "/pub/Mageia-archive/distrib/9/x86_64"

    def test_a_trailing_slash_changes_nothing(self):
        assert mirror_from_distrib_url(ARCHIVE + "/") == \
            mirror_from_distrib_url(ARCHIVE)

    def test_the_geographic_fields_stay_empty(self):
        """They exist to drop a mirror nobody chose.  This one was chosen.

        Left empty rather than guessed, so the ``[server]`` filters have
        nothing to match and cannot refuse the operator's own tree.
        """
        mirror = mirror_from_distrib_url(ARCHIVE)

        assert (mirror.continent, mirror.country, mirror.city) == ("", "", "")

    @pytest.mark.parametrize("url", [
        "mirror.example/distrib/9/x86_64",   # no scheme
        "/srv/mageia/distrib/9/x86_64",      # a path, not a URL
        "file:///srv/mageia/distrib/9/x86_64",
        "rsync://mirror.example/mageia/distrib/9/x86_64",
        "https:///distrib/9/x86_64",         # no host
    ])
    def test_what_is_not_an_http_tree_is_refused(self, url):
        """The download layer speaks http(s); the rest must say so early.

        A local tree looks like it ought to work and does not, so the
        refusal has to come from here rather than from a download that
        fails much later with something unrelated.
        """
        with pytest.raises(ValueError):
            mirror_from_distrib_url(url)


# ── Discovery honours it, offline ───────────────────────────────────────


@pytest.fixture
def db(tmp_path):
    from urpm.core.database import PackageDatabase

    return PackageDatabase(db_path=tmp_path / "packages.db")


@pytest.fixture
def no_mirror_api(monkeypatch):
    """Make any call to the mirror API a test failure.

    The point of the option is that nothing is fetched, and a function
    that quietly fell back to the API would pass a weaker test while
    leaving the bug in place.
    """
    def refuse(*args, **kwargs):
        raise AssertionError("the mirror API was asked for a list")

    monkeypatch.setattr("urpm.core.mirrorlist.fetch_mirrors", refuse)
    return refuse


@pytest.fixture
def reachable(monkeypatch):
    """Answer every HEAD probe, and record the URLs probed."""
    import urllib.request

    probed: list = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def urlopen(request, *args, **kwargs):
        probed.append(request.full_url)
        return Response()

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return probed


class TestDiscoveryHonoursTheTree:
    """:func:`urpm.cli.commands.server.autoconfig_servers`."""

    def test_the_tree_alone_becomes_the_server(
            self, db, no_mirror_api, reachable):
        from urpm.cli.commands.server import autoconfig_servers

        added = autoconfig_servers(
            db, "9", "x86_64", count=3, distrib_url=ARCHIVE)

        assert len(added) == 1
        assert added[0]["host"] == "mirror.example"
        # The release/arch tail is stripped and kept: the media rows
        # append ``9/x86_64/media/...`` to the root themselves.
        assert added[0]["base_path"] == "/pub/Mageia-archive/distrib"
        assert added[0]["url_version"] == "9"

    def test_the_probe_goes_to_the_tree_given(
            self, db, no_mirror_api, reachable):
        from urpm.cli.commands.server import autoconfig_servers

        autoconfig_servers(db, "9", "x86_64", count=3, distrib_url=ARCHIVE)

        assert reachable == [ARCHIVE + "/media/core/release/"]

    def test_the_same_host_is_added_again_for_another_tree(
            self, db, no_mirror_api, reachable):
        """Dedup by host is right for discovery and wrong here.

        A machine pointing at a host's live tree must still be able to
        add that host's archive tree: the two differ only by their path,
        and the path is what the operator came to say.
        """
        from urpm.cli.commands.server import autoconfig_servers

        db.add_server("mirror.example", "https", "mirror.example",
                      "/pub/Mageia", url_version="10")

        added = autoconfig_servers(
            db, "9", "x86_64", count=3, distrib_url=ARCHIVE)

        assert len(added) == 1
        assert added[0]["base_path"] == "/pub/Mageia-archive/distrib"

    def test_the_very_same_tree_is_not_added_twice(
            self, db, no_mirror_api, reachable):
        from urpm.cli.commands.server import autoconfig_servers

        db.add_server("mirror.example", "https", "mirror.example",
                      "/pub/Mageia-archive/distrib", url_version="9")

        assert autoconfig_servers(
            db, "9", "x86_64", count=3, distrib_url=ARCHIVE) == []

    def test_a_tree_that_is_not_one_is_refused_without_a_probe(
            self, db, no_mirror_api, reachable):
        from urpm.cli.commands.server import autoconfig_servers

        assert autoconfig_servers(
            db, "9", "x86_64", count=3,
            distrib_url="/srv/mageia/distrib/9/x86_64") == []
        assert reachable == []
        assert db.list_servers() == []


# ── The commands that bootstrap a root offer it ─────────────────────────


SOURCE = Path(__file__).resolve().parents[1]


class TestTheCommandsOfferIt:
    """The parser surface, which is the whole of what an operator sees."""

    @pytest.mark.parametrize("argv", [
        ["init", "--distrib", ARCHIVE],
        ["image", "make", "-r", "9", "-t", "mga9", "--distrib", ARCHIVE],
        ["mkimage", "-r", "9", "-t", "mga9", "--distrib", ARCHIVE],
    ])
    def test_the_option_is_accepted(self, argv):
        from urpm.cli.main import create_parser

        assert create_parser().parse_args(argv).distrib == ARCHIVE

    def test_a_tree_and_a_mirror_list_are_mutually_exclusive(self):
        """Two answers to one question, so argparse refuses both at once."""
        from urpm.cli.main import create_parser

        with pytest.raises(SystemExit):
            create_parser().parse_args([
                "init", "--distrib", ARCHIVE,
                "--mirrorlist", "https://mirror.example/list",
            ])

    def test_phase_one_of_an_image_is_handed_the_tree(
            self, monkeypatch, tmp_path):
        """The joint the bug lived in, held by a test rather than by care.

        ``_phase1_bootstrap_chroot`` builds its own namespace for
        ``cmd_init``.  Every field it forgets is a field the operator
        cannot reach, and ``distrib`` is the field that decides whether a
        release the API dropped can be bootstrapped at all.
        """
        from urpm.cli.commands import build

        seen: dict = {}

        def cmd_init(init_args, chroot_db):
            seen['distrib'] = getattr(init_args, 'distrib', None)
            return 1  # Stop phase 1 right there; the namespace is the point.

        monkeypatch.setattr(build, "cmd_init", cmd_init)

        # ``workdir`` is given so the throwaway chroot lands under the
        # test's own directory: left to itself phase 1 digs in
        # ~/.cache/urpm/mkimage, where it would outlive the run.
        args = argparse.Namespace(
            distrib=ARCHIVE, workdir=str(tmp_path), keep_chroot=False)
        rc = build._phase1_bootstrap_chroot(
            args, "9", "x86_64", "9-x86_64-minimal", None, None,
            bootstrap_packages=[],
        )

        assert rc == 1
        assert seen['distrib'] == ARCHIVE


class TestAnArchivedReleaseNeedsNoUrlFromTheOperator:
    """The API's silence is ambiguous; the archive resolves it.

    An empty answer is what a release not yet published looks like and
    what an archived one looks like too.  Asking the archive roots
    whether they serve the release settles it on evidence, and spares
    the operator from going to find a URL that urpm-ng already knows.
    """

    @pytest.fixture
    def archive_says_yes(self, monkeypatch):
        from urpm.core import archive as archive_mod

        probed: list = []

        monkeypatch.setattr(archive_mod, "archive_roots",
                            lambda: ("https://archive.example/pub/distrib",))

        def serves(url, timeout=10):
            probed.append(url)
            return True

        monkeypatch.setattr(archive_mod, "_serves", serves)
        return probed

    @pytest.fixture
    def archive_says_no(self, monkeypatch):
        from urpm.core import archive as archive_mod

        monkeypatch.setattr(archive_mod, "archive_roots",
                            lambda: ("https://archive.example/pub/distrib",))
        monkeypatch.setattr(archive_mod, "_serves",
                            lambda url, timeout=10: False)

    @pytest.fixture
    def empty_mirror_api(self, monkeypatch):
        monkeypatch.setattr("urpm.core.mirrorlist.fetch_mirrors",
                            lambda *a, **kw: [])

    def test_the_archive_becomes_the_server(self, db, empty_mirror_api,
                                            archive_says_yes, reachable):
        from urpm.cli.commands.server import autoconfig_servers

        added = autoconfig_servers(db, "9", "x86_64", count=3)

        assert len(added) == 1
        assert added[0]["host"] == "archive.example"
        assert added[0]["base_path"] == "/pub/distrib"

    def test_the_question_asked_is_the_one_discovery_asks_next(
            self, db, empty_mirror_api, archive_says_yes, reachable):
        """``media.cfg`` and not the root: a 200 here guarantees the
        discover step that follows will not 404."""
        from urpm.cli.commands.server import autoconfig_servers

        autoconfig_servers(db, "9", "x86_64", count=3)

        assert archive_says_yes == [
            "https://archive.example/pub/distrib/9/x86_64"
            "/media/media_info/media.cfg"]

    def test_a_release_not_published_yet_is_still_refused(
            self, db, empty_mirror_api, archive_says_no, capsys):
        """Nothing published and nothing archived: the operator is
        early, and inventing servers would only move the failure."""
        from urpm.cli.commands.server import autoconfig_servers

        assert autoconfig_servers(db, "12", "x86_64", count=3) == []
        assert db.list_servers() == []


class TestTheCachedImageSaysWhatItCameFrom:
    """A tag says the release and the architecture, and nothing else.

    ``urpm image make -r 9 --distrib <archive>`` came back out of the
    cache exactly as it was, media and mirrors frozen two months
    earlier, because the cache is keyed on ``9-x86_64-minimal`` and the
    tree the operator named leaves no mark there.  They read « Reusing
    cached » and got a run that could not work: the mirrors of a
    release since archived answer 404 on everything.
    """

    @pytest.mark.parametrize("namespace,expected", [
        ({"distrib": ARCHIVE, "mirrorlist": None}, f"distrib={ARCHIVE}"),
        ({"distrib": None, "mirrorlist": "https://m.example/list"},
         "mirrorlist=https://m.example/list"),
        ({"distrib": None, "mirrorlist": None}, "api"),
        # Both cannot be given at once; if they ever are, the tree is
        # the more explicit of the two and wins, as in discovery.
        ({"distrib": ARCHIVE, "mirrorlist": "https://m.example/list"},
         f"distrib={ARCHIVE}"),
    ])
    def test_what_is_recorded(self, namespace, expected):
        import argparse

        from urpm.cli.commands.build import phase1_sources

        assert phase1_sources(argparse.Namespace(**namespace)) == expected

    @pytest.fixture
    def image(self):
        """An image answering whatever the test puts in ``labels``."""
        class _Container:
            cmd = "podman"

            def __init__(self):
                self.labels = {}
                self.asked = []

            def image_field(self, tag, field):
                self.asked.append(field)
                if field == '.Created':
                    return "2026-10-19 17:55:05.319 +0000 UTC"
                return self.labels.get(tag)

        return _Container()

    def _args(self, distrib=None):
        import argparse

        return argparse.Namespace(distrib=distrib, mirrorlist=None)

    def test_the_same_tree_is_reused(self, image, capsys):
        from urpm.cli.commands.build import _phase1_cache_is_stale

        image.labels["9-x86_64-minimal"] = f"distrib={ARCHIVE}"

        assert _phase1_cache_is_stale(
            image, "9-x86_64-minimal", self._args(ARCHIVE)) is False
        assert capsys.readouterr().out == ""

    def test_another_tree_rebuilds_it(self, image, capsys):
        from urpm.cli.commands.build import _phase1_cache_is_stale

        image.labels["9-x86_64-minimal"] = "api"

        assert _phase1_cache_is_stale(
            image, "9-x86_64-minimal", self._args(ARCHIVE)) is True
        out = capsys.readouterr().out
        assert "api" in out and ARCHIVE in out

    def test_an_image_from_before_the_label_is_named_not_rebuilt(
            self, image, capsys):
        """Hours of bootstrap are not thrown away on a doubt.

        An image built by an older urpm-ng carries no label, and that
        is not a difference: it is an absence.  The operator is told,
        with the command that forces the rebuild, and decides.
        """
        from urpm.cli.commands.build import _phase1_cache_is_stale

        assert _phase1_cache_is_stale(
            image, "9-x86_64-minimal", self._args(ARCHIVE)) is False
        out = capsys.readouterr().out
        assert "podman rmi 9-x86_64-minimal" in out

    def test_nothing_is_said_when_nothing_was_asked(self, image, capsys):
        """No ``--distrib``, no label, nothing to warn about."""
        from urpm.cli.commands.build import _phase1_cache_is_stale

        assert _phase1_cache_is_stale(
            image, "9-x86_64-minimal", self._args()) is False
        assert capsys.readouterr().out == ""

    def test_a_reused_image_is_dated(self, image, capsys):
        """Its media age with it, and the date is what makes that legible."""
        from urpm.cli.commands.build import _say_how_old

        _say_how_old(image, "9-x86_64-minimal")

        assert "2026-10-19" in capsys.readouterr().out


class TestTheLabelIsReallyWritten:
    """``podman import`` is where the record is made."""

    def test_the_import_carries_the_label(self, monkeypatch, tmp_path):
        import io
        import subprocess

        from urpm.core.container import Container, ContainerRuntime

        commands: list = []

        class _Proc:
            returncode = 0
            stdout = None

            def __init__(self, argv, **kwargs):
                commands.append(argv)
                self.stdout = io.BytesIO()
                self.stderr = io.BytesIO()

            def communicate(self):
                return b"", b""

            def wait(self):
                return 0

        monkeypatch.setattr(subprocess, "Popen", _Proc)
        runtime = ContainerRuntime(name="podman", path="/usr/bin/podman",
                                   version="5.0.0")
        container = Container(runtime)

        container.import_from_dir(str(tmp_path), "9-x86_64-minimal",
                                  labels={"org.mageia.urpm.sources":
                                          f"distrib={ARCHIVE}"})

        imports = [c for c in commands if "import" in c]
        assert imports, commands
        assert "--change" in imports[0]
        assert f"LABEL org.mageia.urpm.sources=distrib={ARCHIVE}" \
            in imports[0]
