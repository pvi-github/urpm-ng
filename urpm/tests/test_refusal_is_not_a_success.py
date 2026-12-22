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


class TestTheRefusalSurvivesTheFilter:

    def test_an_orphan_sweep_does_not_cover_the_refusal(self):
        """The exact shape of ``urpm upgrade`` with a cleanup."""
        queue, install = _queue_installing_then_erasing(["old-lib"])

        residual = queue._filter_problems(
            [REFUSAL], install, {"requires_preun"})

        assert residual == [REFUSAL]

    def test_with_no_erase_at_all_the_refusal_stands(self):
        queue, install = _queue_installing_then_erasing([])

        residual = queue._filter_problems(
            [REFUSAL], install, {"requires_preun"})

        assert residual == [REFUSAL]

    def test_with_no_known_asker_nothing_is_exempted(self):
        """``--force`` and ``--nodeps`` skip the check.

        The filter then has nobody to name, and the safe side is to
        exempt nothing rather than to assume.
        """
        queue, install = _queue_installing_then_erasing(["requires_preun"])

        residual = queue._filter_problems([REFUSAL], install, set())

        assert residual == [REFUSAL]


class TestARealSplitIsExemptedAsIntended:

    def test_the_asker_leaves_further_down_the_queue(self):
        """There, and only there, the sentence is a split artefact."""
        queue, install = _queue_installing_then_erasing(["requires_preun"])

        residual = queue._filter_problems(
            [REFUSAL], install, {"requires_preun"})

        assert residual == []

    def test_one_asker_out_of_two_is_not_enough(self):
        """rpm refuses the whole transaction, not the half that leaves."""
        queue, install = _queue_installing_then_erasing(["requires_preun"])

        residual = queue._filter_problems(
            [REFUSAL], install, {"requires_preun", "a-survivor"})

        assert residual == [REFUSAL]


class TestOtherProblemsKeepTheirFate:

    def test_already_installed_stays_benign_for_an_upgrade(self):
        queue, install = _queue_installing_then_erasing([])
        already = ("package a-2-1.x86_64 is already installed",
                   (rpm.RPMPROB_PKG_INSTALLED, None, 0))

        assert queue._filter_problems([already], install, set()) == []

    def test_a_problem_of_another_type_is_never_filtered(self):
        """Same sentence, other number: the number is what counts."""
        queue, install = _queue_installing_then_erasing(["requires_preun"])
        other = ("/bin/a is needed by (installed) requires_preun-1-1.x86_64",
                 (rpm.RPMPROB_CONFLICT, None, 0))

        residual = queue._filter_problems(
            [other], install, {"requires_preun"})

        assert residual == [other]
