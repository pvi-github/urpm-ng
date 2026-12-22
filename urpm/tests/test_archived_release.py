"""A medium whose release has left the distribution.

When Mageia archives a release, its tree leaves the mirror network and
the mirrors prune it.  Nothing tells a machine: the medium keeps a
correct ``relative_path`` and a list of servers that no longer serve
it, so every sync answers 404 everywhere and the medium stays broken
until somebody reconfigures it by hand.  That is what an ``urpm image
update`` of a Mageia 9 image ran into, two releases after the image was
built.

What is pinned here: the question is asked once, it is asked only in
front of the right symptom, and each of its two answers leads to the
right repair.  A refusal from every server is the symptom; a timeout or
an invalid certificate is not one, and must trigger nothing.
"""

from __future__ import annotations

import gzip
from pathlib import Path
from urllib.parse import urlparse

import pytest

from urpm.core import archive as archive_mod
from urpm.core import sync as sync_mod
from urpm.core.archive import (
    ARCHIVE_ROOTS, Relocation, archive_roots, release_and_arch,
    relocate_media,
)
from urpm.core.sync import DownloadResult

ARCHIVE_HOST = "distrib-coffee.ipsl.jussieu.fr"

SYNTHESIS = gzip.compress(
    b"@provides@foo[== 1.0-1.mga9]\n"
    b"@info@foo-1.0-1.mga9.noarch@0@1024@Development/Other\n"
)


def _media(**over):
    media = {'id': 7, 'name': 'Core Release', 'enabled': 1,
             'relative_path': '9/x86_64/media/core/release',
             'short_name': 'core_release', 'is_official': 1}
    media.update(over)
    return media


class _Mirror:
    """What the API returns, cut down to what relocation reads."""

    def __init__(self, url):
        self.url = url


class _FakeDB:
    """The servers and the medium, and nothing else."""

    def __init__(self, servers=()):
        self.servers = [dict(s) for s in servers]
        self.links = []
        self.absences = {}
        self.priorities = {}
        self.imported = []
        self.sync_info = []
        self._next_id = 100

    # -- servers ----------------------------------------------------
    def get_server_by_location(self, protocol, host, base_path=''):
        for s in self.servers:
            if s['host'] == host and s.get('base_path', '') == base_path:
                return s
        return None

    def add_server(self, name, protocol, host, base_path='', **kw):
        self._next_id += 1
        self.servers.append({
            'id': self._next_id, 'name': name, 'protocol': protocol,
            'host': host, 'base_path': base_path,
            'priority': kw.get('priority', 50),
            'is_official': kw.get('is_official', True), 'enabled': 1,
        })
        return self._next_id

    def list_servers(self, enabled_only=False):
        return list(self.servers)

    def set_server_priority(self, name, priority):
        self.priorities[name] = priority
        for s in self.servers:
            if s['name'] == name:
                s['priority'] = priority

    def link_server_media(self, server_id, media_id, relative_path=None):
        if (server_id, media_id) not in self.links:
            self.links.append((server_id, media_id))

    def unlink_server_media(self, server_id, media_id):
        self.links = [l for l in self.links if l != (server_id, media_id)]

    # -- a probe's verdict -------------------------------------------
    def record_release_absent(self, server_id, release, arch,
                              http_code=None):
        self.absences[(server_id, release, arch)] = http_code

    def clear_release_absent(self, server_id, release, arch):
        self.absences.pop((server_id, release, arch), None)

    def list_release_absences(self, release=None, arch=None):
        by_id = {s['id']: s for s in self.servers}
        rows = []
        for (server_id, rel, arch_), code in self.absences.items():
            if release is not None and rel != release:
                continue
            if arch is not None and arch_ != arch:
                continue
            server = by_id.get(server_id, {})
            rows.append({
                'server_id': server_id, 'release': rel, 'arch': arch_,
                'http_code': code, 'checked_at': 0,
                'name': server.get('name'), 'host': server.get('host'),
                'protocol': server.get('protocol'),
                'base_path': server.get('base_path', ''),
                'enabled': server.get('enabled', 1),
            })
        return rows

    # -- medium -----------------------------------------------------
    def get_media(self, name):
        return _media()

    def get_media_by_id(self, media_id):
        return _media()

    def list_media(self):
        return [_media()]

    # -- noise ------------------------------------------------------
    def import_packages(self, packages, media_id=None, source=None,
                        progress_callback=None):
        self.imported.append(list(packages))
        return len(self.imported[-1])

    def update_media_sync_info(self, media_id, md5, last_modified):
        self.sync_info.append((media_id, md5, last_modified))

    def update_server_stats(self, server_id, success=True,
                            bandwidth_kbps=None):
        pass

    # -- what the medium sees, after relocation ----------------------
    def get_servers_for_media(self, media_id, enabled_only=True):
        return self.servers_of(media_id)

    def servers_of(self, media_id):
        ids = [sid for sid, mid in self.links if mid == media_id]
        by_id = {s['id']: s for s in self.servers}
        linked = [by_id[i] for i in ids if i in by_id]
        return sorted(linked, key=lambda s: -(s.get('priority') or 0))


# ──────────────────────────────────────────────────────────────────────
#  What the medium says about itself
# ──────────────────────────────────────────────────────────────────────

class TestReleaseAndArch:

    def test_the_official_layout_is_read(self):
        assert release_and_arch(_media()) == ('9', 'x86_64')

    @pytest.mark.parametrize("path", [
        'mageia10/free/noarch',   # a third-party repo, its own shape
        '10/x86_64',              # truncated
        '',
    ])
    def test_anything_else_is_left_alone(self, path):
        """We only reason about the shape we know.

        For a third-party repository that is twice the right answer: its
        release has not moved, and we know nothing of its tree.
        """
        assert release_and_arch(_media(relative_path=path)) == (None, None)


class TestArchiveRoots:

    def test_the_known_roots_are_the_default(self):
        assert archive_roots() == ARCHIVE_ROOTS
        assert any(ARCHIVE_HOST in root for root in ARCHIVE_ROOTS)

    def test_the_operator_list_replaces_them(self, monkeypatch):
        """Nothing publishes the archives, so they are named.

        An operator serving their own copy of an archived release names
        it, and their list replaces ours instead of adding to it.
        """
        class _Settings:
            class server:
                archive_roots = ["https://mirror.example/archives/distrib"]

        monkeypatch.setattr("urpm.core.settings.get_settings",
                            lambda: _Settings)

        assert archive_roots() == ("https://mirror.example/archives/distrib",)


# ──────────────────────────────────────────────────────────────────────
#  The question, and its two answers
# ──────────────────────────────────────────────────────────────────────

class TestRelocateMedia:

    def test_an_empty_answer_means_archived(self):
        db = _FakeDB()

        moved = relocate_media(db, _media(), fetch=lambda *_a: [])

        assert moved.kind == "archived"
        assert moved.release == "9"
        assert ARCHIVE_HOST in moved.servers
        # And the medium really sees them, at the head of the list.
        assert db.servers_of(7)[0]['host'] in moved.servers
        assert db.servers_of(7)[0]['priority'] == archive_mod.RELOCATED_PRIORITY

    def test_a_full_answer_means_our_list_had_aged(self):
        """The release is still distributed, our copy is what aged.

        Same symptom, other cause, other repair: we start again from the
        mirrors the API gives now.
        """
        db = _FakeDB()
        listed = [_Mirror("https://fresh.example/mageia/distrib/9/x86_64"),
                  _Mirror("https://other.example/pub/mageia/distrib/9/x86_64")]

        moved = relocate_media(db, _media(), fetch=lambda *_a: listed)

        assert moved.kind == "refreshed"
        assert moved.servers == ["fresh.example", "other.example"]
        added = {s['host']: s for s in db.servers}
        assert added["fresh.example"]['base_path'] == "/mageia/distrib"

    def test_an_unreachable_api_is_not_an_archived_release(self):
        """Not knowing is not knowing that it is not."""
        def refuse(*_a):
            raise OSError("network is down")

        assert relocate_media(_FakeDB(), _media(), fetch=refuse) is None

    def test_a_third_party_medium_is_never_relocated(self):
        db = _FakeDB()

        assert relocate_media(db, _media(is_official=0),
                              fetch=lambda *_a: []) is None
        assert db.links == []

    def test_two_media_relocating_at_once_both_get_their_server(self):
        """``media update`` syncs four media at a time.

        Every medium of a release moves to the same root, so the loser
        of the race has its insert refused by the unique key.  It must
        then find the row it meant to write, not give up on the medium.
        """
        db = _FakeDB()
        inserted = {}
        real_add = db.add_server

        def add_once(name, protocol, host, base_path='', **kw):
            if host in inserted:
                raise RuntimeError("UNIQUE constraint failed")
            inserted[host] = real_add(name, protocol, host, base_path, **kw)
            return inserted[host]

        db.add_server = add_once
        first = relocate_media(db, _media(), fetch=lambda *_a: [])
        second = relocate_media(db, _media(id=8), fetch=lambda *_a: [])

        assert first is not None and second is not None
        assert first.servers == second.servers
        assert len([s for s in db.servers if s['host'] == ARCHIVE_HOST]) == 1
        assert db.servers_of(8)

    def test_a_root_already_known_is_relinked_not_duplicated(self):
        """The unique key is ``(host, base_path)``.

        And its priority goes up and never back down: a higher value is
        an operator's choice.
        """
        root = ARCHIVE_ROOTS[0]
        host = root.split("//", 1)[1].split("/", 1)[0]
        base = "/" + root.split("//", 1)[1].split("/", 1)[1]
        db = _FakeDB([{'id': 3, 'name': 'already there', 'host': host,
                       'base_path': base, 'priority': 90, 'protocol': 'https',
                       'enabled': 1}])

        moved = relocate_media(db, _media(), fetch=lambda *_a: [])

        assert moved is not None
        assert len([s for s in db.servers if s['host'] == host]) == 1
        assert db.priorities == {}  # 90 > 60, we leave it alone
        assert (3, 7) in db.links


# ──────────────────────────────────────────────────────────────────────
#  The whole sync
# ──────────────────────────────────────────────────────────────────────

@pytest.fixture
def staged(monkeypatch, tmp_path):
    """A medium nobody serves any more, and an archive that does.

    ``bodies`` says what each host serves for the synthesis, and a host
    missing from that table answers as the ``codes`` table says.
    """
    state = {'bodies': {}, 'codes': {}, 'tried': [], 'asked': [],
             'probed': [], 'root': str(tmp_path), 'listed': []}

    dead = [{'id': 1, 'name': 'muni', 'host': 'ftp.fi.muni.cz',
             'protocol': 'https', 'base_path': '/pub/linux/mageia/distrib',
             'priority': 50, 'enabled': 1}]
    db = _FakeDB(dead)
    db.links.append((1, 7))

    monkeypatch.setattr(
        sync_mod, 'servers_for_media',
        lambda database, media, enabled_only=True: database.servers_of(
            media['id']))
    monkeypatch.setattr(sync_mod, 'check_media_update_needed',
                        lambda *a, **kw: (True, None))
    monkeypatch.setattr(sync_mod, 'head_synthesis',
                        lambda *a, **kw: 'Sun, 29 Nov 2026 02:19:46 GMT')
    monkeypatch.setattr(sync_mod, '_fetch_files_xml_if_changed',
                        lambda *a, **kw: None)
    monkeypatch.setattr(sync_mod, 'advertised_synthesis_md5',
                        lambda *a, **kw: None)

    def download_from_server(url, dest, server, progress_callback=None,
                             timeout=30):
        host = server['host']
        state['tried'].append(host)
        body = state['bodies'].get(host)
        if body is None:
            code = state['codes'].get(host, 404)
            return DownloadResult(success=False, http_code=code,
                                  error=f"HTTP {code}")
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(body)
        import hashlib
        return DownloadResult(success=True, path=Path(dest), size=len(body),
                              md5=hashlib.md5(body).hexdigest())

    monkeypatch.setattr(sync_mod, 'download_from_server',
                        download_from_server)

    def fetch(identity, arch, apply_geo_filter=True):
        state['asked'].append((identity, arch))
        return list(state['listed'])

    monkeypatch.setattr("urpm.core.mirrorlist.fetch_mirrors", fetch)

    def status_of(url, timeout=10):
        """The probe reads the same field as the download.

        A host that serves the synthesis serves the release; the others
        answer what ``codes`` says, 404 by default.
        """
        host = urlparse(url).hostname
        state['probed'].append(host)
        if host in state['bodies']:
            return 200
        return state['codes'].get(host, 404)

    monkeypatch.setattr(archive_mod, '_status_of', status_of)
    state['db'] = db
    return state


def _sync(staged):
    return sync_mod.sync_media(staged['db'], 'Core Release',
                               urpm_root=staged['root'], skip_appstream=True)


class TestTheSyncRepairsItself:

    def test_a_release_that_moved_is_found_again(self, staged):
        """The reported scenario, in one test.

        Every mirror refuses, the API no longer knows the release, the
        medium moves to the archive and the sync completes within the
        same run.
        """
        staged['bodies'] = {ARCHIVE_HOST: SYNTHESIS}

        result = _sync(staged)

        assert result.success is True
        assert result.packages_count == 1
        assert result.relocation.kind == "archived"
        assert result.server_host == ARCHIVE_HOST
        assert staged['asked'] == [('9', 'x86_64')]
        assert staged['tried'][0] == 'ftp.fi.muni.cz'

    def test_the_question_is_asked_once(self, staged):
        """Even when the archive refuses too, we do not loop."""
        staged['bodies'] = {}

        result = _sync(staged)

        assert result.success is False
        assert len(staged['asked']) == 1

    def test_a_timeout_relocates_nothing(self, staged):
        """A mirror that does not answer is its own problem.

        Nothing says the tree has moved, and repointing a medium on
        that would be acting on noise.
        """
        staged['codes'] = {'ftp.fi.muni.cz': None}
        staged['bodies'] = {ARCHIVE_HOST: SYNTHESIS}

        result = _sync(staged)

        assert result.success is False
        assert staged['asked'] == []
        assert result.relocation is None

    def test_a_medium_whose_servers_were_all_set_aside_is_not_lost(self,
                                                                   staged):
        """The probe must not be the final word.

        A mirror caught mid-rsync answers 404 for a second; if it is the
        medium's last one, the medium ends up with no server and the
        sync stopped there, for good.  It asks again, and the mirror
        that answers once more is taken back.
        """
        db = staged['db']
        db.links.clear()
        db.absences[(1, '9', 'x86_64')] = 404
        staged['bodies'] = {'ftp.fi.muni.cz': SYNTHESIS}

        result = _sync(staged)

        assert result.success is True
        assert db.links == [(1, 7)]
        assert db.absences == {}
        assert staged['asked'] == [], "nothing had moved, the API has nothing to say"

    def test_an_ordinary_sync_asks_nobody(self, staged):
        staged['bodies'] = {'ftp.fi.muni.cz': SYNTHESIS}

        result = _sync(staged)

        assert result.success is True
        assert result.relocation is None
        assert staged['asked'] == []


# ──────────────────────────────────────────────────────────────────────
#  The packages, one layer below the synthesis
# ──────────────────────────────────────────────────────────────────────

class TestThePackagesFollowToo:
    """The two layers do not fall together.

    The synthesis is fetched from *one* server and stops at the first
    that answers; the packages are spread over the whole field for
    bandwidth.  A Mageia 9 build therefore found its metadata on the
    only mirror still carrying the release, then lost two packages out
    of thirty-one on mirrors that had pruned it, with nothing in
    between noticing that most of the field cannot serve that release.
    """

    @pytest.fixture
    def downloader(self, monkeypatch):
        """The field as it was: one mirror that pruned, and nothing else.

        The probe sees it, unlinks it, and relocation is what brings
        the archive in.  Putting the archive there from the start would
        test the state afterwards, where nothing is left to repair.
        """
        from urpm.core.download import Downloader

        instance = Downloader.__new__(Downloader)
        instance.db = _FakeDB([
            {'id': 1, 'name': 'muni', 'host': 'ftp.fi.muni.cz',
             'protocol': 'https', 'base_path': '/pub/linux/mageia/distrib',
             'priority': 50, 'enabled': 1},
        ])
        instance.db.links.append((1, 7))
        instance.relocations = []

        def status_of(url, timeout=10):
            return 200 if urlparse(url).hostname == ARCHIVE_HOST else 404

        monkeypatch.setattr(archive_mod, '_status_of', status_of)
        return instance

    def _result(self, *, success=False, all_refused=False, media_id=7,
                filename="foo-1.0-1.mga9.noarch.rpm"):
        from urpm.core.download import DownloadItem, DownloadResult

        item = DownloadItem(name="foo", version="1.0", release="1.mga9",
                            arch="noarch", media_id=media_id,
                            relative_path="9/x86_64/media/core/release")
        object.__setattr__(item, 'servers', [{'id': 1, 'name': 'muni'}])
        return DownloadResult(item=item, success=success,
                              all_refused=all_refused,
                              error="All servers failed: HTTP 404")

    class _Coordinator:
        def __init__(self, answer):
            self.answer = answer
            self.asked = []

        def download_all(self, items, peer_availability,
                         progress_callback=None):
            self.asked.append([i.name for i in items])
            return self.answer, {}

    def test_a_package_nobody_could_serve_moves_its_media(self, downloader,
                                                          monkeypatch):
        monkeypatch.setattr("urpm.core.mirrorlist.fetch_mirrors",
                            lambda *a, **kw: [])
        lost = self._result(all_refused=True)
        second = self._result(success=True)
        coordinator = self._Coordinator([second])

        out = downloader._retry_what_moved_away(
            [lost], coordinator, {}, None)

        assert [r.success for r in out] == [True]
        assert coordinator.asked == [["foo"]]
        # And the retried item was handed the servers the media now has.
        assert lost.item.servers[0]['host'] == ARCHIVE_HOST

    def test_anything_but_a_refusal_is_left_alone(self, downloader,
                                                 monkeypatch):
        """A timeout, a certificate or a body that is not an RPM say
        nothing about where the tree is."""
        asked = []
        monkeypatch.setattr("urpm.core.mirrorlist.fetch_mirrors",
                            lambda *a, **kw: asked.append(1) or [])
        lost = self._result(all_refused=False)
        coordinator = self._Coordinator([])

        out = downloader._retry_what_moved_away([lost], coordinator, {}, None)

        assert out == [lost]
        assert asked == []
        assert coordinator.asked == []

    def test_a_successful_run_asks_nothing(self, downloader, monkeypatch):
        asked = []
        monkeypatch.setattr("urpm.core.mirrorlist.fetch_mirrors",
                            lambda *a, **kw: asked.append(1) or [])
        coordinator = self._Coordinator([])

        results = [self._result(success=True)]
        assert downloader._retry_what_moved_away(
            results, coordinator, {}, None) == results
        assert asked == []

    def test_nothing_is_retried_when_the_media_could_not_move(
            self, downloader, monkeypatch):
        """The API does not answer: not knowing is not knowing not."""
        def refuse(*_a, **_kw):
            raise OSError("network is down")

        monkeypatch.setattr("urpm.core.mirrorlist.fetch_mirrors", refuse)
        lost = self._result(all_refused=True)
        coordinator = self._Coordinator([])

        out = downloader._retry_what_moved_away([lost], coordinator, {}, None)

        assert out == [lost]
        assert coordinator.asked == []


# ──────────────────────────────────────────────────────────────────────
#  The single authority
# ──────────────────────────────────────────────────────────────────────

class TestWhereTheTreeIs:
    """"Where is this release's tree served", one single answer.

    Two readers of the same fact each deriving it on their own side is
    how an image built in October from live mirrors and a December run
    resolving to the archive could both call themselves "api" and
    believe they were identical.
    """

    def _where(self, **over):
        from urpm.core.archive import where_the_tree_is

        arguments = dict(fetch=lambda *_a: [_Mirror("https://m/distrib/9/x")],
                         probe=lambda _url: False)
        arguments.update(over)
        return where_the_tree_is('9', 'x86_64', **arguments)

    def test_a_release_the_api_lists_is_served_by_the_api(self):
        from urpm.core.archive import TREE_API

        assert self._where().kind == TREE_API

    def test_a_release_the_api_dropped_is_looked_for_in_the_archive(self):
        from urpm.core.archive import TREE_ARCHIVE

        tree = self._where(fetch=lambda *_a: [], probe=lambda _url: True)

        assert tree.kind == TREE_ARCHIVE
        assert tree.root.endswith('/9/x86_64')

    def test_a_release_nobody_serves_is_one_not_published_yet(self):
        from urpm.core.archive import TREE_NOWHERE

        assert self._where(fetch=lambda *_a: []).kind == TREE_NOWHERE

    def test_an_operator_who_names_a_tree_answers_the_question(self):
        """And then nothing is asked of anybody."""
        from urpm.core.archive import TREE_NAMED

        asked = []
        tree = self._where(distrib_url="https://mine.example/t",
                           fetch=lambda *_a: asked.append(1) or [])

        assert tree.kind == TREE_NAMED
        assert tree.root == "https://mine.example/t"
        assert asked == []

    def test_an_unreachable_api_is_not_an_answer(self):
        def refuse(*_a):
            raise OSError("network is down")

        assert self._where(fetch=refuse) is None

    def test_the_label_keeps_the_url_only_where_it_means_something(self):
        from urpm.core.archive import (
            TREE_API, TREE_ARCHIVE, TREE_NAMED, Tree,
        )

        assert Tree(TREE_API).label == "api"
        # Which archive mirror answered is not a property of the
        # release: recording it would rebuild every image the day the
        # first root is down.
        assert Tree(TREE_ARCHIVE, "https://a.example/x").label == "archive"
        # Where a named tree *is* the answer.
        assert Tree(TREE_NAMED, "https://mine.example/t").label == \
            "named=https://mine.example/t"
