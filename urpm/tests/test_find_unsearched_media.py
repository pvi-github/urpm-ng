"""``urpm f`` never downloads: it reads the ``files.xml.lzma`` files
that a previous ``urpm media update`` left on disk.  A medium whose
index is absent, unreadable or empty is therefore skipped, and the
command still prints ``No package contains 'X'``.

That sentence is a lie of omission.  The operator concludes the file
belongs to no package on Mageia, when the truth is that a quarter of
the media were never opened.  Worse in the partial case: matches on
screen make the search look complete, so the gap goes unnoticed
precisely where it is most misleading.

Hence a report naming every skipped medium and why, printed whatever
the outcome and governed by no flag.

An *empty* index is the exception, and the one this file had wrong at
first.  A medium whose tree holds no package publishes a well-formed
index with nothing in it, which is what an updates tree looks like on
cauldron or before a release opens.  It was opened and read: nothing
was missed, and no update can change it.  So it is told apart from a
gap, kept out of the « could not be searched » count, and never
followed by the advice to run ``urpm media update``.
"""

from __future__ import annotations

import lzma
from unittest.mock import patch

import pytest

from urpm.cli.commands import query as query_mod
from urpm.core.files_xml import FILES_XML_STUB_SIZE


def _capture(capsys):
    """Return stdout with ANSI attributes already stripped."""
    import re
    out = capsys.readouterr().out
    return re.sub(r'\x1b\[[0-9;]*m', '', out)


def _stub_the_index(path) -> None:
    """Replace an index with the empty one genhdlist2 writes.

    A medium with no package still gets a well-formed ``files.xml.lzma``,
    some 120 bytes of it, and that is the state this file is about.
    """
    path.write_bytes(lzma.compress(b"<media_info></media_info>"))
    assert path.stat().st_size <= FILES_XML_STUB_SIZE


def _reason_for(out: str, media_name: str) -> str:
    """Pull one medium's reason out of the report.

    Compared against another medium's reason rather than against a
    literal, so the tests check that the three situations are told
    apart without freezing the wording that says so.
    """
    line = next(ln for ln in out.splitlines() if media_name in ln)
    return line.split(media_name, 1)[1].strip()


class TestTheReportItself:
    """``_report_media_gaps`` in isolation."""

    def test_a_fully_searched_run_says_nothing(self, capsys):
        query_mod._report_media_gaps([], [], 15, found_something=False)
        assert _capture(capsys) == ""

    def test_every_skipped_medium_is_named_with_its_reason(self, capsys):
        query_mod._report_media_gaps(
            [("Core Release Debug", "index unreadable"),
             ("Tainted Release", "index not downloaded")], [], 15,
            found_something=False)
        out = _capture(capsys)
        assert "Core Release Debug" in out
        assert "index unreadable" in out
        assert "Tainted Release" in out
        assert "index not downloaded" in out

    def test_the_list_is_never_truncated(self, capsys):
        """No ``... and N more``: a partial list would reintroduce the
        very doubt the report exists to remove."""
        many = [(f"Medium {i}", "index not downloaded") for i in range(40)]
        query_mod._report_media_gaps(many, [], 60, found_something=False)
        out = _capture(capsys)
        for i in range(40):
            assert f"Medium {i}" in out
        assert "more)" not in out

    def test_a_total_wipeout_collapses_to_one_line(self, capsys):
        """Listing all fifteen media one by one would bury the point:
        nothing at all was searched."""
        all_gone = [(f"Medium {i}", "index not downloaded") for i in range(15)]
        query_mod._report_media_gaps(all_gone, [], 15, found_something=False)
        out = _capture(capsys)
        assert "Medium 0" not in out
        assert len([ln for ln in out.splitlines() if ln.strip()]) == 2

    def test_no_enabled_media_at_all_is_stated(self, capsys):
        query_mod._report_media_gaps([], [], 0, found_something=False)
        assert _capture(capsys).strip() != ""

    def test_an_empty_medium_is_not_counted_among_the_gaps(self, capsys):
        """One unreadable medium and one empty one make one gap.

        The count is what the operator reads first, and inflating it
        with a medium that answered correctly is how a report stops
        being believed.  The header is the line after the blank one.
        """
        query_mod._report_media_gaps(
            [("Core Debug", "index unreadable")], ["Core Updates"], 3,
            found_something=False)
        out = _capture(capsys)

        header = out.splitlines()[1]
        assert "1" in header and "3" in header
        assert "2" not in header
        assert "Core Updates" in out

    def test_it_never_prefixes_the_fix_with_a_privilege_tool(self, capsys):
        """Mageia does not guarantee sudo, and this message is
        informative: naming the bare command leaves the choice of
        ``su -`` to the machine and the operator."""
        query_mod._report_media_gaps(
            [("Tainted Release", "index not downloaded")], [], 15,
            found_something=False)
        out = _capture(capsys)
        assert "urpm media update" in out
        assert "sudo" not in out
        assert "pkexec" not in out


class _FakeDB:
    def __init__(self, media):
        self._media = media

    def list_media(self):
        return self._media


@pytest.fixture
def three_media(tmp_path, monkeypatch):
    """Core searchable, Debug unreadable, Tainted never downloaded."""
    media = [
        {"id": 1, "name": "Core Release", "enabled": 1},
        {"id": 2, "name": "Core Debug", "enabled": 1},
        {"id": 3, "name": "Tainted Release", "enabled": 1},
        {"id": 4, "name": "Core Updates", "enabled": 0},
    ]

    def local_path(m, base_dir=None):
        return tmp_path / str(m["id"])

    from urpm.core.sync import FILES_XML_PATH
    for m in media:
        (tmp_path / str(m["id"]) / FILES_XML_PATH).parent.mkdir(parents=True)

    # A one-package index compresses below the stub threshold, so pad
    # it out: a real medium carries thousands of entries, and the point
    # here is to exercise the searchable case, not the stub one.
    entries = b''.join(
        b'<files fn="filler%d-1.0-1.mga10.x86_64">\n/usr/lib64/filler%d.so\n'
        b'/usr/share/doc/filler%d/README\n</files>' % (i, i, i)
        for i in range(200)
    )
    payload = lzma.compress(
        b'<media_info><files fn="foo-1.0-1.mga10.x86_64">\n'
        b'/usr/bin/foo\n</files>' + entries + b'</media_info>')
    assert len(payload) > FILES_XML_STUB_SIZE

    (tmp_path / "1" / FILES_XML_PATH).write_bytes(payload)
    unreadable = tmp_path / "2" / FILES_XML_PATH
    unreadable.write_bytes(payload)
    unreadable.chmod(0o000)

    monkeypatch.setattr("urpm.core.config.get_base_dir", lambda **kw: tmp_path)
    monkeypatch.setattr("urpm.core.config.get_media_local_path", local_path)
    return _FakeDB(media)


@pytest.fixture
def args():
    class _Args:
        pattern = "/usr/bin/nowhere"
        available = True
        installed = False
        show_all = False
        all_versions = False
        limit = 0
    return _Args()


@pytest.mark.skipif(
    __import__("os").geteuid() == 0,
    reason="root reads a 0000 file, so unreadability cannot be staged")
class TestWhatCmdFindReports:

    def test_an_empty_result_names_the_gaps(self, three_media, args, capsys):
        assert query_mod.cmd_find(args, three_media) == 1
        out = _capture(capsys)
        assert "Core Debug" in out
        assert "Tainted Release" in out

    def test_a_disabled_medium_is_not_a_gap(self, three_media, args, capsys):
        """It was not searched because the operator turned it off.
        Reporting it would train them to ignore the block."""
        query_mod.cmd_find(args, three_media)
        assert "Core Updates" not in _capture(capsys)

    def test_a_searchable_medium_is_not_a_gap(self, three_media, args, capsys):
        """Its index was opened and scanned; the pattern simply is not
        in it.  Listing it would make the report meaningless."""
        query_mod.cmd_find(args, three_media)
        assert "Core Release" not in _capture(capsys)

    def test_the_gaps_are_reported_alongside_results(
            self, three_media, args, capsys):
        """The whole point: a hit on screen must not imply the search
        was complete."""
        args.pattern = "/usr/bin/foo"
        assert query_mod.cmd_find(args, three_media) == 0
        out = _capture(capsys)
        assert "foo-1.0-1.mga10.x86_64" in out
        assert "Core Debug" in out
        assert "Tainted Release" in out

    def test_the_unreadable_one_is_told_apart_from_the_absent_one(
            self, three_media, args, capsys):
        """Same empty result, opposite fixes: one needs a download, the
        other needs the file modes repaired."""
        query_mod.cmd_find(args, three_media)
        out = _capture(capsys)
        assert _reason_for(out, "Core Debug") != \
            _reason_for(out, "Tainted Release")

    def test_a_stub_is_told_apart_from_an_absent_index(
            self, three_media, args, capsys, tmp_path):
        """genhdlist2 ships a well-formed but empty index for a medium
        that carries no package.  Calling that "not downloaded" would
        send the operator chasing a sync that already succeeded."""
        from urpm.core.sync import FILES_XML_PATH

        query_mod.cmd_find(args, three_media)
        absent = _reason_for(_capture(capsys), "Tainted Release")

        _stub_the_index(tmp_path / "3" / FILES_XML_PATH)

        query_mod.cmd_find(args, three_media)
        assert _reason_for(_capture(capsys), "Tainted Release") != absent

    def test_an_empty_medium_alone_gets_no_update_advice(
            self, three_media, args, capsys, tmp_path):
        """Nothing to fetch, so nothing to advise.

        This is the dead end the report used to walk the operator into:
        ``urpm media update`` answers « up to date » and the next
        search says exactly the same thing again.
        """
        from urpm.core.sync import FILES_XML_PATH

        # Leave only the searchable medium and an empty one.
        _stub_the_index(tmp_path / "3" / FILES_XML_PATH)
        (tmp_path / "2" / FILES_XML_PATH).chmod(0o644)
        _stub_the_index(tmp_path / "2" / FILES_XML_PATH)

        query_mod.cmd_find(args, three_media)
        out = _capture(capsys)
        assert "urpm media update" not in out
        assert "Tainted Release" in out

    def test_an_empty_medium_stays_quiet_when_something_was_found(
            self, three_media, args, capsys, tmp_path):
        """It explains an absence; there is no absence to explain."""
        from urpm.core.sync import FILES_XML_PATH

        _stub_the_index(tmp_path / "3" / FILES_XML_PATH)
        args.pattern = "/usr/bin/foo"

        assert query_mod.cmd_find(args, three_media) == 0
        assert "Tainted Release" not in _capture(capsys)

    def test_the_search_reads_the_root_it_was_given(
            self, three_media, args, capsys, tmp_path, monkeypatch):
        """``--urpm-root`` is the whole point of a query-only root.

        The scan asked the config for the base directory without
        passing the root, so it looked in this system's cache, where a
        medium of another root has no directory at all: every medium
        came back as never downloaded, index or no index.
        """
        seen = {}

        def get_base_dir(dev_mode=None, urpm_root=None):
            seen['urpm_root'] = urpm_root
            return tmp_path

        monkeypatch.setattr("urpm.core.config.get_base_dir", get_base_dir)
        args.urpm_root = "/tmp/elsewhere"

        query_mod.cmd_find(args, three_media)
        assert seen['urpm_root'] == "/tmp/elsewhere"


class TestPublishesFileIndex:
    """What a medium's own ``MD5SUM`` says it offers.

    The question is read off the listing already in the medium's cache,
    downloaded with the synthesis.  It is the only statement we have
    about what the medium *publishes*, as opposed to what we happen to
    hold.
    """

    def _md5sum(self, tmp_path, content):
        from urpm.core.sync import MD5SUM_PATH
        path = tmp_path / MD5SUM_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return tmp_path

    def test_a_listing_naming_the_index_answers_yes(self, tmp_path):
        from urpm.core.sync import publishes_file_index
        root = self._md5sum(tmp_path, (
            "538c415c1c298003d8931e288e71d576  synthesis.hdlist.cz\n"
            "c319340e1aadcc3487dc9a37f2c696dd  files.xml.lzma\n"))

        assert publishes_file_index(root) is True

    def test_a_listing_without_it_answers_no(self, tmp_path):
        """A medium built by hand, which is what a local tree usually is."""
        from urpm.core.sync import publishes_file_index
        root = self._md5sum(tmp_path, (
            "538c415c1c298003d8931e288e71d576  synthesis.hdlist.cz\n"))

        assert publishes_file_index(root) is False

    @pytest.mark.parametrize("content", ["", "   \n"])
    def test_no_listing_at_all_is_not_an_answer(self, tmp_path, content):
        """``None`` is « cannot tell », and must not pass for « no »."""
        from urpm.core.sync import publishes_file_index
        root = self._md5sum(tmp_path, content)

        assert publishes_file_index(root) is None

    def test_an_absent_listing_is_not_an_answer_either(self, tmp_path):
        from urpm.core.sync import publishes_file_index

        assert publishes_file_index(tmp_path) is None


def _fat_index() -> bytes:
    """An index big enough not to read as the empty stub."""
    entries = b''.join(
        b'<files fn="filler%d-1.0-1.mga10.x86_64">\n/usr/lib64/filler%d.so\n'
        b'</files>' % (i, i)
        for i in range(200)
    )
    payload = lzma.compress(b'<media_info>' + entries + b'</media_info>')
    assert len(payload) > FILES_XML_STUB_SIZE
    return payload


@pytest.fixture
def three_kinds_of_medium(tmp_path, monkeypatch):
    """Searchable, publishes no index, has not fetched its own.

    The last two show the same absent file on disk and call for
    opposite answers; the medium's own ``MD5SUM`` is what tells them
    apart.
    """
    from urpm.core.sync import FILES_XML_PATH, MD5SUM_PATH

    media = [
        {"id": 1, "name": "Core Release", "enabled": 1},
        {"id": 2, "name": "Local Tree", "enabled": 1},
        {"id": 3, "name": "Tainted Release", "enabled": 1},
    ]

    def local_path(m, base_dir=None):
        return tmp_path / str(m["id"])

    index = tmp_path / "1" / FILES_XML_PATH
    index.parent.mkdir(parents=True)
    index.write_bytes(_fat_index())

    listing = tmp_path / "2" / MD5SUM_PATH
    listing.parent.mkdir(parents=True)
    listing.write_text(
        "538c415c1c298003d8931e288e71d576  synthesis.hdlist.cz\n",
        encoding="utf-8")

    (tmp_path / "3").mkdir()

    monkeypatch.setattr("urpm.core.config.get_base_dir", lambda **kw: tmp_path)
    monkeypatch.setattr("urpm.core.config.get_media_local_path", local_path)
    return _FakeDB(media)


class TestAMediumThatPublishesNoIndex:
    """« Index de fichiers non téléchargé » was wrong for this one.

    The medium publishes none, so the advice to run ``urpm media
    update`` sent the operator after something that would never
    arrive, and they could follow it for ever.
    """

    def test_it_is_named_with_its_own_reason(self, three_kinds_of_medium,
                                             args, capsys):
        assert query_mod.cmd_find(args, three_kinds_of_medium) == 1
        out = _capture(capsys)

        assert "Local Tree" in out
        assert _reason_for(out, "Local Tree") != \
            _reason_for(out, "Tainted Release")

    def test_the_advice_still_stands_for_the_other_one(
            self, three_kinds_of_medium, args, capsys):
        """One medium does have an index waiting on a mirror, so the
        advice is for it, and it is printed once for the block."""
        query_mod.cmd_find(args, three_kinds_of_medium)

        assert "urpm media update" in _capture(capsys)

    def test_nothing_is_advised_when_nothing_can_be_fetched(
            self, three_kinds_of_medium, args, capsys, tmp_path,
            monkeypatch):
        """With only the medium that publishes none, no advice at all.

        That is the whole defect: an operator following it would wait
        for a file the medium was never going to serve.
        """
        only_local = _FakeDB([{"id": 2, "name": "Local Tree", "enabled": 1}])

        query_mod.cmd_find(args, only_local)
        out = _capture(capsys)

        assert "urpm media update" not in out
