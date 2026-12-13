"""Calling into an object whose class is older than this file.

A urpm that upgrades urpm-ng replaces its own files while it runs.  From
the commit onwards the process holds two generations at once: every
module it had already imported is the old one, in memory, and every
module it imports from then on is read from the new files on disk.  The
objects keep their old classes; the code that touches them is new.

That is how a committed, recorded transaction ended on::

    PackageOperations.hooks_triggered_by() takes 2 positional
    arguments but 3 were given

The new post-commit code called the in-memory object with an argument
its class did not have yet.  Nothing in the old version could prevent
it, because the call is written in the new one: the fix belongs here, in
the generation that is doing the calling.

The rule that makes this work in practice, and the one to keep: what a
caller must be able to count on is passed **positionally**, and anything
added later is passed **by keyword**.  A keyword the live callable does
not know can be dropped, and the call still means what it says, minus a
refinement.  A positional argument cannot: truncating the list would
change which value lands in which parameter.  So only keywords are
dropped here, and :func:`call_with_known_arguments` names the ones it
dropped so the caller can decide what the loss costs.

That decision belongs to the caller and not here, because the two cases
are opposite.  Losing ``operation`` on the rule selection widens the
answer, and a widened answer can be narrowed again by declining to act
(see :func:`reported_instead_of_acted`).  Losing ``moment`` would make
the same answer mean something else entirely, and the only sound reply
is to do nothing with it.

A signature is only the first of four shapes this takes, and the other
three were found by replaying a real 0.9.13 upgrade rather than by
reasoning about it (``urpm/tests/_self_upgrade_probe.py``).  Written
down because each one reads as a defect in the rules when it happens,
and is not:

* a **method** the class does not have yet, hence :func:`method_of`;
* a **name** imported from a module that is the older one.  A lazy
  import of an already-imported module returns what is in
  ``sys.modules``, never the file on disk, so ``from .hooks import
  something_new`` raises :class:`ImportError`.  Anything the tail needs
  therefore lives in a module the release *introduces*, which is why
  :func:`reported_instead_of_acted` sits here and not in
  :mod:`urpm.core.hooks` where its subject belongs;
* an **attribute** added to a class since: one more verb in a closed
  vocabulary, one more field on a rule.  Hence :func:`value_of`, and
  ``getattr`` with a default on a field.
"""

from __future__ import annotations

import inspect
import logging
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, FrozenSet, Iterable, List, Tuple, \
    TYPE_CHECKING

if TYPE_CHECKING:  # never imported at runtime, see the module docstring
    from .hooks import TriggeredHook

logger = logging.getLogger(__name__)

#: Root of the Python code this process runs.  ``urpm/``, from any
#: module inside it.
CODE_ROOT = Path(__file__).resolve().parent.parent


def code_fingerprint(root: Path = CODE_ROOT) -> FrozenSet[tuple]:
    """Fingerprint the code this process runs, as it sits on disk now.

    Answers exactly one question: has the code this process is running
    been replaced underneath it?  Size and mtime rather than a hash,
    because the answer is wanted after every transaction and has to
    stay cheap.  A file that cannot be stat'ed is simply left out; it
    will read as a change next time, which is the safe direction.

    Taken once before serving anything and compared afterwards.  The
    D-Bus service was the first to need it, to step aside when a
    transaction replaced it mid-flight; it lives here because the
    question is not the daemon's own.
    """
    prints = set()
    for path in root.rglob('*.py'):
        try:
            stat = path.stat()
        except OSError:
            continue
        prints.add((str(path), stat.st_mtime_ns, stat.st_size))
    return frozenset(prints)


def call_with_known_arguments(func: Callable, *args: Any,
                              **kwargs: Any) -> Tuple[Any, FrozenSet[str]]:
    """Call *func* with the keyword arguments it actually accepts.

    Args:
        func: The callable, read as it is in memory.  Typically a bound
            method of an object built before this file was loaded.
        *args: Passed through untouched.  Positional arguments are the
            caller's contract, see the module docstring.
        **kwargs: Offered.  Each one the callable cannot name is left
            out, and reported.

    Returns:
        ``(result, dropped)`` where *dropped* holds the names of the
        keyword arguments that were not passed.  It is empty in the
        ordinary case, which is a single process with a single
        generation of code, and that is the only case most callers ever
        see.

    Raises:
        Whatever *func* raises.  A callable that cannot take the
        positional arguments at all is a real incompatibility, not a
        refinement to drop, and it is left to surface.
    """
    try:
        signature = inspect.signature(func)
    except (TypeError, ValueError):
        # A callable whose signature cannot be read, such as some C
        # functions.  Nothing to adapt against: offer everything and
        # let it answer for itself.
        return func(*args, **kwargs), frozenset()

    named = set()
    for name, parameter in signature.parameters.items():
        if parameter.kind is inspect.Parameter.VAR_KEYWORD:
            # ``**kwargs`` accepts anything, so there is nothing to drop.
            return func(*args, **kwargs), frozenset()
        if parameter.kind is not inspect.Parameter.VAR_POSITIONAL:
            named.add(name)

    kept = {name: value for name, value in kwargs.items() if name in named}
    dropped = frozenset(kwargs) - set(kept)
    if dropped:
        logger.warning(
            "%s does not accept %s: calling it without. The code on disk "
            "has been replaced while this process was running.",
            getattr(func, "__qualname__", func), ", ".join(sorted(dropped)),
        )
    return func(*args, **kept), dropped


#: Stands in for an entry of a closed vocabulary that the generation in
#: memory does not have.  It can never equal a verb read from a rule
#: file nor an outcome produced by an action, so comparing against it
#: is simply never true, which is the correct answer: a verb a
#: generation does not know cannot appear in the rules it selected.
NO_SUCH_VALUE = "\x00 not in this generation"


def value_of(vocabulary: Any, name: str) -> str:
    """One entry of a closed vocabulary, as the memory has it.

    :class:`~urpm.core.hooks.Action`,
    :class:`~urpm.core.hooks.Moment` and
    :class:`~urpm.core.init_system.Result` all gained entries over
    time.  Reading one as a plain attribute is how new code raises
    :class:`AttributeError` against an older module: not because the
    object is old, but because the *module* in ``sys.modules`` is, and
    a lazy import of an already-imported module returns the one in
    memory, never the file on disk.

    Measured, not guessed: the 0.9.13 vocabulary holds ``report`` and
    ``restart-service`` and nothing else, where this one also holds
    ``sync-urpmi-config`` and ``migrate-db``.
    """
    return getattr(vocabulary, name, NO_SUCH_VALUE)


def reported_instead_of_acted(
        triggered: Iterable["TriggeredHook"]) -> List["TriggeredHook"]:
    """Demote the rules whose condition could not be evaluated.

    A rule that restricts itself with ``on`` is asking about the
    operation.  When the operation is not knowable, which is what
    happens when the code that selected the rules is older than the
    code reading them, :meth:`~urpm.core.hooks.Hook.matches` cannot
    honour that restriction and the rule fires wider than its author
    meant.

    Firing wider is harmless for a rule that reports and is not for one
    that acts, so the restricted ones come back asking to be reported.
    That is the same line :meth:`~urpm.core.hooks.Hook.matches` draws
    for a release change: safety comes from declining to act, never
    from hiding the rule, so the operator still reads that something
    wanted something.

    Here rather than in :mod:`urpm.core.hooks`, which is where it
    belongs by subject, for the reason :func:`value_of` explains: this
    module is one the release introduces, so it is never in
    ``sys.modules`` already and is always read from disk.  A function
    added to ``hooks`` would be imported by name from a module that can
    be the older one, and the import alone would raise.

    ``Action`` comes from the generation that produced *triggered*, for
    the same reason: those entries can only carry verbs it knows.
    """
    from .hooks import Action

    demoted = []
    for entry in triggered:
        # ``on`` is read with a default for the reason :func:`value_of`
        # explains, one level down: it is a *field* the rule class
        # gained after the mechanism shipped.  A generation without it
        # has no restricted rule to demote.
        if not getattr(entry.hook, "on", ()) \
                or entry.hook.action == Action.REPORT:
            demoted.append(entry)
            continue
        demoted.append(replace(
            entry, hook=replace(entry.hook, action=Action.REPORT)))
    return demoted


def method_of(obj: Any, name: str) -> Any:
    """Return the method *name* of *obj*, or ``None`` when it has none.

    A method that does not exist yet is one of the four shapes listed
    in the module docstring: new code reaching for something the
    in-memory class never had.  Asking first keeps the caller free to degrade,
    where an :class:`AttributeError` thrown from the middle of a
    post-commit tail reads like a defect in the rules.
    """
    method = getattr(obj, name, None)
    if method is None:
        logger.warning(
            "%s has no %s: the code on disk has been replaced while this "
            "process was running.", type(obj).__name__, name,
        )
    return method
