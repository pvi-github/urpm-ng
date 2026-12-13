"""Un média dont la release a quitté la distribution.

Quand Mageia archive une release, son arbre sort du réseau de miroirs
et les miroirs la purgent.  Rien ne le dit à une machine : le média
garde un ``relative_path`` correct et une liste de serveurs qui ne le
servent plus, donc chaque synchro répond 404 partout et le média reste
cassé jusqu'à ce que quelqu'un le reconfigure à la main.  C'est ce
qu'un ``urpm image update`` d'une image Mageia 9 a rencontré, deux
releases après la fabrication de l'image.

Ce qui est épinglé ici : la question est posée une seule fois, elle
n'est posée que devant le bon symptôme, et ses deux réponses mènent
chacune à la bonne réparation.  Un refus de tous les serveurs est le
symptôme ; un délai dépassé ou un certificat invalide n'en est pas un,
et ne doit rien déclencher.
"""

from __future__ import annotations

import gzip
from pathlib import Path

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
    """Ce que l'API rend, réduit à ce que la relocalisation lit."""

    def __init__(self, url):
        self.url = url


class _FakeDB:
    """Les serveurs et le média, et rien d'autre."""

    def __init__(self, servers=()):
        self.servers = [dict(s) for s in servers]
        self.links = []
        self.priorities = {}
        self.imported = []
        self.sync_info = []
        self._next_id = 100

    # -- serveurs ---------------------------------------------------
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
        self.links.append((server_id, media_id))

    # -- média ------------------------------------------------------
    def get_media(self, name):
        return _media()

    def get_media_by_id(self, media_id):
        return _media()

    def list_media(self):
        return [_media()]

    # -- bruit ------------------------------------------------------
    def import_packages(self, packages, media_id=None, source=None,
                        progress_callback=None):
        self.imported.append(list(packages))
        return len(self.imported[-1])

    def update_media_sync_info(self, media_id, md5, last_modified):
        self.sync_info.append((media_id, md5, last_modified))

    def update_server_stats(self, server_id, success=True,
                            bandwidth_kbps=None):
        pass

    # -- ce que le média voit, après relocalisation ------------------
    def servers_of(self, media_id):
        ids = [sid for sid, mid in self.links if mid == media_id]
        by_id = {s['id']: s for s in self.servers}
        linked = [by_id[i] for i in ids if i in by_id]
        return sorted(linked, key=lambda s: -(s.get('priority') or 0))


# ──────────────────────────────────────────────────────────────────────
#  Ce que le média dit de lui-même
# ──────────────────────────────────────────────────────────────────────

class TestReleaseAndArch:

    def test_the_official_layout_is_read(self):
        assert release_and_arch(_media()) == ('9', 'x86_64')

    @pytest.mark.parametrize("path", [
        'mageia10/free/noarch',   # un dépôt tiers, sa propre forme
        '10/x86_64',              # tronqué
        '',
    ])
    def test_anything_else_is_left_alone(self, path):
        """On ne raisonne que sur la forme qu'on connaît.

        Pour un dépôt tiers c'est deux fois la bonne réponse : sa
        release n'a pas bougé, et nous ne savons rien de son arbre.
        """
        assert release_and_arch(_media(relative_path=path)) == (None, None)


class TestArchiveRoots:

    def test_the_known_roots_are_the_default(self):
        assert archive_roots() == ARCHIVE_ROOTS
        assert any(ARCHIVE_HOST in root for root in ARCHIVE_ROOTS)

    def test_the_operator_list_replaces_them(self, monkeypatch):
        """Rien ne publie les archives, donc elles se nomment.

        Un opérateur qui sert sa propre copie d'une release archivée
        la nomme, et sa liste remplace la nôtre au lieu de s'y ajouter.
        """
        class _Settings:
            class server:
                archive_roots = ["https://miroir.exemple/archives/distrib"]

        monkeypatch.setattr("urpm.core.settings.get_settings",
                            lambda: _Settings)

        assert archive_roots() == ("https://miroir.exemple/archives/distrib",)


# ──────────────────────────────────────────────────────────────────────
#  La question, et ses deux réponses
# ──────────────────────────────────────────────────────────────────────

class TestRelocateMedia:

    def test_an_empty_answer_means_archived(self):
        db = _FakeDB()

        moved = relocate_media(db, _media(), fetch=lambda *_a: [])

        assert moved.kind == "archived"
        assert moved.release == "9"
        assert ARCHIVE_HOST in moved.servers
        # Et le média les voit vraiment, en tête de liste.
        assert db.servers_of(7)[0]['host'] in moved.servers
        assert db.servers_of(7)[0]['priority'] == archive_mod.RELOCATED_PRIORITY

    def test_a_full_answer_means_our_list_had_aged(self):
        """La release est toujours distribuée, c'est notre copie qui vieillit.

        Même symptôme, autre cause, autre réparation : on repart des
        miroirs que l'API donne maintenant.
        """
        db = _FakeDB()
        listed = [_Mirror("https://neuf.example/mageia/distrib/9/x86_64"),
                  _Mirror("https://autre.example/pub/mageia/distrib/9/x86_64")]

        moved = relocate_media(db, _media(), fetch=lambda *_a: listed)

        assert moved.kind == "refreshed"
        assert moved.servers == ["neuf.example", "autre.example"]
        added = {s['host']: s for s in db.servers}
        assert added["neuf.example"]['base_path'] == "/mageia/distrib"

    def test_an_unreachable_api_is_not_an_archived_release(self):
        """Ne pas savoir n'est pas savoir que non."""
        def refuse(*_a):
            raise OSError("network is down")

        assert relocate_media(_FakeDB(), _media(), fetch=refuse) is None

    def test_a_third_party_medium_is_never_relocated(self):
        db = _FakeDB()

        assert relocate_media(db, _media(is_official=0),
                              fetch=lambda *_a: []) is None
        assert db.links == []

    def test_two_media_relocating_at_once_both_get_their_server(self):
        """``media update`` synchronise quatre médias à la fois.

        Tous les médias d'une release basculent vers la même racine,
        donc le perdant de la course voit son insertion refusée par la
        clé unique.  Il doit alors trouver la ligne qu'il voulait
        écrire, pas abandonner le média.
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
        """La clé unique est ``(host, base_path)``.

        Et sa priorité monte sans jamais redescendre : une valeur plus
        haute est un choix d'opérateur.
        """
        root = ARCHIVE_ROOTS[0]
        host = root.split("//", 1)[1].split("/", 1)[0]
        base = "/" + root.split("//", 1)[1].split("/", 1)[1]
        db = _FakeDB([{'id': 3, 'name': 'déjà là', 'host': host,
                       'base_path': base, 'priority': 90, 'protocol': 'https',
                       'enabled': 1}])

        moved = relocate_media(db, _media(), fetch=lambda *_a: [])

        assert moved is not None
        assert len([s for s in db.servers if s['host'] == host]) == 1
        assert db.priorities == {}  # 90 > 60, on n'y touche pas
        assert (3, 7) in db.links


# ──────────────────────────────────────────────────────────────────────
#  La synchro entière
# ──────────────────────────────────────────────────────────────────────

@pytest.fixture
def staged(monkeypatch, tmp_path):
    """Un média que plus personne ne sert, et une archive qui le sert.

    ``bodies`` dit ce que chaque hôte sert pour la synthesis, et un
    hôte absent de la table répond comme la table ``codes`` le dit.
    """
    state = {'bodies': {}, 'codes': {}, 'tried': [], 'asked': [],
             'root': str(tmp_path), 'listed': []}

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
    state['db'] = db
    return state


def _sync(staged):
    return sync_mod.sync_media(staged['db'], 'Core Release',
                               urpm_root=staged['root'], skip_appstream=True)


class TestTheSyncRepairsItself:

    def test_a_release_that_moved_is_found_again(self, staged):
        """Le scénario du rapport, en un test.

        Tous les miroirs refusent, l'API ne connaît plus la release,
        le média bascule sur l'archive et la synchro aboutit dans la
        même exécution.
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
        """Même quand l'archive refuse aussi, on ne boucle pas."""
        staged['bodies'] = {}

        result = _sync(staged)

        assert result.success is False
        assert len(staged['asked']) == 1

    def test_a_timeout_relocates_nothing(self, staged):
        """Un miroir qui ne répond pas est son propre problème.

        Rien ne dit que l'arbre a bougé, et repointer un média
        là-dessus serait agir sur du bruit.
        """
        staged['codes'] = {'ftp.fi.muni.cz': None}
        staged['bodies'] = {ARCHIVE_HOST: SYNTHESIS}

        result = _sync(staged)

        assert result.success is False
        assert staged['asked'] == []
        assert result.relocation is None

    def test_an_ordinary_sync_asks_nobody(self, staged):
        staged['bodies'] = {'ftp.fi.muni.cz': SYNTHESIS}

        result = _sync(staged)

        assert result.success is True
        assert result.relocation is None
        assert staged['asked'] == []
