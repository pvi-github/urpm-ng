"""A mirror that stalls must not hold the whole chain hostage.

On a mga9, an archived release, the live mirrors have pruned the tree.
Those answering 404 say so; those that accept the connection and send
nothing say nothing at all, for thirty seconds.

Four defects combined into the symptom seen: sluggish downloads, a log
full of failures, and no mention of the move to the archive.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from urpm.core.download import (
    DownloadError,
    DownloadErrorKind,
    Downloader,
    _votes_on_the_tree,
)


def _err(kind, message="boom", http_code=None):
    return DownloadError(kind=kind, message=message, http_code=http_code)


def _calls_in_download(name: str) -> int:
    """How many times ``download.py`` calls *name*.

    Setting a server aside or writing a reputation produces neither
    output nor failure when it is missing: only the source says whether
    the call is there.
    """
    import ast
    import pathlib

    tree = ast.parse(pathlib.Path(
        "urpm/core/download.py").read_text(encoding="utf-8"))
    return sum(
        1 for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == name
    )


class TestTheVoteOnWhereTheTreeIs:
    """``all_refused`` decides whether we go looking for the archive."""

    def test_a_refusal_votes_yes(self):
        assert _votes_on_the_tree(
            _err(DownloadErrorKind.HARD_HTTP, "HTTP 404", 404)) is True

    def test_a_timeout_abstains(self):
        """The defect: it voted "no", and one was enough."""
        assert _votes_on_the_tree(
            _err(DownloadErrorKind.TRANSIENT_NETWORK, "timeout")) is None

    def test_a_certificate_abstains_too(self):
        """It speaks of the host, not of what the host carries."""
        assert _votes_on_the_tree(
            _err(DownloadErrorKind.PERMANENT_HOST, "cert")) is None

    def test_a_full_disk_says_nothing_about_the_mirrors(self):
        assert _votes_on_the_tree(
            _err(DownloadErrorKind.LOCAL_IO, "no space")) is None

    def test_without_an_error_there_is_no_vote(self):
        assert _votes_on_the_tree(None) is None

    def test_a_field_of_timeouts_is_no_unanimous_refusal(self):
        """What the loop computes, rebuilt over three servers.

        One 404 and two silences: before, that read as "not all
        refused" and the archive was never looked at.
        """
        votes = [v for v in (
            _votes_on_the_tree(_err(DownloadErrorKind.HARD_HTTP, "404", 404)),
            _votes_on_the_tree(_err(DownloadErrorKind.TRANSIENT_NETWORK)),
            _votes_on_the_tree(_err(DownloadErrorKind.TRANSIENT_NETWORK)),
        ) if v is not None]

        assert bool(votes) and all(votes)


class _DB:
    """A minimal database that notes what is written to it."""

    def __init__(self):
        self.stats = []
        self.failures = []

    def update_server_stats(self, server_id, **kw):
        self.stats.append((server_id, kw))

    def record_server_failure(self, server_id, category, detail=None):
        self.failures.append((server_id, category, detail))


@pytest.fixture
def downloader():
    """A downloader whose server sorting is all we care about."""
    import threading

    instance = Downloader.__new__(Downloader)
    instance.db = _DB()
    instance._server_slots_lock = threading.Lock()
    instance._unusable_servers = set()
    instance.relocations = []
    return instance


class TestTheStalledMirrorLeavesTheField:

    @staticmethod
    def _servers():
        return [{'id': 1, 'name': 'fr2', 'host': 'fr2.rpmfind.net'},
                {'id': 2, 'name': 'other', 'host': 'other.example'}]

    def test_it_is_set_aside_for_the_rest_of_the_run(self, downloader):
        downloader._stop_using(self._servers()[0], "no answer")

        assert downloader._unusable_servers == {1}
        assert [s['id'] for s in downloader._usable(self._servers())] == [2]

    def test_setting_aside_never_empties_the_field(self, downloader):
        """Or the medium reports "no server configured"."""
        for server in self._servers():
            downloader._stop_using(server, "no answer")

        assert len(downloader._usable(self._servers())) == 2

    def test_it_is_said_once_not_once_per_file(self, downloader, caplog):
        import logging

        with caplog.at_level(logging.WARNING, logger="urpm.core.download"):
            for _ in range(3):
                downloader._stop_using(self._servers()[0], "no answer")

        said = [r for r in caplog.records
                if "rest of this run" in r.getMessage()]
        assert len(said) == 1

    def test_a_server_without_an_identity_is_ignored(self, downloader):
        downloader._stop_using({'name': 'unknown'}, "no answer")

        assert downloader._unusable_servers == set()

    def test_the_loop_sets_it_aside_when_the_tries_run_out(self):
        """The wiring, read in the source.

        The method already existed for certificates; what was missing
        was the call from the "no tries left" branch.
        """
        assert _calls_in_download("_stop_using") >= 2


class TestTheReputationFinallyRecordsTheNetwork:
    """The category existed, weighed 5, and had no caller at all."""

    def test_the_network_category_has_a_weight(self):
        from urpm.core.db.server import REPUTATION_WEIGHTS

        assert REPUTATION_WEIGHTS["network"] > 0

    def test_the_download_loop_writes_it(self):
        """Read in the source: the only way to see a caller.

        Running the loop would need a fake libcurl; what was missing was
        not the behaviour but the call itself.
        """
        import ast
        import pathlib

        assert _calls_in_download("record_server_failure") >= 1
        tree = ast.parse(pathlib.Path(
            "urpm/core/download.py").read_text(encoding="utf-8"))
        categories = {
            kw.value.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "record_server_failure"
            for kw in node.keywords
            if kw.arg == "category" and isinstance(kw.value, ast.Constant)
        }
        assert "network" in categories


class TestTheMoveToTheArchiveIsAnnounced:

    def test_the_downloader_keeps_what_it_moved(self, downloader,
                                                monkeypatch):
        """``_retry_what_moved_away`` threw relocate_media's answer away."""
        from urpm.core.archive import RELOCATION_ARCHIVED, Relocation

        moved = Relocation(kind=RELOCATION_ARCHIVED, release="9",
                           servers=["ftp.acc.umu.se"])
        monkeypatch.setattr("urpm.core.archive.relocate_media",
                            lambda db, media: moved)
        downloader.db.get_media_by_id = lambda mid: {'id': mid}
        downloader.db.get_servers_for_media = lambda mid, enabled_only=True: []
        item = SimpleNamespace(media_id=7, filename="foo.rpm", servers=[],
                               exclude_server_ids=[], name="foo")
        lost = SimpleNamespace(success=False, all_refused=True, item=item)
        coordinator = SimpleNamespace(
            download_all=lambda items, peers, progress_callback=None: ([], {}))

        downloader._retry_what_moved_away([lost], coordinator, {}, None)

        assert downloader.relocations == [moved]

    def test_the_sentence_names_the_release_and_the_new_host(self):
        from urpm.cli.helpers.relocation import relocation_lines
        from urpm.core.archive import RELOCATION_ARCHIVED, Relocation

        lines = relocation_lines(Relocation(
            kind=RELOCATION_ARCHIVED, release="9",
            servers=["ftp.acc.umu.se"]))

        assert len(lines) == 1
        assert "9" in lines[0] and "umu.se" in lines[0]

    def test_without_a_move_there_is_nothing_to_say(self):
        from urpm.cli.helpers.relocation import relocation_lines

        assert relocation_lines(None) == []

    def test_both_paths_share_the_wording(self):
        """`media update` and the download must say the same thing."""
        from urpm.cli.commands import media
        from urpm.cli.helpers import relocation

        assert media._relocation_lines is relocation.relocation_lines
