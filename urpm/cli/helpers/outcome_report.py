"""Saying what a removal really did, from the rpm database.

Every command that hands a removal to rpm announced its result from the
list of names it had handed over, and returned 0 whatever came back.  A
``%preun`` that exits non-zero makes rpm keep the package, so the count
was wrong and the exit code said the opposite of the truth.

The verdicts themselves come from
:meth:`~urpm.core.operations.PackageOperations.record_action_outcomes`,
which reads the database back.  What is here is the reporting half,
shared by ``remove``, ``autoremove`` and the two other cleanup paths so
the four say the same thing in the same words.
"""

from __future__ import annotations

import sys

from ...i18n import _, ngettext
from .. import colors


def record_outcomes(ops, transaction_id: int, queue_result, root: str = "/"):
    """Persist the scriptlet output and each package's verdict.

    Call before announcing anything: the announcement is built from
    what this returns.
    """
    ops.record_scriptlet_output(transaction_id, queue_result)
    return ops.record_action_outcomes(transaction_id, queue_result,
                                      root=root)


def report_dropped(outcomes) -> int:
    """Name what the transaction did not remove; return the exit code.

    2 when something was left behind, as urpm(1) EXIT CODES has it:
    the transaction completed, but at least one package was dropped and
    is listed on stderr with its reason.
    """
    dropped = outcomes.incomplete
    if not dropped:
        return 0
    print(colors.warning("\n  " + ngettext(
        "{count} package was not removed:",
        "{count} packages were not removed:",
        len(dropped)).format(count=len(dropped))), file=sys.stderr)
    for nevra, _action, reason in dropped:
        line = f"    {nevra}"
        if reason:
            line += f": {reason}"
        print(colors.warning(line), file=sys.stderr)
    return 2


def erased_count(outcomes, fallback: int) -> int:
    """How many packages really left, or *fallback* if nothing was judged.

    An unjudged transaction is what a ``--test`` looks like from here,
    or a child that reported no attempt.  Saying zero would be as wrong
    as saying it all worked.
    """
    return outcomes.erased if outcomes.judged else fallback
