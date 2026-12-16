"""
Media synchronization for urpm

Downloads synthesis/hdlist files from media sources and imports into cache.
"""

import hashlib
import logging
import os
import shutil
import tempfile
import time
import urllib.request
import urllib.error
from pathlib import Path
from typing import Iterable, Optional, Callable, Tuple, List, Dict
from dataclasses import dataclass

from .archive import MOVED_AWAY, Relocation, relocate_media
from .compression import decompress, decompress_stream
from .synthesis import parse_synthesis
from .hdlist import parse_hdlist
from .database import PackageDatabase


logger = logging.getLogger(__name__)

# Default paths for media metadata
SYNTHESIS_PATH = "media_info/synthesis.hdlist.cz"
HDLIST_PATH = "media_info/hdlist.cz"
MD5SUM_PATH = "media_info/MD5SUM"
FILES_XML_PATH = "media_info/files.xml.lzma"
APPSTREAM_PATH = "media_info/appstream.xml.lzma"

# Public read for anything landing under /var/lib/urpm/medias. shutil.move
# from a tempfile.NamedTemporaryFile preserves its 0o600 mode, and
# shutil.copy2 preserves whatever the source carried — both leave catalog
# files unreadable outside root, which breaks non-privileged `urpm f`,
# AppStream generation, and any client reading the media metadata.
MEDIA_FILE_MODE = 0o644
MEDIA_DIR_MODE = 0o755

#: The mode each artefact urpm-ng writes under ``media_info`` is meant
#: to carry, checked and restored by :func:`enforce_media_info_modes`.
#:
#: This table is the contract, and it is deliberately a closed list
#: rather than "everything in the directory": a file that is not named
#: here is none of our business, so a future artefact that is meant to
#: stay root-only can live in the same directory without this pass
#: flattening it open.  Adding one here is the only edit needed to bring
#: it under the check.
#:
#: The keys come from the path constants above so a filename is spelled
#: once.
MEDIA_INFO_MODES = {
    SYNTHESIS_PATH.rsplit('/', 1)[-1]: MEDIA_FILE_MODE,
    HDLIST_PATH.rsplit('/', 1)[-1]: MEDIA_FILE_MODE,
    MD5SUM_PATH.rsplit('/', 1)[-1]: MEDIA_FILE_MODE,
    FILES_XML_PATH.rsplit('/', 1)[-1]: MEDIA_FILE_MODE,
    APPSTREAM_PATH.rsplit('/', 1)[-1]: MEDIA_FILE_MODE,
}

# ``MOVED_AWAY`` : the statuses that say « this file is not here and
# asking again will not change that ».  All of a medium's servers
# answering one of these is the shape of a release whose tree has moved,
# and the only case where :mod:`urpm.core.archive` is asked about it.
# Defined there, since the survey reads the same codes off the release
# marker, and imported above so that this module's long-standing name
# keeps working.


# Import from config
from .config import (get_base_dir, get_media_local_path, build_server_url,
                     build_media_url, is_local_server, media_relative_path)
# Deprecated imports (kept for migration)
from .config import get_hostname_from_url, get_media_dir


def get_media_cache_dir(media_name: str, media_url: str, base_dir: Path = None) -> Path:
    """DEPRECATED: Use get_media_local_path() instead.

    This function uses the old hostname-based structure.
    New code should use get_media_local_path(media_dict).
    """
    import warnings
    warnings.warn("get_media_cache_dir() is deprecated, use get_media_local_path()", DeprecationWarning)
    if base_dir is None:
        base_dir = get_base_dir()
    hostname = get_hostname_from_url(media_url)
    return get_media_dir(base_dir, hostname, media_name)


@dataclass
class DownloadResult:
    """Result of a download operation."""
    success: bool
    path: Optional[Path] = None
    size: int = 0
    md5: Optional[str] = None
    error: Optional[str] = None
    #: HTTP status when the server answered with one.  Kept apart from
    #: ``error`` so a caller can tell a refusal from a timeout without
    #: reading the sentence we wrote for a human: a release that moved
    #: answers 404 on every mirror, and that is the one case worth
    #: acting on (see :mod:`urpm.core.archive`).
    http_code: Optional[int] = None


@dataclass
class SyncResult:
    """Result of a media sync operation."""
    success: bool
    packages_count: int = 0
    synthesis_downloaded: bool = False
    hdlist_downloaded: bool = False
    error: Optional[str] = None
    # True when the conditional HEAD/MD5 check determined nothing
    # changed and no synthesis re-parse was needed.  Distinguishes
    # "up-to-date" from a genuinely-empty medium.
    skipped: bool = False
    #: Set when the medium had to be pointed somewhere else before it
    #: could be read at all, see :mod:`urpm.core.archive`.  Carried up
    #: rather than printed here: the wording belongs to the CLI, which
    #: is also where the translations are.
    relocation: Optional["Relocation"] = None
    # Hostname of the server that actually served this media (the one
    # that won the failover race, or the only enabled server).  ``None``
    # when the sync failed before any server responded, or when the
    # legacy single-URL model applies.  Displayed by the CLI so a
    # user hunting a stale mirror can spot who served what.
    server_host: Optional[str] = None


def download_file(url: str, dest: Path,
                  progress_callback: Callable[[int, int], None] = None,
                  timeout: int = 30,
                  ip_mode: str = 'auto') -> DownloadResult:
    """Download a file from URL to destination.

    Args:
        url: URL to download
        dest: Destination path
        progress_callback: Optional callback(downloaded_bytes, total_bytes)
        timeout: Connection timeout in seconds
        ip_mode: IP version preference ('auto', 'ipv4', 'ipv6', 'dual')

    Returns:
        DownloadResult with success status and metadata
    """
    import socket
    from .config import get_socket_family_for_ip_mode

    # Force IPv4/IPv6 by patching getaddrinfo temporarily
    family = get_socket_family_for_ip_mode(ip_mode)
    original_getaddrinfo = socket.getaddrinfo

    def patched_getaddrinfo(host, port, fam=0, *args, **kwargs):
        # Force the socket family for hostname resolution
        return original_getaddrinfo(host, port, family, *args, **kwargs)

    try:
        socket.getaddrinfo = patched_getaddrinfo

        req = urllib.request.Request(url)
        req.add_header('User-Agent', 'urpm/0.1')

        with urllib.request.urlopen(req, timeout=timeout) as response:
            total_size = int(response.headers.get('Content-Length', 0))
            downloaded = 0
            md5_hash = hashlib.md5()

            dest.parent.mkdir(parents=True, exist_ok=True)

            with open(dest, 'wb') as f:
                while True:
                    chunk = response.read(8192)
                    if not chunk:
                        break
                    f.write(chunk)
                    md5_hash.update(chunk)
                    downloaded += len(chunk)

                    if progress_callback:
                        progress_callback(downloaded, total_size)

            return DownloadResult(
                success=True,
                path=dest,
                size=downloaded,
                md5=md5_hash.hexdigest()
            )

    except urllib.error.HTTPError as e:
        return DownloadResult(success=False, error=f"HTTP {e.code}: {e.reason}",
                              http_code=e.code)
    except urllib.error.URLError as e:
        return DownloadResult(success=False, error=f"URL error: {e.reason}")
    except Exception as e:
        return DownloadResult(success=False, error=str(e))
    finally:
        socket.getaddrinfo = original_getaddrinfo


def get_media_base_url(media_url: str) -> str:
    """Normalize media URL to base path.

    Handles URLs that may or may not end with /
    """
    url = media_url.rstrip('/')
    return url


def build_synthesis_url(media_url: str) -> str:
    """Build full URL for synthesis file."""
    base = get_media_base_url(media_url)
    return f"{base}/{SYNTHESIS_PATH}"


def build_hdlist_url(media_url: str) -> str:
    """Build full URL for hdlist file."""
    base = get_media_base_url(media_url)
    return f"{base}/{HDLIST_PATH}"


def build_md5sum_url(media_url: str) -> str:
    """Build full URL for MD5SUM file."""
    base = get_media_base_url(media_url)
    return f"{base}/{MD5SUM_PATH}"


# =============================================================================
# New v8 schema functions (server/media dicts)
# =============================================================================

def build_synthesis_url_v8(server: dict, media: dict) -> str:
    """Build full URL for synthesis file using server/media model."""
    base_url = build_media_url(server, media)
    return f"{base_url}/{SYNTHESIS_PATH}"


def build_hdlist_url_v8(server: dict, media: dict) -> str:
    """Build full URL for hdlist file using server/media model."""
    base_url = build_media_url(server, media)
    return f"{base_url}/{HDLIST_PATH}"


def build_md5sum_url_v8(server: dict, media: dict) -> str:
    """Build full URL for MD5SUM file using server/media model."""
    base_url = build_media_url(server, media)
    return f"{base_url}/{MD5SUM_PATH}"


def servers_for_media(db, media: dict, enabled_only: bool = True) -> List[dict]:
    """The servers that can supply *media*'s **metadata**, best first.

    Two things happen here, and the second one is the important one.

    First, the step the database layer cannot do: a ``cdrom`` row says
    *which* disc, never *where*, so it is matched against what is
    mounted right now.  A disc that is present becomes an ordinary
    ``file`` server; one that is absent drops out.  Callers then work
    on plain servers throughout.

    Second, **a disc is put last, whatever its priority.**  Metadata
    and files want opposite things from a source.  For a file, the
    cheapest origin wins, and that is the disc while it is in the
    drive.  For metadata, the *most complete* source wins, and a
    pressing is a subset: a Mageia 10 DVD declares 4488 packages of a
    ``Core Release`` that a mirror declares 38861 of, and no
    ``updates`` media at all.  Taking the disc's synthesis because it
    outranks the mirror would silently shrink the medium to what the
    pressing happens to carry, and every other package in it would
    vanish from the pool.  That is exactly what happened the first
    time a disc was attached to a configured machine: ``media update``
    re-parsed ``Core Release`` from the disc and tried to drop 34373
    packages.

    Ordering rather than excluding, because the fallback still has to
    work: with no mirror configured, or none reachable, the disc is
    the only thing that can supply the metadata, and that is the whole
    point of an offline install or upgrade.  The caller tries
    candidates in order and falls through on failure, so « mirrors
    first, disc last » gives both behaviours with no special case.

    Args:
        db: Database instance.
        media: Media dict, needed for its shared ``relative_path``
            when a link carries no override.
        enabled_only: Passed through to the query.

    Returns:
        Server dicts, ready to be handed to :func:`build_media_url` or
        :func:`download_from_server`: the mirrors in the order the
        query ranked them, then any disc that is actually mounted.
    """
    from .removable import is_removable_server, mounted_removable, resolve

    servers = db.get_servers_for_media(media['id'], enabled_only=enabled_only)
    if not any(is_removable_server(s) for s in servers):
        return servers

    mounts = mounted_removable()
    mirrors = []
    discs = []
    for server in servers:
        if not is_removable_server(server):
            mirrors.append(server)
            continue
        located = resolve(server, media_relative_path(server, media), mounts)
        if located is not None:
            discs.append(located)
        else:
            logger.debug("Removable source %s has no mounted disc for %s",
                         server['name'], media['name'])
    return mirrors + discs


def download_from_server(url: str, dest: Path, server: dict,
                         progress_callback: Callable[[int, int], None] = None,
                         timeout: int = 30) -> DownloadResult:
    """Download a file from a server (handles both http(s) and file://).

    Args:
        url: Full URL or local path
        dest: Destination path
        server: Server dict (used to check if local)
        progress_callback: Optional callback(downloaded_bytes, total_bytes)
        timeout: Connection timeout in seconds

    Returns:
        DownloadResult with success status and metadata
    """
    if is_local_server(server):
        # Local file copy
        try:
            # Extract path from file:// URL
            if url.startswith('file://'):
                source_path = Path(url[7:])  # Remove 'file://'
            else:
                source_path = Path(url)
            if not source_path.exists():
                return DownloadResult(success=False, error=f"File not found: {url}")

            dest.parent.mkdir(parents=True, exist_ok=True)

            # Calculate MD5 while copying
            md5_hash = hashlib.md5()
            size = 0

            with open(source_path, 'rb') as src, open(dest, 'wb') as dst:
                while True:
                    chunk = src.read(8192)
                    if not chunk:
                        break
                    dst.write(chunk)
                    md5_hash.update(chunk)
                    size += len(chunk)
                    if progress_callback:
                        progress_callback(size, source_path.stat().st_size)

            return DownloadResult(
                success=True,
                path=dest,
                size=size,
                md5=md5_hash.hexdigest()
            )

        except Exception as e:
            return DownloadResult(success=False, error=str(e))
    else:
        # HTTP(S) download - use server's IP mode preference
        ip_mode = server.get('ip_mode', 'auto') if server else 'auto'
        return download_file(url, dest, progress_callback, timeout, ip_mode=ip_mode)


def get_effective_media_url(db, media: dict) -> Tuple[Optional[dict], Optional[str]]:
    """Get the best server and full media URL for a media.

    Tries servers in priority order. Falls back to legacy media['url'] if no
    servers are linked.

    Args:
        db: Database instance
        media: Media dict

    Returns:
        Tuple of (server_dict or None, full_media_url or None)
        If using legacy URL, server_dict is None
    """
    # Best linked server, skipping removable discs that are not in the
    # drive.  Going through the ranked list rather than asking for a
    # single best one matters here: when the top-ranked server is an
    # absent disc, the mirror behind it is still a perfectly good
    # answer, and giving up would fall through to the legacy URL.
    servers = servers_for_media(db, media, enabled_only=True)

    if servers:
        # Use new model: server + relative path for that pair
        server = servers[0]
        return server, build_media_url(server, media)

    # Fallback to legacy URL in media table
    if media.get('url'):
        return None, media['url']

    # No way to access this media
    return None, None


def parse_md5sum_file(content: str) -> dict:
    """Parse MD5SUM file content.

    Format: <md5>  <filename>

    Returns:
        Dict mapping filename to md5
    """
    result = {}
    for line in content.strip().split('\n'):
        if not line or line.startswith('#'):
            continue
        parts = line.split(None, 1)
        if len(parts) == 2:
            md5, filename = parts
            # Remove leading ./ if present
            filename = filename.lstrip('./')
            result[filename] = md5
    return result


def publishes_file_index(media_dir: Path) -> Optional[bool]:
    """Does this medium publish a file index at all?

    Read from the ``MD5SUM`` already sitting in the medium's own cache,
    which lists what the publisher generated.  No network: the file was
    downloaded with the synthesis, and it is the only statement we have
    about what the medium *offers* rather than about what we happen to
    hold.

    The question exists because an absent ``files.xml.lzma`` has two
    opposite meanings.  Either the medium publishes one and we have not
    fetched it, which an update repairs, or the medium publishes none,
    and then telling the operator to run an update sends them after
    something that will never arrive.  A medium built by hand, which is
    what a local tree usually is, often has no index at all.

    Returns:
        ``True`` when the index is advertised, ``False`` when the
        listing is there and does not mention it, and ``None`` when
        there is no listing to read, which is not an answer and must
        not be treated as one.
    """
    md5sum = media_dir / MD5SUM_PATH
    try:
        content = md5sum.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return None
    advertised = parse_md5sum_file(content)
    if not advertised:
        return None
    return FILES_XML_PATH.rsplit('/', 1)[-1] in advertised


def head_synthesis(synthesis_url: str, server: dict = None,
                   timeout: int = 10) -> Optional[str]:
    """HTTP HEAD on synthesis to retrieve Last-Modified header.

    This is the lightest possible freshness check — no body is downloaded.
    For local file:// servers, falls back to filesystem mtime.

    Args:
        synthesis_url: Full URL to synthesis.hdlist.cz.
        server: Optional server dict (to detect file:// servers).
        timeout: Connection timeout in seconds.

    Returns:
        Last-Modified header value as string, or None if HEAD fails
        or the server doesn't provide the header.
    """
    if server and is_local_server(server):
        # Local file — use mtime directly
        from email.utils import formatdate
        local_path = synthesis_url.replace('file://', '')
        try:
            mtime = Path(local_path).stat().st_mtime
            return formatdate(mtime, usegmt=True)
        except OSError:
            return None

    try:
        req = urllib.request.Request(synthesis_url, method='HEAD')
        req.add_header('User-Agent', 'urpm/0.1')
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.headers.get('Last-Modified')
    except Exception:
        return None


def sync_media_tail(db: PackageDatabase, media_id: int,
                    base_dir: Path = None,
                    skip_appstream: bool = False) -> bool:
    """Refresh what ``install`` and ``upgrade`` never read.

    A media sync splits cleanly in two.  The head — synthesis, parse,
    import — is what a resolution needs, and weighs a few megabytes.
    The tail is ``files.xml.lzma`` and the AppStream catalogue built
    from it: nine tenths of the bytes, read only later by ``urpm f``,
    ``urpm show --files`` and the distupgrade file-provides injection.

    Putting that tail behind its own entry point is what lets a manual
    ``urpm media update`` hand the terminal back after the head.  It
    cannot simply be "the same sync, run again later": ``sync_media``
    returns early once the freshness check reports nothing changed, and
    the tail sits past that return, so a re-run right after a sync
    would skip every medium and the tail would never happen at all.

    Standing on its own costs one ``MD5SUM`` per medium — 576 bytes —
    re-fetched rather than handed over from the sync that preceded it.
    That is cheaper than carrying state between two processes, and it
    keeps the function callable from anywhere: the CLI when no daemon
    answers, ``urpmd`` when one does.

    The freshness condition is the file's own: ``files.xml.lzma`` is
    fetched when ``media.files_xml_md5`` differs from what ``MD5SUM``
    advertises, whatever the synthesis did.  AppStream then keys on the
    file's ``(mtime, size)``, so it follows by itself.

    Args:
        db: Database instance.
        media_id: Which medium to complete.
        base_dir: Base urpm directory; auto-detected when ``None``.
        skip_appstream: Fetch the file index but leave the AppStream
            catalogue alone.

    Returns:
        True when the medium was processed, False when no server could
        be reached.  Never raises: it runs after a sync that already
        succeeded, and a stale file index must not turn that into a
        failure.
    """
    if base_dir is None:
        base_dir = get_base_dir()

    media = db.get_media_by_id(media_id)
    if not media:
        return False
    media_name = media['name']

    linked_servers = servers_for_media(db, media, enabled_only=True)
    if linked_servers:
        candidates = [(s, build_media_url(s, media)) for s in linked_servers]
    elif media.get('url'):
        candidates = [(None, media['url'])]
    else:
        return False

    cache_media_info = get_media_local_path(media, base_dir) / "media_info"

    # MD5SUM first: it carries the condition for everything below.  Try
    # the candidates in the order the pool ranked them, exactly as the
    # synthesis fetch does, so a dead mirror does not strand the tail.
    md5sums = {}
    server = None
    media_url = None
    for candidate, candidate_url in candidates:
        url = (build_md5sum_url_v8(candidate, media) if candidate
               else build_md5sum_url(candidate_url))
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            result = (download_from_server(url, tmp_path, candidate)
                      if candidate else download_file(url, tmp_path))
            if not result.success:
                continue
            md5sums = parse_md5sum_file(tmp_path.read_text())
        except Exception as exc:  # noqa: BLE001
            logger.debug("MD5SUM unreadable for %s: %s", media_name, exc)
            continue
        finally:
            tmp_path.unlink(missing_ok=True)
        server, media_url = candidate, candidate_url
        break

    if media_url is None:
        logger.warning("No mirror answered for the file index of %s",
                       media_name)
        return False

    try:
        _fetch_files_xml_if_changed(
            db, media_id, media, server, media_url,
            cache_media_info, md5sums,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("files.xml.lzma refresh failed for %s: %s",
                       media_name, exc)

    if not skip_appstream:
        try:
            from .appstream import AppStreamManager
            AppStreamManager(db, base_dir).sync_media_appstream(
                media_id=media_id,
                media_name=media_name,
                media_url=media_url,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("AppStream sync failed for %s: %s",
                           media_name, exc)

    return True


def media_ids_needing_tail(db: PackageDatabase,
                           resynced_ids: Iterable[int] = (),
                           base_dir: Path = None,
                           limit_to: Optional[Iterable[int]] = None,
                           ) -> List[int]:
    """Which media must go through :func:`sync_media_tail`.

    Two reasons, and the second one used to be missing.

    A medium whose synthesis was just re-imported obviously needs its
    tail: that is *resynced_ids*, in the order the caller gives them.

    A medium with **no file index on disk** needs it just as much, and
    its synthesis says nothing about that.  The tail is best effort by
    design: it swallows its own errors (a mirror that answered for the
    synthesis and not for ``MD5SUM``, a checksum mismatch, a lost
    connection), and it is often handed to ``urpmd`` to run in the
    background, where a shutdown ends it quietly.  When that happens
    the index is simply absent, and the freshness check at the head of
    the next sync reports « up to date » and returns before the tail.
    So nobody ever came back for it, while ``urpm f`` kept telling the
    operator to run the very command that had just skipped it.

    ``sync_media_tail`` is already conditional and idempotent, keyed on
    the MD5 that ``MD5SUM`` advertises, so adding a medium here costs
    one ``MD5SUM`` fetch — 576 bytes — and only for a medium that is
    actually missing its index.  On a healthy machine this returns
    exactly *resynced_ids* and no extra byte leaves the host.

    A medium whose ``MD5SUM`` does not list ``files.xml.lzma`` at all
    stays in the answer at every call, for that one small fetch: the
    alternative, remembering the refusal, would hide a mirror that
    starts publishing one.

    Args:
        db: Database instance.
        resynced_ids: media whose synthesis was just re-imported.
        base_dir: Base urpm directory; auto-detected when ``None``.
            Pass the one derived from ``--urpm-root`` so the sweep
            looks in the right root's cache.
        limit_to: when given, only these media are considered for the
            missing-index sweep.  ``urpm media update <name>`` is a
            targeted intent and has no business fetching the index of
            a medium nobody named.

    Returns:
        Media ids, *resynced_ids* first and without duplicates.
    """
    if base_dir is None:
        base_dir = get_base_dir()

    wanted = list(dict.fromkeys(resynced_ids))
    seen = set(wanted)
    allowed = None if limit_to is None else set(limit_to)

    for media in db.list_media():
        media_id = media['id']
        if media_id in seen or not media.get('enabled', True):
            continue
        if allowed is not None and media_id not in allowed:
            continue
        index = get_media_local_path(media, base_dir) / FILES_XML_PATH
        if not index.exists():
            wanted.append(media_id)
            seen.add(media_id)

    return wanted


def _fetch_files_xml_if_changed(db: PackageDatabase, media_id: int,
                                media: dict, server: Optional[dict],
                                media_url: str, cache_media_info: Path,
                                md5sums: dict) -> None:
    """Refresh ``files.xml.lzma`` in ``cache_media_info`` when it changed.

    Conditional download keyed on the MD5 reported in the just-parsed
    ``MD5SUM`` file (same source of truth as for ``synthesis.hdlist.cz``).
    If the remote MD5 matches what we stored last time, nothing is
    downloaded and we exit silently.  When MD5SUM doesn't list
    ``files.xml.lzma`` at all, we leave whatever is on disk in place.

    The freshly downloaded file is not parsed nor imported anywhere —
    ``urpm f`` streams it directly via
    :func:`urpm.core.files_xml.iter_file_matches`.

    Args:
        db: Database instance — used to read and update
            ``media.files_xml_md5``.
        media_id: Numeric media id.
        media: Media dict (v8 schema info).
        server: Server dict the synthesis was just fetched from, or
            ``None`` for the legacy single-URL flow.
        media_url: Effective media URL, used by the legacy URL
            builders when ``server`` is ``None``.
        cache_media_info: ``<media>/media_info`` destination directory.
        md5sums: Parsed contents of the ``MD5SUM`` file already
            downloaded for the synthesis check.
    """
    remote_md5 = md5sums.get('files.xml.lzma')
    if not remote_md5:
        # No entry in MD5SUM — either the medium does not publish a
        # files.xml.lzma (some mirrors / dev media) or MD5SUM was
        # unavailable.  Leave on-disk state untouched.
        return

    media_info = db.get_media_by_id(media_id)
    stored_md5 = (media_info or {}).get('files_xml_md5')
    dest = cache_media_info / FILES_XML_PATH.split('/')[-1]

    if stored_md5 == remote_md5 and dest.exists():
        return  # Up to date, nothing to fetch.

    files_xml_url = (
        f"{build_media_url(server, media)}/{FILES_XML_PATH}"
        if server
        else f"{media_url}/{FILES_XML_PATH}"
    )

    with tempfile.NamedTemporaryFile(
        delete=False, suffix='.files.xml.lzma',
    ) as tmp:
        tmp_path = Path(tmp.name)
    try:
        if server:
            result = download_from_server(files_xml_url, tmp_path, server)
        else:
            result = download_file(files_xml_url, tmp_path)
        if not result.success:
            logger.debug(
                "files.xml.lzma download failed for media %d: %s",
                media_id, getattr(result, 'error', 'unknown'),
            )
            return
        # Verify the body we received hashes to what MD5SUM advertised.
        # ``download_*`` already streams a hash alongside the bytes, so
        # this is a cheap comparison.  A mismatch points at a corrupted
        # or stale mirror — keep the previous on-disk copy (if any),
        # leave ``media.files_xml_md5`` untouched so the next ``urpm
        # media update`` retries.
        if result.md5 != remote_md5:
            logger.warning(
                "files.xml.lzma checksum mismatch for media %d "
                "(got %s, expected %s); keeping previous copy",
                media_id, result.md5, remote_md5,
            )
            return
        shutil.move(str(tmp_path), str(dest))
        os.chmod(dest, MEDIA_FILE_MODE)
        db.update_media_files_xml_md5(media_id, remote_md5)
    finally:
        tmp_path.unlink(missing_ok=True)


def advertised_synthesis_md5(server: Optional[dict], media_url: str,
                             media: Optional[dict] = None,
                             filename: str = "synthesis.hdlist.cz",
                             ) -> Optional[str]:
    """What a medium says one of its metadata files hashes to.

    Read from that medium's own ``MD5SUM``, 576 bytes, and always from
    **the very server the file came from**.  Comparing one mirror's
    body against another mirror's checksum would reject a mirror that
    is merely, and consistently, a snapshot behind — which is a state
    rpm-based distributions live with and urpmi always accepted.  What
    must be refused is a single server disagreeing with itself.

    Args:
        server: the server the file was downloaded from, or ``None``
            for the legacy single-URL flow.
        media_url: effective media URL, used by the legacy builders.
        media: media dict, for the v8 URL builders.
        filename: the entry to read, ``synthesis.hdlist.cz`` by
            default, ``hdlist.cz`` for the full metadata.

    Returns:
        The advertised MD5, or ``None`` when the medium publishes no
        ``MD5SUM``, does not list that file in it, or the file could
        not be fetched.  A ``None`` means "cannot verify", never
        "mismatch": callers import unverified rather than refuse a
        medium whose publisher ships no checksum at all.
    """
    url = (build_md5sum_url_v8(server, media) if server and media
           else build_md5sum_url(media_url))

    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        result = (download_from_server(url, tmp_path, server) if server
                  else download_file(url, tmp_path))
        if not result.success:
            logger.debug("MD5SUM unavailable at %s: %s", url, result.error)
            return None
        return parse_md5sum_file(tmp_path.read_text()).get(filename)
    except Exception as exc:  # noqa: BLE001
        logger.debug("MD5SUM unreadable at %s: %s", url, exc)
        return None
    finally:
        tmp_path.unlink(missing_ok=True)


def check_media_update_needed(db: PackageDatabase, media_id: int,
                              media_url: str,
                              server: dict = None,
                              media: dict = None) -> Tuple[bool, Optional[str]]:
    """Check if a media needs to be updated.

    Two-tier freshness check, lightest first:

    1. **HTTP HEAD** on synthesis.hdlist.cz → compare ``Last-Modified``
       with stored value.  If unchanged, return immediately (no download).
    2. **MD5SUM fallback** — download the small MD5SUM file and compare
       the synthesis hash.  Used when HEAD fails (405, no header, etc.)
       or when Last-Modified changed (to confirm with content hash).

    Args:
        db: Database instance
        media_id: Media ID
        media_url: Full URL to the media (for legacy compatibility)
        server: Optional server dict (v8 schema, used for file:// handling)
        media: Optional media dict (v8 schema)

    Returns:
        Tuple of (needs_update, new_md5)
    """
    media_info = db.get_media_by_id(media_id)

    # --- Tier 1: HTTP HEAD (cheapest) ---
    if server and media:
        synthesis_url = build_synthesis_url_v8(server, media)
    else:
        synthesis_url = build_synthesis_url(media_url)

    remote_last_modified = head_synthesis(synthesis_url, server)

    if remote_last_modified and media_info:
        stored_last_modified = media_info.get('synthesis_last_modified')
        if stored_last_modified and stored_last_modified == remote_last_modified:
            logger.debug("Media %d: HEAD Last-Modified unchanged, skipping",
                         media_id)
            return False, media_info.get('synthesis_md5')

    # --- Tier 2: MD5SUM download (fallback / confirmation) ---
    try:
        if server and media:
            md5_url = build_md5sum_url_v8(server, media)
        else:
            md5_url = build_md5sum_url(media_url)

        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp_path = Path(tmp.name)

        if server:
            result = download_from_server(md5_url, tmp_path, server)
        else:
            result = download_file(md5_url, tmp_path)

        if not result.success:
            tmp_path.unlink(missing_ok=True)
            return True, None

        content = tmp_path.read_text()
        tmp_path.unlink()

        md5sums = parse_md5sum_file(content)
        synthesis_md5 = md5sums.get('synthesis.hdlist.cz')

        if not synthesis_md5:
            return True, None

        if media_info and media_info.get('synthesis_md5') == synthesis_md5:
            # MD5 identical — HEAD gave a false positive (or wasn't available).
            # Update stored Last-Modified so next check skips via HEAD.
            if remote_last_modified:
                db.update_media_sync_info(media_id, synthesis_md5,
                                          remote_last_modified)
            return False, synthesis_md5

        return True, synthesis_md5

    except Exception:
        return True, None


def sync_media(db: PackageDatabase, media_name: str,
               progress_callback: Callable[[str, int, int], None] = None,
               force: bool = False,
               download_hdlist: bool = False,
               urpm_root: str = None,
               skip_appstream: bool = False,
               defer_tail: bool = False,
               relocation: Optional[Relocation] = None) -> SyncResult:
    """Synchronize a media source.

    Downloads synthesis (and optionally hdlist), parses and imports into DB.
    Supports both v8 schema (server/media) and legacy (media.url) models.

    Args:
        db: Database instance
        media_name: Name of media to sync
        progress_callback: Optional callback(stage, current, total)
        force: Force update even if MD5 matches
        download_hdlist: Also download hdlist for full metadata
        urpm_root: If set, store files in <urpm_root>/var/lib/urpm/
        skip_appstream: Skip AppStream sync (default: False)
        relocation: What was done to make this medium reachable, when
            this call is the second one, after
            :func:`~urpm.core.archive.relocate_media` moved it.  Set by
            that retry and by nothing else: it is both the answer
            carried back to the caller and the guard that keeps the
            retry from happening twice.

    Returns:
        SyncResult with status
    """
    # Determine base directory (normal or urpm_root)
    base_dir = get_base_dir(urpm_root=urpm_root)
    media = db.get_media(media_name)
    if not media:
        return SyncResult(success=False, error=f"Media '{media_name}' not found")

    if not media['enabled']:
        return SyncResult(success=False, error=f"Media '{media_name}' is disabled")

    media_id = media['id']

    # Build an ordered list of (server_dict, media_url) candidates to try.
    # get_servers_for_media() already orders by priority DESC, bandwidth_kbps DESC
    # so we try the fastest/most reliable servers first.
    # Falls back to a single legacy URL entry if no servers are linked.
    linked_servers = servers_for_media(db, media, enabled_only=True)
    if linked_servers:
        server_candidates = [
            (s, build_media_url(s, media)) for s in linked_servers
        ]
    elif media.get('url'):
        server_candidates = [(None, media['url'])]
    else:
        # No server left at all, which is also what a medium looks like
        # once a survey has set aside every mirror that purged its
        # release.  Asking again is what makes that state recoverable:
        # the survey re-probes the servers it set aside, takes back any
        # that answers, and the archive is reached from here too.
        # Without this the first survey would be final, and a mirror
        # caught mid-rsync would cost a medium for good.
        regained = (relocate_media(db, media) if relocation is None
                    else None)
        if regained is not None and regained.servers:
            return sync_media(
                db, media_name, progress_callback=progress_callback,
                force=force, download_hdlist=download_hdlist,
                urpm_root=urpm_root, skip_appstream=skip_appstream,
                defer_tail=defer_tail, relocation=regained,
            )
        return SyncResult(success=False, error=f"No server available for '{media_name}'")

    # Check if update needed using the best available server.
    # On failure check_media_update_needed already returns (True, None),
    # meaning we'll proceed with the download — acceptable behaviour.
    #
    # The MD5 it brings back is what the medium *advertises* for its
    # synthesis, and the download loop below checks the body against
    # it.  It used to be dropped on the floor, and that is how a medium
    # could be imported from a file it was never served: a mirror in
    # the middle of its rsync publishes the new ``MD5SUM`` before the
    # new ``synthesis.hdlist.cz`` (the names sort that way), so for the
    # length of that window it advertises one snapshot and serves the
    # previous one.  We imported the previous one, stored the hash of
    # what we received as the medium's state, and the medium stayed
    # short of several hundred packages with ``media update`` answering
    # « up to date ».
    advertised_md5 = None
    first_server, first_url = server_candidates[0]
    if not force:
        needs_update, advertised_md5 = check_media_update_needed(
            db, media_id, first_url, server=first_server, media=media
        )
        if not needs_update:
            if progress_callback:
                progress_callback("up-to-date", 0, 0)
            return SyncResult(
                success=True, packages_count=0, skipped=True,
                server_host=(first_server or {}).get('host'),
                relocation=relocation,
            )

    # Create temp directory for downloads
    with tempfile.TemporaryDirectory(prefix='urpm_sync_') as tmpdir:
        tmpdir = Path(tmpdir)

        if progress_callback:
            progress_callback("downloading synthesis", 0, 0)

        synthesis_path = tmpdir / "synthesis.hdlist.cz"

        def dl_progress(current, total):
            if progress_callback:
                progress_callback("downloading synthesis", current, total)

        # Try servers in order until one succeeds (failover).
        # We update server stats on each attempt so slow/broken servers
        # are gradually deprioritised for future syncs.
        server = None
        media_url = None
        result = None
        all_errors = []
        # One entry per server that failed, holding the status it
        # answered with, or None when it did not answer at all
        # (timeout, TLS, DNS).  A server whose body did not match what
        # the medium advertises leaves no entry at all: it *has* the
        # file.  Read below, where relocating asks that every server
        # have refused and that every refusal be a definitive one.
        refusals = []

        for candidate, candidate_url in server_candidates:
            synthesis_url = (
                build_synthesis_url_v8(candidate, media) if candidate
                else build_synthesis_url(candidate_url)
            )
            t_start = time.time()
            attempt = (
                download_from_server(synthesis_url, synthesis_path, candidate, dl_progress)
                if candidate
                else download_file(synthesis_url, synthesis_path, dl_progress)
            )
            elapsed = time.time() - t_start

            if candidate and candidate.get('id'):
                sid = candidate['id']
                if attempt.success and elapsed >= 0.5 and attempt.size:
                    kbps = int(attempt.size / elapsed / 1024)
                    db.update_server_stats(sid, success=True, bandwidth_kbps=kbps)
                elif attempt.success:
                    db.update_server_stats(sid, success=True)
                else:
                    db.update_server_stats(sid, success=False)

            name = candidate['name'] if candidate else candidate_url

            if attempt.success:
                expected = advertised_md5
                if expected is None or attempt.md5 != expected:
                    # Either there is nothing to compare with, or what
                    # we are holding disagrees — which can also simply
                    # mean the mirror finished its rsync between the
                    # freshness check and now.  Ask this very server
                    # again, 576 bytes, and judge on its fresh answer.
                    expected = advertised_synthesis_md5(
                        candidate, candidate_url, media)

                if expected and attempt.md5 != expected:
                    # The body is not the one this medium advertises.
                    # Importing it would declare a medium we were never
                    # served: fewer packages, or other ones, with no
                    # way to tell afterwards.  Next mirror.
                    message = (
                        f"{name}: synthesis does not match the MD5 the "
                        f"medium advertises (got {attempt.md5}, "
                        f"expected {expected})")
                    logger.warning("%s", message)
                    all_errors.append(message)
                    continue

                server = candidate
                media_url = candidate_url
                result = attempt
                advertised_md5 = expected
                break

            refusals.append(attempt.http_code)
            all_errors.append(f"{name}: {attempt.error}")
            # logger.warning(f"Sync failed on {name}: {attempt.error}")
            print((f"Sync failed on {name}: {attempt.error}"))

        if result is None or not result.success:
            # Every server refused the file outright, which is what a
            # release that moved looks like: the path is still correct,
            # the mirrors simply no longer carry it.  Ask once where it
            # went, repair the medium's server list, and try again.  A
            # timeout or a certificate error does not come here: those
            # are one mirror's own trouble, and re-pointing a medium
            # over them would be acting on noise.
            if (relocation is None
                    and len(refusals) == len(server_candidates)
                    and all(code in MOVED_AWAY for code in refusals)):
                moved = relocate_media(db, media)
                if moved is not None:
                    return sync_media(
                        db, media_name, progress_callback=progress_callback,
                        force=force, download_hdlist=download_hdlist,
                        urpm_root=urpm_root, skip_appstream=skip_appstream,
                        defer_tail=defer_tail, relocation=moved,
                    )
            return SyncResult(
                success=False,
                error=f"Failed to download synthesis (tried {len(server_candidates)} server(s)): "
                      + "; ".join(all_errors[-3:])
            )

        synthesis_downloaded = True
        hdlist_downloaded = False

        # Optionally download hdlist
        if download_hdlist:
            if progress_callback:
                progress_callback("downloading hdlist", 0, 0)

            if server:
                hdlist_url = build_hdlist_url_v8(server, media)
            else:
                hdlist_url = build_hdlist_url(media_url)

            hdlist_path = tmpdir / "hdlist.cz"

            def hdl_progress(current, total):
                if progress_callback:
                    progress_callback("downloading hdlist", current, total)

            if server:
                hdl_result = download_from_server(hdlist_url, hdlist_path, server, hdl_progress)
            else:
                hdl_result = download_file(hdlist_url, hdlist_path, hdl_progress)

            hdlist_downloaded = hdl_result.success

            if hdlist_downloaded:
                # Same rule as the synthesis: a body that does not
                # match what the medium advertises is not this medium's
                # metadata.  The sync does not fail over it — hdlist is
                # the optional full metadata — but the file is dropped
                # rather than cached under the medium's name.
                expected_hdlist = advertised_synthesis_md5(
                    server, media_url, media, filename="hdlist.cz")
                if expected_hdlist and hdl_result.md5 != expected_hdlist:
                    logger.warning(
                        "hdlist.cz from %s does not match the MD5 the "
                        "medium advertises (got %s, expected %s); not "
                        "caching it",
                        (server or {}).get('name') or media_url,
                        hdl_result.md5, expected_hdlist,
                    )
                    hdlist_downloaded = False

        # Parse and import synthesis (UPSERT handles obsolete packages)
        if progress_callback:
            progress_callback("parsing synthesis", 0, 0)

        try:
            packages = parse_synthesis(synthesis_path)

            def import_progress(count, name):
                if progress_callback:
                    progress_callback(f"importing: {name}", count, 0)

            count = db.import_packages(
                packages,
                media_id=media_id,
                source='synthesis',
                progress_callback=import_progress
            )

        except Exception as e:
            return SyncResult(
                success=False,
                error=f"Failed to parse synthesis: {e}"
            )

        # Copy files to permanent cache
        # v8 schema: official/<relative_path>/ or custom/<short_name>/
        # Legacy: <hostname>/<media_name>/
        if media.get('relative_path'):
            # v8 schema - use new path structure
            cache_media_dir = get_media_local_path(media, base_dir)
        else:
            # Legacy - use old hostname-based structure
            cache_media_dir = get_media_cache_dir(media_name, media_url)

        cache_media_info = cache_media_dir / "media_info"
        cache_media_info.mkdir(parents=True, exist_ok=True)
        os.chmod(cache_media_info, MEDIA_DIR_MODE)

        # Copy synthesis
        cache_synthesis = cache_media_info / "synthesis.hdlist.cz"
        shutil.copy2(synthesis_path, cache_synthesis)
        os.chmod(cache_synthesis, MEDIA_FILE_MODE)

        # Copy hdlist if downloaded
        if hdlist_downloaded:
            cache_hdlist = cache_media_info / "hdlist.cz"
            shutil.copy2(tmpdir / "hdlist.cz", cache_hdlist)
            os.chmod(cache_hdlist, MEDIA_FILE_MODE)

        # Download and copy MD5SUM
        if server:
            md5sum_url = build_md5sum_url_v8(server, media)
        else:
            md5sum_url = build_md5sum_url(media_url)

        md5sum_path = tmpdir / "MD5SUM"

        if server:
            md5_result = download_from_server(md5sum_url, md5sum_path, server)
        else:
            md5_result = download_file(md5sum_url, md5sum_path)

        # Parse MD5SUM once — both synthesis state-update (above) and
        # the files.xml.lzma conditional fetch (below) rely on it.
        md5sums = {}
        if md5_result.success:
            cache_md5sum = cache_media_info / "MD5SUM"
            shutil.copy2(md5sum_path, cache_md5sum)
            os.chmod(cache_md5sum, MEDIA_FILE_MODE)
            try:
                md5sums = parse_md5sum_file(md5sum_path.read_text())
            except Exception as exc:
                # MD5SUM is best-effort here: ``OSError`` if the temp
                # file vanished, ``ValueError`` / ``UnicodeDecodeError``
                # if the body is malformed.  None of those should
                # abort a synthesis sync that already succeeded.
                logger.debug(
                    "Could not parse MD5SUM for %s: %s",
                    media_name, exc,
                )

        # Retrieve Last-Modified from the server we just synced from
        sync_synthesis_url = (
            build_synthesis_url_v8(server, media) if server
            else build_synthesis_url(media_url)
        )
        last_modified = head_synthesis(sync_synthesis_url, server)

        # Update media sync info (thread-safe).  ``result.md5`` is the
        # hash of the body we imported, and the loop above made sure it
        # is the one the medium advertises whenever the medium says so,
        # which is what makes the ``Last-Modified`` shortcut in
        # :func:`check_media_update_needed` safe: the state we store
        # now describes a medium we really were served.
        db.update_media_sync_info(media_id, result.md5, last_modified)

        # Conditionally fetch files.xml.lzma alongside the synthesis.
        # The file is consumed on demand by ``urpm f`` (no DB import);
        # we only refresh it when MD5SUM says it changed.  Errors are
        # logged but never fail the whole sync — having a slightly
        # stale (or missing) files.xml.lzma is much better than
        # blocking a synthesis update on a flaky files.xml mirror.
        #
        # ``defer_tail`` leaves it, and the AppStream catalogue built
        # from it, to :func:`sync_media_tail`.  That is nine tenths of
        # the bytes a sync moves, and nothing a resolution reads.
        if not defer_tail:
            try:
                _fetch_files_xml_if_changed(
                    db, media_id, media, server, media_url,
                    cache_media_info, md5sums,
                )
            except Exception as exc:
                logger.warning(
                    "files.xml.lzma refresh failed for %s: %s",
                    media_name, exc,
                )

        # Feed adaptive scheduling model with this content change
        try:
            from ..daemon.adaptive import record_content_change
            record_content_change(db, media_id)
        except Exception:
            pass  # Adaptive scheduling is optional

        # Sync AppStream metadata.  Deferred with the file index it
        # reads: its freshness key is that file's (mtime, size), so
        # running it here while the index waits would be a no-op.
        appstream_synced = False
        if not skip_appstream and not defer_tail:
            if progress_callback:
                progress_callback("syncing appstream", 0, 0)
            try:
                from .appstream import AppStreamManager
                appstream_mgr = AppStreamManager(db, base_dir)
                appstream_result = appstream_mgr.sync_media_appstream(
                    media_id=media_id,
                    media_name=media_name,
                    media_url=media_url,
                    progress_callback=lambda msg: progress_callback("appstream", 0, 0) if progress_callback else None
                )
                appstream_synced = appstream_result.success
            except Exception as e:
                # AppStream sync failure is not fatal
                import logging
                logging.getLogger(__name__).warning(f"AppStream sync failed for {media_name}: {e}")

        if progress_callback:
            progress_callback("done", count, count)

        return SyncResult(
            success=True,
            packages_count=count,
            synthesis_downloaded=synthesis_downloaded,
            hdlist_downloaded=hdlist_downloaded,
            server_host=(server or {}).get('host'),
            relocation=relocation,
        )


def sync_all_media(db: PackageDatabase,
                   progress_callback: Callable[[str, str, int, int], None] = None,
                   force: bool = False,
                   max_workers: int = 4,
                   urpm_root: str = None,
                   skip_appstream: bool = False,
                   defer_tail: bool = False) -> List[Tuple[str, SyncResult]]:
    """Synchronize all enabled media in parallel.

    Args:
        db: Database instance
        progress_callback: Optional callback(media_name, stage, current, total)
        force: Force update even if MD5 matches
        max_workers: Maximum parallel downloads (default: 4)
        urpm_root: If set, store files in <urpm_root>/var/lib/urpm/
        skip_appstream: Skip AppStream sync and merge (default: False)

    Returns:
        List of (media_name, SyncResult) tuples
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import threading

    media_list = db.list_media()
    enabled_media = [m for m in media_list if m['enabled']]

    if not enabled_media:
        return []

    # Thread-safe progress callback wrapper
    progress_lock = threading.Lock()

    def thread_safe_progress(name, stage, current, total):
        if progress_callback:
            with progress_lock:
                progress_callback(name, stage, current, total)

    def sync_one(media_name: str) -> Tuple[str, SyncResult]:
        """Sync a single media (runs in thread)."""
        def media_progress(stage, current, total):
            thread_safe_progress(media_name, stage, current, total)

        result = sync_media(db, media_name, media_progress, force=force,
                           urpm_root=urpm_root, skip_appstream=skip_appstream,
                           defer_tail=defer_tail)
        return (media_name, result)

    # Use parallel execution
    results = []
    num_workers = min(max_workers, len(enabled_media))

    with ThreadPoolExecutor(max_workers=num_workers) as executor:
        futures = {
            executor.submit(sync_one, m['name']): m['name']
            for m in enabled_media
        }

        for future in as_completed(futures):
            media_name = futures[future]
            try:
                result = future.result()
                results.append(result)
            except Exception as e:
                results.append((media_name, SyncResult(success=False, error=str(e))))

    # Sort by original order
    name_order = {m['name']: i for i, m in enumerate(enabled_media)}
    results.sort(key=lambda x: name_order.get(x[0], 999))

    # Merge AppStream catalogs and refresh system cache
    if not skip_appstream:
        try:
            from .appstream import AppStreamManager
            base_dir = get_base_dir(urpm_root=urpm_root)
            appstream_mgr = AppStreamManager(db, base_dir)

            if progress_callback:
                progress_callback("__appstream__", "merging catalogs", 0, 0)

            total_components, media_count = appstream_mgr.merge_all_catalogs()

            if total_components > 0:
                if progress_callback:
                    progress_callback("__appstream__", "refreshing cache", 0, 0)
                appstream_mgr.refresh_system_cache()

        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(f"AppStream merge failed: {e}")

    enforce_media_info_modes(db, urpm_root=urpm_root)

    return results


def enforce_media_info_modes(db: PackageDatabase,
                             urpm_root: str = None) -> int:
    """Restore the published mode on the files listed in
    :data:`MEDIA_INFO_MODES`, across every medium.

    The download paths already chmod what they write, but that only
    ever fixes a file they actually fetch.  A file is fetched when its
    MD5 changes, so one left with the wrong mode by an older build —
    ``shutil.move`` from a ``NamedTemporaryFile`` hands over 0600 —
    keeps it until the mirror happens to republish it.  On
    ``core/release`` that can be months, and for all that time a
    non-privileged ``urpm f`` reads nothing and says so to nobody: the
    caller checks ``exists()``, which succeeds, then the decompressor
    fails and the match list comes back empty.

    Every medium is visited, including the disabled ones: a medium
    switched off today is a medium switched on tomorrow, and the check
    costs one ``stat`` per named file.

    ``file://`` media are skipped.  Their ``media_info`` is not a copy
    we own but the medium itself, usually mounted or shared, and
    changing modes there would be a change on the operator's own tree
    rather than in our cache.

    Args:
        db: Database instance.
        urpm_root: Alternate root, as passed to :func:`sync_all_media`.

    Returns:
        How many files were actually changed.  Zero is the normal
        answer and callers are expected to stay quiet about it.
    """
    base_dir = get_base_dir(urpm_root=urpm_root) if urpm_root else get_base_dir()
    fixed = 0
    refused = 0

    for media in db.list_media():
        try:
            servers = db.get_servers_for_media(media['id'])
        except Exception:  # noqa: BLE001 — a media row without servers
            servers = []
        if any(is_local_server(s) for s in servers):
            continue

        media_info = get_media_local_path(media, base_dir) / "media_info"
        for filename, mode in MEDIA_INFO_MODES.items():
            path = media_info / filename
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                if (path.stat().st_mode & 0o777) == mode:
                    continue
                os.chmod(path, mode)
                fixed += 1
                logger.info("Restored %o on %s", mode, path)
            except OSError as exc:
                # A read-only chroot, a medium whose tree we do not own,
                # or a run without the privileges to chmod.  The sync
                # itself succeeded; this is a tidy-up and must not turn
                # that into a failure.
                refused += 1
                logger.debug("Could not chmod %s: %s", path, exc)

    if refused:
        logger.warning(
            "Could not restore the mode on %d media_info file(s); "
            "a non-privileged `urpm f` may read nothing from them",
            refused,
        )
    return fixed




def get_mageia_version_arch() -> Tuple[Optional[str], Optional[str]]:
    """Detect this system's release identity and architecture.

    Defers to :func:`urpm.core.config.get_system_identity`, the single
    authority on release identity.  This function used to parse
    ``/etc/mageia-release`` on its own with ``Mageia release (\\d+)``,
    which answers ``11`` on a cauldron — the version being prepared, not
    the one mirrors serve.

    No caller remains in this repository; the function is kept because
    it is public API and consumers outside the tree have not been
    looked for.

    Returns:
        ``(identity, arch)``: identity is ``'cauldron'`` or a release
        number, or ``None`` when it cannot be determined.  The
        architecture is always reported.
    """
    import platform

    from .config import get_system_identity

    return get_system_identity(), platform.machine()


