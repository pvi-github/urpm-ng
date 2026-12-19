"""Un miroir qui cale ne doit pas tenir toute la chaîne en otage.

Sur une mga9, release archivée, les miroirs vivants ont purgé l'arbre.
Ceux qui répondent 404 le disent ; ceux qui acceptent la connexion et
n'envoient rien ne disent rien du tout, trente secondes durant.

Quatre défauts se composaient pour donner le symptôme observé : des
téléchargements poussifs, un journal plein d'échecs, et aucune mention
du passage à l'archive.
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
    """Combien de fois ``download.py`` appelle *name*.

    Une mise de côté ou une écriture de réputation ne produit ni sortie
    ni échec quand elle manque : seul le source dit si l'appel est là.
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


class TestLeVoteSurLOuEstLArbre:
    """``all_refused`` décide si on part chercher l'archive."""

    def test_un_refus_vote_oui(self):
        assert _votes_on_the_tree(
            _err(DownloadErrorKind.HARD_HTTP, "HTTP 404", 404)) is True

    def test_un_délai_s_abstient(self):
        """Le défaut : il votait « non », et un seul suffisait."""
        assert _votes_on_the_tree(
            _err(DownloadErrorKind.TRANSIENT_NETWORK, "timeout")) is None

    def test_un_certificat_s_abstient_aussi(self):
        """Il parle de l'hôte, pas de ce que l'hôte porte."""
        assert _votes_on_the_tree(
            _err(DownloadErrorKind.PERMANENT_HOST, "cert")) is None

    def test_un_disque_plein_ne_parle_pas_des_miroirs(self):
        assert _votes_on_the_tree(
            _err(DownloadErrorKind.LOCAL_IO, "no space")) is None

    def test_sans_erreur_il_n_y_a_pas_de_voix(self):
        assert _votes_on_the_tree(None) is None

    def test_un_parc_de_délais_ne_fait_pas_un_refus_unanime(self):
        """Ce que calcule la boucle, reconstitué sur trois serveurs.

        Un 404 et deux silences : avant, ça donnait « pas tous
        refusé » et on ne regardait jamais l'archive.
        """
        votes = [v for v in (
            _votes_on_the_tree(_err(DownloadErrorKind.HARD_HTTP, "404", 404)),
            _votes_on_the_tree(_err(DownloadErrorKind.TRANSIENT_NETWORK)),
            _votes_on_the_tree(_err(DownloadErrorKind.TRANSIENT_NETWORK)),
        ) if v is not None]

        assert bool(votes) and all(votes)


class _DB:
    """Base minimale qui note ce qu'on lui écrit."""

    def __init__(self):
        self.stats = []
        self.failures = []

    def update_server_stats(self, server_id, **kw):
        self.stats.append((server_id, kw))

    def record_server_failure(self, server_id, category, detail=None):
        self.failures.append((server_id, category, detail))


@pytest.fixture
def downloader():
    """Un téléchargeur dont seul le tri des serveurs nous intéresse."""
    import threading

    instance = Downloader.__new__(Downloader)
    instance.db = _DB()
    instance._server_slots_lock = threading.Lock()
    instance._unusable_servers = set()
    instance.relocations = []
    return instance


class TestLeMiroirQuiCaleSortDuParc:

    @staticmethod
    def _servers():
        return [{'id': 1, 'name': 'fr2', 'host': 'fr2.rpmfind.net'},
                {'id': 2, 'name': 'autre', 'host': 'autre.example'}]

    def test_il_est_écarté_pour_le_reste_du_run(self, downloader):
        downloader._stop_using(self._servers()[0], "no answer")

        assert downloader._unusable_servers == {1}
        assert [s['id'] for s in downloader._usable(self._servers())] == [2]

    def test_l_écarter_ne_vide_jamais_le_parc(self, downloader):
        """Sinon le médium remonte « aucun serveur configuré »."""
        for server in self._servers():
            downloader._stop_using(server, "no answer")

        assert len(downloader._usable(self._servers())) == 2

    def test_c_est_dit_une_fois_pas_une_fois_par_fichier(self, downloader,
                                                         caplog):
        import logging

        with caplog.at_level(logging.WARNING, logger="urpm.core.download"):
            for _ in range(3):
                downloader._stop_using(self._servers()[0], "no answer")

        said = [r for r in caplog.records
                if "rest of this run" in r.getMessage()]
        assert len(said) == 1

    def test_un_serveur_sans_identité_est_ignoré(self, downloader):
        downloader._stop_using({'name': 'inconnu'}, "no answer")

        assert downloader._unusable_servers == set()

    def test_la_boucle_l_écarte_quand_les_essais_sont_épuisés(self):
        """Le câblage, lu dans le source.

        La méthode existait déjà pour les certificats ; ce qui manquait
        était l'appel depuis la branche « plus d'essais ».
        """
        assert _calls_in_download("_stop_using") >= 2


class TestLaRéputationEnregistreEnfinLeRéseau:
    """La catégorie existait, pesait 5, et n'avait aucun appelant."""

    def test_la_catégorie_réseau_a_un_poids(self):
        from urpm.core.db.server import REPUTATION_WEIGHTS

        assert REPUTATION_WEIGHTS["network"] > 0

    def test_la_boucle_de_téléchargement_l_écrit(self):
        """Lue dans le source : seule façon de constater un appelant.

        Faire tourner la boucle demanderait un faux libcurl ; ce qui
        manquait n'était pas le comportement mais l'appel lui-même.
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


class TestLaBasculeVersLArchiveSeDit:

    def test_le_téléchargeur_retient_ce_qu_il_a_déplacé(self, downloader,
                                                        monkeypatch):
        """``_retry_what_moved_away`` jetait la réponse de relocate_media."""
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

    def test_la_phrase_nomme_la_release_et_le_nouvel_hôte(self):
        from urpm.cli.helpers.relocation import relocation_lines
        from urpm.core.archive import RELOCATION_ARCHIVED, Relocation

        lines = relocation_lines(Relocation(
            kind=RELOCATION_ARCHIVED, release="9",
            servers=["ftp.acc.umu.se"]))

        assert len(lines) == 1
        assert "9" in lines[0] and "umu.se" in lines[0]

    def test_sans_déplacement_il_n_y_a_rien_à_dire(self):
        from urpm.cli.helpers.relocation import relocation_lines

        assert relocation_lines(None) == []

    def test_les_deux_chemins_partagent_la_formulation(self):
        """`media update` et le téléchargement doivent dire pareil."""
        from urpm.cli.commands import media
        from urpm.cli.helpers import relocation

        assert media._relocation_lines is relocation.relocation_lines
