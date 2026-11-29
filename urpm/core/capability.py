"""The capability grammar, in one place.

A capability is a name, optionally followed by a version constraint.
Two notations reach us, and both mean the same thing:

* ``NAME[op evr]`` — Mageia's synthesis, and our own database, which
  stores synthesis strings verbatim.
* ``NAME op evr`` — rpm's own spelling: a spec file, the output of
  ``%generate_buildrequires``, anything an operator types.

The unspaced ``NAMEopevr`` is **not** recognised, and that is a
decision rather than an omission.  Capability names carry ``=`` all the
time: ``font(:lang=aa)``,
``gstreamer1(decoder-audio/mpeg)(mpegversion=1)(layer=1)()(64bit)``.
On this machine's database 20 115 of them do.  Reading an operator
without the surrounding spaces turns every one of those names into a
different name with a bogus constraint, which is a far worse trade than
refusing a spelling nothing in the chain emits: rpm writes the spaces,
synthesis writes the brackets, and no caller ever supported the
unspaced form.  A space, on the other hand, is unambiguous — no
capability name contains one.

Brackets also occur **inside** a name.  PEP 508 extras produce
``python3dist(setuptools-scm[toml])``, and the bracket pair there is
part of the name of a real capability, provided by a real package
(``python3-setuptools-scm+toml``).  A parser that stops the name at the
first ``[`` turns that into the capability ``python3dist(setuptools-scm``
with a leftover, and every dependency edge through it silently breaks:
the provider stops being findable, the requirement stops being
satisfiable, and the resolver says "package not found" about a package
sitting in the medium.

So groups are peeled **from the right**, and only while they are
recognised.  Anything unrecognised is part of the name.  That rule is
the whole module, and it is why this grammar is not re-implemented
anywhere else: it was, three times, and the copy that broke was the one
every ``urpm build`` depended on.

Shapes measured on the mga10 ``core/release`` synthesis (716 763
capabilities): 253 493 ``[op evr]``, 4 685 ``[*]``, 752 ``[*][op evr]``,
7 names carrying inner brackets.  On the whole database of this machine,
400 provided capabilities and 55 required ones carry an inner bracket,
across 232 packages.

No binding owns this grammar.  rpm's own parser works on a header's
dependency arrays, not on a string; libsolv evaluates the spaced form
inside ``pool.select`` but hands nothing back; and the bracket notation
is Mageia's alone.  Hence a parser here, written once, scanning rather
than guessing with a regex.
"""

from __future__ import annotations

from typing import Tuple

#: Every operator the three notations use.  ``==`` is synthesis
#: spelling for ``=``; both mean equality.
OPERATORS = ('>=', '<=', '==', '=', '>', '<')

#: Marker a scriptlet dependency carries in synthesis (``/bin/sh[*]``).
#: It qualifies the dependency without constraining a version, so it is
#: peeled and dropped.
SCRIPTLET_MARKER = '*'


def split_capability(cap: str) -> Tuple[str, str, str]:
    """Split *cap* into ``(name, operator, version)``.

    The operator and the version are empty strings when the capability
    carries no constraint, which is the common case.

    ::

        perl(Foo::Bar)                       -> ('perl(Foo::Bar)', '', '')
        libpng[>= 1.6.0]                     -> ('libpng', '>=', '1.6.0')
        apache[*][>= 2.0.54]                 -> ('apache', '>=', '2.0.54')
        /bin/sh[*]                           -> ('/bin/sh', '', '')
        python3dist(foo[bar])[== 1.0]        -> ('python3dist(foo[bar])', '==', '1.0')
        python3dist(foo[bar])                -> ('python3dist(foo[bar])', '', '')
        python3dist(foo[bar]) >= 3.4         -> ('python3dist(foo[bar])', '>=', '3.4')
        font(:lang=aa)                       -> ('font(:lang=aa)', '', '')

    A boolean (rich) dependency — ``(a or b)``, ``(a if b)`` — is
    returned untouched, operators and all: it is a tree, not a name and
    a constraint, and only rpm's or libsolv's own parser can read it.
    Callers that care must test it before asking here; see
    :func:`urpm.core.resolver.is_rich_dep`.

    Args:
        cap: a capability string in any of the three notations.

    Returns:
        ``(name, operator, version)``, the operator being one of
        :data:`OPERATORS` or ``''``.
    """
    name = cap.strip()
    if not name:
        return '', '', ''
    if name.startswith('('):
        return name, '', ''

    operator = ''
    version = ''

    # Bracket notation, peeled right to left.  A group that is neither
    # the scriptlet marker nor ``op evr`` belongs to the name, and
    # peeling stops there: it is how an extras capability keeps its
    # own brackets.
    while name.endswith(']'):
        start = name.rfind('[')
        if start < 0:
            break
        inside = name[start + 1:-1]
        if inside == SCRIPTLET_MARKER:
            name = name[:start]
            continue
        parts = inside.split(None, 1)
        if len(parts) == 2 and parts[0] in OPERATORS:
            # Right to left, so the first constraint met is the
            # right-most one; keep it and ignore any further group
            # (genhdlist2 and genmedia never emit two).
            if not operator:
                operator, version = parts[0], parts[1].strip()
            name = name[:start]
            continue
        break

    if operator:
        return name, operator, version

    # rpm notation.  Only on a name that carries no bracket
    # constraint, since the two notations never mix.
    return _split_spaced_notation(name)


def _split_spaced_notation(cap: str) -> Tuple[str, str, str]:
    """Split ``NAME op evr`` on its spaces, else return the name as is.

    Exactly three space-separated fields, the middle one an operator:
    anything else is a name.  Being that strict is what keeps a name
    containing an operator character safe, since a capability name
    never contains a space.
    """
    fields = cap.split()
    if len(fields) != 3 or fields[1] not in OPERATORS:
        return cap, '', ''
    return fields[0], fields[1], fields[2]


def balanced(text: str) -> bool:
    """Whether every parenthesis in *text* is closed, in order.

    A capability name may nest them — ``bundled(npm(@xterm/addon))`` —
    but never leave one open.  An unbalanced string therefore did not
    come out of the synthesis intact, which is what
    :func:`urpm.core.synthesis._split_synthesis_line` uses it for.
    """
    depth = 0
    for char in text:
        if char == '(':
            depth += 1
        elif char == ')':
            depth -= 1
            if depth < 0:
                return False
    return depth == 0
