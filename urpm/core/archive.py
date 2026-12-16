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

Two questions, asked in that order, and the second only when the first
leaves it open.

**Which of this machine's servers still serve the release.**  That is a
measurement, one ``HEAD`` per server on the release's own ``media.cfg``,
and :func:`survey_release` writes the answer down: a server that refuses
it is recorded in ``server_release_absent`` and unlinked from the
release's media, one that answers again is taken back.  Before that
existed, a purged mirror was indistinguishable from a working one until
a download failed on it, the discovery was made again for every file,
nothing was kept, and ``link_official_mesh`` put the mirror back at the
next ``media update``.  A machine left on an archived release therefore
sat in a state nobody could read: servers all marked enabled, none of
them known to serve anything.

**Whether the release is still distributed at all.**  Asked of the API
only when no server is left, and its two outcomes are symmetric.  A
release absent from the API is archived and the media are pointed at the
archive roots that carry this architecture.  A release still listed is
still distributed, and then it is our *copy* of the mirror list that has
aged, so they are pointed at the mirrors the API gives now.  Both repair
the same symptom, and which one applies is not a guess.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

if TYPE_CHECKING:
    from .database import PackageDatabase

logger = logging.getLogger(__name__)

#: HTTP codes that say « this is not here », as opposed to « I cannot
#: answer right now ».  A refusal is a fact about the tree; a timeout, a
#: certificate or a 500 is the host's own trouble and says nothing about
#: where the release is.  Re-exported by :mod:`urpm.core.sync`, which
#: reads them off the synthesis download.
MOVED_AWAY = frozenset({403, 404, 410})

#: The release-level file a survey asks every server for.  It is the
#: first thing media discovery reads, so a server that does not serve it
#: serves no medium of that release either, whatever the link table says.
RELEASE_MARKER = "media/media_info/media.cfg"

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
#: mirror, so the next sync reaches it first.
RELOCATED_PRIORITY = 60

#: What was done about a medium, in the three shapes it can take.
#: ``PRUNED`` is the ordinary one and the only one that needs no second
#: thought: some servers no longer carry the release, others still do.
RELOCATION_PRUNED = "pruned"
RELOCATION_ARCHIVED = "archived"
RELOCATION_REFRESHED = "refreshed"


@dataclass(frozen=True)
class Relocation:
    """What was done about a medium nobody could serve any more.

    ``kind`` is ``"pruned"`` when servers that had purged the release
    were set aside and others still serve it, ``"archived"`` when the
    release has left the API altogether, and ``"refreshed"`` when it is
    still listed and only our copy of the mirror list had aged.  The
    caller phrases it; this module does not speak to operators.
    """

    kind: str
    release: str = ""
    servers: List[str] = field(default_factory=list)
    dropped: List[str] = field(default_factory=list)

    @property
    def host(self) -> str:
        """First server the medium can now be read from."""
        return self.servers[0] if self.servers else ""


#: What one server answered about one release.
SERVES = "serves"
ABSENT = "absent"
UNDECIDED = "undecided"


@dataclass(frozen=True)
class Survey:
    """What every server of a release answered about it, once.

    Host names rather than rows: this is what gets reported and
    compared, never what gets written back.  ``undecided`` is the state
    that must not be acted upon, and keeping it apart from the other two
    is the whole point of surveying rather than guessing: a mirror that
    timed out keeps its links and will be asked again.
    """

    release: str = ""
    arch: str = ""
    serves: List[str] = field(default_factory=list)
    absent: List[str] = field(default_factory=list)
    undecided: List[str] = field(default_factory=list)
    restored: List[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        """Did this survey alter what the media can be read from?"""
        return bool(self.absent or self.restored)


#: How long one process reuses its own answer.  The point is to ask
#: once per ``media update`` and not once per medium, which is four
#: syncs at a time, so anything covering a run would do.  It has an
#: expiry because ``urpmd`` is a single process that syncs for weeks:
#: without one, the first answer it ever got would be its last, and a
#: mirror that purged the release later, or came back later, would
#: never be noticed again.
SURVEY_MEMORY_SECONDS = 1800

#: One survey per (release, arch), with the moment it was taken.  The
#: verdict itself lives in the database, which is what a later run reads.
_SURVEYED: Dict[Tuple[str, str], Tuple[float, Survey]] = {}


def forget_surveys() -> None:
    """Drop the memory of what was surveyed, keeping the verdicts.

    For tests, and for anything that means to ask again right now.  The
    database keeps what was measured either way.
    """
    _SURVEYED.clear()


def _remembered(key: Tuple[str, str]) -> Optional[Survey]:
    """The answer this process already has, while it is still fresh."""
    import time

    known = _SURVEYED.get(key)
    if known is None:
        return None
    taken, survey = known
    if time.monotonic() - taken > SURVEY_MEMORY_SECONDS:
        del _SURVEYED[key]
        return None
    return survey


#: The four answers to « where is this release's tree served from ».
#: ``NOWHERE`` is a release that is published neither by the API nor by
#: an archive, which is what one not yet released looks like.
TREE_API = "api"
TREE_ARCHIVE = "archive"
TREE_NAMED = "named"
TREE_NOWHERE = "nowhere"


@dataclass(frozen=True)
class Tree:
    """Where a release's tree is served from, and from which root.

    ``label`` is what gets written on an image built from it, and the
    difference between what it keeps and what it drops is the point.
    For the archive it keeps only the word: which of the two archive
    mirrors answered is not a property of the release, and recording it
    would have an image rebuilt because the first root was down the day
    after.  For a tree the operator named, the URL *is* the answer, so
    it stays.
    """

    kind: str
    root: str = ""

    @property
    def label(self) -> str:
        """One word per state, the URL kept only where it means something."""
        if self.kind == TREE_NAMED:
            return f"{TREE_NAMED}={self.root}"
        return self.kind


def archive_roots() -> Tuple[str, ...]:
    """The archive roots, operator's list first when they set one."""
    from .settings import get_settings

    configured = tuple(get_settings().server.archive_roots or ())
    return configured or ARCHIVE_ROOTS


def where_the_tree_is(
    identity: str,
    arch: str,
    *,
    distrib_url: Optional[str] = None,
    mirrorlist_url: Optional[str] = None,
    fetch: Optional[Callable] = None,
    probe: Optional[Callable] = None,
) -> Optional[Tree]:
    """Answer « where is this release's tree served from », once.

    The authority on that question, consulted both by whoever builds
    media from it and by whoever has to tell whether an image built
    earlier came from the same place.  Two readers of the same fact
    deriving it apart is how an image built from live mirrors in
    October and a run resolving to the archive in December could both
    call themselves ``api`` and compare equal.

    An operator who names a tree answers the question themselves, and
    nothing is asked.  Otherwise the API is asked, once and without the
    geographic filter, since what is being established is whether the
    release is distributed at all and not which of its mirrors this
    machine accepts.  A release the API no longer lists is looked for
    in the archive, on evidence: see :func:`archive_tree_for`.

    Returns:
        The answer, or ``None`` when the API could not be reached,
        which is not an answer and must not be read as one.
    """
    if distrib_url:
        return Tree(TREE_NAMED, distrib_url)
    if mirrorlist_url:
        return Tree(TREE_NAMED, mirrorlist_url)

    if fetch is None:
        from .mirrorlist import fetch_mirrors

        def fetch(release, architecture):
            return fetch_mirrors(release, architecture,
                                 apply_geo_filter=False)

    try:
        listed = fetch(identity, arch)
    except Exception as exc:  # noqa: BLE001 - unreachable is not an answer
        logger.warning("could not ask the mirror API about Mageia %s: %s",
                       identity, exc)
        return None

    if listed:
        return Tree(TREE_API)

    archived = archive_tree_for(identity, arch, probe=probe)
    if archived:
        return Tree(TREE_ARCHIVE, archived)
    return Tree(TREE_NOWHERE)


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


def survey_release(
    db: "PackageDatabase",
    identity: str,
    arch: str,
    *,
    status: Optional[Callable] = None,
    force: bool = False,
) -> Survey:
    """Ask every server of a release whether it still serves it.

    One ``HEAD`` per server on the release's own ``media.cfg``, in
    parallel, and the answers are written down: a refusal records the
    absence and unlinks that server from the release's media, a success
    clears an absence recorded earlier and links it back.  Anything else
    is left exactly as it was.

    This is what replaces finding out by failing.  Before it, a server
    that had purged an archived release was indistinguishable from a
    working one until a download hit it, the discovery was made again
    for every file, nothing was kept, and ``link_official_mesh`` put the
    server back at the next ``media update``.  Now the question is asked
    once, of everyone, at the moment it becomes live, and the answer is
    a fact in the database.

    Scope is deliberately narrow.  Only official ``http``/``https``
    servers are asked: a third-party repository has its own layout and
    this probe would be meaningless on it, a pressing serves a subset by
    construction, and a disabled server is the operator's choice and
    costs a request for nothing.  Only ``media.cfg`` is read, never a
    package: a missing package is a missing package, where a missing
    release marker is a purged tree.

    Args:
        db: Package database.
        identity: Release as it appears in the media's own paths, ``"9"``.
        arch: Architecture, ``"x86_64"``.
        status: Seam, ``url -> Optional[int]``, the HTTP code or ``None``
            when the server did not answer at all.
        force: Ask again even if this process already did.

    Returns:
        The answers, by host.  Empty when there is nothing to ask, which
        is not an error: a release with no official server left has
        already been surveyed, or never had one.
    """
    import time

    key = (identity, arch)
    if not force:
        known = _remembered(key)
        if known is not None:
            return known

    media = _release_media(db, identity, arch)
    absences = {row['server_id']: row
                for row in _absences(db, identity, arch)}
    servers = _servers_to_survey(db, media, absences)

    if not servers:
        survey = Survey(release=identity, arch=arch)
        _SURVEYED[key] = (time.monotonic(), survey)
        return survey

    answers = _ask_them_all(servers, identity, arch, status or _status_of)
    serves, absent, undecided, restored = [], [], [], []
    for server, code in answers:
        host = server.get('host') or ''
        verdict = _verdict(code)
        if verdict is ABSENT:
            absent.append(host)
            _set_aside(db, server, media, identity, arch, code)
        elif verdict is SERVES:
            serves.append(host)
            if server['id'] in absences:
                restored.append(host)
                _take_back(db, server, media, identity, arch)
        else:
            undecided.append(host)
            logger.debug("server %s did not answer about Mageia %s: %s",
                         host, identity, code)

    survey = Survey(release=identity, arch=arch, serves=serves,
                    absent=absent, undecided=undecided, restored=restored)
    if absent or restored:
        logger.info("Mageia %s %s: %d server(s) serve it, %d dropped it, "
                    "%d came back, %d did not answer", identity, arch,
                    len(serves), len(absent), len(restored), len(undecided))
    _SURVEYED[key] = (time.monotonic(), survey)
    return survey


def _verdict(code: Optional[int]) -> str:
    """Read one HTTP answer as one of the three states."""
    if code is None:
        return UNDECIDED
    if code in MOVED_AWAY:
        return ABSENT
    if 200 <= code < 400:
        return SERVES
    # 5xx and the rest : the host's own trouble, not the tree's.
    return UNDECIDED


def _release_media(db: "PackageDatabase", identity: str,
                   arch: str) -> List[dict]:
    """The official media of one release, by their own relative paths.

    Read off ``relative_path`` rather than off ``mageia_version`` and
    ``architecture``: it is the path the probe and every download use,
    so it is the one the verdict must be about.  For an official medium
    the three agree, which is why the database can join on the columns.
    """
    try:
        rows = db.list_media()
    except Exception as exc:  # noqa: BLE001 - a failed survey is not fatal
        logger.warning("could not list media for the survey: %s", exc)
        return []
    return [m for m in rows if m.get('is_official')
            and release_and_arch(m) == (identity, arch)]


def _absences(db: "PackageDatabase", identity: str, arch: str) -> List[dict]:
    """Servers already recorded as not serving this release."""
    try:
        return db.list_release_absences(identity, arch)
    except Exception as exc:  # noqa: BLE001 - absent table, old DB, locked
        logger.debug("could not read the recorded absences: %s", exc)
        return []


def _servers_to_survey(db: "PackageDatabase", media: List[dict],
                       absences: Dict[int, dict]) -> List[dict]:
    """Who to ask : everyone linked, plus everyone set aside before.

    The ones set aside matter as much as the others.  They are the only
    way back for a mirror that was caught mid-rsync, and they are also
    what keeps a medium whose every server was pruned from having
    nobody left to ask.
    """
    found: Dict[int, dict] = {}
    for medium in media:
        try:
            linked = db.get_servers_for_media(medium['id'], enabled_only=True)
        except Exception as exc:  # noqa: BLE001
            logger.debug("could not list the servers of media %s: %s",
                         medium.get('name'), exc)
            continue
        for server in linked:
            if server.get('id') is not None:
                found.setdefault(server['id'], server)

    for server_id, row in absences.items():
        if server_id not in found and row.get('enabled'):
            found[server_id] = {
                'id': server_id, 'name': row.get('name'),
                'protocol': row.get('protocol'), 'host': row.get('host'),
                'base_path': row.get('base_path') or '',
                'is_official': 1,
            }

    return [s for s in found.values()
            if s.get('protocol') in ('http', 'https')
            and s.get('is_official', 1)]


def _ask_them_all(servers: List[dict], identity: str, arch: str,
                  status: Callable) -> List[Tuple[dict, Optional[int]]]:
    """One request per server, all at once, answers paired with servers."""
    from .config import build_server_url

    def ask(server):
        url = (f"{build_server_url(server).rstrip('/')}"
               f"/{identity}/{arch}/{RELEASE_MARKER}")
        try:
            return server, status(url)
        except Exception as exc:  # noqa: BLE001 - an answer, not a crash
            logger.debug("probing %s raised: %s", url, exc)
            return server, None

    if len(servers) == 1:
        return [ask(servers[0])]
    with ThreadPoolExecutor(max_workers=min(8, len(servers))) as pool:
        return list(pool.map(ask, servers))


def _status_of(url: str, timeout: int = 10) -> Optional[int]:
    """The HTTP code of a ``HEAD``, or ``None`` when there was none."""
    import urllib.error
    import urllib.request

    request = urllib.request.Request(url, method="HEAD")
    request.add_header("User-Agent", "urpm-ng")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:
            return answer.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except (urllib.error.URLError, OSError, ValueError) as exc:
        logger.debug("no answer from %s: %s", url, exc)
        return None


def _set_aside(db: "PackageDatabase", server: dict, media: List[dict],
               identity: str, arch: str, code: Optional[int]) -> None:
    """Record that this server dropped the release, and unlink it."""
    try:
        db.record_release_absent(server['id'], identity, arch, code)
    except Exception as exc:  # noqa: BLE001
        logger.warning("could not record that %s dropped Mageia %s: %s",
                       server.get('host'), identity, exc)
        return
    for medium in media:
        try:
            db.unlink_server_media(server['id'], medium['id'])
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not unlink %s from %s: %s",
                           server.get('host'), medium.get('name'), exc)


def _take_back(db: "PackageDatabase", server: dict, media: List[dict],
               identity: str, arch: str) -> None:
    """It answers again : drop the verdict and link it back."""
    try:
        db.clear_release_absent(server['id'], identity, arch)
    except Exception as exc:  # noqa: BLE001
        logger.warning("could not clear the absence of %s: %s",
                       server.get('host'), exc)
        return
    for medium in media:
        try:
            db.link_server_media(server['id'], medium['id'])
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not link %s back to %s: %s",
                           server.get('host'), medium.get('name'), exc)


def relocate_media(
    db: "PackageDatabase",
    media: dict,
    *,
    fetch: Optional[Callable] = None,
    status: Optional[Callable] = None,
) -> Optional[Relocation]:
    """Establish where this release is served from, and act on it.

    Called once, after every server of the medium has failed with a
    refusal that re-asking cannot change, or when the medium has no
    server left at all.

    Two questions, in that order, and the second is only asked when the
    first leaves it open.  :func:`survey_release` asks every server
    whether it still serves the release: that is a measurement, it
    covers all the media of the release at once, and it is written
    down.  Only when it finds nobody left is the mirror API asked
    whether the release is still distributed, which decides between
    « our copy of the mirror list had aged » and « this release is
    archived ».

    So a package or a synthesis that no mirror has, on a release every
    mirror still carries, now relocates nothing at all: it is a missing
    file and the error says so, where before it added archive servers
    to a medium that had no business reading from them.

    Args:
        db: Package database.
        media: The medium row, as the sync is holding it.
        fetch: Seam for the API call, ``(identity, arch) -> [MirrorInfo]``.
            Defaults to :func:`urpm.core.mirrorlist.fetch_mirrors`
            without geo filtering: the question here is whether the API
            knows this release at all, not which of its mirrors the
            operator accepts, and a filter that empties the list would
            read as « archived ».
        status: Seam for the survey, see :func:`survey_release`.

    Returns:
        What was done, or ``None`` when nothing was: a medium that is
        not official, one whose layout is not the Mageia one, a release
        every server still serves, an API that cannot be reached, or an
        answer that leads nowhere.  Never raises: this runs inside a
        sync that has already failed, and its own failure must not
        replace the error the operator needs to read.
    """
    if not media.get('is_official'):
        return None

    identity, arch = release_and_arch(media)
    if not identity or not arch:
        logger.debug("media %s has no official layout, not relocating",
                     media.get('name'))
        return None

    survey = survey_release(db, identity, arch, status=status)
    if survey.serves:
        # Somebody still carries this tree, so the release has not
        # moved and the API has nothing to add: what was wrong is that
        # the medium was reading from mirrors that purged it, and those
        # are now out of the way.  Nothing to say when none was.
        if not survey.changed:
            return None
        return Relocation(kind=RELOCATION_PRUNED, release=identity,
                          servers=survey.serves, dropped=survey.absent)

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
        kind = RELOCATION_REFRESHED
    else:
        roots = _archive_roots_serving(identity, arch, status or _status_of)
        kind = RELOCATION_ARCHIVED
        logger.info("Mageia %s has left the mirror API: it is archived",
                    identity)

    # Every medium of the release moved, not just the one that failed:
    # they share the tree, so repairing them one failed sync at a time
    # would take as many ``media update`` runs as the release has media.
    moving = [media] + [m for m in _release_media(db, identity, arch)
                        if m.get('id') != media.get('id')]
    added = _point_media_at(db, moving, roots, kind)
    if not added:
        return None
    return Relocation(kind=kind, release=identity, servers=added,
                      dropped=survey.absent)


def _archive_roots_serving(identity: str, arch: str,
                           status: Callable) -> List[str]:
    """The archive roots that carry this release, refusals dropped.

    An archive root is data rather than discovery, but whether it
    carries a given release and architecture is neither: Mageia 9 is in
    both archives for ``x86_64`` and in one of them for ``i586``.  A
    root that refuses the release marker is left out, where one that
    does not answer at all is kept: not knowing is not knowing that
    not, and the two roots are the last resort there is.
    """
    keep = []
    for root in archive_roots():
        url = f"{root.rstrip('/')}/{identity}/{arch}/{RELEASE_MARKER}"
        try:
            code = status(url)
        except Exception as exc:  # noqa: BLE001
            logger.debug("probing the archive at %s raised: %s", url, exc)
            code = None
        if _verdict(code) is ABSENT:
            logger.info("the archive at %s does not carry Mageia %s %s",
                        root, identity, arch)
            continue
        keep.append(root)
    return keep


def _point_media_at(db: "PackageDatabase", media: List[dict],
                    roots: List[str], kind: str) -> List[str]:
    """Attach *roots* as servers of every medium in *media*, in order.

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
            for medium in media:
                db.link_server_media(server_id, medium['id'])
        except Exception as exc:  # noqa: BLE001 - one root failing is not all
            logger.warning("could not attach %s to the media of %s: %s",
                           root, kind, exc)
            continue
        linked.append(parsed.hostname)
        logger.info("%d media can now be read from %s",
                    len(media), parsed.hostname)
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
