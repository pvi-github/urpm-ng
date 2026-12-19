"""A transaction rpm refused must never be announced as a success.

``"is needed by (installed)"`` is not a remark, it is a refusal: rpm
leaves the database untouched.  The filter used to drop it from every
queue, so an upgrade that broke an installed package's removal scriptlet
installed nothing and reported the number of packages asked for.

The first fix exempted it only when a later operation of the queue
erased something, which was still too loose: an upgrade that also sweeps
orphans queues exactly that shape, and an orphan is by definition a
package nothing needs any more, never the one standing in the way.  The
exemption now has to *name* the packages still asking, which
``_check_deps`` reads out of ``ts.check()``'s structured answer.
"""

from __future__ import annotations

from pathlib import Path

import pytest

rpm = pytest.importorskip("rpm")

from urpm.core.transaction_queue import TransactionQueue  # noqa: E402

REFUSAL = (
    "/bin/a is needed by (installed) requires_preun-1-1.x86_64",
    (rpm.RPMPROB_REQUIRES, None, 0),
)


def _queue_installing_then_erasing(erased):
    """An install op, then an erase of *erased*, as an upgrade sweep is."""
    queue = TransactionQueue()
    queue.add_install([Path("/nowhere/a-2-1.x86_64.rpm")],
                      operation_id="upgrade")
    if erased:
        queue.add_erase(list(erased), operation_id="orphan_cleanup")
    return queue, queue.operations[0]


class TestLeRefusSurvitAuFiltre:

    def test_un_balayage_d_orphelins_ne_couvre_pas_le_refus(self):
        """La disposition exacte de ``urpm upgrade`` avec nettoyage."""
        queue, install = _queue_installing_then_erasing(["vieille-lib"])

        residual = queue._filter_problems(
            [REFUSAL], install, {"requires_preun"})

        assert residual == [REFUSAL]

    def test_sans_aucune_suppression_le_refus_passe(self):
        queue, install = _queue_installing_then_erasing([])

        residual = queue._filter_problems(
            [REFUSAL], install, {"requires_preun"})

        assert residual == [REFUSAL]

    def test_sans_demandeur_connu_rien_n_est_exempté(self):
        """``--force`` et ``--nodeps`` sautent la vérification.

        Le filtre n'a alors personne à nommer, et le côté sûr est de ne
        rien exempter plutôt que de supposer.
        """
        queue, install = _queue_installing_then_erasing(["requires_preun"])

        residual = queue._filter_problems([REFUSAL], install, set())

        assert residual == [REFUSAL]


class TestUneVraieCoupureEstBienExemptée:

    def test_le_demandeur_part_plus_loin_dans_la_file(self):
        """Là, et seulement là, la phrase est un artefact de découpage."""
        queue, install = _queue_installing_then_erasing(["requires_preun"])

        residual = queue._filter_problems(
            [REFUSAL], install, {"requires_preun"})

        assert residual == []

    def test_un_demandeur_sur_deux_ne_suffit_pas(self):
        """rpm refuse la transaction entière, pas la moitié qui part."""
        queue, install = _queue_installing_then_erasing(["requires_preun"])

        residual = queue._filter_problems(
            [REFUSAL], install, {"requires_preun", "un-survivant"})

        assert residual == [REFUSAL]


class TestLesAutresProblèmesGardentLeurSort:

    def test_déjà_installé_reste_bénin_pour_une_montée(self):
        queue, install = _queue_installing_then_erasing([])
        already = ("package a-2-1.x86_64 is already installed",
                   (rpm.RPMPROB_PKG_INSTALLED, None, 0))

        assert queue._filter_problems([already], install, set()) == []

    def test_un_problème_d_un_autre_type_n_est_jamais_filtré(self):
        """Même phrase, autre numéro : le numéro fait foi."""
        queue, install = _queue_installing_then_erasing(["requires_preun"])
        other = ("/bin/a is needed by (installed) requires_preun-1-1.x86_64",
                 (rpm.RPMPROB_CONFLICT, None, 0))

        residual = queue._filter_problems(
            [other], install, {"requires_preun"})

        assert residual == [other]
