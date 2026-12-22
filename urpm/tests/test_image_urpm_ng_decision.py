"""Where ``urpm image`` goes looking for urpm-ng-core, and why.

``urpm image update mga9-32`` stopped on "no urpm-ng to install: no
local build matches this target, and no configured media covers it",
while the image's MageiaBiz Urpm-NG medium carried
``urpm-ng-core-0.9.14-35.mga9`` and had been synchronised three lines
above.

Two defects added up, and no test covered the decision tree itself.

The probe that says whether a medium of the target provides the package
asked ``urpm q --qf '%{V}-%{R}' urpm-ng-core``.  ``q`` is the alias of
``search``, which has no ``--qf``: the command exited 2 on every image
ever built, and the answer was always "no medium provides it".

And the tree only consulted the target's medium in the "there is a
local build" branch.  With no local build it jumped straight to the
host's medium, whose detection looked at the medium's first server
only and gave up if that one had no host name, which is the case of a
local ``file://`` mirror.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from urpm.core import image_urpm_ng as mod
from urpm.core.image_urpm_ng import (
    SOURCE_LOCAL, SOURCE_MEDIA, _decide_source, _detect_host_source,
)

RPM = Path("/tmp/urpm-ng-core-0.9.14-41.mga10.noarch.rpm")


def _decide(**over):
    """The engine with every signal at its quietest, then overridden."""
    arguments = dict(
        requested="auto",
        local_rpm=None,
        target_has_media=False,
        target_media_version=None,
        installed_version=None,
        host_media=None,
        non_interactive=True,
        log=lambda *_a: None,
    )
    arguments.update(over)
    return _decide_source(**arguments)


@pytest.fixture
def a_local_build(monkeypatch):
    monkeypatch.setattr(mod, "_rpm_file_version", lambda _p: "0.9.14-41")
    return RPM


# ──────────────────────────────────────────────────────────────────────
#  The decision tree
# ──────────────────────────────────────────────────────────────────────

class TestTheRuleTree:

    def test_a_standalone_target_takes_the_local_build(self, a_local_build):
        """Rule 1: nothing provides the package over there, the build goes in."""
        assert _decide(local_rpm=a_local_build) == SOURCE_LOCAL

    def test_a_target_with_media_keeps_them_without_a_tty(self,
                                                          a_local_build):
        """Rule 2, non-interactive: the target's medium wins."""
        assert _decide(local_rpm=a_local_build,
                       target_has_media=True) == "keep_media"

    def test_the_operator_may_prefer_the_local_build(self, a_local_build,
                                                     monkeypatch):
        monkeypatch.setattr(mod, "_confirm_local_over_media",
                            lambda *_a: True)

        assert _decide(local_rpm=a_local_build, target_has_media=True,
                       non_interactive=False) == SOURCE_LOCAL

    def test_the_operator_may_keep_the_media(self, a_local_build,
                                             monkeypatch):
        monkeypatch.setattr(mod, "_confirm_local_over_media",
                            lambda *_a: False)

        assert _decide(local_rpm=a_local_build, target_has_media=True,
                       non_interactive=False) == "keep_media"

    def test_an_older_local_build_is_not_even_proposed(self, a_local_build,
                                                       monkeypatch):
        """A known, newer version on the medium side settles it."""
        asked = []
        monkeypatch.setattr(mod, "_confirm_local_over_media",
                            lambda *_a: asked.append(True) or True)

        assert _decide(local_rpm=a_local_build, target_has_media=True,
                       target_media_version="0.9.14-42",
                       non_interactive=False) == "keep_media"
        assert asked == []

    def test_no_local_build_and_the_target_has_media(self):
        """Rule 3, the default: the image can serve itself.

        That is the reported case.  The upgrade that follows installs
        the package from the image's medium, and there is nothing
        specific to do here.
        """
        assert _decide(target_has_media=True) == "keep_media"

    def test_no_local_build_and_no_media_anywhere_is_said_plainly(self):
        with pytest.raises(mod._NoLocalMatchError):
            _decide()

    def test_the_host_media_is_the_last_resort(self, monkeypatch):
        """Rule 4: nothing local, nothing in the target, but the host serves."""
        monkeypatch.setattr(mod, "_target_media_reachable",
                            lambda *_a: True)

        assert _decide(host_media={"name": "MageiaBiz Urpm-NG"}) \
            == SOURCE_MEDIA

    def test_a_host_media_that_does_not_cover_the_target_is_refused(
            self, monkeypatch):
        """A repository may publish 10/x86_64 and nothing for 9/aarch64."""
        monkeypatch.setattr(mod, "_target_media_reachable",
                            lambda *_a: False)

        with pytest.raises(mod._NoLocalMatchError):
            _decide(host_media={"name": "MageiaBiz Urpm-NG"})


class TestTheForcedArms:
    """``--urpm-ng-source`` short-circuits the tree."""

    def test_local_forced_without_a_local_build_is_refused(self):
        with pytest.raises(mod._NoLocalMatchError):
            _decide(requested=SOURCE_LOCAL)

    def test_media_forced_wins_over_the_target_own_media(self):
        """The operator asked for the host's, they get it."""
        assert _decide(requested=SOURCE_MEDIA, target_has_media=True,
                       host_media={"name": "x"}) == SOURCE_MEDIA


# ──────────────────────────────────────────────────────────────────────
#  The probe put to the container
# ──────────────────────────────────────────────────────────────────────

class _Exec:
    def __init__(self, returncode=0, stdout=""):
        self.returncode = returncode
        self.stdout = stdout


class _FakeContainer:
    def __init__(self, returncode=0):
        self.commands = []
        self._returncode = returncode

    def exec(self, cid, argv):
        self.commands.append(argv)
        return _Exec(self._returncode)


class TestTheContainerProbe:

    def test_it_asks_which_media_provides_the_package(self):
        container = _FakeContainer()

        mod._container_media_provides_urpm_ng(container, "cid")

        assert container.commands == [
            ["urpm", "whatprovides", "urpm-ng-core"]]

    def test_the_answer_is_the_exit_status(self):
        assert mod._container_media_provides_urpm_ng(
            _FakeContainer(returncode=0), "cid") is True
        assert mod._container_media_provides_urpm_ng(
            _FakeContainer(returncode=1), "cid") is False

    def test_the_command_is_one_urpm_really_accepts(self):
        """The original defect, pinned where it was born.

        ``urpm q --qf ...`` had always exited 2 because ``search`` has
        no ``--qf``.  A command built for a container must go through
        the real argument parser.
        """
        import contextlib
        import io

        from urpm.cli.main import create_parser

        container = _FakeContainer()
        mod._container_media_provides_urpm_ng(container, "cid")
        argv = container.commands[0][1:]  # without "urpm"

        buffer = io.StringIO()
        with contextlib.redirect_stderr(buffer), \
                contextlib.redirect_stdout(buffer):
            create_parser().parse_args(argv)


# ──────────────────────────────────────────────────────────────────────
#  The host's medium, and the server behind it
# ──────────────────────────────────────────────────────────────────────

class _FakeDB:
    """The media carrying urpm-ng-core, and their servers."""

    def __init__(self, carrying, servers):
        self._carrying = carrying
        self._servers = servers

    def media_ids_carrying(self, name):
        return list(self._carrying)

    def get_media_by_id(self, media_id):
        return {'id': media_id, 'name': f'media {media_id}',
                'relative_path': '10/x86_64/media/urpm/release'}

    def get_servers_for_media(self, media_id, enabled_only=True):
        return list(self._servers.get(media_id, []))


def _file_server():
    return {'id': 1, 'name': 'local-mirror', 'protocol': 'file',
            'host': '', 'base_path': '/home/packager/mgabiz'}


def _mirror():
    return {'id': 2, 'name': 'mageia', 'protocol': 'https',
            'host': 'www.mageia.biz', 'base_path': '/repo/Mageia/mgabiz'}


class TestDetectHostSource:

    def test_a_media_served_only_from_a_local_tree_is_passed_over(self):
        """The exact defect from the report.

        The host's newest ``urpm-ng-core`` sat in a medium whose only
        server is a local directory, with no host name: the detection
        took that server, saw an empty host and answered "no medium for
        this target", while another medium with a mirror carried the
        package.
        """
        db = _FakeDB(carrying=[49, 46],
                     servers={49: [_file_server()], 46: [_mirror()]})

        found = _detect_host_source(db, '9', 'x86_64')

        assert found is not None
        assert found['discover_url'] == (
            "https://www.mageia.biz/repo/Mageia/mgabiz/9/x86_64/media/")

    def test_the_local_tree_is_not_preferred_inside_one_media_either(self):
        db = _FakeDB(carrying=[46],
                     servers={46: [_file_server(), _mirror()]})

        found = _detect_host_source(db, '9', 'x86_64')

        assert found is not None
        assert 'www.mageia.biz' in found['discover_url']

    def test_nothing_reachable_is_nothing(self):
        db = _FakeDB(carrying=[49], servers={49: [_file_server()]})

        assert _detect_host_source(db, '9', 'x86_64') is None

    def test_no_media_carries_it_at_all(self):
        assert _detect_host_source(_FakeDB([], {}), '9', 'x86_64') is None


class TestTheHostRepositoryComesFirst:
    """And not the target's media, which cost two rounds.

    Putting the target's media first looked right for an image being
    updated: they were chosen for it, and one of them has just been
    synchronised.  It is wrong, and silently so.  Mageia's official
    media carry urpm-ng too, in an older version, so "a medium provides
    it" is true for almost every image: the answer became "keep the
    media", the upgrade that followed found nothing newer, and ``urpm
    image update`` announced a refreshed image that had not moved.
    Measured on mga9: the official media offer ``0.9.14-1`` while the
    operator's repository publishes ``0.9.14-35``.
    """

    def test_the_repository_wins_over_the_media_of_the_target(self,
                                                              monkeypatch):
        """The case that announced an update without making one."""
        monkeypatch.setattr(mod, "_target_media_reachable", lambda *_a: True)

        assert _decide(target_has_media=True,
                       host_media={"name": "MageiaBiz Urpm-NG"}) \
            == SOURCE_MEDIA

    def test_the_media_of_the_target_answer_when_no_repository_covers_it(
            self, monkeypatch):
        """A repository may publish 10/x86_64 and nothing for this release.

        Then the target's media are all there is, and that beats not
        touching the image at all.
        """
        monkeypatch.setattr(mod, "_target_media_reachable", lambda *_a: False)

        assert _decide(target_has_media=True,
                       host_media={"name": "unreachable"}) == "keep_media"

    def test_the_media_of_the_target_answer_when_there_is_no_repository(self):
        assert _decide(target_has_media=True) == "keep_media"

    def test_nothing_anywhere_is_still_said_plainly(self):
        with pytest.raises(mod._NoLocalMatchError):
            _decide(target_has_media=False)

    def test_the_two_entry_points_walk_the_same_order(self):
        """Pinned on the code: no ordering parameter left to pass.

        Two orders meant two behaviours that no visible output told
        apart, only the version of urpm-ng that ended up in the image.
        """
        import inspect as _inspect

        parameters = _inspect.signature(mod._decide_source).parameters

        assert "fresh_target" not in parameters


class TestWhatTheContainerSaysItIs:
    """A container names its release, and the identity is what counts.

    A cauldron's ``/etc/os-release`` announces the version it is in the
    process of *becoming*, ``VERSION_ID=11``, while ``/etc/version``
    says ``11 0.0.5 cauldron`` and every mirror serves the tree under
    ``cauldron/``.  The probe read the first file: the operator's
    repository was therefore looked for under ``/11/x86_64/``, a 404,
    while it had `urpm-ng-core-0.9.14-40.mga11` under
    ``/cauldron/x86_64/``.  The image was never refreshed and the
    command said it had been.
    """

    class _Container:
        def __init__(self, files):
            self.files = files
            self.asked = []

        def exec(self, cid, argv):
            self.asked.append(argv)
            name = argv[-1].rsplit('/', 1)[-1]
            text = self.files.get(name)
            if text is None:
                return _Exec(returncode=1, stdout="")
            return _Exec(returncode=0, stdout=text)

    def test_a_cauldron_is_named_cauldron(self):
        """Le cas du rapport : les deux fichiers se contredisent."""
        container = self._Container({
            "version": "11 0.0.5 cauldron\n",
            "os-release": 'ID=mageia\nVERSION_ID=11\n',
        })

        assert mod._container_identity(container, "cid") == "cauldron"

    def test_a_release_is_named_by_its_number(self):
        container = self._Container({
            "version": "10 4 official\n",
            "os-release": 'ID=mageia\nVERSION_ID=10\n',
        })

        assert mod._container_identity(container, "cid") == "10"

    def test_a_half_bootstrapped_chroot_still_answers(self):
        """``cmd_init`` seeds os-release before mageia-release-common lands."""
        container = self._Container({'os-release': 'VERSION_ID=9\n'})

        assert mod._container_identity(container, "cid") == "9"

    def test_an_image_that_says_nothing_answers_nothing(self):
        assert mod._container_identity(self._Container({}), "cid") is None

    def test_the_authority_is_the_one_that_decides(self):
        """The three files are handed to it, the order is its own.

        This probe was the sixth site answering that question on its
        own, and the third to get a cauldron wrong.
        """
        container = self._Container({"version": "11 0.0.5 cauldron\n"})

        mod._container_identity(container, "cid")

        read = [argv[-1] for argv in container.asked]
        assert read == ["/etc/version", "/etc/os-release",
                        "/etc/mageia-release"]
