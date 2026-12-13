"""An index that was never written must not be out of reach for ever.

A media sync has two halves.  The head (synthesis, parse, import) is
what a resolution needs; the tail (``files.xml.lzma`` and the AppStream
catalogue built from it) is nine tenths of the bytes and is read only
later, by ``urpm f`` and friends.  The tail is deliberately best
effort: it swallows its own errors, and ``urpm media update`` usually
hands it to ``urpmd`` to finish in the background.

So the tail can simply not happen.  And when it does not, the next
``urpm media update`` reported « up to date » and skipped it, because
the list of media to finish was built from those whose synthesis had
moved.  That premise holds for an index that exists, not for one that
was never there.  Meanwhile ``urpm f`` kept advising the operator to
run the very command that had just skipped the medium, which is a
closed loop with the operator inside it.

What follows pins the way out: the decision of which media need the
tail lives in ``core/``, counts a missing index as a reason on its own,
and stays honest about the root it was asked about.
"""

from __future__ import annotations

import argparse
import lzma
import os

import pytest

from urpm.core.sync import FILES_XML_PATH, media_ids_needing_tail


def _media(media_id: int, name: str, relative_path: str,
           enabled: int = 1) -> dict:
    """The fields :func:`get_media_local_path` and the sweep read."""
    return {
        'id': media_id, 'name': name, 'enabled': enabled,
        'is_official': 1, 'relative_path': relative_path,
    }


class _FakeDB:
    def __init__(self, media):
        self._media = media

    def list_media(self):
        return self._media


def _write_index(base_dir, media, payload: bytes) -> None:
    from urpm.core.config import get_media_local_path

    path = get_media_local_path(media, base_dir) / FILES_XML_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)


#: What genhdlist2 publishes for a medium with no package at all.  On
#: disk it is a file like any other, and that is the point: it is not a
#: missing index and must not be fetched again.
STUB = lzma.compress(b"<media_info></media_info>")


@pytest.fixture
def three_media():
    return [
        _media(1, "Core Release", "10/x86_64/media/core/release"),
        _media(2, "Core Updates", "10/x86_64/media/core/updates"),
        _media(3, "Tainted Release", "10/x86_64/media/tainted/release",
               enabled=0),
    ]


class TestWhichMediaNeedTheTail:
    """:func:`media_ids_needing_tail`, the decision itself."""

    def test_a_resynced_medium_is_kept_in_the_order_given(
            self, three_media, tmp_path):
        for media in three_media:
            _write_index(tmp_path, media, STUB)

        assert media_ids_needing_tail(
            _FakeDB(three_media), [2, 1], base_dir=tmp_path) == [2, 1]

    def test_a_missing_index_is_a_reason_on_its_own(
            self, three_media, tmp_path):
        """The bug, in one line: nobody had re-synced this medium, and
        nobody was ever going to."""
        _write_index(tmp_path, three_media[0], STUB)

        assert media_ids_needing_tail(
            _FakeDB(three_media), [], base_dir=tmp_path) == [2]

    def test_an_empty_index_is_not_a_missing_one(
            self, three_media, tmp_path):
        """A stub is a complete answer: the tree holds no package.
        Fetching it again every time would ask a mirror to repeat
        itself for ever."""
        for media in three_media:
            _write_index(tmp_path, media, STUB)

        assert media_ids_needing_tail(
            _FakeDB(three_media), [], base_dir=tmp_path) == []

    def test_a_disabled_medium_is_left_alone(self, three_media, tmp_path):
        """Nothing reads its index, so nothing justifies the fetch."""
        _write_index(tmp_path, three_media[0], STUB)
        _write_index(tmp_path, three_media[1], STUB)

        assert 3 not in media_ids_needing_tail(
            _FakeDB(three_media), [], base_dir=tmp_path)

    def test_a_medium_is_never_listed_twice(self, three_media, tmp_path):
        """Re-synced *and* missing its index is one medium, one fetch."""
        _write_index(tmp_path, three_media[0], STUB)

        assert media_ids_needing_tail(
            _FakeDB(three_media), [2], base_dir=tmp_path) == [2]

    def test_limit_to_narrows_the_sweep_only(self, three_media, tmp_path):
        """``urpm media update <name>`` is a targeted intent.

        The medium the operator named is swept; the others are not,
        even when their index is missing too.  What the caller passes
        as already re-synced is not filtered: it is not a guess.
        """
        db = _FakeDB(three_media)

        assert media_ids_needing_tail(
            db, [], base_dir=tmp_path, limit_to={1}) == [1]
        assert media_ids_needing_tail(
            db, [2], base_dir=tmp_path, limit_to={1}) == [2, 1]

    def test_it_looks_in_the_root_it_was_given(self, three_media, tmp_path):
        """Two roots, two answers, and no sharing between them."""
        here, elsewhere = tmp_path / "here", tmp_path / "elsewhere"
        for media in three_media:
            _write_index(here, media, STUB)

        db = _FakeDB(three_media)
        assert media_ids_needing_tail(db, [], base_dir=here) == []
        assert media_ids_needing_tail(db, [], base_dir=elsewhere) == [1, 2]


class _Result:
    """Enough of a ``SyncResult`` for the dispatcher.

    Every field the reporting path reads, even the ones this file does
    not exercise: a stub that answers less than the real class turns a
    missing attribute into a test failure far from its cause, which is
    exactly how ``relocation`` showed up here.
    """

    def __init__(self, success=True, skipped=False, relocation=None):
        self.success = success
        self.skipped = skipped
        self.packages_count = 0
        self.server_host = None
        self.relocation = relocation


class TestMediaUpdateRepairsIt:
    """``_finish_media_tail``: the dispatcher that used to filter it out."""

    @pytest.fixture
    def root_base(self, tmp_path):
        """Where ``--urpm-root DIR`` keeps its media cache.

        The dispatcher derives it from the root the command was given,
        so a test writing indexes anywhere else would stage the very
        « no index on disk » state it means to rule out.
        """
        from urpm.core.config import get_base_dir

        return get_base_dir(urpm_root=str(tmp_path))

    @pytest.fixture
    def tail_calls(self, monkeypatch):
        calls = []

        def sync_media_tail(db, media_id, base_dir=None, skip_appstream=False):
            calls.append((media_id, base_dir))
            return True

        monkeypatch.setattr("urpm.core.sync.sync_media_tail",
                            sync_media_tail)
        monkeypatch.setattr(
            "urpm.core.operations.PackageOperations"
            ".notify_urpmd_media_tail",
            staticmethod(lambda ids: False))
        return calls

    def test_an_up_to_date_medium_with_no_index_is_finished(
            self, three_media, tmp_path, root_base, tail_calls):
        """What the operator was promised by ``urpm f`` now happens."""
        from urpm.cli.commands.media import _finish_media_tail

        _write_index(root_base, three_media[0], STUB)
        args = argparse.Namespace(urpm_root=str(tmp_path))

        _finish_media_tail(
            _FakeDB(three_media),
            [("Core Release", _Result(skipped=True)),
             ("Core Updates", _Result(skipped=True))],
            False, args)

        assert [media_id for media_id, _base in tail_calls] == [2]

    def test_a_foreign_root_is_never_delegated_to_the_daemon(
            self, three_media, tmp_path, root_base, monkeypatch):
        """``urpmd`` serves this system and reads this system's
        database: the ids it would be handed index another one, and the
        root that asked would wait for an index nobody is fetching."""
        from urpm.cli.commands.media import _finish_media_tail

        notified = []
        calls = []
        monkeypatch.setattr(
            "urpm.core.operations.PackageOperations"
            ".notify_urpmd_media_tail",
            staticmethod(lambda ids: (notified.append(ids), True)[1]))
        monkeypatch.setattr(
            "urpm.core.sync.sync_media_tail",
            lambda db, media_id, base_dir=None, skip_appstream=False:
                calls.append(media_id))

        _write_index(root_base, three_media[0], STUB)
        _finish_media_tail(
            _FakeDB(three_media), [], False,
            argparse.Namespace(urpm_root=str(tmp_path)))

        assert notified == []
        assert calls == [2]

    def test_naming_one_medium_repairs_that_one_and_no_other(
            self, three_media, tmp_path, root_base, tail_calls,
            monkeypatch):
        """``urpm media update <name>`` is where an operator comes to
        repair a single medium, and it returned on « up to date »
        without ever looking at the index.  It must now look, and look
        no further than the medium that was named.
        """
        from urpm.cli.commands import media as media_mod

        monkeypatch.setattr(
            "urpm.core.sync.sync_media",
            lambda *a, **kw: _Result(skipped=True))

        db = _FakeDB(three_media)
        db.get_media = lambda name: next(
            m for m in three_media if m['name'] == name)

        args = argparse.Namespace(
            name="Core Updates", urpm_root=str(tmp_path),
            force=False, no_appstream=False)
        assert media_mod._do_media_update(args, db, sync_lock=None) == 0

        assert [media_id for media_id, _base in tail_calls] == [2]

    def test_a_healthy_machine_is_left_in_peace(
            self, three_media, tmp_path, root_base, tail_calls):
        """Nothing re-synced, every index in place: not one byte."""
        from urpm.cli.commands.media import _finish_media_tail

        for media in three_media:
            _write_index(root_base, media, STUB)

        _finish_media_tail(
            _FakeDB(three_media),
            [("Core Release", _Result(skipped=True))],
            False, argparse.Namespace(urpm_root=str(tmp_path)))

        assert tail_calls == []


@pytest.mark.skipif(os.geteuid() == 0,
                    reason="the privilege check returns at once for root")
class TestRootlessMediaManagement:
    """A tree the operator owns needs no privilege to be managed."""

    def test_root_is_demanded_by_default(self):
        from urpm.cli.commands.media import _require_media_management

        with pytest.raises(SystemExit) as exit_info:
            _require_media_management(argparse.Namespace())
        assert exit_info.value.code == 77

    def test_rootless_is_taken_at_its_word(self):
        """``media add`` and ``media update`` already read the flag;
        enable, disable and remove refused in the same situation, so
        adding a medium to a query root worked and re-enabling it did
        not."""
        from urpm.cli.commands.media import _require_media_management

        _require_media_management(argparse.Namespace(allow_no_root=True))
