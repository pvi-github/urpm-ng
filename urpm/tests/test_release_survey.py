"""Savoir quels serveurs portent encore une release, plutôt que l'apprendre en échouant.

Une machine restée en Mageia 9 était dans un entre-deux que personne ne
pouvait lire : neuf serveurs affichés « activé », aucun dont on sache
s'il porte encore la release, et la vérité ne sortait qu'au
téléchargement, fichier par fichier, sans que rien ne soit retenu.  Pire,
``link_official_mesh`` remettait au sync suivant le miroir qui venait de
refuser, puisque le maillage repose sur la convention « tout miroir
officiel porte tout l'arbre », convention qui cesse d'être vraie le jour
où une release est archivée et que les miroirs la purgent un par un.

Ce qui est épinglé ici : une requête par serveur sur le ``media.cfg`` de
la release, le verdict écrit en base et respecté par le maillage, et les
trois états bien distingués.  Porte / ne porte plus / on ne sait pas : le
troisième ne doit déclencher aucune écriture, sinon un miroir pris en
plein rsync coûte un média pour de bon.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from urllib.parse import urlparse

import pytest

from urpm.core import archive as archive_mod
from urpm.core.archive import (
    RELOCATION_ARCHIVED, RELOCATION_PRUNED, Survey, forget_surveys,
    relocate_media, survey_release,
)
from urpm.core.database import PackageDatabase

MUNI = "ftp.fi.muni.cz"
GARR = "mageia.mirror.garr.it"
ARCHIVE_HOST = "distrib-coffee.ipsl.jussieu.fr"


# ──────────────────────────────────────────────────────────────────────
#  Un parc réduit à ce que le sondage lit
# ──────────────────────────────────────────────────────────────────────

def _media(**over):
    media = {'id': 7, 'name': 'Core Release', 'enabled': 1,
             'relative_path': '9/x86_64/media/core/release',
             'mageia_version': '9', 'architecture': 'x86_64',
             'short_name': 'core_release', 'is_official': 1}
    media.update(over)
    return media


def _server(sid, host, **over):
    server = {'id': sid, 'name': host, 'protocol': 'https', 'host': host,
              'base_path': '/mageia/distrib', 'priority': 50, 'enabled': 1,
              'is_official': 1}
    server.update(over)
    return server


class _DB:
    """Les serveurs, les médias, leurs liens, et les absences."""

    def __init__(self, servers=(), media=(), links=(), absences=()):
        self.servers = [dict(s) for s in servers]
        self.media = [dict(m) for m in media] or [_media()]
        self.links = list(links)
        self.absences = {key: 404 for key in absences}
        self.probed = []

    def list_media(self):
        return list(self.media)

    def get_servers_for_media(self, media_id, enabled_only=True):
        by_id = {s['id']: s for s in self.servers}
        return [by_id[sid] for sid, mid in self.links
                if mid == media_id and sid in by_id
                and (not enabled_only or by_id[sid].get('enabled'))]

    def link_server_media(self, server_id, media_id, relative_path=None):
        if (server_id, media_id) not in self.links:
            self.links.append((server_id, media_id))

    def unlink_server_media(self, server_id, media_id):
        self.links = [l for l in self.links if l != (server_id, media_id)]

    def record_release_absent(self, server_id, release, arch, http_code=None):
        self.absences[(server_id, release, arch)] = http_code

    def clear_release_absent(self, server_id, release, arch):
        self.absences.pop((server_id, release, arch), None)

    def list_release_absences(self, release=None, arch=None):
        by_id = {s['id']: s for s in self.servers}
        rows = []
        for (sid, rel, arch_), code in self.absences.items():
            if release is not None and rel != release:
                continue
            if arch is not None and arch_ != arch:
                continue
            server = by_id.get(sid, {})
            rows.append({'server_id': sid, 'release': rel, 'arch': arch_,
                         'http_code': code, 'checked_at': 0,
                         'name': server.get('name'),
                         'host': server.get('host'),
                         'protocol': server.get('protocol', 'https'),
                         'base_path': server.get('base_path', ''),
                         'enabled': server.get('enabled', 1)})
        return rows

    # -- ce que la relocalisation utilise, quand on y arrive ---------
    def get_server_by_location(self, protocol, host, base_path=''):
        for s in self.servers:
            if s['host'] == host and s.get('base_path', '') == base_path:
                return s
        return None

    def add_server(self, name, protocol, host, base_path='', **kw):
        sid = max([s['id'] for s in self.servers], default=0) + 1
        self.servers.append({'id': sid, 'name': name, 'protocol': protocol,
                             'host': host, 'base_path': base_path,
                             'priority': kw.get('priority', 50),
                             'is_official': 1, 'enabled': 1})
        return sid

    def list_servers(self, enabled_only=False):
        return list(self.servers)

    def set_server_priority(self, name, priority):
        for s in self.servers:
            if s['name'] == name:
                s['priority'] = priority


def _answers(table, default=404):
    """Un sondeur qui répond d'après une table ``hôte -> code``."""
    def status(url, timeout=10):
        return table.get(urlparse(url).hostname, default)
    return status


# ──────────────────────────────────────────────────────────────────────
#  Les trois états, et ce que chacun autorise
# ──────────────────────────────────────────────────────────────────────

class TestWhatOneAnswerMeans:

    def test_a_refusal_sets_the_server_aside(self):
        """Le cas du rapport : le miroir a purgé la release."""
        db = _DB([_server(1, MUNI), _server(2, GARR)],
                 links=[(1, 7), (2, 7)])

        survey = survey_release(db, '9', 'x86_64',
                                status=_answers({GARR: 200, MUNI: 404}))

        assert survey.serves == [GARR]
        assert survey.absent == [MUNI]
        assert db.absences[(1, '9', 'x86_64')] == 404
        assert db.links == [(2, 7)]

    @pytest.mark.parametrize("code", [None, 500, 503])
    def test_not_answering_changes_nothing(self, code):
        """Ne pas savoir n'est pas savoir que non.

        Un délai, un DNS ou un 500 sont le problème de l'hôte, pas une
        information sur l'arbre : le serveur garde ses liens et sera
        redemandé.
        """
        db = _DB([_server(1, MUNI)], links=[(1, 7)])

        survey = survey_release(db, '9', 'x86_64',
                                status=_answers({MUNI: code}))

        assert survey.undecided == [MUNI]
        assert db.links == [(1, 7)]
        assert db.absences == {}

    def test_a_server_that_answers_again_is_taken_back(self):
        """La décision est réversible, sinon un rsync coûte un miroir.

        Le serveur mis de côté reste en base et reste interrogé : c'est
        le seul chemin de retour qu'il ait.
        """
        db = _DB([_server(1, MUNI)], absences=[(1, '9', 'x86_64')])

        survey = survey_release(db, '9', 'x86_64',
                                status=_answers({MUNI: 200}))

        assert survey.restored == [MUNI]
        assert db.absences == {}
        assert db.links == [(1, 7)]

    def test_a_redirect_is_an_answer(self):
        """Un miroir qui redirige sert la release."""
        db = _DB([_server(1, MUNI)], links=[(1, 7)])

        survey = survey_release(db, '9', 'x86_64',
                                status=_answers({MUNI: 301}))

        assert survey.serves == [MUNI]
        assert db.links == [(1, 7)]


class TestWhoGetsAsked:

    def test_the_release_marker_is_what_is_asked_for(self):
        """Jamais un paquet : un paquet manquant est un paquet manquant."""
        asked = []
        db = _DB([_server(1, MUNI)], links=[(1, 7)])

        def status(url, timeout=10):
            asked.append(url)
            return 200

        survey_release(db, '9', 'x86_64', status=status)

        assert asked == [f"https://{MUNI}/mageia/distrib/9/x86_64"
                         "/media/media_info/media.cfg"]

    @pytest.mark.parametrize("server", [
        _server(1, 'disque', protocol='file', base_path='/mnt/dvd'),
        _server(1, 'dépôt tiers', is_official=0),
    ])
    def test_only_official_http_servers_are_asked(self, server):
        """Un pressage sert un sous-ensemble par construction, et d'un
        dépôt tiers nous ne connaissons pas l'arbre : sonder l'un ou
        l'autre à cette adresse ne voudrait rien dire."""
        db = _DB([server], links=[(1, 7)])

        survey = survey_release(db, '9', 'x86_64',
                                status=_answers({}, default=404))

        assert survey == Survey(release='9', arch='x86_64')
        assert db.links == [(1, 7)]

    def test_a_disabled_server_costs_no_request(self):
        db = _DB([_server(1, MUNI, enabled=0)], links=[(1, 7)])

        survey = survey_release(db, '9', 'x86_64',
                                status=_answers({MUNI: 404}))

        assert survey.absent == []
        assert db.links == [(1, 7)]

    def test_another_release_is_not_concerned(self):
        """Un serveur peut avoir purgé la 9 et servir la 10.

        Et une architecture et pas l'autre : klid.dk porte le x86_64 de
        la 9 et plus son i586.
        """
        db = _DB([_server(1, MUNI)],
                 media=[_media(), _media(id=8, name='Core 10',
                               relative_path='10/x86_64/media/core/release',
                               mageia_version='10')],
                 links=[(1, 7), (1, 8)])

        survey_release(db, '9', 'x86_64', status=_answers({MUNI: 404}))

        assert db.links == [(1, 8)]

    def test_every_medium_of_the_release_is_unlinked_at_once(self):
        """La release entière bascule, pas le média qui a échoué."""
        db = _DB([_server(1, MUNI)],
                 media=[_media(), _media(id=8, name='Core Updates',
                               relative_path='9/x86_64/media/core/updates')],
                 links=[(1, 7), (1, 8)])

        survey_release(db, '9', 'x86_64', status=_answers({MUNI: 404}))

        assert db.links == []


class TestTheQuestionIsAskedOnce:

    def test_a_second_medium_of_the_release_reuses_the_answer(self):
        """``media update`` synchronise quatre médias à la fois."""
        count = []
        db = _DB([_server(1, MUNI)], links=[(1, 7)])

        def status(url, timeout=10):
            count.append(url)
            return 200

        survey_release(db, '9', 'x86_64', status=status)
        survey_release(db, '9', 'x86_64', status=status)

        assert len(count) == 1

    def test_the_operator_can_ask_again(self):
        """``urpm server test`` redemande, c'est son intérêt."""
        count = []
        db = _DB([_server(1, MUNI)], links=[(1, 7)])

        def status(url, timeout=10):
            count.append(url)
            return 200

        survey_release(db, '9', 'x86_64', status=status)
        survey_release(db, '9', 'x86_64', status=status, force=True)

        assert len(count) == 2

    def test_the_memory_expires(self, monkeypatch):
        """``urpmd`` est un seul processus qui synchronise des semaines.

        Sans péremption, la première réponse qu'il obtient serait la
        dernière : un miroir qui purge la release plus tard, ou qui
        revient plus tard, ne serait plus jamais remarqué.
        """
        monkeypatch.setattr(archive_mod, 'SURVEY_MEMORY_SECONDS', 0)
        count = []
        db = _DB([_server(1, MUNI)], links=[(1, 7)])

        def status(url, timeout=10):
            count.append(url)
            return 200

        survey_release(db, '9', 'x86_64', status=status)
        survey_release(db, '9', 'x86_64', status=status)

        assert len(count) == 2

    def test_the_memory_is_per_release(self):
        db = _DB([_server(1, MUNI)],
                 media=[_media(), _media(id=8,
                               relative_path='10/x86_64/media/core/release',
                               mageia_version='10')],
                 links=[(1, 7), (1, 8)])
        asked = []

        def status(url, timeout=10):
            asked.append(url)
            return 200

        survey_release(db, '9', 'x86_64', status=status)
        survey_release(db, '10', 'x86_64', status=status)

        assert len(asked) == 2


# ──────────────────────────────────────────────────────────────────────
#  Ce que le sondage autorise à faire ensuite
# ──────────────────────────────────────────────────────────────────────

class TestRelocationActsOnTheSurvey:

    def test_a_release_everyone_still_serves_relocates_nothing(self):
        """Un paquet absent partout est un paquet absent.

        Avant, ce symptôme ajoutait des serveurs d'archive à un média
        qui n'avait rien à y lire.
        """
        asked = []
        db = _DB([_server(1, MUNI), _server(2, GARR)], links=[(1, 7), (2, 7)])

        moved = relocate_media(db, _media(),
                               fetch=lambda *a: asked.append(1) or [],
                               status=_answers({MUNI: 200, GARR: 200}))

        assert moved is None
        assert asked == []
        assert db.absences == {}

    def test_a_pool_partly_purged_is_pruned_and_said_so(self):
        """Il reste quelqu'un : la release n'a pas bougé, le parc si."""
        asked = []
        db = _DB([_server(1, MUNI), _server(2, GARR)], links=[(1, 7), (2, 7)])

        moved = relocate_media(db, _media(),
                               fetch=lambda *a: asked.append(1) or [],
                               status=_answers({MUNI: 404, GARR: 200}))

        assert moved.kind == RELOCATION_PRUNED
        assert moved.dropped == [MUNI]
        assert moved.servers == [GARR]
        assert asked == [], "l'API ne sait rien de plus que ce qu'on a mesuré"

    def test_the_api_is_only_asked_once_nobody_serves(self):
        db = _DB([_server(1, MUNI)], links=[(1, 7)])

        moved = relocate_media(db, _media(), fetch=lambda *a: [],
                               status=_answers({MUNI: 404, ARCHIVE_HOST: 200}))

        assert moved.kind == RELOCATION_ARCHIVED
        assert moved.servers == [ARCHIVE_HOST]
        assert moved.dropped == [MUNI]

    def test_an_archive_that_lacks_this_arch_is_not_linked(self):
        """Les deux archives portent le x86_64 de la 9, une seule son i586.

        Une racine d'archive est une donnée, mais ce qu'elle porte n'en
        est pas une : ça se demande.
        """
        db = _DB([_server(1, MUNI, base_path='/mageia/distrib')],
                 media=[_media(id=9, architecture='i586',
                               relative_path='9/i586/media/core/release')],
                 links=[(1, 9)])

        moved = relocate_media(db, _media(id=9, architecture='i586',
                                         relative_path='9/i586/media'
                                                       '/core/release'),
                               fetch=lambda *a: [],
                               status=_answers({ARCHIVE_HOST: 200}))

        assert moved.servers == [ARCHIVE_HOST]
        assert [s['host'] for s in db.servers if s['id'] != 1] \
            == [ARCHIVE_HOST]

    def test_an_archive_that_does_not_answer_is_kept(self):
        """Les deux racines sont le dernier recours qu'il y ait."""
        db = _DB([_server(1, MUNI)], links=[(1, 7)])

        moved = relocate_media(db, _media(), fetch=lambda *a: [],
                               status=_answers({MUNI: 404}, default=None))

        assert moved.kind == RELOCATION_ARCHIVED
        assert len(moved.servers) == 2


# ──────────────────────────────────────────────────────────────────────
#  Le verdict tient contre le maillage, en base réelle
# ──────────────────────────────────────────────────────────────────────

@pytest.fixture
def real_db():
    """Une vraie base SQLite : le maillage est du SQL, il se teste tel quel."""
    with tempfile.TemporaryDirectory(prefix="release_survey_") as tmp:
        db = PackageDatabase(db_path=Path(tmp) / "packages.db")
        try:
            yield db
        finally:
            db.close()


def _real_medium(db, name, relative_path, version='9', arch='x86_64'):
    return db.add_media(name=name, short_name=name.lower().replace(' ', '_'),
                        mageia_version=version, architecture=arch,
                        relative_path=relative_path, is_official=True,
                        allow_unsigned=False, enabled=True,
                        update_media=False, priority=50, url=None)


def _real_server(db, host):
    return db.add_server(name=host, protocol='https', host=host,
                         base_path='/mageia/distrib', is_official=True,
                         enabled=True, priority=50)


class TestTheMeshRespectsTheVerdict:

    def test_a_server_set_aside_is_not_re_linked(self, real_db):
        """Le maillage relie tout serveur officiel à tout média officiel.

        C'est la convention Mageia, et elle est fausse pour une release
        archivée : sans cette exception, le sync suivant remettait
        devant chaque téléchargement le miroir qui venait de refuser.
        """
        media_id = _real_medium(real_db, 'Core Release',
                                '9/x86_64/media/core/release')
        dead = _real_server(real_db, MUNI)
        alive = _real_server(real_db, GARR)
        real_db.record_release_absent(dead, '9', 'x86_64', 404)

        real_db.link_official_mesh()

        linked = {s['host'] for s in real_db.get_servers_for_media(media_id)}
        assert linked == {GARR}
        assert alive  # le maillage a bien fait son travail pour l'autre

    def test_the_verdict_is_per_release_and_arch(self, real_db):
        """Un miroir qui a purgé le i586 de la 9 garde le reste."""
        nine_64 = _real_medium(real_db, 'Core 9', '9/x86_64/media/core/release')
        nine_32 = _real_medium(real_db, 'Core 9 i586',
                               '9/i586/media/core/release', arch='i586')
        ten = _real_medium(real_db, 'Core 10', '10/x86_64/media/core/release',
                           version='10')
        server = _real_server(real_db, MUNI)
        real_db.record_release_absent(server, '9', 'i586', 404)

        real_db.link_official_mesh()

        def hosts(media_id):
            return {s['host'] for s in real_db.get_servers_for_media(media_id)}

        assert hosts(nine_64) == {MUNI}
        assert hosts(ten) == {MUNI}
        assert hosts(nine_32) == set()

    def test_clearing_it_lets_the_mesh_link_again(self, real_db):
        media_id = _real_medium(real_db, 'Core Release',
                                '9/x86_64/media/core/release')
        server = _real_server(real_db, MUNI)
        real_db.record_release_absent(server, '9', 'x86_64', 404)
        real_db.link_official_mesh()
        assert real_db.get_servers_for_media(media_id) == []

        real_db.clear_release_absent(server, '9', 'x86_64')
        real_db.link_official_mesh()

        assert [s['host'] for s in real_db.get_servers_for_media(media_id)] \
            == [MUNI]


class TestTheVerdictIsReadable:

    def test_it_says_what_refused_and_when(self, real_db):
        server = _real_server(real_db, MUNI)
        real_db.record_release_absent(server, '9', 'x86_64', 410)

        rows = real_db.list_release_absences('9', 'x86_64')

        assert len(rows) == 1
        assert rows[0]['host'] == MUNI
        assert rows[0]['http_code'] == 410
        assert rows[0]['checked_at'] > 0
        assert rows[0]['enabled'] == 1

    def test_recording_it_again_refreshes_the_date(self, real_db):
        """Ce qui dit à un lecteur l'âge du verdict."""
        server = _real_server(real_db, MUNI)
        real_db.record_release_absent(server, '9', 'x86_64', 404)
        first = real_db.list_release_absences()[0]['checked_at']

        real_db.record_release_absent(server, '9', 'x86_64', 403)
        again = real_db.list_release_absences()[0]

        assert len(real_db.list_release_absences()) == 1
        assert again['http_code'] == 403
        assert again['checked_at'] >= first

    def test_removing_a_server_takes_its_verdict_with_it(self, real_db):
        server = _real_server(real_db, MUNI)
        real_db.record_release_absent(server, '9', 'x86_64', 404)

        real_db.remove_server(MUNI)

        assert real_db.list_release_absences() == []

    def test_the_listing_says_the_server_serves_nothing_here(self, real_db,
                                                             capsys):
        """« Activé » pour un hôte qui ne porte plus rien, c'est le
        reproche d'origine : la table le disait disponible."""
        from urpm.cli.commands.server import cmd_server_list

        server = _real_server(real_db, MUNI)
        _real_server(real_db, GARR)
        real_db.record_release_absent(server, '9', 'x86_64', 404)

        cmd_server_list(type('A', (), {'all': False})(), real_db)

        out = capsys.readouterr().out
        assert "no Mageia 9" in out
        line = [ln for ln in out.splitlines() if GARR in ln][0]
        assert "enabled" in line


class TestTheProcessMemoryIsNotTheVerdict:

    def test_forgetting_the_surveys_does_not_forget_the_absences(self):
        """Le cache est une économie de requêtes, pas un état."""
        db = _DB([_server(1, MUNI)], links=[(1, 7)])
        survey_release(db, '9', 'x86_64', status=_answers({MUNI: 404}))

        forget_surveys()

        assert db.absences == {(1, '9', 'x86_64'): 404}
