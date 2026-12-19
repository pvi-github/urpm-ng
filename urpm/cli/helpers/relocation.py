"""Telling the operator that a medium had to be pointed elsewhere.

Shared by the two paths that can relocate a medium: ``urpm media
update``, where a sync runs out of servers, and a download, where every
mirror refuses a package.  The second used to say nothing at all, so an
operator on an archived release saw slow downloads and failures in the
log with no word of what had happened.

The wording lives on the CLI side because this is where the
translations are.
"""

from __future__ import annotations

from ...i18n import _, ngettext
from .. import colors


def relocation_lines(relocation) -> list:
    """Say that a medium had to be pointed somewhere else to work.

    Empty for the ordinary case, which is every one but the move
    itself: the lines exist to explain a host that suddenly changed,
    not to narrate a mechanism.

    Three cases, and the difference matters to whoever reads it:
    mirrors purging a release one by one is ordinary and leaves the
    medium working, an archived release is a permanent state of the
    distribution, and a renewed mirror list only says our own copy had
    aged.
    """
    if relocation is None:
        return []
    from ...core.archive import RELOCATION_ARCHIVED, RELOCATION_PRUNED

    host = shorten_host(relocation.host)
    if relocation.kind == RELOCATION_PRUNED:
        # Naming the hosts matters: it is the only place an operator
        # learns which of their servers was set aside, and why.
        return ["    " + colors.dim(_(
            "Mageia {release} is gone from {dropped}, this medium now "
            "reads from {host}"
        ).format(release=relocation.release, host=host,
                 dropped=host_list(relocation.dropped)))]
    if relocation.kind == RELOCATION_ARCHIVED:
        return ["    " + colors.warning(_(
            "Mageia {release} is archived, this medium now reads from {host}"
        ).format(release=relocation.release, host=host))]
    return ["    " + colors.dim(_(
        "The mirror list for Mageia {release} was renewed, this medium now "
        "reads from {host}"
    ).format(release=relocation.release, host=host))]


def host_list(hosts: list, most: int = 3) -> str:
    """Name a few hosts, and count the rest.

    The pool of a release being archived purges by the dozen, and a
    line cannot carry them all.
    """
    shown = [shorten_host(h) for h in hosts[:most]]
    left = len(hosts) - len(shown)
    if left > 0:
        shown.append(ngettext("{n} other", "{n} others", left).format(n=left))
    return ", ".join(shown)


def shorten_host(host: str) -> str:
    """Trim ``www.``, ``ftp.`` and other noise for compact display.

    ``mageia.mirror.garr.it`` compresses to ``garr.it``: enough to
    identify the mirror across syncs without swallowing half the
    terminal.  Bare hostnames and IPs come back unchanged.
    """
    if not host:
        return ""
    h = host.lower()
    if all(seg.isdigit() for seg in h.split(".")):
        return h
    for prefix in ("www.", "ftp.", "ftp-", "us.", "mirror.", "mirrors."):
        if h.startswith(prefix):
            h = h[len(prefix):]
    # Keep the last two labels of a long FQDN: usually the
    # organisation ("garr.it", "kernel.org", "cicku.me").
    parts = h.split(".")
    if len(parts) > 2:
        h = ".".join(parts[-2:])
    return h
