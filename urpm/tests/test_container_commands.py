"""Toute ligne ``urpm`` fabriquée pour un conteneur doit être acceptée.

Deux commandes inventées ont vécu des mois dans le dépôt, chacune
échouant à chaque exécution sans que rien ne le dise.

``urpm q --qf '%{V}-%{R}' urpm-ng-core``, pour demander à une image
quelle version de urpm-ng-core ses médias offrent : ``q`` est l'alias
de ``search``, qui n'a pas de ``--qf``.  Sortie en 2, réponse lue comme
« aucun média ne le fournit », et une image dont le média portait le
paquet s'est vu répondre qu'il n'y avait rien à installer.

``urpm media add --custom <nom> <nom> file://…``, pour déclarer le
média local où une chaîne de builds dépose ses paquets : ``media add``
prend un seul argument positionnel, l'URL.  Trois pour un, argparse
répond « unrecognized arguments » et sort avant d'agir, donc le média
n'existait jamais et un paquet construit à l'étape N restait invisible
à l'étape N+1.

Les deux se voient en une ligne de test : faire passer chaque argv par
le vrai analyseur d'arguments.  C'est ce que fait ce fichier, sur
toutes les lignes que le dépôt fabrique, trouvées dans les sources
plutôt qu'énumérées à la main, pour que la prochaine n'y échappe pas.

Il vérifie aussi qu'une commande lancée sans personne au clavier reçoit
son drapeau non interactif quand elle en a un, puisque la nôtre, celle
du média local, ne le passait pas non plus.
"""

from __future__ import annotations

import ast
import contextlib
import io
import pathlib
from typing import List, Optional, Tuple

import pytest

REPO = pathlib.Path(__file__).resolve().parents[2]

#: Ce qui exécute une ligne de commande dans un conteneur.  Les deux
#: méthodes de :class:`~urpm.core.container.Container`, l'une rendant la
#: sortie, l'autre la laissant filer à l'écran.
RUNNERS = ("exec", "exec_stream")

#: Remplace un argument que la source calcule.  Les noms de médias, les
#: chemins et les paquets en sont, et leur valeur ne change rien à ce
#: que l'analyseur accepte.
PLACEHOLDER = "PLACEHOLDER"


def _container_argvs() -> List[Tuple[str, List[Optional[str]]]]:
    """Toutes les lignes ``urpm`` remises à un conteneur.

    Cherchées dans l'arbre des sources : une liste énumérée à la main
    laisserait passer la prochaine, qui est précisément le cas que ce
    fichier existe pour attraper.
    """
    found = []
    for path in sorted((REPO / "urpm").rglob("*.py")):
        if path.name.startswith("test_") or path.name.startswith("_self_"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not (isinstance(func, ast.Attribute)
                    and func.attr in RUNNERS):
                continue
            for arg in node.args:
                if not (isinstance(arg, ast.List) and arg.elts):
                    continue
                first = arg.elts[0]
                if not (isinstance(first, ast.Constant)
                        and first.value == "urpm"):
                    continue
                # A ``*expansion`` stands for zero or more arguments
                # the source computes, so it is left out rather than
                # stood in for: what matters is that everything spelled
                # out around it still parses.  ``media add`` with its
                # ``--version`` expanded away is exactly that case.
                items = [e.value if isinstance(e, ast.Constant) else None
                         for e in arg.elts
                         if not isinstance(e, ast.Starred)]
                where = f"{path.relative_to(REPO)}:{node.lineno}"
                found.append((where, items))
    return found


def _label(case) -> str:
    where, items = case
    return f"{where} {' '.join(i or '…' for i in items[1:])}"


ARGVS = _container_argvs()
IDS = [_label(c) for c in ARGVS]


def _parse(argv: List[str]):
    """Parse *argv* silently, returning ``(namespace, exit_code, text)``."""
    from urpm.cli.main import create_parser

    buffer = io.StringIO()
    try:
        with contextlib.redirect_stderr(buffer), \
                contextlib.redirect_stdout(buffer):
            return create_parser().parse_args(argv), None, ""
    except SystemExit as exit_:
        return None, exit_.code, buffer.getvalue().strip()


def _concrete(items: List[Optional[str]]) -> List[str]:
    """``argv`` with every computed argument replaced."""
    return [PLACEHOLDER if item is None else item for item in items]


def _verb_is_computed(items: List[Optional[str]]) -> bool:
    """Is one of the words naming the command itself computed?

    ``urpm media <verb> <name>`` is built from a loop over ``enable``
    and ``disable``: a placeholder there is refused for being a
    placeholder, not for being wrong, and only a refusal tells the two
    apart.  So this is asked after the parse, never before, and it is
    the only case allowed to go unchecked.
    """
    return any(item is None for item in items[1:3])


def test_the_repository_really_builds_some() -> None:
    """Guard the guard: an empty sweep would pass in silence."""
    assert len(ARGVS) >= 10


@pytest.mark.parametrize("case", ARGVS, ids=IDS)
def test_every_command_handed_to_a_container_parses(case) -> None:
    where, items = case
    argv = _concrete(items)

    namespace, code, text = _parse(argv[1:])

    # ``--help`` exits 0 on purpose: it is how the build chain asks an
    # older urpm whether it knows a flag before passing it.
    if "--help" in argv:
        assert code == 0, f"{where}: {text}"
        return
    if namespace is None and _verb_is_computed(items):
        pytest.skip(f"{where}: the verb itself is computed")
    assert namespace is not None, f"{where}: {text}"


@pytest.mark.parametrize("case", ARGVS, ids=IDS)
def test_a_command_with_a_non_interactive_switch_is_given_it(case) -> None:
    """Nobody is at the keyboard of a container.

    The rule is read off the parser rather than off a list kept here:
    a command that defines ``--auto`` is one that can stop and ask, so
    it gets it.  A command that defines none cannot, and is left alone.
    """
    where, items = case
    argv = _concrete(items)
    if "--help" in argv:
        return

    namespace, _code, _text = _parse(argv[1:])
    if namespace is None or not hasattr(namespace, "auto"):
        return

    assert namespace.auto is True, (
        f"{where}: this command can prompt, and nothing in a container "
        "will answer it; pass --auto")


class TestOurLinesStayInOrderWithOurChildrens:
    """Un journal lu avec ``| tee`` racontait l'histoire à l'envers.

    Python tamponne par blocs une sortie redirigée, là où un conteneur
    ou un scriptlet rpm écrit sur le même descripteur directement.  Tout
    ce qu'urpm disait atterrissait donc d'un bloc à la fin du fichier,
    après des sorties survenues bien plus tard : dans le journal d'une
    fabrication d'image, les deux phases et leurs avertissements
    arrivaient après les 1265 lignes du conteneur qu'elles annonçaient.
    """

    def test_a_redirected_stdout_is_line_buffered(self, tmp_path):
        """Mesuré de bout en bout : un enfant au milieu reste au milieu."""
        import subprocess
        import sys

        program = tmp_path / "ordered.py"
        program.write_text(
            "import subprocess, sys\n"
            "if not sys.stdout.isatty():\n"
            "    sys.stdout.reconfigure(line_buffering=True)\n"
            "print('ours: before')\n"
            "subprocess.run(['sh', '-c', 'echo childs: between'])\n"
            "print('ours: after')\n",
            encoding="utf-8")

        done = subprocess.run([sys.executable, "-I", str(program)],
                              capture_output=True, text=True, timeout=60)

        assert done.stdout.splitlines() == [
            "ours: before", "childs: between", "ours: after"]

    def test_the_cli_asks_for_it_before_it_says_anything(self):
        """Épinglé sur le code : après le premier ``print`` c'est trop tard.

        Et gardé dans un ``try``, parce qu'une sortie standard
        remplacée, ce que fait la suite de tests, n'a pas toujours de
        ``reconfigure`` et qu'aucune commande ne vaut d'échouer pour
        ça.
        """
        import ast
        import pathlib

        source = (REPO / "urpm/cli/main.py").read_text(encoding="utf-8")
        assert "line_buffering=True" in source

        tree = ast.parse(source)
        guarded = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Try)
            and "line_buffering" in ast.unparse(node)
        ]
        assert guarded, "the reconfigure call is not guarded"
