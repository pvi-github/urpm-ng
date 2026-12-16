"""Un média personnalisé sans version dans son URL tombe dans le bon seau.

``urpm build --image mga11-64 spec1 spec2`` s'est arrêté sur ::

    Erreur : Ambiguous media configuration: both 11 and cauldron media
    are enabled. Use 'urpm config version-mode <system|cauldron>' to
    choose.

Une chaîne de builds crée un média local pour y déposer ses paquets, et
ce média était étiqueté avec le *numéro* de la release de la machine.
Dans une image cauldron, les médias officiels sont étiquetés
``cauldron`` et la machine s'annonce ``11`` : le média local arrivait
donc seul de son côté, la configuration devenait ambiguë, et plus rien
ne se résolvait.  Les deux specs ont échoué sur l'installation de leurs
BuildRequires, sans que rien ne nomme le média fautif.

Le numéro était faux pour une deuxième raison : sur une racine
étrangère, la release de cette machine-ci ne dit rien de l'arbre qu'on
configure.

Donc les médias déjà là répondent les premiers : ce sont eux que la
résolution comparera à cette ligne, et une release sur laquelle ils
s'accordent est le seau où elle va.  Ce sont aussi les seuls à pouvoir
répondre dans un chroot qui n'a pas encore de fichier de release, ce
qui est le cas de tout chroot tant que ``mageia-release-common`` n'y
est pas installé.
"""

from __future__ import annotations

import pytest

from urpm.cli.commands.media import _release_of_this_database


class _DB:
    """Juste ce que la fonction lit."""

    def __init__(self, media=(), urpm_root=None):
        self._media = list(media)
        self.urpm_root = urpm_root

    def list_media(self):
        return list(self._media)


def _medium(version, enabled=1, name="m"):
    return {'name': name, 'mageia_version': version, 'enabled': enabled}


class TestTheMediaAlreadyThereAnswerFirst:

    def test_a_cauldron_database_tags_cauldron(self):
        """Le cas du rapport, en un test."""
        db = _DB([_medium('cauldron', name='Core Release'),
                  _medium('cauldron', name='Core Updates')])

        assert _release_of_this_database(db) == 'cauldron'

    def test_a_numeric_database_tags_that_number(self):
        db = _DB([_medium('9'), _medium('9')])

        assert _release_of_this_database(db) == '9'

    def test_a_disabled_medium_does_not_vote(self):
        """Seuls les médias activés comptent, comme pour la résolution.

        Une image cauldron porte cinquante-huit médias désactivés et
        deux activés ; ce sont les deux qui décident.
        """
        db = _DB([_medium('cauldron', enabled=1),
                  _medium('10', enabled=0),
                  _medium('9', enabled=0)])

        assert _release_of_this_database(db) == 'cauldron'

    def test_a_placeholder_does_not_vote(self):
        """``unknown`` est ce qu'écrit la migration d'un média illisible."""
        db = _DB([_medium('cauldron'), _medium('unknown')])

        assert _release_of_this_database(db) == 'cauldron'

    @pytest.mark.parametrize("media", [
        (),                                  # une base toute neuve
        (_medium('9'), _medium('cauldron')),  # deux seaux, aucun accord
    ])
    def test_without_an_agreement_the_system_answers(self, media, monkeypatch):
        """Et son identité, jamais son numéro."""
        from urpm.cli.commands import media as media_mod

        monkeypatch.setattr("urpm.core.config.get_system_identity",
                            lambda root=None: 'cauldron')

        assert _release_of_this_database(_DB(media)) == 'cauldron'

    def test_the_root_is_asked_before_this_machine(self, monkeypatch):
        """Une racine étrangère ne se tague pas avec la release d'ici."""
        asked = []

        def identity(root=None):
            asked.append(root)
            return 'cauldron' if root == '/mnt/chroot' else '10'

        monkeypatch.setattr("urpm.core.config.get_system_identity", identity)

        assert _release_of_this_database(_DB(urpm_root='/mnt/chroot')) \
            == 'cauldron'
        assert asked[0] == '/mnt/chroot'

    def test_a_chroot_that_cannot_say_falls_back_here(self, monkeypatch):
        """Un chroot sans fichier de release, ce qu'est tout chroot neuf."""
        monkeypatch.setattr(
            "urpm.core.config.get_system_identity",
            lambda root=None: None if root else '10')

        assert _release_of_this_database(_DB(urpm_root='/mnt/fresh')) == '10'

    def test_nothing_anywhere_is_an_empty_string(self, monkeypatch):
        """Et pas ``None``, que le générateur de noms prendrait mal."""
        monkeypatch.setattr("urpm.core.config.get_system_identity",
                            lambda root=None: None)

        assert _release_of_this_database(_DB()) == ''
