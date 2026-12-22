"""A custom medium with no version in its URL lands in the right bucket.

``urpm build --image mga11-64 spec1 spec2`` stopped on ::

    Error: Ambiguous media configuration: both 11 and cauldron media
    are enabled. Use 'urpm config version-mode <system|cauldron>' to
    choose.

A build chain creates a local medium to drop its packages into, and
that medium was tagged with the machine's release *number*.  In a
cauldron image the official media are tagged ``cauldron`` and the
machine announces ``11``: the local medium therefore arrived alone on
its own side, the configuration became ambiguous, and nothing resolved
any more.  Both specs failed on installing their BuildRequires, with
nothing naming the medium at fault.

The number was wrong for a second reason: on a foreign root, this
machine's release says nothing about the tree being configured.

So the media already there answer first: they are what the resolution
will compare this row against, and a release they agree on is the
bucket it goes into.  They are also the only ones able to answer in a
chroot that has no release file yet, which is every chroot until
``mageia-release-common`` is installed in it.
"""

from __future__ import annotations

import pytest

from urpm.cli.commands.media import _release_of_this_database


class _DB:
    """Just what the function reads."""

    def __init__(self, media=(), urpm_root=None):
        self._media = list(media)
        self.urpm_root = urpm_root

    def list_media(self):
        return list(self._media)


def _medium(version, enabled=1, name="m"):
    return {'name': name, 'mageia_version': version, 'enabled': enabled}


class TestTheMediaAlreadyThereAnswerFirst:

    def test_a_cauldron_database_tags_cauldron(self):
        """The reported case, in one test."""
        db = _DB([_medium('cauldron', name='Core Release'),
                  _medium('cauldron', name='Core Updates')])

        assert _release_of_this_database(db) == 'cauldron'

    def test_a_numeric_database_tags_that_number(self):
        db = _DB([_medium('9'), _medium('9')])

        assert _release_of_this_database(db) == '9'

    def test_a_disabled_medium_does_not_vote(self):
        """Only enabled media count, as for the resolution.

        A cauldron image carries fifty-eight disabled media and two
        enabled ones; the two are what decide.
        """
        db = _DB([_medium('cauldron', enabled=1),
                  _medium('10', enabled=0),
                  _medium('9', enabled=0)])

        assert _release_of_this_database(db) == 'cauldron'

    def test_a_placeholder_does_not_vote(self):
        """``unknown`` is what the migration writes for an unreadable medium."""
        db = _DB([_medium('cauldron'), _medium('unknown')])

        assert _release_of_this_database(db) == 'cauldron'

    @pytest.mark.parametrize("media", [
        (),                                  # a brand new database
        (_medium('9'), _medium('cauldron')),  # two buckets, no agreement
    ])
    def test_without_an_agreement_the_system_answers(self, media, monkeypatch):
        """And its identity, never its number."""
        from urpm.cli.commands import media as media_mod

        monkeypatch.setattr("urpm.core.config.get_system_identity",
                            lambda root=None: 'cauldron')

        assert _release_of_this_database(_DB(media)) == 'cauldron'

    def test_the_root_is_asked_before_this_machine(self, monkeypatch):
        """A foreign root is not tagged with the release from here."""
        asked = []

        def identity(root=None):
            asked.append(root)
            return 'cauldron' if root == '/mnt/chroot' else '10'

        monkeypatch.setattr("urpm.core.config.get_system_identity", identity)

        assert _release_of_this_database(_DB(urpm_root='/mnt/chroot')) \
            == 'cauldron'
        assert asked[0] == '/mnt/chroot'

    def test_a_chroot_that_cannot_say_falls_back_here(self, monkeypatch):
        """A chroot with no release file, which every fresh chroot is."""
        monkeypatch.setattr(
            "urpm.core.config.get_system_identity",
            lambda root=None: None if root else '10')

        assert _release_of_this_database(_DB(urpm_root='/mnt/fresh')) == '10'

    def test_nothing_anywhere_is_an_empty_string(self, monkeypatch):
        """And not ``None``, which the name generator would take badly."""
        monkeypatch.setattr("urpm.core.config.get_system_identity",
                            lambda root=None: None)

        assert _release_of_this_database(_DB()) == ''
