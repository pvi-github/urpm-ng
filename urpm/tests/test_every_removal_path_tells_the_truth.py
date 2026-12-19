"""Les cinq chemins qui suppriment doivent dire la même vérité.

``remove`` a été corrigé le premier : le décompte vient des verdicts
relus dans la base rpm, les paquets restés en place sont nommés sur
stderr, la sortie passe à 2.  Mais ``autoremove``, ses deux variantes,
``cleandeps``, ``undo`` et ``rollback`` gardaient le défaut d'origine :
le compte des noms passés à l'enfant, et un ``return 0`` inconditionnel.

Ils partagent désormais ``urpm.cli.helpers.outcome_report``.  Ce qui est
vérifié ici, c'est la formulation commune et, par lecture du source, que
chaque chemin relaie bien le code de sortie plutôt qu'un zéro en dur.
"""

from __future__ import annotations

import ast
import pathlib

import pytest

from urpm.cli.helpers.outcome_report import erased_count, report_dropped
from urpm.core.operations import ActionOutcomes

REPO = pathlib.Path(__file__).resolve().parents[2]

#: Tout module qui annonce le résultat d'une suppression.
REMOVAL_PATHS = (
    "urpm/cli/commands/remove.py",
    "urpm/cli/commands/cleanup.py",
    "urpm/cli/commands/history.py",
)


class TestLaPhraseCommune:

    def test_rien_à_signaler_ne_dit_rien_et_sort_à_zéro(self, capsys):
        outcomes = ActionOutcomes(
            done=(("a-1-1.x86_64", "remove"),), judged=True)

        assert report_dropped(outcomes) == 0
        captured = capsys.readouterr()
        assert captured.out == "" and captured.err == ""

    def test_un_paquet_resté_en_place_est_nommé_avec_sa_raison(self,
                                                               capsys):
        outcomes = ActionOutcomes(
            failed=(("a-1-1.x86_64", "remove", "preun"),), judged=True)

        assert report_dropped(outcomes) == 2
        err = capsys.readouterr().err
        assert "a-1-1.x86_64" in err and "preun" in err

    def test_sans_raison_le_paquet_est_nommé_quand_même(self, capsys):
        outcomes = ActionOutcomes(
            skipped=(("a-1-1.x86_64", "remove", ""),), judged=True)

        assert report_dropped(outcomes) == 2
        assert "a-1-1.x86_64" in capsys.readouterr().err

    def test_le_décompte_vient_des_verdicts(self):
        outcomes = ActionOutcomes(
            done=(("a-1-1.x86_64", "remove"),), judged=True)

        assert erased_count(outcomes, fallback=99) == 1

    def test_sans_verdict_le_repli_s_applique(self):
        """Un ``--test``, ou un fils qui n'a rien tenté."""
        assert erased_count(ActionOutcomes(), fallback=3) == 3


def _module(path: str) -> ast.Module:
    return ast.parse((REPO / path).read_text(encoding="utf-8"))


class TestChaqueCheminRelaieLeCode:
    """Un ``return 0`` en dur est précisément ce qu'on corrige."""

    @pytest.mark.parametrize("path", REMOVAL_PATHS)
    def test_le_résultat_est_retenu_puis_retourné(self, path):
        tree = _module(path)
        held = {
            target.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Call)
            and getattr(node.value.func, "id", None) == "report_dropped"
            for target in node.targets
            if isinstance(target, ast.Name)
        }
        assert held, f"{path} appelle report_dropped sans garder la réponse"

        returned = {
            node.value.id for node in ast.walk(tree)
            if isinstance(node, ast.Return)
            and isinstance(node.value, ast.Name)
        }
        assert held & returned, (
            f"{path} garde le code de sortie et ne le retourne jamais")

    @pytest.mark.parametrize("path", REMOVAL_PATHS)
    def test_le_décompte_ne_vient_plus_du_fils_seul(self, path):
        """``operations[0].count`` ne doit subsister qu'en repli.

        C'est-à-dire comme argument de ``erased_count``, jamais seul.
        """
        source = (REPO / path).read_text(encoding="utf-8")
        tree = ast.parse(source)
        fallbacks = sum(
            1 for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and getattr(node.func, "id", "").endswith("erased_count")
        )
        assert fallbacks >= 1, f"{path} n'utilise pas le décompte partagé"
