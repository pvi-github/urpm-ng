"""Où ``urpm image`` va chercher urpm-ng-core, et pourquoi.

``urpm image update mga9-32`` s'arrêtait sur « no urpm-ng to install:
no local build matches this target, and no configured media covers
it », alors que le média MageiaBiz Urpm-NG de l'image portait
``urpm-ng-core-0.9.14-35.mga9`` et venait d'être synchronisé trois
lignes plus haut.

Deux défauts se cumulaient, et aucun test ne couvrait l'arbre de
décision lui-même.

La sonde qui dit si un média de la cible fournit le paquet demandait
``urpm q --qf '%{V}-%{R}' urpm-ng-core``.  ``q`` est l'alias de
``search``, qui n'a pas de ``--qf`` : la commande sortait en 2 sur
toutes les images jamais construites, et la réponse était toujours
« aucun média ne le fournit ».

Et l'arbre ne consultait le média de la cible que dans la branche « il
y a un build local ».  Sans build local il sautait directement au
média de l'hôte, dont la détection ne regardait que le premier serveur
du média et abandonnait si celui-là n'avait pas de nom d'hôte, ce qui
est le cas d'un miroir local en ``file://``.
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
#  L'arbre de décision
# ──────────────────────────────────────────────────────────────────────

class TestTheRuleTree:

    def test_a_standalone_target_takes_the_local_build(self, a_local_build):
        """Règle 1 : rien ne fournit le paquet là-bas, le build entre."""
        assert _decide(local_rpm=a_local_build) == SOURCE_LOCAL

    def test_a_target_with_media_keeps_them_without_a_tty(self,
                                                          a_local_build):
        """Règle 2, en non interactif : le média de la cible gagne."""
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
        """Une version connue et plus récente côté média clôt la question."""
        asked = []
        monkeypatch.setattr(mod, "_confirm_local_over_media",
                            lambda *_a: asked.append(True) or True)

        assert _decide(local_rpm=a_local_build, target_has_media=True,
                       target_media_version="0.9.14-42",
                       non_interactive=False) == "keep_media"
        assert asked == []

    def test_no_local_build_and_the_target_has_media(self):
        """Règle 3, le défaut : l'image sait se servir elle-même.

        C'est le cas du rapport.  La mise à jour qui suit installe le
        paquet depuis le média de l'image, et il n'y a rien de
        spécifique à faire ici.
        """
        assert _decide(target_has_media=True) == "keep_media"

    def test_no_local_build_and_no_media_anywhere_is_said_plainly(self):
        with pytest.raises(mod._NoLocalMatchError):
            _decide()

    def test_the_host_media_is_the_last_resort(self, monkeypatch):
        """Règle 4 : rien en local, rien dans la cible, mais l'hôte sert."""
        monkeypatch.setattr(mod, "_target_media_reachable",
                            lambda *_a: True)

        assert _decide(host_media={"name": "MageiaBiz Urpm-NG"}) \
            == SOURCE_MEDIA

    def test_a_host_media_that_does_not_cover_the_target_is_refused(
            self, monkeypatch):
        """Un dépôt peut publier 10/x86_64 et rien pour 9/aarch64."""
        monkeypatch.setattr(mod, "_target_media_reachable",
                            lambda *_a: False)

        with pytest.raises(mod._NoLocalMatchError):
            _decide(host_media={"name": "MageiaBiz Urpm-NG"})


class TestTheForcedArms:
    """``--urpm-ng-source`` court-circuite l'arbre."""

    def test_local_forced_without_a_local_build_is_refused(self):
        with pytest.raises(mod._NoLocalMatchError):
            _decide(requested=SOURCE_LOCAL)

    def test_media_forced_wins_over_the_target_own_media(self):
        """L'opérateur a demandé celui de l'hôte, il l'obtient."""
        assert _decide(requested=SOURCE_MEDIA, target_has_media=True,
                       host_media={"name": "x"}) == SOURCE_MEDIA


# ──────────────────────────────────────────────────────────────────────
#  La sonde posée au conteneur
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
        """Le défaut d'origine, épinglé là où il est né.

        ``urpm q --qf …`` sortait en 2 depuis toujours parce que
        ``search`` n'a pas de ``--qf``.  Une commande fabriquée pour un
        conteneur doit passer le vrai analyseur d'arguments.
        """
        import contextlib
        import io

        from urpm.cli.main import create_parser

        container = _FakeContainer()
        mod._container_media_provides_urpm_ng(container, "cid")
        argv = container.commands[0][1:]  # sans « urpm »

        buffer = io.StringIO()
        with contextlib.redirect_stderr(buffer), \
                contextlib.redirect_stdout(buffer):
            create_parser().parse_args(argv)


# ──────────────────────────────────────────────────────────────────────
#  Le média de l'hôte, et le serveur qui est derrière
# ──────────────────────────────────────────────────────────────────────

class _FakeDB:
    """Les médias portant urpm-ng-core, et leurs serveurs."""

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
        """Le défaut exact du rapport.

        Le ``urpm-ng-core`` le plus récent de l'hôte était dans un
        média dont l'unique serveur est un répertoire local, sans nom
        d'hôte : la détection prenait ce serveur-là, voyait un hôte
        vide et rendait « aucun média pour cette cible », alors qu'un
        autre média avec un miroir portait le paquet.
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
