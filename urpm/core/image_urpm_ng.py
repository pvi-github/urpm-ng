"""Install / upgrade urpm-ng-core in image chroots and running containers.

Two entry points share the same decision engine:

- :func:`install_urpm_ng_core` -- called by ``urpm image make`` at
  Phase 1 to install urpm-ng-core into the fresh chroot being built.
- :func:`ensure_urpm_ng_in_container` -- called by ``urpm image update``
  right after ``urpm media update`` inside the running container that
  is about to become the updated image.

Both walk the same decision tree (waterfall by default, overridable
via the ``--urpm-ng-source={auto,local,media}`` flag or completely
bypassed via ``--urpm-ng-core=<path>``):

1. **Local match wins on a standalone target.**  If a RPM in
   ``rpmbuild/RPMS/`` matches ``VERSION+RELEASE+arch+disttag`` AND
   the target (image being built, or existing image) is standalone
   for urpm-ng (no media provides it), install the local RPM.  The
   image stays as configured.
2. **Local match + target already has a media providing urpm-ng-core
   + local newer.**  Prompt the user: use the local build, or stick
   with the media?  Default in ``-y`` / non-interactive mode: stick
   with the media, ``urpm u`` will handle it.
3. **No local match, host has a media providing urpm-ng-core, and
   that media covers target arch + Mageia release.**  Add the media
   to the target (with pubkey), install urpm-ng-core from it.  The
   target now has this media configured for future updates.
4. **No local match, and the target's own media provide it.**
   Nothing urpm-ng-specific left to do: the upgrade that follows
   installs from there.  It is the answer when no repository of the
   host covers this release, and it comes *after* rule 3 rather than
   before for the reason spelled out in
   :func:`_why_the_host_repository_comes_first`, which cost two rounds
   to get right.
5. **No local match, nothing anywhere.**
   Nothing can be installed, and that is said plainly.  This used to
   download the latest release from the project's GitHub page; the
   project lives on Mageia's forge now, so that arm could only 404,
   and reaching for a third party's API to install our own package
   was a fragility of its own.  The message names the two ways out,
   building locally or configuring a media that covers the target.

The code is deliberately agnostic to ``mgabiz`` -- rule 3 only sees
"a host media that provides urpm-ng-core and can be transposed to
the target arch + release".  The day urpm-ng ships in core/updates,
rule 3 keeps matching against that media instead, without a single
line of code change.

The ``--urpm-ng-core=<path>`` flag overrides every rule and installs
exactly that file; ``--urpm-ng-source=<value>`` skips the waterfall
and pins to a specific arm.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional, TYPE_CHECKING

from ..i18n import _, confirm_yes

if TYPE_CHECKING:
    from .container import Container
    from .database import PackageDatabase


# Valid values for the ``source=`` argument of the public entries.
#
# There used to be a fourth, ``github``, which downloaded the latest
# release from the project's GitHub repository and was also the last
# resort of the waterfall below.  The project lives on Mageia's own
# forge now, so that arm could only ever 404 — and depending on a
# third party's API to install our own package was a fragility of its
# own.  What it did is covered by ``media``, from a repository we
# publish ourselves.
SOURCE_AUTO = "auto"
SOURCE_LOCAL = "local"
SOURCE_MEDIA = "media"
SOURCE_VALUES = (SOURCE_AUTO, SOURCE_LOCAL, SOURCE_MEDIA)


__all__ = [
    "install_urpm_ng_core",
    "ensure_urpm_ng_in_container",
    "SOURCE_VALUES",
]


# ══════════════════════════════════════════════════════════════════════
#  Public entry -- image make (fresh chroot on disk)
# ══════════════════════════════════════════════════════════════════════

def install_urpm_ng_core(
    chroot_dir: str,
    chroot_db: "PackageDatabase",
    arch: str,
    mageia_release: str,
    *,
    host_db: Optional["PackageDatabase"] = None,
    source: str = SOURCE_AUTO,
    explicit_rpm: Optional[str] = None,
    allow_disttag_mismatch: bool = False,
    log: callable = print,
) -> int:
    """Install ``urpm-ng-core`` into a fresh chroot at ``chroot_dir``.

    Args:
        chroot_dir: Filesystem path to the chroot being built.
        chroot_db: PackageDatabase pointing at the chroot's
            ``/var/lib/urpm/packages.db`` (already initialised by
            ``cmd_init`` earlier in Phase 1).
        arch: Target architecture (``x86_64``, ``i686``, ``aarch64`` ...).
        mageia_release: Target Mageia release (``9``, ``10``, ``cauldron``).
        host_db: Host PackageDatabase (default DB path).  Loaded lazily
            if not provided.  Used by rule-3 detection.
        source: Waterfall vs. pinned source.  ``auto`` walks the
            rules; ``local`` / ``media`` skip the waterfall and force
            that arm (error as documented in the module docstring).
        explicit_rpm: Path to a specific RPM to install.  Overrides
            every waterfall rule -- treated as a hard directive.
        log: Progress printer (defaults to ``print`` so the module
            works standalone).

    Returns:
        0 on success, non-zero on failure.
    """
    if explicit_rpm:
        return _install_explicit_rpm_in_chroot(
            chroot_dir, chroot_db, Path(explicit_rpm), log,
        )

    _check_source(source)
    if host_db is None:
        from .database import PackageDatabase
        host_db = PackageDatabase()

    # Signal detection.
    # ``system-numeric`` was set by ``cmd_init`` (either from an
    # explicit ``cauldron:N`` or a media.cfg probe).  Falling back to
    # the raw release covers the numeric-target case where identity
    # and numeric coincide.
    target_numeric = (chroot_db.get_config('system-numeric')
                      or (mageia_release if mageia_release.isdigit()
                          else None))
    local_rpm = _detect_local_match(
        arch, mageia_release, target_numeric, allow_disttag_mismatch)
    chroot_media_version = _chroot_media_version(chroot_db)
    host_media = _detect_host_source(host_db, mageia_release, arch)
    non_interactive = not sys.stdin.isatty()

    choice = _decide_source(
        requested=source,
        local_rpm=local_rpm,
        target_has_media=chroot_media_version is not None,
        target_media_version=chroot_media_version,
        installed_version=None,  # fresh chroot, nothing installed yet
        host_media=host_media,
        non_interactive=non_interactive,
        log=log,
    )

    if choice == SOURCE_LOCAL:
        log(f"  urpm-ng-core: local match -> {local_rpm.name}")
        return _install_local_rpm_in_chroot(chroot_dir, chroot_db, local_rpm)
    if choice == "keep_media":
        # Rule 2 declined the local: chroot media provides urpm-ng-core
        # and user (or -y) chose to stick with it.  No urpm-ng-specific
        # action -- ``urpm u`` upstream will pick the media version.
        log("  urpm-ng-core: taking the chroot-media version")
        return _install_from_chroot_media(chroot_dir, chroot_db)
    if choice == SOURCE_MEDIA:
        log(f"  urpm-ng-core: adding host media '{host_media['name']}' to chroot")
        return _install_from_host_media_in_chroot(
            chroot_dir, chroot_db, host_media, log,
        )
    log(f"  ERROR: unexpected source decision {choice!r}")
    return 1


# ══════════════════════════════════════════════════════════════════════
#  Public entry -- image update (running container)
# ══════════════════════════════════════════════════════════════════════

def ensure_urpm_ng_in_container(
    container: "Container",
    cid: str,
    host_db: Optional["PackageDatabase"] = None,
    *,
    source: str = SOURCE_AUTO,
    explicit_rpm: Optional[str] = None,
    allow_disttag_mismatch: bool = False,
    log: callable = print,
) -> int:
    """Install / upgrade urpm-ng-core inside a running image container.

    Called by ``urpm image update`` after ``urpm media update`` on the
    image's own media.  Walks the same rule tree as
    :func:`install_urpm_ng_core` -- see the module docstring.

    Args:
        container: :class:`Container` wrapper.
        cid: Running container id.
        host_db: Host PackageDatabase (default DB).  Loaded lazily.
        source, explicit_rpm, log: See :func:`install_urpm_ng_core`.

    Returns:
        0 on success, non-zero on failure.
    """
    if explicit_rpm:
        return _install_explicit_rpm_in_container(
            container, cid, Path(explicit_rpm), log,
        )

    _check_source(source)

    # Detect target release + arch from inside the container so a mga10
    # host can upgrade an mga9 image without hard-coding release/arch.
    release = _container_mageia_release(container, cid)
    arch = _container_arch(container, cid)
    if not release or not arch:
        log("  Warning: could not detect image release/arch, skipping urpm-ng")
        return 0

    if host_db is None:
        from .database import PackageDatabase
        host_db = PackageDatabase()

    # The image's ``/etc/mageia-release`` was seeded by mkimage phase
    # 1 with the target numeric, so ``release`` here is already the
    # numeric (``'11'`` for a cauldron image, not ``'cauldron'``).
    # That means the plain N-only branch of _accepted_disttags fires
    # and rejects RPMs built on a mga{N-1} host.  Ask the container's
    # ``/etc/os-release`` (seeded by ``cmd_init``) for the symbolic
    # identity when one is set.
    identity = _container_identity(container, cid) or release
    target_numeric = release if release.isdigit() else None
    local_rpm = _detect_local_match(
        arch, identity, target_numeric, allow_disttag_mismatch)
    image_has_media = _container_media_provides_urpm_ng(container, cid)
    installed_version = _container_installed_version(container, cid)
    # The identity and not the number: a repository serves a cauldron
    # under ``cauldron/``, and asked for ``11/`` it answers 404 whether
    # or not it publishes the release.  Looked up with the number, the
    # operator's own repository was declared unable to serve a Mageia 11
    # image that it had `urpm-ng-core-0.9.14-40.mga11` waiting in.
    host_media = _detect_host_source(host_db, identity, arch)
    non_interactive = not sys.stdin.isatty()

    choice = _decide_source(
        requested=source,
        local_rpm=local_rpm,
        target_has_media=image_has_media,
        # Not knowable from here, see the probe above.  Rule 2 asks the
        # operator rather than comparing against a version nobody can
        # produce.
        target_media_version=None,
        installed_version=installed_version,
        host_media=host_media,
        non_interactive=non_interactive,
        log=log,
    )

    if choice == SOURCE_LOCAL:
        log(f"  urpm-ng-core: local match -> {local_rpm.name}")
        return _install_local_rpm_in_container(container, cid, local_rpm, log)
    if choice == "keep_media":
        log("  urpm-ng-core: keeping the image-media version, urpm u will handle it")
        return 0
    if choice == SOURCE_MEDIA:
        log(f"  urpm-ng-core: adding host media '{host_media['name']}' to image")
        return _install_from_host_media_in_container(
            container, cid, host_media, log,
        )
    log(f"  ERROR: unexpected source decision {choice!r}")
    return 1


# ══════════════════════════════════════════════════════════════════════
#  Shared decision engine
# ══════════════════════════════════════════════════════════════════════

def _decide_source(
    *,
    requested: str,
    local_rpm: Optional[Path],
    target_has_media: bool,
    target_media_version: Optional[str],
    installed_version: Optional[str],
    host_media: Optional[dict],
    non_interactive: bool,
    log: callable,
) -> str:
    """Walk the rule tree and return one of:

    - ``"local"``      -- install the local RPM
    - ``"media"``      -- add the host media, install from it
    - ``"keep_media"`` -- target already has a media providing urpm-ng-core;
                          don't do anything urpm-ng-specific, upstream
                          ``urpm u`` handles it.

    ``requested`` is the CLI flag value.  ``auto`` walks the rules;
    the other two force that arm.

    ``target_has_media`` and ``target_media_version`` answer two
    different questions and are passed apart on purpose.  Whether a
    medium provides urpm-ng-core is what the rules branch on, and both
    sides can answer it; which version it offers is only needed to
    compare with a local build, and a running image cannot be asked
    for it.  Deriving the first from the second is what hid rule 3:
    the container-side probe could not answer, so every image looked
    like it had no media at all.

    There is no remote last resort any more: when neither a local
    build nor a reachable medium can serve the target, this raises
    instead of reaching for a release on a third-party forge.  Saying
    so is more useful than a download that 404s, and the operator has
    two concrete ways out, named in the message.
    """
    # Explicit ``--urpm-ng-source=<X>`` overrides the waterfall.
    if requested == SOURCE_LOCAL:
        if local_rpm:
            return SOURCE_LOCAL
        raise _NoLocalMatchError(
            "--urpm-ng-source=local but no local RPM matches VERSION/RELEASE/arch/mga"
        )
    if requested == SOURCE_MEDIA:
        if host_media is not None:
            return SOURCE_MEDIA
        raise _NoLocalMatchError(
            "--urpm-ng-source=media but the host has no media for this "
            "target; configure one, or build urpm-ng locally and use "
            "--urpm-ng-source=local"
        )

    # ── AUTO waterfall ────────────────────────────────────────────────

    if local_rpm:
        # Rule 1: standalone or creation → local wins.
        if not target_has_media:
            return SOURCE_LOCAL
        # Rule 2: target has media + local newer → PROMPT.
        # ``-y`` / non-interactive keeps the media; only an explicit
        # user confirmation swaps to the local build.
        #
        # The media's version is not always knowable: a running image
        # is asked whether a medium *provides* urpm-ng-core, which is
        # a question every version of urpm can answer, where asking
        # for a version string is not (see
        # :func:`_container_media_provides_urpm_ng`).  Unknown, the
        # operator is asked all the same, which is the whole point of
        # the rule: they are the one who knows whether their build is
        # the one they want in that image.
        local_ver = _rpm_file_version(local_rpm)
        media_ver = target_media_version
        newer_or_unknown = (media_ver is None
                            or _version_gt(local_ver, media_ver))
        if newer_or_unknown and not non_interactive:
            if _confirm_local_over_media(local_rpm, media_ver, log):
                return SOURCE_LOCAL
        return "keep_media"

    # No local match.  The host's repository first, the target's own
    # media after: see where the order is argued, below.

    # Rule 3: host has a source that actually covers target arch+release.
    if host_media is not None and _target_media_reachable(host_media, log):
        return SOURCE_MEDIA

    # Rule 4: the target's own media, when the host had nothing to
    # offer for this release.  Whatever they carry is older than what
    # the operator publishes, by definition of the order, and still
    # better than refusing to touch the image at all.
    if target_has_media:
        return "keep_media"

    # Nothing left to install from.  Also lands here when rule 3's
    # media.cfg is not reachable for this target -- a repository that
    # publishes 10/x86_64 and nothing for 9/aarch64, say.
    raise _NoLocalMatchError(
        "no urpm-ng to install: no local build matches this target, and "
        "no configured media covers it; build it locally, or add a media "
        "that serves this release and architecture"
    )


def _why_the_host_repository_comes_first() -> None:
    """Documentation, not code: why rule 3 precedes rule 4.

    Both the target's own media and the host's repository can carry
    urpm-ng-core, and the order between them was wrong twice before
    settling here.

    Putting the target's media first looked right for an image being
    updated: they were chosen for it and one of them was synced a few
    lines earlier.  It is wrong, and quietly.  Mageia's own media carry
    urpm-ng too, an older build of it, so « a medium provides it » is
    true for nearly every image: the answer became « keep the media »,
    the upgrade that followed found nothing newer, and ``urpm image
    update`` reported a refreshed image that had not moved.  Measured
    on a Mageia 9 image, the official media offer ``0.9.14-1`` where
    the operator's repository publishes ``0.9.14-35``.

    So the repository the operator publishes comes first, which is also
    what the mechanism is for: an image is refreshed from what its owner
    builds.  Their media stay as the answer when no repository covers
    this release, where they are all there is.

    Rule 1 and rule 2 are untouched by this: a local build still wins
    on a target that has nothing, and still prompts on one that has.
    """


class _NoLocalMatchError(RuntimeError):
    """Raised by ``_decide_source`` when a forced arm can't be satisfied."""


def _check_source(source: str) -> None:
    if source not in SOURCE_VALUES:
        raise ValueError(
            f"invalid source {source!r}, expected one of {SOURCE_VALUES}"
        )


# ══════════════════════════════════════════════════════════════════════
#  Signal detection -- side-agnostic
# ══════════════════════════════════════════════════════════════════════

def _accepted_disttags(
    mageia_release: str,
    target_numeric: Optional[str],
    allow_disttag_mismatch: bool,
) -> Optional[set]:
    """Compute the set of disttag substrings a local RPM name may
    carry to be considered a match for this target.

    * ``allow_disttag_mismatch=True`` — packager assumed responsibility;
      returns ``None``, callers treat that as "accept any ``.mga…``".
    * Numeric release (``10``, ``11``, …) — accepts only ``.mgaN.``;
      an RPM built for a different N is almost always the wrong file
      to inject into an image tree.
    * Cauldron — accepts ``.mgaN.`` for cauldron's current numeric
      *and* ``.mga{N-1}.`` for the previous stable.  Rationale: the
      packager typically rebuilds ``urpm-ng`` on their current stable
      host (``mga{N-1}``) to test its behaviour in a cauldron image
      (``mga{N}``).  urpm-ng-core is noarch pure Python, so the disttag
      is cosmetic; letting the stable RPM in unblocks that workflow
      without opening the door to arbitrary crossings.  When
      ``target_numeric`` is unknown we fall back to accepting any
      ``.mga…`` and note it in the caller so the choice is visible.
    """
    if allow_disttag_mismatch:
        return None
    if mageia_release == 'cauldron':
        if target_numeric and target_numeric.isdigit():
            n = int(target_numeric)
            return {f".mga{n}.", f".mga{n - 1}."}
        # Unknown numeric — behave as if the packager passed
        # ``--allow-disttag-mismatch`` but let the caller print a
        # note (this branch is uncommon: cauldron init failed to
        # probe media.cfg AND no explicit ``cauldron:N`` was passed).
        return None
    return {f".mga{mageia_release}."}


def _detect_local_match(
    arch: str,
    mageia_release: str,
    target_numeric: Optional[str] = None,
    allow_disttag_mismatch: bool = False,
) -> Optional[Path]:
    """Return the fresh urpm-ng-core RPM matching VERSION+RELEASE+arch+disttag.

    Looks first at ``$URPM_NG_SOURCE_DIR``, then walks up from CWD to
    find a checkout that carries ``VERSION``, ``RELEASE`` and
    ``rpmbuild/SPECS/urpm-ng.spec``.  Returns the RPM matching the
    checkout's current NVR + the target arch + an acceptable disttag
    (see :func:`_accepted_disttags`).  Returns ``None`` if any of
    those doesn't line up.
    """
    candidates: list[Path] = []
    env_src = os.environ.get("URPM_NG_SOURCE_DIR")
    if env_src:
        candidates.append(Path(env_src))
    cwd = Path.cwd()
    for p in (cwd, *cwd.parents):
        if (
            (p / "VERSION").exists()
            and (p / "RELEASE").exists()
            and (p / "rpmbuild" / "SPECS" / "urpm-ng.spec").exists()
        ):
            candidates.append(p)
            break

    accepted = _accepted_disttags(
        mageia_release, target_numeric, allow_disttag_mismatch)
    for src in candidates:
        try:
            version = (src / "VERSION").read_text().strip()
            release = (src / "RELEASE").read_text().strip()
        except OSError:
            continue
        for suffix in (f".{arch}.rpm", ".noarch.rpm"):
            for rpm in src.glob(
                f"rpmbuild/RPMS/**/urpm-ng-core-{version}-{release}*{suffix}"
            ):
                if "-debuginfo-" in rpm.name or "-debugsource-" in rpm.name:
                    continue
                if accepted is not None and not any(
                        tag in rpm.name for tag in accepted):
                    continue
                return rpm
    return None


def _detect_host_source(
    host_db: "PackageDatabase",
    target_release: str,
    target_arch: str,
) -> Optional[dict]:
    """Return the host media that provides urpm-ng-core, enriched with
    a ``discover_url`` built for the *target* release + arch (so a
    mga10 host can build a mga9 image).  Returns None when no media
    provides urpm-ng-core or when the URL cannot be reconstructed.

    Every server of that medium is considered, in the order the ranking
    gives them, and the first one a URL can be built from wins.  Taking
    the best-ranked one alone was enough to lose the medium entirely: a
    local mirror served over ``file://`` ranks first and has no host
    name, so a repository published both on a local tree and on a web
    server came back as « no media for this target » with its mirror
    sitting right behind.
    """
    found = _first_reachable_medium(host_db)
    if found is None:
        return None
    media, srv = found
    protocol = srv.get("protocol") or "https"
    host = srv.get("host")
    base_path = (srv.get("base_path") or "").rstrip("/")

    # The URL that ``cmd_media_discover`` needs is the *discovery
    # point* (``<mirror>/<url_segment>/<arch>/media/media_info/media.cfg``),
    # not the sub-repo the host happens to have configured.  Mageia
    # layouts pack the sub-repo tail after ``media/`` (e.g.
    # ``10/x86_64/media/urpm/release``); a naive reconstruction that
    # preserved that tail sent ``cmd_media_discover`` looking for
    # ``.../media/urpm/release/media_info/media.cfg`` -- a 404, because
    # the real manifest lives one level up at
    # ``.../media/media_info/media.cfg``.  Rebuild from scratch using
    # the target release + arch; the host's own ``relative_path``
    # sub-repo suffix is irrelevant here.
    #
    # The URL segment is the mirror-specific ``url_version`` when
    # known (e.g. ``cauldron`` when the mirror was configured for a
    # release that is still baking in cauldron).  Fallback to
    # ``target_release`` handles pre-v32 rows and custom servers
    # with no detected Mageia layout.  See
    # :func:`choose_target_url_segment` for the 3-case rule that
    # avoids using a stale numeric pin (mga10 host building a mga9
    # image would otherwise fetch under ``/10/``).
    from .distupgrade.version import choose_target_url_segment
    from .config import get_system_version
    host_release = get_system_version() or target_release
    url_segment, _ = choose_target_url_segment(
        srv.get("url_version"), host_release, target_release,
    )
    media = dict(media)
    media["discover_url"] = (
        f"{protocol}://{host}{base_path}/{url_segment}/{target_arch}/media/"
    )
    return media


def _first_reachable_medium(host_db: "PackageDatabase"):
    """The first host medium carrying urpm-ng-core with a mirror behind it.

    Returns ``(media, server)`` or ``None``.  Both halves have to hold
    for the medium to be of any use to a chroot or a container: the
    medium must carry the package, and it must be reachable over the
    network, since what follows hands its URL to the target's own
    ``urpm media discover``.
    """
    for media_id in host_db.media_ids_carrying("urpm-ng-core"):
        media = host_db.get_media_by_id(media_id)
        if not media:
            continue
        for srv in host_db.get_servers_for_media(media_id, enabled_only=True):
            if srv.get("host") and (srv.get("protocol")
                                    or "https") in ("http", "https"):
                return media, srv
    return None


def _target_media_reachable(host_media: dict, log) -> bool:
    """Return True when the target-arch/release media URL actually
    serves a ``media.cfg`` (HEAD probe on the discovery point).

    ``_detect_host_source`` rebuilds the URL for the target arch and
    release from the host server row -- but a third-party repo (say
    mgabiz) can perfectly publish mga10/x86_64 while having nothing
    at all for mga9/aarch64.  Probing ``media.cfg`` is the honest
    test: it's exactly the file ``cmd_media_discover`` will fetch
    next, so a 200 here guarantees the discover step won't 404.
    """
    base = host_media.get("discover_url", "").rstrip("/")
    if not base.startswith(("http://", "https://")):
        return False
    url = f"{base}/media_info/media.cfg"
    req = urllib.request.Request(url, method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=6) as resp:
            return 200 <= resp.status < 400
    except urllib.error.HTTPError as e:
        log(f"  media probe: {url} → HTTP {e.code}")
        return False
    except (urllib.error.URLError, OSError, ValueError) as e:
        log(f"  media probe: {url} → {e}")
        return False


def _rpm_file_version(rpm: Path) -> str:
    """Return ``version-release`` for a local RPM file via ``rpm -qp``."""
    r = subprocess.run(
        ["rpm", "-qp", "--nosignature", "--qf", "%{V}-%{R}", str(rpm)],
        capture_output=True, text=True,
    )
    return r.stdout.strip() if r.returncode == 0 else ""


def _version_gt(a: str, b: str) -> bool:
    """Return True if RPM version-release string ``a`` is greater than ``b``.

    Uses ``rpm.labelCompare`` for correct RPM version semantics
    (handles ``.``, ``-``, tilde etc. per rpm's own rules).
    """
    if not a or not b:
        return bool(a) and not b
    try:
        import rpm
    except ImportError:
        return a > b  # crude lexical fallback
    def split(vr: str):
        if "-" in vr:
            v, r = vr.rsplit("-", 1)
        else:
            v, r = vr, ""
        return ("", v, r)
    return rpm.labelCompare(split(a), split(b)) > 0


# ══════════════════════════════════════════════════════════════════════
#  Signal detection -- chroot side (image make)
# ══════════════════════════════════════════════════════════════════════

def _chroot_media_version(chroot_db: "PackageDatabase") -> Optional[str]:
    """Return ``version-release`` of urpm-ng-core available in the chroot's
    configured media, or None if no media provides it.
    """
    pkg = chroot_db.get_package("urpm-ng-core")
    if not pkg:
        return None
    ver = pkg.get("version")
    rel = pkg.get("release")
    if not ver:
        return None
    return f"{ver}-{rel}" if rel else ver


# ══════════════════════════════════════════════════════════════════════
#  Signal detection -- container side (image update)
# ══════════════════════════════════════════════════════════════════════

def _container_mageia_release(container: "Container", cid: str) -> Optional[str]:
    """Read ``Mageia release N`` from ``/etc/mageia-release`` inside a container."""
    result = container.exec(cid, ["cat", "/etc/mageia-release"])
    if result.returncode != 0:
        return None
    text = (result.stdout or "").strip()
    parts = text.split()
    if len(parts) >= 3 and parts[0] == "Mageia" and parts[1] == "release":
        return parts[2]
    return None


#: The files :func:`~urpm.core.config.get_system_identity` reads, in no
#: particular order: the order is its own business, and the point of
#: handing it all three is that it keeps deciding.
_IDENTITY_FILES = ("version", "os-release", "mageia-release")


def _container_identity(container: "Container", cid: str) -> Optional[str]:
    """What release a container's own files say it is.

    Copies the three files out and hands them to
    :func:`~urpm.core.config.get_system_identity` as a root, rather
    than reading one of them here.  That function calls itself the
    single authority on this question and says why: five sites used to
    answer it apart, three of them wrong on a cauldron.

    This was the sixth, and it was wrong the same way.  It read
    ``VERSION_ID`` from ``/etc/os-release``, which on a cauldron
    announces the version it is *becoming*: a Mageia 11 build image
    answered ``11`` where ``/etc/version`` says ``11 0.0.5 cauldron``
    and where every mirror serves the tree under ``cauldron/``.  The
    host repository was then looked for under ``/11/x86_64/``, a 404,
    so urpm-ng was never refreshed in that image and the command said
    it had updated it.
    """
    from ..core.config import get_system_identity

    with tempfile.TemporaryDirectory(prefix='urpm-identity-') as tmp:
        etc = Path(tmp) / 'etc'
        etc.mkdir()
        for name in _IDENTITY_FILES:
            got = container.exec(cid, ["cat", f"/etc/{name}"])
            if got.returncode == 0 and (got.stdout or "").strip():
                (etc / name).write_text(got.stdout, encoding='utf-8')
        return get_system_identity(root=tmp)


def _container_arch(container: "Container", cid: str) -> Optional[str]:
    """Return ``uname -m`` output from inside a container."""
    result = container.exec(cid, ["uname", "-m"])
    if result.returncode != 0:
        return None
    return (result.stdout or "").strip() or None


def _container_installed_version(container: "Container", cid: str) -> Optional[str]:
    """Return ``version-release`` of urpm-ng-core installed in the container, or None."""
    result = container.exec(
        cid, ["rpm", "-q", "--qf", "%{V}-%{R}", "urpm-ng-core"],
    )
    if result.returncode != 0:
        return None
    text = (result.stdout or "").strip()
    return text or None


def _container_media_provides_urpm_ng(container: "Container",
                                      cid: str) -> bool:
    """Does a medium configured in this image provide urpm-ng-core?

    Asked of the image's own urpm, which is the authority on its own
    media, and asked as a question every version of it can answer:
    ``whatprovides`` reads the media database and says so by its exit
    status.  No output is parsed and no flag is needed, which matters
    because the urpm inside an image can be years older than this
    file.

    It used to ask ``urpm q --qf '%{V}-%{R}' urpm-ng-core`` for a
    version string.  ``q`` is ``search``, which has no ``--qf``: the
    command exited 2 on every image ever built, the answer was always
    « no media provides it », and an image whose medium carried the
    right package was told there was nothing to install.
    """
    result = container.exec(
        cid, ["urpm", "whatprovides", "urpm-ng-core"],
    )
    return result.returncode == 0


# ══════════════════════════════════════════════════════════════════════
#  Install helpers -- chroot side (image make)
# ══════════════════════════════════════════════════════════════════════

def _install_explicit_rpm_in_chroot(
    chroot_dir: str,
    chroot_db: "PackageDatabase",
    rpm: Path,
    log: callable,
) -> int:
    if not rpm.exists():
        log(f"  ERROR: --urpm-ng-core file not found: {rpm}")
        return 1
    log(f"  urpm-ng-core: --urpm-ng-core -> {rpm.name}")
    return _install_local_rpm_in_chroot(chroot_dir, chroot_db, rpm)


def _install_local_rpm_in_chroot(
    chroot_dir: str,
    chroot_db: "PackageDatabase",
    rpm: Path,
) -> int:
    from ..cli.commands.install import cmd_install
    ns = _chroot_install_args(chroot_dir, [str(rpm.resolve())], nosignature=True)
    return cmd_install(ns, chroot_db)


def _install_from_chroot_media(
    chroot_dir: str,
    chroot_db: "PackageDatabase",
) -> int:
    from ..cli.commands.install import cmd_install
    ns = _chroot_install_args(chroot_dir, ["urpm-ng-core"], nosignature=False)
    return cmd_install(ns, chroot_db)


def _install_from_host_media_in_chroot(
    chroot_dir: str,
    chroot_db: "PackageDatabase",
    media: dict,
    log: callable,
) -> int:
    """Add the host's media to the chroot (with pubkey), then install."""
    from ..cli.commands.media import cmd_media_discover

    discover_url = media.get("discover_url")
    if not discover_url:
        log("  ERROR: reconstructed media has no discover_url")
        return 1

    _import_pubkey_best_effort_chroot(
        chroot_dir, f"{discover_url.rstrip('/')}/media_info/pubkey", log,
    )
    ns = argparse.Namespace(
        urpm_root=chroot_dir,
        root=None,
        url=discover_url,
        with_categories=None,
        without_categories=None,
        sources=False,
        debug=False,
        dry_run=False,
        # Skip the host-root privilege check: we are operating on a
        # chroot the caller already owns.
        allow_no_root=True,
    )
    rc = cmd_media_discover(ns, chroot_db)
    if rc != 0:
        log(f"  ERROR: 'urpm media discover' returned {rc}")
        return rc

    # Discover only creates the media rows; their synthesis is not on
    # disk yet, so the chroot DB doesn't know about the packages they
    # provide.  Sync the freshly-added media before letting the solver
    # look for urpm-ng-core.
    log("  Syncing freshly-added media metadata...")
    from ..cli.commands.media import cmd_media_update
    upd_ns = argparse.Namespace(
        urpm_root=chroot_dir,
        root=None,
        name=None,                # sync every enabled media
        force=False,
        no_appstream=True,        # skip appstream sync in chroot
        allow_no_root=True,
    )
    rc = cmd_media_update(upd_ns, chroot_db)
    if rc != 0:
        log(f"  ERROR: 'urpm media update' returned {rc}")
        return rc

    return _install_from_chroot_media(chroot_dir, chroot_db)


def _chroot_install_args(
    chroot_dir: str,
    packages: list,
    nosignature: bool,
) -> argparse.Namespace:
    """Build the ``cmd_install`` Namespace for the Phase 1
    ``urpm-ng-core`` install.

    ``noscripts`` is deliberately **off** here: this call happens
    after ``filesystem`` / ``makedev`` / ``setup`` /
    ``basesystem-minimal-core`` are already extracted with their
    scriptlets, so bash / coreutils / glibc / shadow-utils are all
    in place.  Any ``%post`` a transitive dep of urpm-ng-core ships
    (``update-alternatives`` for gcc's ``/usr/bin/gcc`` symlink,
    Python's ``pyc`` byte-compile, …) needs to run *now* — Phase 2
    only re-touches packages whose version bumped, so a scriptlet
    skipped in Phase 1 would never be replayed for the finished
    image.  The bootstrap-stage packages that legitimately need
    ``--noscripts`` (filesystem's /proc, makedev's shell-only
    posttrans) are handled in their own dedicated ``_install(...,
    noscripts=True)`` calls in ``cmd_mkimage``.
    """
    return argparse.Namespace(
        urpm_root=chroot_dir,
        root=chroot_dir,
        packages=packages,
        auto=True,
        without_recommends=True,
        with_suggests=False,
        download_only=False,
        nodeps=False,
        nosignature=nosignature,
        noscripts=False,
        force=False,
        reinstall=False,
        debug=None,
        watched=None,
        prefer=None,
        all=False,
        test=False,
        sync=True,
        allow_no_root=True,
        config_policy="replace",
        no_readme=True,
        arch=None,
    )


def _import_pubkey_best_effort_chroot(
    chroot_dir: str,
    pubkey_url: str,
    log: callable,
) -> None:
    pubkey_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".pubkey", delete=False) as f:
            pubkey_path = f.name
        try:
            urllib.request.urlretrieve(pubkey_url, pubkey_path)
        except (urllib.error.URLError, OSError) as e:
            log(f"    Warning: pubkey fetch from {pubkey_url} failed: {e}")
            return
        # Hermetic env — keeps the operator's ``~/.rpmmacros`` /
        # XDG dirs out of the chroot rpm.  See
        # :mod:`urpm.core.userns_env`.
        from .userns_env import bootstrap_env
        result = subprocess.run(
            ["rpm", "--root", chroot_dir, "--import", pubkey_path],
            capture_output=True, text=True,
            env=bootstrap_env(chroot_dir),
        )
        if result.returncode != 0:
            log(f"    Warning: pubkey import failed: {result.stderr.strip()}")
    finally:
        if pubkey_path:
            try:
                os.unlink(pubkey_path)
            except OSError:
                pass


# ══════════════════════════════════════════════════════════════════════
#  Install helpers -- container side (image update)
# ══════════════════════════════════════════════════════════════════════

def _install_explicit_rpm_in_container(
    container: "Container",
    cid: str,
    rpm: Path,
    log: callable,
) -> int:
    if not rpm.exists():
        log(f"  ERROR: --urpm-ng-core file not found: {rpm}")
        return 1
    log(f"  urpm-ng-core: --urpm-ng-core -> {rpm.name}")
    return _install_local_rpm_in_container(container, cid, rpm, log)


def _install_local_rpm_in_container(
    container: "Container",
    cid: str,
    rpm: Path,
    log: callable,
) -> int:
    dst = f"{cid}:/tmp/{rpm.name}"
    if not container.cp(str(rpm.resolve()), dst):
        log(f"  ERROR: failed to copy {rpm.name} into container")
        return 1
    rc = container.exec_stream(cid, [
        "urpm", "i", "--auto", "--reinstall", "--nosignature",
        f"/tmp/{rpm.name}",
    ])
    container.exec(cid, ["rm", "-f", f"/tmp/{rpm.name}"])
    if rc != 0:
        log(f"  ERROR: install of {rpm.name} in container returned {rc}")
    return rc


def _install_from_host_media_in_container(
    container: "Container",
    cid: str,
    media: dict,
    log: callable,
) -> int:
    """Add the host media to the container (with pubkey), then install urpm-ng-core.

    Per rule 3: the media is added to the image so future
    ``urpm image update`` runs pick up urpm-ng-core naturally via
    ``urpm u`` without going through this code path again.
    """
    discover_url = media.get("discover_url")
    if not discover_url:
        log("  ERROR: reconstructed media has no discover_url")
        return 1

    pubkey_url = f"{discover_url.rstrip('/')}/media_info/pubkey"
    rc = container.exec_stream(cid, [
        "sh", "-c",
        f"curl -fsSL -o /tmp/urpm-ng-pubkey {pubkey_url} "
        f"&& rpm --import /tmp/urpm-ng-pubkey; "
        f"rm -f /tmp/urpm-ng-pubkey",
    ])
    if rc != 0:
        log(f"  Warning: pubkey fetch/import returned {rc}")

    rc = container.exec_stream(cid, [
        "urpm", "media", "discover", discover_url,
    ])
    if rc != 0:
        log(f"  ERROR: 'urpm media discover' returned {rc}")
        return rc

    rc = container.exec_stream(cid, ["urpm", "media", "update"])
    if rc != 0:
        log(f"  Warning: post-discover media update returned {rc}")

    rc = container.exec_stream(cid, [
        "urpm", "i", "--auto", "urpm-ng-core",
    ])
    if rc != 0:
        log(f"  ERROR: 'urpm i urpm-ng-core' returned {rc}")
        return rc
    return 0


# ══════════════════════════════════════════════════════════════════════
#  User prompts
# ══════════════════════════════════════════════════════════════════════

def _confirm_local_over_media(
    local_rpm: Path,
    media_version: Optional[str],
    log: callable,
) -> bool:
    """Ask whether the local build goes in instead of the media's.

    *media_version* is ``None`` when the target is a running image: it
    can be asked whether a medium provides urpm-ng-core, not which
    version that medium offers.  The question is then put without it,
    which is honest and loses nothing, the operator being the one who
    knows what they want in that image.
    """
    local_ver = _rpm_file_version(local_rpm)
    if media_version is None:
        print(
            _("  A media of the target provides urpm-ng-core, and a local "
              "build is here ({local}).\n"
              "  Use the local build?  [y/N] ").format(local=local_ver),
            end="",
        )
    else:
        print(
            _("  Local urpm-ng-core is newer ({local}) than the media "
              "version ({media}).\n"
              "  Use the local build?  [y/N] ").format(
                  local=local_ver, media=media_version),
            end="",
        )
    try:
        reply = input()
    except (EOFError, KeyboardInterrupt):
        return False
    return confirm_yes(reply)
