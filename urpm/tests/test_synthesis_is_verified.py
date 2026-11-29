"""A medium is imported from the file it advertises, or not at all.

``MD5SUM`` sorts before ``synthesis.hdlist.cz``.  A mirror in the
middle of its rsync therefore publishes the new checksums while it is
still serving the previous synthesis, and for the length of that
window it advertises one snapshot and hands out another.

We downloaded both files in the same sync, computed the hash of the
body we received, read the hash the medium advertised — and never
compared them.  The medium went into the database short of several
hundred packages, the hash of what we received was stored as its
state, and the ``Last-Modified`` shortcut in
:func:`check_media_update_needed` then answered « up to date » for
good.  A packager building against Mageia versions hit it as a
BuildRequires that could not be satisfied by a package sitting in the
medium.

The comparison costs nothing: both values are already in hand.  What
follows pins it, including the two ways it must *not* fire — a mirror
that is consistently a snapshot behind is a normal state, and a medium
whose publisher ships no ``MD5SUM`` must still be usable.
"""

from __future__ import annotations

import gzip
from pathlib import Path
from unittest.mock import patch

import pytest

from urpm.core import sync as sync_mod
from urpm.core.sync import DownloadResult, advertised_synthesis_md5

#: A synthesis holding one package, so the real parser and the real
#: import run over real bytes.
SYNTHESIS = gzip.compress(
    b"@provides@foo[== 1.0-1.mga10]\n"
    b"@info@foo-1.0-1.mga10.noarch@0@1024@Development/Other\n"
)

#: What the mirror in our story advertises while it serves something
#: else.  Any value that is not the body's own hash will do.
ADVERTISED = "f" * 32


def _media():
    return {'id': 7, 'name': 'Core Release', 'enabled': 1,
            'relative_path': '10/x86_64/media/core/release',
            'short_name': 'core_release', 'is_official': 1}


def _server(name, host):
    return {'id': hash(name) % 1000, 'name': name, 'host': host,
            'protocol': 'https', 'base_path': '/mageia/distrib'}


class _FakeDB:
    """Only what :func:`sync_media` touches on the synthesis path."""

    def __init__(self):
        self.imported = []
        self.sync_info = []
        self.stats = []

    # -- media -----------------------------------------------------
    def get_media(self, name):
        return _media()

    def get_media_by_id(self, media_id):
        return _media()

    # -- the two writes the test watches ---------------------------
    def import_packages(self, packages, media_id=None, source=None,
                        progress_callback=None):
        self.imported.append(list(packages))
        return len(self.imported[-1])

    def update_media_sync_info(self, media_id, md5, last_modified):
        self.sync_info.append((media_id, md5, last_modified))

    # -- noise -----------------------------------------------------
    def update_server_stats(self, server_id, success=True,
                            bandwidth_kbps=None):
        self.stats.append((server_id, success))

    def list_media(self):
        return [_media()]


@pytest.fixture
def servers():
    """Two mirrors, tried in this order."""
    return [_server('mirror-one', 'one.example'),
            _server('mirror-two', 'two.example')]


@pytest.fixture
def staged(monkeypatch, servers, tmp_path):
    """Stage the network and the tail, and record what was served.

    ``bodies`` maps a server name to the bytes it serves for the
    synthesis; ``advertised`` maps it to the MD5 it claims.  Both are
    filled by each test.
    """
    state = {'bodies': {}, 'advertised': {}, 'served': [],
             'root': str(tmp_path)}

    monkeypatch.setattr(
        sync_mod, 'servers_for_media',
        lambda db, media, enabled_only=True: servers)
    monkeypatch.setattr(
        sync_mod, 'check_media_update_needed',
        lambda *a, **kw: (True, state.get('held')))
    monkeypatch.setattr(sync_mod, 'head_synthesis',
                        lambda *a, **kw: 'Sun, 29 Nov 2026 02:19:46 GMT')
    monkeypatch.setattr(sync_mod, '_fetch_files_xml_if_changed',
                        lambda *a, **kw: None)

    def download_from_server(url, dest, server, progress_callback=None,
                             timeout=30):
        name = server['name']
        state['served'].append(name)
        body = state['bodies'].get(name)
        if body is None:
            return DownloadResult(success=False, error='404')
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(body)
        import hashlib
        return DownloadResult(success=True, path=Path(dest), size=len(body),
                              md5=hashlib.md5(body).hexdigest())

    monkeypatch.setattr(sync_mod, 'download_from_server',
                        download_from_server)
    monkeypatch.setattr(
        sync_mod, 'advertised_synthesis_md5',
        lambda server, media_url, media=None, filename="synthesis.hdlist.cz":
            state['advertised'].get(server['name']))
    return state


def _sync(db, staged):
    return sync_mod.sync_media(db, 'Core Release',
                               urpm_root=staged['root'],
                               skip_appstream=True)


class TestTheBodyMustMatchWhatIsAdvertised:

    def test_a_mirror_disagreeing_with_itself_is_not_imported(
            self, staged, servers):
        """The defect, in one test.

        One mirror only, serving a body its own ``MD5SUM`` does not
        describe.  Nothing may reach the database: not the packages,
        not the medium's state — storing the latter is what made the
        wrong medium look up to date for ever.
        """
        staged['bodies'] = {'mirror-one': SYNTHESIS,
                            'mirror-two': SYNTHESIS}
        staged['advertised'] = {'mirror-one': ADVERTISED,
                                'mirror-two': ADVERTISED}
        db = _FakeDB()

        result = _sync(db, staged)

        assert result.success is False
        assert db.imported == []
        assert db.sync_info == []
        assert 'advertises' in result.error

    def test_the_next_mirror_is_tried(self, staged):
        """A rsync window is one mirror's business, not the medium's."""
        import hashlib

        staged['bodies'] = {'mirror-one': SYNTHESIS,
                            'mirror-two': SYNTHESIS}
        staged['advertised'] = {
            'mirror-one': ADVERTISED,
            'mirror-two': hashlib.md5(SYNTHESIS).hexdigest(),
        }
        db = _FakeDB()

        result = _sync(db, staged)

        assert result.success is True
        assert result.packages_count == 1
        assert result.server_host == 'two.example'
        # The third entry is the ``MD5SUM`` the sync caches next to the
        # synthesis it accepted, from the same mirror.
        assert staged['served'][:2] == ['mirror-one', 'mirror-two']

    def test_a_matching_body_is_imported(self, staged):
        import hashlib

        staged['bodies'] = {'mirror-one': SYNTHESIS}
        staged['advertised'] = {
            'mirror-one': hashlib.md5(SYNTHESIS).hexdigest()}
        db = _FakeDB()

        result = _sync(db, staged)

        assert result.success is True
        assert [p['name'] for p in db.imported[0]] == ['foo']
        assert db.sync_info[0][1] == hashlib.md5(SYNTHESIS).hexdigest()

    def test_a_medium_without_a_published_checksum_still_syncs(
            self, staged):
        """``None`` means « cannot verify », never « mismatch ».

        Some community media publish no ``MD5SUM``; refusing them would
        trade a silent defect for a loud regression.
        """
        staged['bodies'] = {'mirror-one': SYNTHESIS}
        staged['advertised'] = {}
        db = _FakeDB()

        result = _sync(db, staged)

        assert result.success is True
        assert len(db.imported) == 1

    def test_the_checksum_in_hand_spares_a_second_request(self, staged):
        """The freshness check already fetched ``MD5SUM``.

        When what it brought back matches the body, the medium has
        already been verified and asking again would be 576 bytes spent
        per medium per sync, on a shared infrastructure, for an answer
        we hold.
        """
        import hashlib

        asked = []
        staged['bodies'] = {'mirror-one': SYNTHESIS}
        staged['held'] = hashlib.md5(SYNTHESIS).hexdigest()

        def advertised(server, media_url, media=None,
                       filename="synthesis.hdlist.cz"):
            asked.append(server['name'])
            return None

        with patch.object(sync_mod, 'advertised_synthesis_md5', advertised):
            db = _FakeDB()
            result = _sync(db, staged)

        assert result.success is True
        assert asked == []


class TestReadingWhatIsAdvertised:
    """:func:`advertised_synthesis_md5`, the 576-byte question."""

    def test_it_reads_the_entry_of_the_file_asked_for(self, monkeypatch):
        body = (b"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa  hdlist.cz\n"
                b"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb  synthesis.hdlist.cz\n")

        def download_from_server(url, dest, server, progress_callback=None,
                                 timeout=30):
            Path(dest).write_bytes(body)
            return DownloadResult(success=True, path=Path(dest))

        monkeypatch.setattr(sync_mod, 'download_from_server',
                            download_from_server)

        assert advertised_synthesis_md5(
            _server('m', 'm.example'), 'https://m.example/x',
            _media()) == 'b' * 32
        assert advertised_synthesis_md5(
            _server('m', 'm.example'), 'https://m.example/x',
            _media(), filename='hdlist.cz') == 'a' * 32

    def test_an_unreachable_md5sum_is_not_a_mismatch(self, monkeypatch):
        monkeypatch.setattr(
            sync_mod, 'download_from_server',
            lambda *a, **kw: DownloadResult(success=False, error='timeout'))

        assert advertised_synthesis_md5(
            _server('m', 'm.example'), 'https://m.example/x',
            _media()) is None

    def test_a_file_absent_from_the_listing_is_not_a_mismatch(
            self, monkeypatch):
        def download_from_server(url, dest, server, progress_callback=None,
                                 timeout=30):
            Path(dest).write_bytes(b"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa  "
                                   b"files.xml.lzma\n")
            return DownloadResult(success=True, path=Path(dest))

        monkeypatch.setattr(sync_mod, 'download_from_server',
                            download_from_server)

        assert advertised_synthesis_md5(
            _server('m', 'm.example'), 'https://m.example/x',
            _media()) is None
