"""A release that has left the distribution, and where it went.

When Mageia archives a release, its tree moves off the mirror network
and the mirrors purge it.  Nothing tells a machine that: the medium
keeps a correct ``relative_path`` and a list of servers that no longer
carry it, so every sync answers 404 on every mirror and the medium
stays broken until someone reconfigures it by hand.  That is what an
``urpm image update`` of a Mageia 9 image hit, two releases after the
image was built.

Three facts shape what can be done about it, all measured against the
infrastructure rather than assumed.

The API says nothing about archives.  ``mageia.9.x86_64.list`` returns
an empty body, and the full mirror list carries ``type=distrib`` and
nothing else: no endpoint, no flag, no second list.  A release does not
get marked archived, it simply disappears.  **That disappearance is the
signal**, and it is the only one there is: a release with configured
media and no entry in the API has left the distribution.

Few mirrors carry the archive.  Of the 80 distribution roots the API
advertises, exactly two serve an archived tree, in France and in the
United States.  Two more had not purged release 9 yet, which is a
transient state and no basis for anything.  So the roots are data, not
discovery: there is nothing to discover.

The layout is the same.  An archive root serves
``<root>/<release>/<arch>/media/…``, so a medium's ``relative_path``
needs no rewriting: only the server it is read from changes, which is
also the smallest possible change to make.

The two outcomes of the one question this module asks are deliberately
symmetric.  A release absent from the API is archived and the medium is
pointed at the archive roots.  A release still listed is still
distributed, and then it is our *copy* of the mirror list that has
aged, so the medium is pointed at the mirrors the API gives now.  Both
repair the same symptom, and which one applies is not a guess.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable, List, Optional, Tuple
from urllib.parse import urlparse

if TYPE_CHECKING:
    from .database import PackageDatabase

logger = logging.getLogger(__name__)

#: Roots serving an archived tree, as ``<root>/<release>/<arch>``.
#: Probed over every distribution root the mirror API advertises, four
#: candidate layouts each: these two answered, and they are the whole
#: list.  An operator with another one adds it under ``[server]`` as
#: ``archive_roots``; nothing here is discoverable, so nothing here
#: pretends to be.
ARCHIVE_ROOTS: Tuple[str, ...] = (
    "https://distrib-coffee.ipsl.jussieu.fr/pub/linux/Mageia-archive/distrib",
    "https://mirror.math.princeton.edu/pub/mageia-archive/distrib",
)

#: What a medium's ``relative_path`` looks like for an official tree:
#: ``<identity>/<arch>/media/<sub>/<kind>``.  A third-party repository
#: uses its own shape and is never relocated, which is correct twice
#: over: its release did not move, and we know nothing of its layout.
_OFFICIAL_PATH_MARKER = "media"

#: Priority given to a relocated server, above the default 50 of a
#: mirror, so the next sync reaches it first and the dead mirrors are
#: never tried again.  They stay linked rather than being unlinked: a
#: 404 can also be a mirror mid-sync, and un-breaking a medium is not a
#: reason to forget where it used to live.
RELOCATED_PRIORITY = 60


@dataclass(frozen=True)
class Relocation:
    """What was done about a medium nobody could serve any more.

    ``kind`` is ``"archived"`` when the release has left the API, and
    ``"refreshed"`` when it is still listed and only our copy of the
    mirror list had aged.  The caller phrases it; this module does not
    speak to operators.
    """

    kind: str
    release: str = ""
    servers: List[str] = field(default_factory=list)

    @property
    def host(self) -> str:
        """First server the medium can now be read from."""
        return self.servers[0] if self.servers else ""


def archive_roots() -> Tuple[str, ...]:
    """The archive roots, operator's list first when they set one."""
    from .settings import get_settings

    configured = tuple(get_settings().server.archive_roots or ())
    return configured or ARCHIVE_ROOTS


def archive_tree_for(identity: str, arch: str,
                     probe: Optional[Callable] = None) -> Optional[str]:
    """The archive tree really serving this release, or ``None``.

    An empty answer from the mirror API has two meanings that look
    identical from there: a release not published yet, and a release
    archived.  This is what tells them apart, and it tells them apart
    on evidence rather than on a date: it asks the archive roots
    whether they serve this release's ``media.cfg``, which is the very
    file media discovery reads next.

    One or two requests, and only on a path that has already failed:
    ``urpm init`` for a release the API does not list, or a medium no
    mirror could serve any more.

    Args:
        identity: Release identity, ``"9"``.
        arch: Architecture, ``"x86_64"``.
        probe: Seam, ``url -> bool``.  Defaults to a ``HEAD``.

    Returns:
        ``<root>/<identity>/<arch>`` for the first root that answers,
        in the order the roots are written, so the operator's own entry
        comes first.  ``None`` when none does, which for a release that
        was never published is the whole truth.
    """
    if probe is None:
        probe = _serves

    for root in archive_roots():
        tree = f"{root.rstrip('/')}/{identity}/{arch}"
        if probe(f"{tree}/media/media_info/media.cfg"):
            logger.info("Mageia %s is served from the archive at %s",
                        identity, tree)
            return tree
    return None


def _serves(url: str, timeout: int = 10) -> bool:
    """Is that file there?  Never raises, a failure answers no."""
    import urllib.error
    import urllib.request

    request = urllib.request.Request(url, method="HEAD")
    request.add_header("User-Agent", "urpm-ng")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:
            return 200 <= answer.status < 400
    except (urllib.error.URLError, OSError, ValueError) as exc:
        logger.debug("archive probe on %s: %s", url, exc)
        return False


def release_and_arch(media: dict) -> Tuple[Optional[str], Optional[str]]:
    """``(identity, arch)`` read off a medium's own relative path.

    ``None, None`` for anything that is not the official layout, which
    is the shape this module is allowed to reason about.
    """
    parts = [p for p in (media.get('relative_path') or '').split('/') if p]
    if len(parts) < 3 or parts[2] != _OFFICIAL_PATH_MARKER:
        return None, None
    return parts[0], parts[1]


def relocate_media(
    db: "PackageDatabase",
    media: dict,
    *,
    fetch: Optional[Callable] = None,
) -> Optional[Relocation]:
    """Point a medium nobody can serve at somewhere that can serve it.

    Called once, after every server of the medium has failed with a
    refusal that re-asking cannot change.  Asks the mirror API for this
    release, once, and repairs the medium's server list according to
    the answer (see the module docstring for the two outcomes).

    Args:
        db: Package database.
        media: The medium row, as the sync is holding it.
        fetch: Seam for the API call, ``(identity, arch) -> [MirrorInfo]``.
            Defaults to :func:`urpm.core.mirrorlist.fetch_mirrors`
            without geo filtering: the question here is whether the API
            knows this release at all, not which of its mirrors the
            operator accepts, and a filter that empties the list would
            read as « archived ».

    Returns:
        What was done, or ``None`` when nothing could be: a medium that
        is not official, one whose layout is not the Mageia one, an API
        that cannot be reached, or an answer that leads nowhere.  Never
        raises: this runs inside a sync that has already failed, and
        its own failure must not replace the error the operator needs
        to read.
    """
    if not media.get('is_official'):
        return None

    identity, arch = release_and_arch(media)
    if not identity or not arch:
        logger.debug("media %s has no official layout, not relocating",
                     media.get('name'))
        return None

    if fetch is None:
        from .mirrorlist import fetch_mirrors

        def fetch(release, architecture):
            return fetch_mirrors(release, architecture,
                                 apply_geo_filter=False)

    try:
        listed = fetch(identity, arch)
    except Exception as exc:  # noqa: BLE001 - unreachable is not archived
        logger.warning("could not ask the mirror API about Mageia %s: %s",
                       identity, exc)
        return None

    if listed:
        roots = [m.url.rsplit(f"/{identity}/", 1)[0] for m in listed
                 if f"/{identity}/" in m.url]
        kind = "refreshed"
    else:
        roots = list(archive_roots())
        kind = "archived"
        logger.info("Mageia %s has left the mirror API: it is archived",
                    identity)

    added = _point_media_at(db, media, roots, kind)
    if not added:
        return None
    return Relocation(kind=kind, release=identity, servers=added)


def _point_media_at(db: "PackageDatabase", media: dict,
                    roots: List[str], kind: str) -> List[str]:
    """Attach *roots* to *media* as servers, best effort, in order.

    Returns the host names actually linked.  A root that is already a
    server is relinked and re-prioritised rather than duplicated: the
    unique key is ``(host, base_path)``, and the operator's own entry
    for the same tree is theirs, not ours to double.
    """
    linked: List[str] = []
    for root in roots:
        parsed = urlparse(root.rstrip('/'))
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            continue
        try:
            existing = db.get_server_by_location(
                parsed.scheme, parsed.hostname, parsed.path)
            if existing is None:
                try:
                    server_id = db.add_server(
                        _server_name(db, parsed.hostname, kind),
                        parsed.scheme, parsed.hostname, parsed.path,
                        is_official=True, priority=RELOCATED_PRIORITY)
                except Exception:  # noqa: BLE001 - very likely the race
                    # ``media update`` syncs four media at a time, and
                    # all the media of one release relocate to the same
                    # root: the loser of that race finds the row it was
                    # about to insert, which is the row it wanted.  The
                    # unique key is ``(host, base_path)``, so asking
                    # again settles it.
                    existing = db.get_server_by_location(
                        parsed.scheme, parsed.hostname, parsed.path)
                    if existing is None:
                        raise
            if existing is not None:
                server_id = existing['id']
                # Raised, never lowered: a higher value is an operator's
                # deliberate choice and outranks ours.
                if (existing.get('priority') or 0) < RELOCATED_PRIORITY:
                    db.set_server_priority(existing['name'],
                                           RELOCATED_PRIORITY)
            db.link_server_media(server_id, media['id'])
        except Exception as exc:  # noqa: BLE001 - one root failing is not all
            logger.warning("could not attach %s to media %s: %s",
                           root, media.get('name'), exc)
            continue
        linked.append(parsed.hostname)
        logger.info("media %s can now be read from %s",
                    media.get('name'), parsed.hostname)
    return linked


def _server_name(db: "PackageDatabase", host: str, kind: str) -> str:
    """A name free of collisions, saying where the server comes from."""
    base = f"{host} ({kind})"
    taken = {s['name'] for s in db.list_servers()}
    if base not in taken:
        return base
    for n in range(2, 100):
        candidate = f"{base} {n}"
        if candidate not in taken:
            return candidate
    return f"{base} {len(taken)}"
