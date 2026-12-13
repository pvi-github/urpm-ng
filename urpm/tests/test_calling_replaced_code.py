"""Du code neuf qui appelle des objets plus vieux que lui.

Une mise à jour d'urpm-ng par urpm-ng remplace ses propres fichiers
pendant la transaction.  À partir du commit le processus porte deux
générations : les modules déjà importés sont les anciens, en mémoire,
et ceux importés ensuite sont lus sur le disque neuf.  Les objets
gardent leur ancienne classe, le code qui les appelle est neuf.

C'est ainsi qu'une transaction validée et enregistrée a fini sur ::

    PackageOperations.hooks_triggered_by() takes 2 positional
    arguments but 3 were given

parce que l'appelant neuf passait un argument que la classe de 0.9.13
n'avait pas encore.  Rien dans l'ancienne version ne pouvait l'éviter :
c'est la nouvelle qui écrit l'appel, donc c'est elle qui doit s'adapter.

Ce fichier épingle les deux moitiés de la correction.  L'adaptation,
qui n'offre que des mots-clés et dit lesquels elle a retirés.  Et la
dégradation, parce qu'une règle qui se restreint par commande ne peut
pas être évaluée honnêtement quand la commande est inconnue : elle est
alors rapportée et non exécutée.

La signature de 0.9.13 est reproduite telle quelle, à un seul
paramètre, pour que le cas réel soit joué et pas raconté.  Et la
dernière classe du fichier ne la reproduit même pas : elle sort
l'arbre 0.9.13 de l'historique, l'écrase par l'arbre courant comme le
fait rpm, et appelle pour de bon dans un interpréteur à part.  C'est
elle qui a trouvé les trois défauts que la simple adaptation des
arguments ne couvrait pas, tous de la même famille : du code neuf qui
lit un nom neuf dans un *module* resté ancien.
"""

from __future__ import annotations

import ast
import inspect
import pathlib
import shutil
import subprocess
import sys
from typing import List

import pytest

from urpm.core import mixed_code
from urpm.core.hooks import Action, Hook, Moment, TriggeredHook
from urpm.core.mixed_code import (
    call_with_known_arguments, method_of, reported_instead_of_acted,
)
from urpm.cli.helpers import hook_report

REPO = pathlib.Path(__file__).resolve().parents[2]


# ──────────────────────────────────────────────────────────────────────
#  Les deux faux objets : une classe d'avant, une classe d'aujourd'hui
# ──────────────────────────────────────────────────────────────────────

def _rule(identifier="declared-restarts", action=Action.REPORT,
          on=frozenset(), moment=Moment.ON_COMPLETION):
    return Hook(identifier=identifier, watch="restart-on-completion",
                action=action, on=on, moment=moment)


def _triggered(hook=None, subjects=("urpm-dbus",)):
    return TriggeredHook(hook or _rule(), frozenset(subjects))


class OpsOf0913:
    """``PackageOperations`` telle qu'elle était en 0.9.13.

    Un seul paramètre, exactement comme
    ``git show 0.9.13:urpm/core/operations.py``.
    """

    def __init__(self, triggered=None):
        self._triggered = list(triggered or [_triggered()])
        self.asked_with = []
        self.acted_on = None
        self.db = _Db()

    def hooks_triggered_by(self, transaction_id) -> List[TriggeredHook]:
        self.asked_with.append(transaction_id)
        return list(self._triggered)

    def run_hooks(self, triggered):
        self.acted_on = list(triggered)
        return [(entry, []) for entry in self.acted_on]


class OpsOfToday:
    """La même, avec les deux paramètres ajoutés depuis."""

    def __init__(self, triggered=None):
        self._triggered = list(triggered or [_triggered()])
        self.asked_with = []
        self.acted_on = None
        self.db = _Db()

    def hooks_triggered_by(self, transaction_id, operation="", moment=""):
        self.asked_with.append((transaction_id, operation, moment))
        if moment and moment != Moment.ON_COMPLETION:
            return []
        return list(self._triggered)

    def run_hooks(self, triggered):
        self.acted_on = list(triggered)
        return [(entry, []) for entry in self.acted_on]


class _Db:
    def __init__(self):
        self.deferred = []

    def record_deferred_action(self, *a, **kw):
        self.deferred.append((a, kw))
        return len(self.deferred)


# ──────────────────────────────────────────────────────────────────────
#  L'adaptation
# ──────────────────────────────────────────────────────────────────────

class TestCallWithKnownArguments:

    def test_a_keyword_the_callable_ignores_is_dropped_and_named(self):
        ops = OpsOf0913()

        result, dropped = call_with_known_arguments(
            ops.hooks_triggered_by, 7, operation="install")

        assert ops.asked_with == [7]
        assert dropped == {"operation"}
        assert len(result) == 1

    def test_a_keyword_the_callable_knows_is_passed(self):
        ops = OpsOfToday()

        result, dropped = call_with_known_arguments(
            ops.hooks_triggered_by, 7, operation="install")

        assert ops.asked_with == [(7, "install", "")]
        assert dropped == frozenset()
        assert len(result) == 1

    def test_a_callable_taking_kwargs_is_offered_everything(self):
        seen = {}

        def anything(transaction_id, **kw):
            seen.update(kw)
            return "done"

        result, dropped = call_with_known_arguments(
            anything, 1, operation="install", moment="after-exit")

        assert result == "done"
        assert dropped == frozenset()
        assert seen == {"operation": "install", "moment": "after-exit"}

    def test_an_unreadable_signature_is_offered_everything(self,
                                                           monkeypatch):
        """Un appelable dont la signature ne se lit pas répond pour lui.

        Certaines fonctions C n'ont pas de signature introspectable.
        Retirer tous les mots-clés dans ce cas transformerait une
        incompatibilité supposée en appel appauvri à coup sûr.
        """
        def refuse(_func):
            raise ValueError("no signature")

        monkeypatch.setattr(inspect, "signature", refuse)
        ops = OpsOfToday()

        _result, dropped = call_with_known_arguments(
            ops.hooks_triggered_by, 7, operation="install")

        assert dropped == frozenset()
        assert ops.asked_with == [(7, "install", "")]

    def test_a_positional_argument_is_never_dropped(self):
        """Le contrat, c'est le positionnel.

        Tronquer la liste changerait quelle valeur arrive dans quel
        paramètre, donc l'incompatibilité remonte au lieu d'être
        maquillée.
        """
        with pytest.raises(TypeError):
            call_with_known_arguments(OpsOf0913().hooks_triggered_by, 7, 8)


class TestMethodOf:

    def test_a_method_that_exists_comes_back(self):
        ops = OpsOfToday()
        assert method_of(ops, "run_hooks") == ops.run_hooks

    def test_a_method_that_does_not_exist_is_none(self, caplog):
        assert method_of(OpsOfToday(), "migrate_everything") is None
        assert "has no migrate_everything" in caplog.text


class TestCodeFingerprint:

    def test_it_sees_the_tree_it_is_given(self, tmp_path):
        (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
        before = mixed_code.code_fingerprint(tmp_path)
        (tmp_path / "a.py").write_text("x = 2222\n", encoding="utf-8")

        assert mixed_code.code_fingerprint(tmp_path) != before

    def test_its_default_root_is_our_own_code(self):
        assert mixed_code.CODE_ROOT.name == "urpm"
        assert len(mixed_code.code_fingerprint()) > 50


# ──────────────────────────────────────────────────────────────────────
#  La dégradation
# ──────────────────────────────────────────────────────────────────────

class TestReportedInsteadOfActed:

    def test_a_rule_restricting_itself_is_demoted(self):
        entry = _triggered(_rule(identifier="urpmi-config",
                                 action=Action.SYNC_URPMI_CONFIG,
                                 on=frozenset({"distupgrade"})))

        demoted, = reported_instead_of_acted([entry])

        assert demoted.hook.action == Action.REPORT
        assert demoted.hook.identifier == "urpmi-config"
        assert demoted.subjects == entry.subjects

    def test_a_rule_restricting_nothing_is_untouched(self):
        entry = _triggered(_rule(action=Action.RESTART_SERVICE))

        assert reported_instead_of_acted([entry]) == [entry]

    def test_a_reporting_rule_is_returned_as_it_is(self):
        entry = _triggered(_rule(action=Action.REPORT,
                                 on=frozenset({"install"})))

        assert reported_instead_of_acted([entry]) == [entry]


# ──────────────────────────────────────────────────────────────────────
#  Le cas réel, bout en bout
# ──────────────────────────────────────────────────────────────────────

class TestTheTailSurvivesAnOlderObject:

    def test_the_rules_are_applied_instead_of_raising(self, capsys):
        """Le défaut, en un test.

        Avant, cet appel levait ``TypeError`` et la queue post-commit
        sautait, dont le marquage des dépendances.
        """
        ops = OpsOf0913()

        hook_report.run_post_operation_hooks(ops, 42, "install")

        # Deux fois : les règles immédiates, puis les différées.
        assert ops.asked_with == [42, 42]
        assert ops.acted_on is not None
        assert "urpm-dbus" in capsys.readouterr().out

    def test_a_restricted_rule_is_reported_not_run(self, capsys):
        entry = _triggered(_rule(identifier="urpmi-config",
                                 action=Action.SYNC_URPMI_CONFIG,
                                 on=frozenset({"distupgrade"})),
                           subjects=())
        ops = OpsOf0913([entry])

        hook_report.run_post_operation_hooks(ops, 42, "install")

        acted, = ops.acted_on
        assert acted.hook.action == Action.REPORT
        out = capsys.readouterr().out
        assert "urpmi-config" in out
        assert "sync-urpmi-config" in out

    def test_nothing_is_said_when_nothing_was_lost(self, capsys):
        """Une seule règle non restreinte : rien à expliquer."""
        ops = OpsOf0913([_triggered(_rule(action=Action.RESTART_SERVICE))])

        hook_report.run_post_operation_hooks(ops, 42, "install")

        assert "replaced while this operation ran" not in \
            capsys.readouterr().out

    def test_an_object_without_the_method_at_all_is_survived(self, caplog):
        class Ops:
            db = _Db()

        hook_report.run_post_operation_hooks(Ops(), 42, "install")

        assert "has no hooks_triggered_by" in caplog.text

    def test_todays_object_is_called_in_full(self, capsys):
        ops = OpsOfToday()

        hook_report.run_post_operation_hooks(ops, 42, "install")

        assert (42, "install", "") in ops.asked_with
        assert "replaced while this operation ran" not in \
            capsys.readouterr().out


class TestDeferringNeedsTheMoment:

    def test_an_object_that_knows_no_moment_defers_nothing(self, caplog):
        """Ici un mot-clé retiré change le *sens* de la réponse.

        Sans ``moment``, ce qui revient est la liste des règles
        immédiates, déjà exécutées quelques lignes plus haut.  Les
        différer les exécuterait toutes une seconde fois.
        """
        ops = OpsOf0913()

        lines = hook_report.defer_post_exit_actions(ops, 42, "install")

        assert lines == []
        assert ops.db.deferred == []
        assert "knows no deferred rules" in caplog.text

    def test_todays_object_is_asked_for_the_deferred_moment(self):
        ops = OpsOfToday()

        hook_report.defer_post_exit_actions(ops, 42, "install")

        assert (42, "install", Moment.AFTER_EXIT) in ops.asked_with


# ──────────────────────────────────────────────────────────────────────
#  Les gardes mécaniques
# ──────────────────────────────────────────────────────────────────────

#: Les méthodes que la queue post-commit appelle sur un objet construit
#: avant elle.  Toute nouvelle entrée ici doit passer par
#: :mod:`urpm.core.mixed_code`.
POST_COMMIT_METHODS = {
    "hooks_triggered_by", "run_hooks", "packages_behind_hooks",
}

#: Les fichiers qui appellent ces méthodes.  Un appel direct y est un
#: retour du défaut : il travaille sur l'objet tel qu'il est en mémoire
#: en supposant la signature du disque.
POST_COMMIT_CALLERS = (
    "urpm/cli/helpers/hook_report.py",
    "urpm/dbus/service.py",
    "urpm/core/distupgrade/stages_4_5.py",
)


class TestNoCallerSkipsTheAdapter:

    @pytest.mark.parametrize("relpath", POST_COMMIT_CALLERS)
    def test_the_post_commit_methods_are_never_called_directly(self,
                                                               relpath):
        tree = ast.parse((REPO / relpath).read_text(encoding="utf-8"))
        direct = [node.func.attr
                  for node in ast.walk(tree)
                  if isinstance(node, ast.Call)
                  and isinstance(node.func, ast.Attribute)
                  and node.func.attr in POST_COMMIT_METHODS]

        assert direct == [], (
            f"{relpath} calls {direct} on the object as it is in memory; "
            "go through urpm.core.mixed_code so a class older than this "
            "file is still callable")


class TestTheDisciplineThatMakesItWork:
    """Ce qui s'ajoute à la queue post-commit s'ajoute avec un défaut.

    L'adaptation ne sait retirer qu'un mot-clé.  Elle ne rattrape ni un
    paramètre positionnel ajouté, ni le sens d'un paramètre existant
    qui change.  La table ci-dessous est donc le contrat : le préfixe
    positionnel est figé, et tout le reste porte une valeur par défaut.
    """

    #: ``méthode -> paramètres positionnels obligatoires``, self exclu.
    REQUIRED = {
        "hooks_triggered_by": ["transaction_id"],
        "run_hooks": ["triggered"],
        "packages_behind_hooks": ["transaction_id", "triggered"],
    }

    @pytest.mark.parametrize("name", sorted(REQUIRED))
    def test_only_the_recorded_prefix_is_required(self, name):
        from urpm.core.operations import PackageOperations

        parameters = list(
            inspect.signature(getattr(PackageOperations, name)).parameters
            .values())[1:]  # self
        required = [p.name for p in parameters
                    if p.default is inspect.Parameter.empty
                    and p.kind is not inspect.Parameter.VAR_KEYWORD
                    and p.kind is not inspect.Parameter.VAR_POSITIONAL]

        assert required == self.REQUIRED[name]

    @pytest.mark.parametrize("cls_name", ["OperationOutcome",
                                          "TriggeredHook"])
    def test_what_travels_with_a_rule_only_grows_with_defaults(self,
                                                               cls_name):
        """Les objets que la vieille méthode construit avec le code neuf.

        Le corps de 0.9.13 importe ``hooks`` paresseusement, donc il
        instancie ces classes-là, neuves, avec ses arguments d'alors.
        Un champ ajouté sans défaut casserait l'appel de l'intérieur.
        """
        import dataclasses
        from urpm.core import hooks

        fields = dataclasses.fields(getattr(hooks, cls_name))
        without_default = [f.name for f in fields
                           if f.default is dataclasses.MISSING
                           and f.default_factory is dataclasses.MISSING]

        assert without_default == {
            "OperationOutcome": [],
            "TriggeredHook": ["hook"],
        }[cls_name]

    def test_hooks_for_still_takes_two_arguments(self):
        """Appelé par le corps de 0.9.13 avec deux arguments."""
        from urpm.core.hooks import hooks_for

        parameters = list(inspect.signature(hooks_for).parameters.values())
        required = [p.name for p in parameters
                    if p.default is inspect.Parameter.empty]

        assert required == ["outcome", "hooks"]


# ──────────────────────────────────────────────────────────────────────
#  Le scénario entier, joué
# ──────────────────────────────────────────────────────────────────────

#: La dernière version dont la signature n'avait qu'un paramètre, donc
#: le point de départ qui a produit le rapport de terrain.  Son arbre
#: est sorti de l'historique : une imitation écrite à la main ne
#: trouverait que les écarts auxquels on a déjà pensé.
OLDEST_SUPPORTED_TAG = "0.9.13"

PROBE = pathlib.Path(__file__).parent / "_self_upgrade_probe.py"


def _old_tree(tag: str, into: pathlib.Path):
    """Extraire ``urpm/`` d'une étiquette, ou passer le test."""
    if shutil.which("git") is None or shutil.which("rsync") is None:
        pytest.skip("git et rsync sont nécessaires pour rejouer la montée")
    archive = into / "tree.tar"
    done = subprocess.run(
        ["git", "archive", "-o", str(archive), tag, "urpm"],
        cwd=REPO, capture_output=True, text=True)
    if done.returncode != 0:
        pytest.skip(f"l'étiquette {tag} n'est pas dans ce dépôt")
    extracted = into / "old"
    extracted.mkdir()
    subprocess.run(["tar", "-xf", str(archive), "-C", str(extracted)],
                   check=True)
    return extracted / "urpm"


class TestARealSelfUpgrade:
    """0.9.13 en mémoire, l'arbre courant sur le disque, et un appel.

    Ce que le processus de pytest ne peut pas faire : ``urpm`` y est
    déjà importé depuis l'arbre courant, et on ne remplace pas un
    paquet déjà importé par un autre.  D'où l'interpréteur enfant.
    """

    @pytest.fixture(scope="class")
    def probe(self, tmp_path_factory):
        work = tmp_path_factory.mktemp("self-upgrade")
        old = _old_tree(OLDEST_SUPPORTED_TAG, work)
        run = work / "run"
        run.mkdir()
        done = subprocess.run(
            [sys.executable, "-I", str(PROBE), str(old),
             str(REPO / "urpm"), str(run)],
            capture_output=True, text=True, timeout=300)
        return done

    def _said(self, probe, key):
        for line in probe.stdout.splitlines():
            if line.startswith(f"PROBE {key}="):
                return line.split("=", 1)[1]
        return None

    def test_the_starting_point_is_really_the_old_one(self, probe):
        """Sinon le test se jouerait contre lui-même."""
        assert self._said(probe, "verbs_then") == "report,restart-service"
        assert self._said(probe, "has_moment_then") == "False"

    def test_the_new_tail_imports_in_an_old_process(self, probe):
        """Premier défaut trouvé ici : un nom neuf dans un module ancien.

        ``from ...core.hooks import reported_instead_of_acted`` levait
        ``ImportError``, parce qu'un import paresseux d'un module déjà
        importé rend celui de la mémoire et jamais le fichier du
        disque.  D'où le déménagement de la fonction dans un module
        que la version introduit.
        """
        assert self._said(probe, "import") == "ok", probe.stdout

    def test_the_rules_are_applied(self, probe):
        """Deuxième et troisième : un verbe, puis un champ, ajoutés depuis.

        ``Action.SYNC_URPMI_CONFIG``, ``Result.DECLINED`` et le champ
        ``on`` de la règle n'existent pas en 0.9.13 ; les lire comme
        des attributs levait ``AttributeError`` une fois l'import
        passé.
        """
        assert self._said(probe, "call") == "ok", probe.stdout
        assert self._said(probe, "acted") == "1"
        assert probe.returncode == 0

    def test_nothing_is_deferred_to_a_watcher_that_cannot_exist(self,
                                                                probe):
        """0.9.13 n'a pas de second moment, donc pas de règle différée."""
        assert "has no deferred moment" in probe.stderr \
            or "none deferred" in probe.stderr, probe.stderr
