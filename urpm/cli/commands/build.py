"""Build commands: mkimage, build, cleanup."""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import TYPE_CHECKING

from ...i18n import _, ngettext
if TYPE_CHECKING:
    from ...core.database import PackageDatabase
    from ...core.container import Container

from ..helpers.package import resolve_target_arch
from .media import cmd_init
from .install import cmd_install


# Debug flag for mkimage
DEBUG_MKIMAGE = False
DEBUG_BUILD = True

def _get_profile_dirs() -> list:
    """Get profile directories, including dev mode path."""
    dirs = [
        Path('/usr/share/urpm/profiles'),
        Path('/etc/urpm/profiles'),
    ]
    # Dev mode: also check data/profiles/ relative to package
    dev_path = Path(__file__).parent.parent.parent.parent / 'data' / 'profiles'
    if dev_path.exists():
        dirs.insert(0, dev_path)
    return dirs


def load_profiles() -> dict:
    """Load mkimage profiles from YAML files.

    Searches in order:
    1. /usr/share/urpm/profiles/*.yaml (system, from package)
    2. /etc/urpm/profiles/*.yaml (local admin additions)

    If a local profile has the same name as a system profile,
    the local one is ignored with a warning.

    Returns:
        Dict mapping profile name to {'description': str, 'packages': list}
    """
    import yaml

    profiles = {}
    profile_dirs = _get_profile_dirs()

    for i, profile_dir in enumerate(profile_dirs):
        is_system = (i == 0)  # First dir has priority

        if not profile_dir.exists():
            continue

        for yaml_file in sorted(profile_dir.glob('*.yaml')):
            name = yaml_file.stem

            # Check for duplicate
            if name in profiles:
                if not is_system:
                    print(_("Warning: local profile '{name}' ignored "
                            "(system profile exists, use a different name)").format(name=name))
                continue

            try:
                with open(yaml_file, 'r') as f:
                    data = yaml.safe_load(f)

                if not isinstance(data, dict):
                    continue

                profiles[name] = {
                    'description': data.get('description', ''),
                    'packages': data.get('packages', []),
                }

            except Exception as e:
                print(_("Warning: failed to load profile {path}: {error}").format(path=yaml_file, error=e))

    return profiles


def get_profile_names() -> list:
    """Get list of available profile names for argument parser."""
    return list(load_profiles().keys())


def cmd_cleanup_chroot(args, db: 'PackageDatabase') -> int:
    """Unmount the filesystems a build chroot left behind.

    Undoes what ``urpm init`` mounts under a target root, in reverse
    order so the nested ones go first.  Called by an operator, and by
    the image bootstrap on its own temporary directory.

    The other half of ``urpm cleanup``, the legacy-scriptlets
    migration, lives in :mod:`urpm.cli.commands.history`: it only ever
    touches history tables, and a machine without the container tools
    must still be able to run it.  The two halves share nothing but
    the verb they were both hung on, which the history rework
    (``doc/SPEC_REWORK_HISTORY.md``) is meant to separate for good.
    """
    from .. import colors

    urpm_root = getattr(args, 'urpm_root', None)
    if not urpm_root:
        print(colors.error(_("Error: --urpm-root is required for cleanup")))
        return 1

    root_path = Path(urpm_root)
    if not root_path.exists():
        print(colors.error(_("Error: {path} does not exist").format(path=urpm_root)))
        return 1

    print(_("Cleaning up mounts in {path}...").format(path=urpm_root))

    # Unmount in reverse order (most nested first)
    mounts_to_check = [
        root_path / 'dev/pts',
        root_path / 'dev/shm',
        root_path / 'dev/mqueue',
        root_path / 'dev/hugepages',
        root_path / 'proc',
        root_path / 'sys',
        root_path / 'dev',
    ]

    def is_mounted(path: Path) -> bool:
        """Check if path is a mount point."""
        try:
            with open('/proc/mounts', 'r') as f:
                path_str = str(path.resolve())
                for line in f:
                    parts = line.split()
                    if len(parts) >= 2 and parts[1] == path_str:
                        return True
        except (OSError, IOError):
            pass
        return False

    unmounted = 0
    for mount_path in mounts_to_check:
        if mount_path.exists() and is_mounted(mount_path):
            result = subprocess.run(
                ['umount', str(mount_path)],
                capture_output=True, text=True
            )
            if result.returncode == 0:
                print(_("  Unmounted {path}").format(path=mount_path))
                unmounted += 1
            else:
                print(colors.warning(_("  Failed to unmount {path}: {error}").format(
                    path=mount_path, error=result.stderr.strip())))

    if unmounted == 0:
        print(_("  No mounts to clean up"))
    else:
        print(colors.success(ngettext(
            "  {count} filesystem unmounted",
            "  {count} filesystems unmounted",
            unmounted).format(count=unmounted)))

    return 0


def cmd_mkimage(args, db: 'PackageDatabase') -> int:
    """Create a minimal Docker/Podman image for RPM builds (two-phase)."""
    from ...core.container import detect_runtime, Container
    from .. import colors

    # Locale + systemd hint for scriptlets inside phase 1 chroot.
    # We force the mkimage process itself into ``C`` so the stderr
    # silencer in transaction_queue can match rpm / systemd-sysusers
    # warnings by their English wording ("Creating group '...'",
    # "/proc/ is not mounted", ...).  BUT that scrub would also
    # sterilise the language ``container.exec_stream`` propagates
    # into phase-2 containers, leaving ``urpm install`` output in
    # English even for a French user.  Save the caller's real
    # ``LANG`` in a dedicated env var so ``exec_stream`` can hand
    # it to the container without disturbing our own C locale.
    os.environ['URPM_HOST_LANG'] = os.environ.get('LANG', '') or ''
    # LANGUAGE is a colon-separated fallback list ("en_US:fr_FR:fr")
    # that gettext consults independently of LANG.  Saving it lets
    # container.exec_stream forward the operator's full preference
    # list into phase-2 containers instead of guessing a single code
    # from LANG (which would drop the fallbacks silently).
    os.environ['URPM_HOST_LANGUAGE'] = os.environ.get('LANGUAGE', '') or ''
    os.environ['LC_ALL'] = 'C'
    os.environ['LANGUAGE'] = 'C'
    os.environ['SYSTEMD_OFFLINE'] = '1'

    release = args.release
    arch = resolve_target_arch(args)
    tag = args.tag
    runtime_name = getattr(args, 'runtime', None)
    profile_name = getattr(args, 'profile', None) or 'build'
    extras_str = getattr(args, 'packages', None) or ''
    buildrequires_src = getattr(args, 'buildrequires', None)
    addmedia = getattr(args, 'addmedia', None) or []
    import_key = getattr(args, 'import_key', False)
    exclude_packages = getattr(args, 'exclude', None) or []

    # Effective ``forward_proxy``: CLI flag wins when explicit (True/False),
    # otherwise fall back to the ``[image] forward_proxy`` setting. Default
    # off — chroot bootstrap runs in a scrubbed env, no proxy vars leak in
    # unless the operator opts in.
    from ...core.settings import get_settings
    cli_forward_proxy = getattr(args, 'forward_proxy', None)
    if cli_forward_proxy is None:
        forward_proxy = get_settings().image.forward_proxy
    else:
        forward_proxy = bool(cli_forward_proxy)

    # Detect container runtime
    try:
        runtime = detect_runtime(runtime_name)
    except RuntimeError as e:
        print(colors.error(str(e)))
        return 1

    container = Container(runtime)

    # Refuse to clobber an existing final image
    if container.image_exists(tag):
        print(colors.error(
            _("Image {tag} already exists (remove with: {rt} rmi {tag})").format(
                tag=tag, rt=runtime.name)))
        return 1

    # Resolve requested profile -> package list
    profiles = load_profiles()
    if profile_name not in profiles:
        print(colors.error(
            _("Unknown profile: {p}").format(p=profile_name)))
        return 1

    requested_packages = list(profiles[profile_name].get('packages', []))

    # Append --packages extras (comma-separated)
    for extra in extras_str.split(','):
        extra = extra.strip()
        if extra:
            requested_packages.append(extra)

    # Append BuildRequires from spec/srpm if asked
    if buildrequires_src:
        br = _extract_buildrequires(buildrequires_src)
        if br:
            requested_packages.extend(br)
        requested_packages.append('rpm-build')

    # Deduplicate preserving order
    seen = set()
    deduped = []
    for p in requested_packages:
        if p not in seen:
            seen.add(p)
            deduped.append(p)
    requested_packages = deduped

    # Compute phase 2 extras = requested minus bootstrap set
    bootstrap_profile = profiles.get('bootstrap', {})
    bootstrap_packages = list(bootstrap_profile.get('packages', []))
    bootstrap_set = set(bootstrap_packages)
    phase2_packages = [p for p in requested_packages if p not in bootstrap_set]

    # Cache key MUST include the arch: the bootstrap chroot is
    # arch-native (Phase 1 installs ``<arch>`` packages, so the
    # resulting rpmdb is arch-specific).  A bare ``{release}-minimal``
    # tag silently reused an x86_64 bootstrap for an i686 build and
    # ended up promoting an x86_64 rpmdb under a ``cauldron-i686``
    # tag — the upgrade then listed x86_64 packages because that is
    # all the rpmdb knew about.
    minimal_tag = f"{release}-{arch}-minimal"

    # Where this run would get the media from, asked once and used
    # twice: to tell whether a cached image came from the same place,
    # and to write that place on the image phase 1 builds.  Asking it
    # apart in those two spots is what let an image built from live
    # mirrors and a run resolving to the archive both call themselves
    # \u00ab api \u00bb and compare equal.
    from ...core.archive import where_the_tree_is

    tree = where_the_tree_is(
        release, arch,
        distrib_url=getattr(args, 'distrib', None),
        mirrorlist_url=getattr(args, 'mirrorlist', None),
    )

    # Phase 1: bootstrap chroot -> minimal image (cached across runs).
    # The verdict is taken before the phase announces itself, and said
    # after: \u00ab reusing \u00bb then why it may not be what was asked reads in
    # the order things happen, where the reverse reads backwards.
    reuse = (container.image_exists(minimal_tag)
             and not _phase1_cache_is_stale(container, minimal_tag, tree,
                                            say=False))
    if not reuse:
        print(colors.bold(_(
            "[Phase 1/2] Building bootstrap chroot \u2192 {tag}").format(tag=minimal_tag)))
        rc = _phase1_bootstrap_chroot(
            args, release, arch, minimal_tag, container, db,
            bootstrap_packages=bootstrap_packages,
            forward_proxy=forward_proxy,
            tree=tree,
        )
        if rc != 0:
            return rc
    else:
        print(colors.dim(_(
            "[Phase 1/2] Reusing cached {tag} (remove with: podman rmi {tag})").format(tag=minimal_tag)))
        _say_how_old(container, minimal_tag)
        _phase1_cache_is_stale(container, minimal_tag, tree)

    # Phase 2: promote minimal image to the final build image
    print(colors.bold(_(
        "[Phase 2/2] Promoting {src} \u2192 {dst}").format(src=minimal_tag, dst=tag)))
    return _phase2_container_promote(
        container, minimal_tag, tag, addmedia, import_key,
        phase2_packages, buildrequires_src,
        exclude_packages=exclude_packages,
        workdir=getattr(args, 'workdir', None),
    )


#: Where a minimal image came from, written on it at import time and
#: read back before it is reused.  A tag says the release and the
#: architecture; it cannot say which tree the media were declared from,
#: and for a release that gets archived between two runs that is the
#: whole difference.
SOURCES_LABEL = "org.mageia.urpm.sources"


def _phase1_cache_is_stale(container: "Container", tag: str,
                           tree, say: bool = True) -> bool:
    """Was the cached image built from somewhere else than this run resolves?

    *tree* is what :func:`urpm.core.archive.where_the_tree_is` answered
    for this run, or ``None`` when it could not be asked.  Compared
    against the label the image carries, which is the same answer,
    recorded when it was built.

    Recording the *answer* and not the *request* is the point.  A
    Mageia 9 image built in October from live mirrors and a run in
    December resolving to the archive both come from « no flag given »,
    so a key built on the request called them equal and reused an image
    whose every mirror had purged the release.  The answer tells them
    apart without the operator having to name anything.

    An image from before the label answers ``None``, and that is read
    on evidence rather than on odds.  The label and archive support
    were written in the same week, so an unlabelled image cannot have
    been built from an archive: a run that resolves there is looking at
    an image that cannot match, and rebuilds.  A run that resolves to
    the API, where almost every image comes from, is looking at one
    that probably matches, and reuses.

    ``say`` is False when the caller only wants the verdict, so the
    reason can be printed after the phase has announced itself rather
    than before it.
    """
    from .. import colors
    from ...core.archive import TREE_ARCHIVE

    if tree is None:
        # The API could not be reached.  Not knowing is not a
        # difference, and a machine that is offline still deserves its
        # cached image.
        return False

    recorded = container.image_field(tag, f'index .Labels "{SOURCES_LABEL}"')
    wanted = tree.label
    if recorded == wanted:
        return False
    if recorded is None:
        if tree.kind != TREE_ARCHIVE:
            return False
        if say:
            print(colors.warning(_(
                "  {tag} predates the archive, and this release is served "
                "from {root} now: rebuilding it").format(
                    tag=tag, root=tree.root)))
        return True
    if say:
        print(colors.warning(_(
            "  {tag} was built from {recorded}, this run resolves to "
            "{wanted}: rebuilding it").format(tag=tag, recorded=recorded,
                                              wanted=wanted)))
    return True


def _say_how_old(container: "Container", tag: str) -> None:
    """Date a reused image, because its media age with it.

    An image carries the mirrors that were current when it was built,
    and a release that has since been archived leaves every one of
    them answering 404.  The date is what makes that legible before
    the sync says it.
    """
    from .. import colors

    created = container.image_field(tag, '.Created')
    if created:
        # podman answers ``2026-10-19 17:55:05.319 +0000 UTC`` and
        # docker an ISO timestamp; the day is the first field of both,
        # and the day is what the operator needs here.
        day = created.replace('T', ' ').split(' ', 1)[0]
        print(colors.dim(_("  Built on {date}").format(date=day)))


def _local_media_mounts(addmedia) -> "list[tuple[str, str]]":
    """Host paths the ``--addmedia`` URLs point at, for bind-mounting.

    A ``file://`` medium names a directory on the *host*.  The container
    sees nothing of it unless it is mounted in, so without this the
    medium is added and every package under it is missing — the failure
    lands at sync time, on a path that exists, blaming the wrong thing.

    Mounted at the same path on both sides, deliberately.  The URL then
    needs no rewriting, and a mounted ISO or DVD works with no code of
    its own: ``file:///run/media/<user>/Mageia-10-x86_64/…`` is a
    directory like any other once the medium is mounted.  Rewriting to
    some internal mount point would work here and would have to be
    undone the day that case arrives.

    Read-only: an image build has no business writing to the operator's
    mirror, and an ISO mount refuses it anyway.

    Raises :class:`FileNotFoundError` naming the URL when the path is
    not there — a missing mirror directory is worth saying plainly
    before booting a container that cannot succeed.
    """
    from urllib.parse import unquote, urlparse

    mounts = []
    for name, url in addmedia or []:
        if not url.startswith("file://"):
            continue
        path = unquote(urlparse(url).path)
        if not Path(path).is_dir():
            raise FileNotFoundError(
                _("media {name}: {path} does not exist on this machine "
                  "(from {url})").format(name=name, path=path, url=url))
        mounts.append((path, path, "ro"))
    return mounts


def media_add_command(url: str, name: str, import_key: bool) -> list:
    """The ``urpm media add`` to run inside an image being promoted.

    ``--auto`` travels with ``--import-key``, and only with it.  Without
    the key, this command asks nothing.  With it, ``media add`` prints
    the key's id, fingerprint and uid, then asks for confirmation.
    Nobody can answer: it runs through ``podman exec``, which gets a
    pseudo-tty for its output and no stdin, so the question appeared and
    the media add then aborted on end-of-file, taking the image build
    with it.

    ``--import-key`` on the ``urpm image make`` command line is the
    operator's consent.  Asking a second time where the answer cannot
    arrive is the defect, not the safeguard: the key's identity is
    still printed, the container's output being streamed through.

    Args:
        url: Media URL, passed as the only positional.
        name: Display name, reused as the short name.
        import_key: Whether the media's GPG key should be imported.

    Returns:
        The argv to hand to the container.
    """
    command = ['urpm', 'media', 'add', '--custom', url,
               '--name', name, '--shortname', name]
    if import_key:
        command += ['--import-key', '--auto']
    return command


def _phase2_container_promote(
    container: 'Container',
    minimal_tag: str,
    final_tag: str,
    addmedia: list,
    import_key: bool,
    extra_packages: list,
    buildrequires_src: str | None,
    exclude_packages: list | None = None,
    workdir: str | None = None,
) -> int:
    """Promote a minimal bootstrap image into a full build image.

    Boots the minimal image in a throwaway container with scriptlets active,
    adds custom media if requested, runs a full `urpm upgrade` (rejoue les
    scriptlets non tournés en Phase 1), installs the requested extras plus
    any BuildRequires, then commits the result as ``final_tag``.

    ``exclude_packages``, when non-empty, is applied at the very end via
    ``urpm erase --force --keep-orphans --sync`` right before the
    commit.  Used for cases where a spec later built in this image
    refuses to see a package the base install pulled in — canonical
    example: ``python3-zstandard`` blocks firefox's mach ``pip check``
    when the spec sets ``MACH_BUILD_PYTHON_NATIVE_PACKAGE_SOURCE=system``.
    ``--sync`` in particular guards against the rpm-DB lock race that
    would otherwise fire when the previous ``urpm install`` still has
    post-install triggers running.  Failures are warnings, not fatal —
    a missing target is usually benign (the package wasn't pulled in
    after all).
    """
    from .. import colors

    cid = None
    try:
        print(_("  Booting minimal image {tag}...").format(tag=minimal_tag))
        volumes = _local_media_mounts(addmedia)
        for host_path, _guest, _mode in volumes:
            print(_("  Exposing {path} to the container (read-only)").format(
                path=host_path))
        cid = container.run(
            minimal_tag, ['sleep', 'infinity'],
            detach=True, rm=False, network='host',
            volumes=volumes or None,
        )
        print(_("  Container: {cid}").format(cid=cid[:12]))
        # Detect the container's user-space arch so subsequent
        # ``container.exec*`` calls auto-prepend ``linux32`` when
        # running an i386/i486/i586/i686 user-space on an x86_64
        # kernel — without that, ``uname -m`` would lie and confuse
        # rpm-build's CFLAGS, Python's ``sysconfig.get_platform``,
        # …  See ``Container.probe_arch``.
        container.probe_arch(cid)

        for name, url in addmedia:
            print(_("  Adding media {name}...").format(name=name))
            # `media add` takes the URL as its only positional; the
            # display name and the short name are options.  Passing
            # them positionally — as this did — leaves argparse with
            # three positionals for one and the whole build stops at
            # « unrecognized arguments ».
            add_cmd = media_add_command(url, name, import_key)
            ret = container.exec_stream(cid, add_cmd)
            if ret != 0:
                print(colors.error(
                    _("Failed to add media {name} ({url})").format(
                        name=name, url=url)))
                return 1

        print(_("  Updating media..."))
        ret = container.exec_stream(cid, ['urpm', 'media', 'update'])
        if ret != 0:
            print(colors.warning(_("  Warning: media update returned {code}").format(code=ret)))

        # Note: bootstrap scriptlets are NOT replayed in bulk here. A blanket
        # `rpm -Uvh --replacepkgs` over the bootstrap set breaks on packages
        # that own system-critical directories (e.g. filesystem owns /proc,
        # which cannot be rewritten while mounted). Phase 1 already bootstraps
        # the TLS trust store via `update-ca-trust extract`, which is the only
        # scriptlet known to be load-bearing for Phase 2 operations. The
        # `urpm upgrade` below will naturally replay scriptlets for any
        # bootstrap package that has a newer version available.
        print(_("  Upgrading packages (picks up any newer versions)..."))
        ret = container.exec_stream(cid, ['urpm', 'upgrade', '--auto'])
        if ret != 0:
            print(colors.warning(_("  Warning: upgrade returned {code}").format(code=ret)))

        # Detect whether the urpm inside the container supports
        # ``--no-readme`` -- mgabiz mga9 still serves urpm-ng-core-0.8.1-1
        # which predates the flag, and passing it there triggers
        # ``unrecognized arguments`` and aborts the whole install.
        _help = container.exec(cid, ['urpm', 'install', '--help'])
        no_readme_flag = (
            ['--no-readme']
            if _help.returncode == 0 and '--no-readme' in (_help.stdout or '')
            else []
        )

        if extra_packages:
            print(_("  Installing {n} extra packages...").format(n=len(extra_packages)))
            ret = container.exec_stream(
                cid, ['urpm', 'install', '--auto', '--without-recommends',
                      *no_readme_flag, *extra_packages])
            if ret != 0:
                print(colors.error(_("Failed to install extra packages")))
                return 1

        if buildrequires_src:
            src_path = Path(buildrequires_src).resolve()
            if not src_path.exists():
                print(colors.error(_("BuildRequires source not found: {p}").format(p=src_path)))
                return 1
            dst_in_container = f"/tmp/{src_path.name}"
            # Ensure /tmp exists (some minimal images lack it — filesystem's
            # %post didn't run in --noscripts Phase 1, and _cleanup_chroot_for_image
            # wiped tmp/* contents).
            container.exec(cid, ['mkdir', '-p', '/tmp'])
            print(_("  Copying {name} into container...").format(name=src_path.name))
            if not container.cp(str(src_path), f"{cid}:{dst_in_container}"):
                print(colors.error(_("Failed to copy BuildRequires source")))
                return 1
            print(_("  Installing BuildRequires..."))
            ret = container.exec_stream(
                cid, ['urpm', 'install', '--auto', '--without-recommends',
                      *no_readme_flag, '--buildrequires', dst_in_container])
            if ret != 0:
                print(colors.error(_("Failed to install BuildRequires")))
                return 1

        if exclude_packages:
            print(ngettext(
                "  Excluding {n} package from the image...",
                "  Excluding {n} packages from the image...",
                len(exclude_packages)).format(n=len(exclude_packages)))
            # ``urpm erase`` covers everything ``rpm -e --nodeps`` did
            # here plus dependency-aware discipline: ``--force`` lets
            # us intentionally break a Requires: (that's the whole
            # point of the flag), ``--keep-orphans`` prevents a cascade
            # into unrelated packages, and ``--sync`` waits for any
            # pending post-install triggers to release the rpm lock
            # before we return — which ``rpm -e`` did not, so calling
            # exclude right after a big ``urpm install`` used to lose
            # the race.
            for pkg in exclude_packages:
                res = container.exec(cid, [
                    'urpm', 'erase', '--auto', '--force',
                    '--keep-orphans', '--sync', pkg,
                ])
                if res.returncode == 0:
                    print("    " + colors.dim(_("- removed {pkg}").format(pkg=pkg)))
                else:
                    combined = ((res.stderr or '') + (res.stdout or '')).strip()
                    if 'not installed' in combined or 'no package' in combined.lower():
                        print("    " + colors.dim(
                            _("- {pkg} was not installed, skipped").format(pkg=pkg)))
                    else:
                        print(colors.warning("    " + _(
                            "- urpm erase {pkg} failed: {msg}").format(
                                pkg=pkg, msg=combined)))

        # Stop any lingering processes before commit
        container.exec(cid, ['sh', '-c', 'kill 1 2>/dev/null || true'])

        print(_("  Committing image {tag}...").format(tag=final_tag), end='', flush=True)
        if not container.commit(cid, final_tag, tmpdir=workdir):
            print()
            print(colors.error(_("Failed to commit image")))
            return 1
        print(_(" done"))
        return 0

    except Exception as e:
        print(colors.error(_("Phase 2 failed: {error}").format(error=e)))
        return 1

    finally:
        if cid:
            container.rm(cid, force=True)


def _phase1_bootstrap_chroot(
    args,
    release: str,
    arch: str,
    minimal_tag: str,
    container: 'Container',
    db: 'PackageDatabase',
    bootstrap_packages: list | None = None,
    forward_proxy: bool = False,
    tree=None,
) -> int:
    """Build a minimal bootstrap chroot and import it as ``minimal_tag``.

    Phase 1 of mkimage.  Delegates the chroot population to the Mageia
    packages themselves (``filesystem`` / ``setup`` / ``basesystem-minimal``)
    instead of manually pre-creating the FHS layout, UsrMove symlinks
    or ``/etc/passwd`` entries.

    Install order (see the sequence block below for the rationale):

      1. ``filesystem`` alone, WITH scriptlets — its Lua %pretrans
         must run to lay down /usr/{bin,sbin,lib,lib64} and the
         /bin, /sbin, /lib, /lib64 UsrMove symlinks before anything
         else extracts files under those paths.
      2. ``makedev`` alone, with ``--noscripts`` — its shell
         %posttrans needs a populated chroot; we skip it here.
      3. ``setup`` with scriptlets — ships /etc/passwd/group/shadow.
      4. ``basesystem-minimal`` with scriptlets — the solver pulls in
         glibc, bash, coreutils, shadow-utils, kmod, timezone, ...
      5. Everything else from the ``bootstrap`` profile, with scriptlets.
      6. ``urpm-ng`` — from repos first, then local RPM fallback (not
         yet in official Mageia repos).

    Phase 2 will boot this image inside a container and replays any
    remaining scriptlet work via ``urpm upgrade`` before adding profile
    extras.
    """
    from ...core.database import PackageDatabase
    from .. import colors

    if bootstrap_packages is None:
        bootstrap = load_profiles().get('bootstrap')
        if bootstrap is None:
            print(colors.error(_("Error: 'bootstrap' profile not found")))
            return 1
        bootstrap_packages = list(bootstrap['packages'])
    else:
        bootstrap_packages = list(bootstrap_packages)

    keep_chroot = getattr(args, 'keep_chroot', False)

    workdir = getattr(args, 'workdir', None)
    if not workdir:
        xdg_cache = os.environ.get('XDG_CACHE_HOME', os.path.expanduser('~/.cache'))
        workdir = os.path.join(xdg_cache, 'urpm', 'mkimage')
        os.makedirs(workdir, exist_ok=True)

    MIN_SPACE_GB = 2
    try:
        stat = os.statvfs(workdir)
        free_gb = (stat.f_bavail * stat.f_frsize) / (1024 ** 3)
        if free_gb < MIN_SPACE_GB:
            print(colors.error(_("Insufficient disk space in {path}").format(path=workdir)))
            print(colors.error(_("  Available: {available:.1f} GB, required: {required} GB").format(
                available=free_gb, required=MIN_SPACE_GB)))
            return 1
    except OSError as e:
        print(colors.warning(_("Could not check disk space: {error}").format(error=e)))

    tmpdir = tempfile.mkdtemp(prefix='urpm-mkimage-', dir=workdir)
    print(_("  Bootstrap chroot: {path}").format(path=tmpdir))

    try:
        (Path(tmpdir) / "tmp").mkdir(parents=True, exist_ok=True)
        chroot_db_path = Path(tmpdir) / "var/lib/urpm/packages.db"
        chroot_db_path.parent.mkdir(parents=True, exist_ok=True)
        chroot_db = PackageDatabase(db_path=chroot_db_path)

        print(_("  Initializing chroot media..."))
        # ``distrib`` is forwarded because phase 1 is the only place the
        # chroot's media are declared, and it is the phase that cannot
        # use ``--addmedia``: a release the mirror API no longer lists
        # left the operator with nothing to say here, and the bootstrap
        # died on « no server could be added » before phase 2 had a
        # chance to add anything.
        init_args = argparse.Namespace(
            urpm_root=tmpdir, release=release, arch=arch,
            mirrorlist=None, distrib=getattr(args, 'distrib', None),
            auto=True, no_sync=False, no_mount=True,
        )
        ret = cmd_init(init_args, chroot_db)
        if ret != 0:
            print(colors.error(_("Failed to initialize chroot")))
            return ret

        if os.geteuid() == 0:
            proc_path = os.path.join(tmpdir, 'proc')
            sys_path = os.path.join(tmpdir, 'sys')
            os.makedirs(proc_path, exist_ok=True)
            os.makedirs(sys_path, exist_ok=True)
            subprocess.run(['mount', '-t', 'proc', 'proc', proc_path], check=True)
            subprocess.run(['mount', '-t', 'sysfs', 'sysfs', sys_path], check=True)

        os.environ['SYSTEMD_OFFLINE'] = '1'
        # Silence the two known-benign rpm warnings that ``setup``
        # emits when extracted early into a nearly-empty chroot
        # (``failed to open /etc/group for id/name lookup`` +
        # ``group shadow does not exist``).  See the matching filter
        # block in ``transaction_queue._execute_in_userns``.  Scoped
        # to phase 1 only -- unset before returning so a normal
        # ``urpm install`` never hides these lines.
        os.environ['URPM_MKIMAGE_SILENCE'] = '1'

        def _install(pkgs: list, label: str, *,
                     noscripts: bool = False, nodeps: bool = False,
                     nosig: bool = False) -> int:
            """Install *pkgs* into the chroot.

            *noscripts=True* is only for packages whose scriptlets
            cannot run in a barely-populated chroot (``filesystem``,
            ``makedev``, and the very first ``setup`` seed).  Every
            other install stage MUST leave scriptlets active — that
            is what lets ``basesystem`` packages register system users
            via ``useradd -R``, etc.

            *nodeps=True* skips dependency checking.  Only used for the
            initial ``setup`` seed at stage 0, which needs to run before
            its own runtime dep (``glibc``) is available.
            """
            mode = _("[no-scripts] ") if noscripts else ""
            print(_("  Installing {mode}{label}...").format(mode=mode, label=label))
            ns = argparse.Namespace(
                urpm_root=tmpdir, root=tmpdir,
                packages=pkgs, auto=True,
                without_recommends=True, with_suggests=False,
                download_only=False, nodeps=nodeps, nosignature=nosig,
                noscripts=noscripts, force=False, reinstall=False,
                debug=None, watched=None, prefer=None,
                all=False, test=False, sync=True,
                allow_no_root=True, config_policy='replace', no_readme=True,
                # Propagate the bootstrap arch so cmd_install does not
                # fall back to the host's ``uname -m`` and end up
                # trying to fetch x86_64 packages into an i686 chroot.
                arch=arch,
                forward_proxy=forward_proxy,
            )
            return cmd_install(ns, chroot_db)

        # ── Bootstrap install sequence (aligned with docker-brew-mageia) ──
        #
        # The chroot is empty (only mount targets + /var/lib/rpm).  We
        # let the Mageia packages themselves populate it, in an order
        # that keeps each stage's scriptlets executable:
        #
        # 1. filesystem + makedev with ``--noscripts``:
        #    - filesystem's %pretrans is pure Lua (no shell needed) and
        #      creates the FHS + UsrMove symlinks (/bin → usr/bin, etc.)
        #      before the %files extraction.  Running it with scripts
        #      enabled *would* also work here, but staying with
        #      ``--noscripts`` matches upstream (docker-brew-mageia's
        #      mkimage-buildah.sh) and keeps behaviour deterministic
        #      across mga9 (shell %pretrans) and mga10 (Lua %pretrans).
        #    - makedev's %posttrans is a shell script that runs
        #      ``useradd``, ``df``, ``mount``, ``mknod``.  None of those
        #      exist in an empty chroot yet, so it MUST be --noscripts.
        #
        # 2. setup with scriptlets:
        #    - Ships /etc/passwd, /etc/group, /etc/shadow via %files
        #      (no scriptlet needed for those).  Its %posttrans (Lua)
        #      fixes /etc/shadow's group ownership to ``shadow`` — which
        #      is defined in /etc/group as part of the same %files.
        #
        # 3. basesystem-minimal with scriptlets:
        #    - The solver pulls glibc, bash, coreutils, shadow-utils,
        #      kmod, timezone, utempter and the rest of the minimal
        #      base.  Their scriptlets all execute cleanly now that
        #      /etc/passwd and /etc/group are in place.
        #
        # 4. Everything else listed in the ``bootstrap`` profile.
        #    Most are already pulled transitively by basesystem-minimal;
        #    naming them explicitly makes the chroot's package set
        #    reproducible and gives the operator a clear failure line
        #    when a specific one goes missing upstream.
        # Order matters. ``filesystem`` is installed FIRST, and with
        # scriptlets active: its %pretrans is pure Lua (embedded in rpm,
        # needs no shell in the chroot) and creates /usr, /usr/{bin,sbin,
        # lib,lib64} + the /bin, /sbin, /lib, /lib64 UsrMove symlinks
        # BEFORE any other package extracts files under those paths.
        # Skipping this %pretrans (via --noscripts) risks another package's
        # cpio auto-mkdir turning /bin into a real directory in the same
        # transaction, which then breaks filesystem's own symlink
        # extraction and leaves the chroot with /bin empty.
        #
        # ``makedev`` keeps --noscripts: its %posttrans is shell
        # (``useradd``, ``df``, ``mount``, ``mknod``) and would require a
        # populated chroot to run.  Its %files (the /usr/sbin/makedev
        # binary) extract fine on their own.
        BOOTSTRAP_STAGES = ('setup', 'filesystem', 'makedev', 'basesystem-minimal-core')

        # Stage 0: seed /etc via setup, --noscripts --nodeps.
        #
        # RPM extracts every ``%files`` AFTER running every ``%pre`` of
        # the whole transaction.  ``glibc`` (pulled as a dependency of
        # ``filesystem`` at stage 1) has a Lua ``%preinstall`` that does
        # a group lookup, which fails loudly in an empty chroot :
        #    error: failed to open /etc/group for id/name lookup
        #    warning: group shadow does not exist - using root
        # We can't reorder ``setup`` to run before ``glibc`` in a single
        # transaction (RPM extracts ``%files`` per-package but ``%pre``
        # per-transaction).  So we install ``setup`` on its own in a
        # zero-th transaction, with ``--noscripts`` to avoid running its
        # own ``%posttrans`` in a chroot that still has no shell, and
        # ``--nodeps`` so RPM doesn't reject it for missing ``glibc``.
        # Only its ``%files`` extraction runs -- exactly what we want:
        # /etc/passwd, /etc/group, /etc/shadow show up on disk before
        # any other ``%pre`` scriptlet gets a chance to look at them.
        if _install(['setup'], 'setup (seed /etc)',
                    noscripts=True, nodeps=True) != 0:
            print(colors.error(_("Failed to seed /etc via setup")))
            return 1

        # Pin ``/etc/mageia-release`` to the target's numeric.
        #
        # The ``setup`` package ships this file baked at its own build
        # time, which during a flip window can lag behind the release
        # cauldron is *actually* aiming at (setup is often re-bumped
        # last).  We overwrite it with the value ``cmd_init`` stashed
        # in ``config.system-numeric`` so:
        #
        #   * rpmbuild inside the resulting image resolves
        #     ``%mgaversion`` and ``%dist`` from the intended numeric
        #     (mga11) rather than setup's stale one (mga10 during the
        #     transition).
        #   * urpm inside the image sees a coherent identity when it
        #     falls back to ``get_system_version()``.
        #
        # If ``system-numeric`` isn't set (offline init, bare
        # ``--release cauldron`` that couldn't probe), we leave the
        # file exactly as setup shipped it — the fallback still works,
        # just less accurately during the flip.
        # ``system-numeric`` was written by ``cmd_init`` on the chroot
        # DB just above — use *that* one, not the host's outer ``db``.
        target_numeric = chroot_db.get_config('system-numeric') or ''
        if target_numeric:
            release_line = f"Mageia release {target_numeric} (Official) for {arch}\n"
            mageia_release = Path(tmpdir) / 'etc' / 'mageia-release'
            try:
                mageia_release.write_text(release_line, encoding='utf-8')
                print(colors.dim(_(
                    "  Pinned /etc/mageia-release → {n}").format(n=target_numeric)))
            except OSError as e:
                print(colors.warning(_(
                    "  Could not rewrite /etc/mageia-release: {e}").format(e=e)))

        if _install(['filesystem'], 'filesystem') != 0:
            print(colors.error(_("Failed to install filesystem")))
            return 1
        if _install(['makedev'], 'makedev', noscripts=True) != 0:
            print(colors.error(_("Failed to install makedev")))
            return 1
        # ``setup`` already installed at stage 0 (seed) -- ``cmd_install``
        # would print "Nothing to do" for it, so skip it here.
        if _install(['basesystem-minimal-core'], 'basesystem-minimal-core') != 0:
            print(colors.error(_("Failed to install basesystem-minimal-core")))
            return 1

        remaining = [p for p in bootstrap_packages
                     if p not in BOOTSTRAP_STAGES]
        if remaining:
            label = _("bootstrap remainder ({n} pkgs)").format(n=len(remaining))
            if _install(remaining, label) != 0:
                print(colors.error(_("Failed to install bootstrap packages")))
                return 1

        # urpm-ng-core: cadré in SPEC_IMAGE_URPM_NG_INCLUSION.
        # Two modes tried in order (dev-local > repo-backed); the code
        # lives in ``urpm.core.image_urpm_ng`` so this branch stays a
        # one-liner and ``urpm image make`` remains agnostic to which
        # media urpm-ng lives in today.
        print(_("  Installing urpm-ng-core..."))
        from ...core.image_urpm_ng import install_urpm_ng_core
        if install_urpm_ng_core(
            chroot_dir=tmpdir,
            chroot_db=chroot_db,
            arch=arch,
            mageia_release=release,
            host_db=db,
            source=getattr(args, 'urpm_ng_source', 'auto'),
            explicit_rpm=getattr(args, 'urpm_ng_core', None),
            allow_disttag_mismatch=getattr(args, 'allow_disttag_mismatch', False),
            log=print,
        ) != 0:
            print(colors.error(_("Failed to install urpm-ng-core")))
            print(_("  Build it locally with 'make rpm' and retry, "
                    "or ensure a media providing urpm-ng-core is "
                    "configured on the host."))
            return 1

        # Bootstrap the TLS trust store inside the chroot so the committed
        # `<release>-minimal` image can do HTTPS out of the box (Phase 2's
        # own replay would otherwise face a chicken-and-egg: downloading the
        # RPMs to re-run ca scriptlets itself needs HTTPS). This is the ONLY
        # exec-in-chroot we allow in Phase 1 — it's the exact command the
        # `rootcerts` %post runs, and keeps the minimal image self-sufficient.
        print(_("  Bootstrapping TLS trust store..."))
        uct_bin = Path(tmpdir) / 'usr/bin/update-ca-trust'
        if uct_bin.exists():
            chroot_cmd = ['chroot', tmpdir, '/usr/bin/update-ca-trust', 'extract']
            # Hermetic env — ``update-ca-trust`` is a shell script
            # that shells out to openssl/p11-kit ; nothing in the
            # operator's shell should reach it.
            from ...core.userns_env import bootstrap_env, env_prefix
            uct_env = bootstrap_env(tmpdir, forward_proxy=forward_proxy)
            if os.geteuid() != 0:
                # Inside the namespace, so podman keeps the operator's
                # own HOME and XDG variables and still finds its
                # rootless storage.  See
                # :func:`urpm.core.userns_env.env_prefix`.
                uct = subprocess.run(
                    ['podman', 'unshare', *env_prefix(uct_env), *chroot_cmd],
                    capture_output=True, text=True)
            else:
                uct = subprocess.run(chroot_cmd, capture_output=True,
                                     text=True, env=uct_env)
            if uct.returncode != 0:
                print(colors.warning(_(
                    "  Warning: update-ca-trust returned {rc}: {err}").format(
                    rc=uct.returncode, err=uct.stderr.strip())))
        else:
            print(colors.warning(_(
                "  Warning: update-ca-trust not found in chroot (TLS may fail)")))

        print(_("  Cleaning up chroot..."))
        chroot_db.close()
        _cleanup_chroot_for_image(tmpdir)
        cmd_cleanup_chroot(argparse.Namespace(urpm_root=tmpdir), None)

        print(_("  Importing as {tag}...").format(tag=minimal_tag), end='', flush=True)
        # The image says where it came from, in the words of the one
        # authority on that question, so the next run can compare
        # without deriving the answer a second time.  Nothing is
        # written when that question could not be answered: a wrong
        # label would be worse than none.
        labels = ({SOURCES_LABEL: tree.label} if tree is not None else None)
        if not container.import_from_dir(tmpdir, minimal_tag,
                                          use_userns=(os.geteuid() != 0),
                                          labels=labels):
            print()
            print(colors.error(_("Failed to import minimal image")))
            return 1
        print(_(" done"))
        return 0

    except Exception as e:
        print(colors.error(_("Phase 1 failed: {error}").format(error=e)))
        return 1

    finally:
        # Undo the phase-1 stderr silencing so a subsequent ``urpm
        # install`` in the same session behaves normally.
        os.environ.pop('URPM_MKIMAGE_SILENCE', None)
        if not keep_chroot:
            cmd_cleanup_chroot(argparse.Namespace(urpm_root=tmpdir), None)
            shutil.rmtree(tmpdir, ignore_errors=True)
        else:
            print(_("Chroot kept at: {path}").format(path=tmpdir))


def _cleanup_chroot_for_image(root: str):
    """Clean up chroot before creating container image.

    Removes caches, logs, and temporary files to reduce image size.
    """
    import glob

    from .. import colors

    cleanup_patterns = [
        'var/cache/urpmi/*',
        'var/cache/dnf/*',
        'var/log/*',
        'tmp/*',
        'var/tmp/*',
        'root/.bash_history',
        'usr/share/doc/*',
        'usr/share/man/*',
        'usr/share/info/*',
        'etc/**/*.rpmnew',                  # Config file backups (new version)
        'etc/**/*.rpmold',                  # Config file backups (old version)
        'etc/**/*.rpmsave',                 # Config file backups (saved)
    ]

    removed = 0
    for pattern in cleanup_patterns:
        for path in glob.glob(os.path.join(root, pattern), recursive=True):
            try:
                if os.path.isfile(path):
                    os.remove(path)
                    removed += 1
                elif os.path.isdir(path):
                    shutil.rmtree(path, ignore_errors=True)
                    removed += 1
            except (IOError, OSError):
                pass

    # Flush every file under ``/var/lib/urpm/medias/`` while keeping the
    # directory tree (~150 MB freed on a fresh mga10-64 image).  Both the
    # cached ``.rpm`` payloads AND the synthesis/files.xml metadata go:
    # the resolution a build needs is then driven by ``packages.db``
    # alone, which stores the same capability strings the synthesis
    # carries.
    #
    # That equivalence is a claim about two code paths, not an
    # observation, and it was false for a year: the database path
    # re-parses those strings, and its parser stopped a capability name
    # at the first ``[``, so every PEP 508 extras capability
    # (``python3dist(setuptools-scm[toml])``, 400 of them in mga10)
    # became unmatchable the moment the synthesis was gone.  Builds were
    # the only thing resolving this way, so they were the only thing
    # that failed.  Both paths now go through
    # :func:`urpm.core.capability.split_capability`, and
    # ``urpm/tests/test_capability_grammar.py`` is what keeps them
    # agreeing.
    medias_root = os.path.join(root, 'var', 'lib', 'urpm', 'medias')
    if os.path.isdir(medias_root):
        for dirpath, _dirs, files in os.walk(medias_root):
            for fname in files:
                try:
                    os.remove(os.path.join(dirpath, fname))
                    removed += 1
                except (IOError, OSError):
                    pass

    # Compact the SQLite databases before commit.  Left unattended, the
    # write-ahead log (``packages.db-wal``) balloons to ~90 MB on a
    # fresh bootstrap -- more than the ``packages.db`` itself, and pure
    # dead weight in the image (the log is meaningful only during an
    # active session).  Split into three independent steps so a lock
    # held by an rpm-helper subprocess on VACUUM doesn't lose us the
    # WAL flush too:
    #   1. ``wal_checkpoint(TRUNCATE)`` + ``journal_mode=DELETE``:
    #      flush the WAL into the main file and leave WAL mode.  This
    #      alone gets rid of the 90 MB WAL file, which is the bulk of
    #      the win.
    #   2. ``VACUUM`` on a fresh connection: reclaims ~15 MB of free
    #      pages accumulated as bootstrap transactions expanded then
    #      contracted the tables.  Best-effort -- if a scriptlet
    #      subprocess still holds an fcntl lock (which sqlite's own
    #      timeout can't wait through), skip it, we already got the
    #      big win from step 1.
    #   3. Unconditionally unlink ``-wal`` / ``-shm`` / ``-journal``
    #      side-files: journal_mode=DELETE should have done it but
    #      some SQLite builds defer the unlink to the next writer.
    import sqlite3
    for db_name in ('packages.db', 'files.db'):
        db_path = os.path.join(root, 'var', 'lib', 'urpm', db_name)
        if not os.path.isfile(db_path):
            continue
        print(_("  Compacting {db}...").format(db=db_name),
              end='', flush=True)

        wal_flushed = False
        try:
            conn = sqlite3.connect(db_path, timeout=10.0)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.close()
            wal_flushed = True
        except sqlite3.Error as e:
            print()
            print(colors.warning(
                _("  Warning: WAL flush failed on {db}: {err}").format(
                    db=db_name, err=e)))

        vacuumed = False
        try:
            conn = sqlite3.connect(db_path, timeout=10.0)
            conn.execute("VACUUM")
            conn.close()
            vacuumed = True
        except sqlite3.Error:
            # VACUUM lock is best-effort. WAL already flushed above,
            # which recovers ~85 of the ~90 MB win.  Stay quiet -- a
            # warning here scares users for a 5 MB miss.
            pass

        for suffix in ('-wal', '-shm', '-journal'):
            side = db_path + suffix
            if os.path.isfile(side):
                try:
                    os.remove(side)
                    removed += 1
                except OSError:
                    pass

        if wal_flushed:
            print(_(" done"), "(VACUUM)" if vacuumed else "(WAL only)")

    print(ngettext(
        "  Removed {count} cache/log entry",
        "  Removed {count} cache/log entries",
        removed).format(count=removed))

    # Ensure /var/tmp exists (required by RPM scriptlets)
    var_tmp = os.path.join(root, 'var', 'tmp')
    if not os.path.exists(var_tmp):
        os.makedirs(var_tmp, mode=0o1777, exist_ok=True)
        print(_("  Created /var/tmp"))

    # Fix PATH for Mageia 9 compatibility (/bin and /sbin are separate)
    # Must be in /etc/bashrc for non-login interactive shells (podman run -it)
    bashrc_path = os.path.join(root, 'etc', 'bashrc')
    if os.path.exists(bashrc_path):
        try:
            with open(bashrc_path, 'r') as f:
                bashrc_content = f.read()
            if 'path-compat' not in bashrc_content:
                with open(bashrc_path, 'a') as f:
                    f.write('\n# Mageia 9 compatibility: add /bin /sbin if not symlinks\n')
                    f.write('[ -d /bin ] && [ ! -L /bin ] && [[ ":$PATH:" != *":/bin:"* ]] && export PATH="$PATH:/bin"\n')
                    f.write('[ -d /sbin ] && [ ! -L /sbin ] && [[ ":$PATH:" != *":/sbin:"* ]] && export PATH="$PATH:/sbin"\n')
                print(_("  Added PATH fix to /etc/bashrc"))
        except (IOError, OSError):
            pass

    # Create /etc/machine-id if missing (required by systemd, dbus, etc.)
    machine_id_path = os.path.join(root, 'etc', 'machine-id')
    if not os.path.exists(machine_id_path):
        try:
            import uuid
            machine_id = uuid.uuid4().hex  # 32 hex chars, no dashes
            with open(machine_id_path, 'w') as f:
                f.write(machine_id + '\n')
            print(_("  Created /etc/machine-id"))
        except (IOError, OSError):
            pass


def _confirm_id_delegation(auto: bool) -> bool:
    """Check the id delegation is wide enough, and let the user decide.

    A build in a rootless container can only name the uids its user
    namespace translates.  Too narrow a delegation does not fail the
    build outright — most specs never go near the limit — so this is a
    warning and a question, not a refusal.

    Returns True to go on building.  ``--auto`` still prints the
    recommendation, it only skips the question ; so does a
    non-interactive run, since a scripted build has nobody to answer
    and must not hang on a prompt.
    """
    from .. import colors
    from ...i18n import confirm_yes
    from ...core.userns import (
        format_build_range_warning,
        probe_current_user,
    )

    capability = probe_current_user()
    if capability.wide_enough_for_build:
        return True

    print(colors.warning(format_build_range_warning(capability)))

    if auto or not sys.stdin.isatty():
        print(colors.dim(_("Continuing anyway.")))
        return True

    try:
        answer = input("\n" + _("Build anyway? [y/N] "))
    except (EOFError, OSError):
        print(_("\nAborted"))
        return False
    if confirm_yes(answer):
        return True
    print(_("Aborted"))
    return False


def cmd_build(args, db: 'PackageDatabase') -> int:
    """Build RPM package(s) in isolated containers."""
    import glob as globmod
    from ...core.container import detect_runtime, Container
    from .. import colors

    image = args.image
    sources = args.sources
    output_dir = Path(args.output) if args.output else Path('./build-output')
    parallel = getattr(args, 'parallel', 1)
    keep_container = getattr(args, 'keep_container', False)
    runtime_name = getattr(args, 'runtime', None)
    no_update = getattr(args, 'no_update', False)
    with_rpms_patterns = getattr(args, 'with_rpms', []) or []
    subrel = getattr(args, 'subrel', None) or None  # treat '' as unset
    rpmmacros_path = getattr(args, 'rpmmacros', None) or None
    # ``--with-network`` predates ``--net-isolation`` and means exactly
    # its ``off`` value ; kept as an alias so no existing command line
    # changes behaviour.
    net_isolation = getattr(args, 'net_isolation', 'auto')
    if getattr(args, 'with_network', False):
        net_isolation = 'off'
    nocheck = getattr(args, 'nocheck', False)
    auto = getattr(args, 'auto', False)

    if not _confirm_id_delegation(auto):
        return 1

    # Media scoping for this build only.  Identifiers are passed to
    # the container verbatim : it has its own database and its own
    # media, so host-side resolution would be meaningless here.
    enablemedia = getattr(args, 'enablemedia', None)
    disablemedia = getattr(args, 'disablemedia', None)
    if rpmmacros_path:
        rpmmacros_path = Path(rpmmacros_path)
        if not rpmmacros_path.is_file():
            print(colors.error(_("rpmmacros file not found: {path}").format(
                path=rpmmacros_path)))
            return 2

    from ..helpers.build_limits import resolve_build_limits
    try:
        limits = resolve_build_limits(
            build_cpus=getattr(args, 'build_cpus', None),
            build_memory=getattr(args, 'build_memory', None),
            full_throttle=getattr(args, 'full_throttle', False),
            strict_memory=getattr(args, 'strict_memory', False),
        )
    except ValueError as e:
        print(colors.error(str(e)))
        return 2

    # Turn --with/--without into a ready-to-splice rpmbuild arg string.
    # Empty when neither flag is set → adds nothing to the command line.
    with_bconds = getattr(args, 'with_bconds', None) or []
    without_bconds = getattr(args, 'without_bconds', None) or []
    bcond_args = ''.join(
        [f'--with {f} ' for f in with_bconds] +
        [f'--without {f} ' for f in without_bconds]
    )

    # Expand glob patterns for --with-rpms
    with_rpms = []
    for pattern in with_rpms_patterns:
        expanded = globmod.glob(pattern)
        if expanded:
            with_rpms.extend(Path(p) for p in expanded if p.endswith('.rpm'))
        elif Path(pattern).exists():
            with_rpms.append(Path(pattern))
        else:
            print(colors.warning(_("No RPMs found matching: {pattern}").format(pattern=pattern)))

    # Detect container runtime
    try:
        runtime = detect_runtime(runtime_name)
    except RuntimeError as e:
        print(colors.error(str(e)))
        return 1

    container = Container(runtime)
    print(_("Using {name} {version}").format(name=runtime.name, version=runtime.version))

    # Check image exists
    if not container.image_exists(image):
        print(colors.error(_("Image not found: {image}").format(image=image)))
        print(colors.dim(_("Create one with: urpm mkimage --release 10 --tag <tag>")))
        return 1

    # Validate sources
    valid_sources = []
    for source in sources:
        source_path = Path(source)
        if not source_path.exists():
            print(colors.warning(_("Source not found: {source}").format(source=source)))
            continue
        # Accept .spec files or .src.rpm (source RPMs)
        if source_path.suffix == '.spec':
            valid_sources.append(source_path)
        elif source_path.suffix == '.rpm' and '.src.' in source_path.name:
            valid_sources.append(source_path)
        elif source_path.suffix == '.rpm':
            print(colors.warning(_("Binary RPM cannot be built: {source}").format(source=source)))
            print(colors.dim(_("  Use a .src.rpm or .spec file instead")))
            continue
        else:
            print(colors.warning(_("Unsupported source type: {source}").format(source=source)))
            continue

    if not valid_sources:
        print(colors.error(_("No valid sources to build")))
        return 1

    print("\n" + ngettext(
        "Building {count} package",
        "Building {count} packages",
        len(valid_sources)).format(count=len(valid_sources)))
    print("  " + _("Image:  {image}").format(image=image))
    if with_rpms:
        print("  " + ngettext(
            "Pre-install: {count} local RPM",
            "Pre-install: {count} local RPMs",
            len(with_rpms)).format(count=len(with_rpms)))
    if parallel > 1:
        print("  " + _("Parallel: {parallel}").format(parallel=parallel))
    if limits.memory is not None:
        swap_note = (_("no swap") if limits.memory_swap == limits.memory
                     else _("swap free"))
        mem_txt = f"{limits.memory} ({swap_note})"
    else:
        mem_txt = _("unlimited")
    print("  " + _("Build cap: {cpus} CPUs, {memory} memory").format(
        cpus=(limits.cpus if limits.cpus is not None else _("unlimited")),
        memory=mem_txt,
    ))
    # An untested package must never come out quietly.
    if nocheck:
        print("  " + colors.warning(
            _("Skipping %check: the packages produced are untested")))

    results = []

    def build_one(source_path: Path) -> tuple:
        """Build a single package. Returns (source, success, message)."""
        return _build_single_package(
            container, image, source_path, output_dir, keep_container,
            with_rpms, no_update=no_update, subrel=subrel,
            rpmmacros_path=rpmmacros_path, limits=limits,
            bcond_args=bcond_args, net_isolation=net_isolation,
            nocheck=nocheck,
            enablemedia=enablemedia, disablemedia=disablemedia,
        )

    stop_on_fail = getattr(args, 'stop_on_fail', False)
    rollback_between_builds = getattr(args, 'rollback_between_builds', False)

    if parallel > 1 and len(valid_sources) > 1:
        # Isolated multi-container path: one fresh container per spec,
        # up to ``parallel`` running in flight.  Kept for build-system
        # experiments (see doc/TODO_BUILD_MULTI_IMAGE_DASHBOARD.md);
        # not the interactive default because its interleaved output
        # is hard to follow.
        with ThreadPoolExecutor(max_workers=parallel) as executor:
            futures = {executor.submit(build_one, src): src for src in valid_sources}
            for future in as_completed(futures):
                result = future.result()
                results.append(result)
                source, success, msg = result
                status = colors.success(_("OK")) if success else colors.error(_("FAIL"))
                print(f"  [{status}] {source.name}: {msg}")
    else:
        # Default: chain every spec inside a single container so the
        # shared setup (media update, urpm upgrade, rpm-build install)
        # runs once and the artefacts of an earlier spec are available
        # as BuildRequires for a later spec via the produced-rpms
        # local media.
        from ..helpers.build_chain import run_shared_container_chain
        results = run_shared_container_chain(
            container, image, valid_sources, output_dir,
            keep_container=keep_container,
            with_rpms=with_rpms,
            no_update=no_update,
            subrel=subrel,
            rpmmacros_path=rpmmacros_path,
            stop_on_fail=stop_on_fail,
            rollback_between_builds=rollback_between_builds,
            limits=limits,
            bcond_args=bcond_args,
            net_isolation=net_isolation,
            nocheck=nocheck,
            enablemedia=enablemedia,
            disablemedia=disablemedia,
            _find_workspace_fn=_find_workspace,
            _diagnose_fn=_diagnose_unsatisfied_buildrequires,
        )

    # Summary
    success_count = sum(1 for _n, ok, _m in results if ok)
    fail_count = len(results) - success_count

    print(f"\n{'='*60}")
    print(_("Build Summary"))
    print(f"{'='*60}")
    print("  " + _("Success: {count}").format(count=success_count))
    print("  " + _("Failed:  {count}").format(count=fail_count))
    print("  " + _("Output:  {path}").format(path=output_dir))

    if fail_count > 0:
        print(_("\nFailed packages:"))
        for source, success, msg in results:
            if not success:
                print(f"  {colors.error('X')} {source.name}: {msg}")

    return 0 if fail_count == 0 else 1


def _find_workspace(source_path: Path) -> tuple:
    """Find the workspace root and SOURCES directory for a spec file.

    Supports layouts:
    - workspace/SPECS/foo.spec + workspace/SOURCES/
    - workspace/foo.spec + workspace/SOURCES/
    - dir/foo.spec + dir/SOURCES/ (or dir/*.tar.gz)

    Returns:
        Tuple of (workspace_path, sources_dir, is_rpmbuild_layout)
        - workspace_path: Root of the workspace (for output)
        - sources_dir: Directory containing source files
        - is_rpmbuild_layout: True if SPECS/SOURCES layout
    """
    source_path = Path(source_path).resolve()
    parent = source_path.parent

    # Check if spec is in SPECS/ directory
    if parent.name == 'SPECS':
        workspace = parent.parent
        sources_dir = workspace / 'SOURCES'
        if sources_dir.is_dir():
            return (workspace, sources_dir, True)

    # Check for SOURCES/ in same directory as spec
    sources_dir = parent / 'SOURCES'
    if sources_dir.is_dir():
        return (parent, sources_dir, True)

    # Check for source files directly in same directory
    sources = list(parent.glob('*.tar.gz')) + list(parent.glob('*.tar.xz')) + \
              list(parent.glob('*.tar.bz2')) + list(parent.glob('*.tgz'))
    if sources:
        return (parent, parent, False)

    # No sources found - return parent anyway
    return (parent, None, False)


def _build_single_package(
    container: 'Container',
    image: str,
    source_path: Path,
    output_dir: Path,
    keep_container: bool,
    with_rpms: list = None,
    no_update: bool = False,
    subrel: str | None = None,
    rpmmacros_path: Path | None = None,
    limits: 'BuildLimits | None' = None,
    bcond_args: str = '',
    net_isolation: str = 'auto',
    nocheck: bool = False,
    enablemedia=None,
    disablemedia=None,
) -> tuple:
    """Build a single package in a container.

    Args:
        container: Container runtime wrapper
        image: Container image to use
        source_path: Path to .spec or .src.rpm file
        output_dir: Output directory for SRPM builds
        keep_container: Keep container after build for debugging
        with_rpms: List of local RPM paths to install before build
        no_update: Skip media sync and package update before building
        subrel: Optional sub-release tag — injected as ``%subrel``
            into ``/root/.rpmmacros`` of the container so Mageia
            specs using ``%mkrel %{release}`` end up producing
            ``NAME-VERSION-RELEASE.TAG.DIST.ARCH.rpm``.
        rpmmacros_path: Optional host path to a complete rpmmacros file
            that should be dropped as ``/root/.rpmmacros`` inside the
            container.  When ``subrel`` is also given, the
            ``%subrel TAG`` line is appended after this file's content
            so ``--subrel`` takes precedence over anything the file
            may define.
        limits: Resolved container resource caps.  When ``None`` the
            container runs uncapped and rpmbuild uses its default
            ``%_smp_mflags`` (typically ``-j$(nproc)``).
        net_isolation: ``auto``, ``strict`` or ``off`` — whether the
            spec's ``%prep`` / ``%build`` / ``%install`` / ``%check``
            runs with the network cut.  See
            :func:`urpm.cli.helpers.build_chain.resolve_net_wrap`.
        nocheck: Skip the spec's ``%check`` section entirely, by
            passing ``--nocheck`` to the final ``rpmbuild``.

    Returns:
        Tuple of (source_path, success, message)
    """
    if with_rpms is None:
        with_rpms = []
    from .. import colors

    cid = None
    workspace = None
    is_spec_build = source_path.suffix == '.spec'
    smp_define = (
        f'--define "_smp_mflags {limits.smp_mflags}" '
        if limits and limits.smp_mflags else ''
    )
    # Only the ``-ba`` pass takes it: ``-br`` stops before ``%build``
    # and never reaches ``%check``.
    nocheck_arg = '--nocheck ' if nocheck else ''

    try:
        # 1. Start fresh container with host network (for urpmd P2P access)
        from ..helpers.build_chain import (
            NetIsolationUnavailable,
            resolve_net_wrap,
            start_build_container,
        )
        cid = start_build_container(container, image, limits, net_isolation)
        print(_("  Container: {cid}").format(cid=cid[:12]))
        # See ``Container.probe_arch``: pin the personality wrapper
        # now so that rpmbuild, gcc, meson, Python's
        # ``sysconfig.get_platform`` and friends all see the right
        # ``uname -m`` when this image is 32-bit on a 64-bit kernel.
        container.probe_arch(cid)
        try:
            net_wrap = resolve_net_wrap(container, cid, net_isolation)
        except NetIsolationUnavailable as exc:
            return (source_path, False, str(exc))

        # Build ``/root/.rpmmacros`` from the optional user-supplied
        # file plus the optional ``--subrel`` tag.  ``--subrel`` is
        # appended last so it wins over any earlier definition.  We
        # write the macros file host-side then ``container.cp`` it in
        # rather than shell-quoting a macro containing ``%`` through
        # a chain of subprocesses.  Use case for the full file:
        # overriding ``%packager``, ``%vendor``, ``%dist`` or any
        # other macro a third-party builder wants to set without
        # touching the spec.
        if rpmmacros_path or subrel:
            macros_content = ''
            if rpmmacros_path:
                print(_("  rpmmacros: {path}").format(path=rpmmacros_path))
                macros_content = rpmmacros_path.read_text()
                if macros_content and not macros_content.endswith('\n'):
                    macros_content += '\n'
            if subrel:
                print(_("  Sub-release tag: {tag}").format(tag=subrel))
                macros_content += f'%subrel {subrel}\n'
            with tempfile.NamedTemporaryFile(
                mode='w', suffix='.rpmmacros',
                prefix='urpm-build-', delete=False,
            ) as macros_tmp:
                macros_tmp.write(macros_content)
                macros_tmp_path = macros_tmp.name
            try:
                container.cp(macros_tmp_path, f'{cid}:/root/.rpmmacros')
            finally:
                Path(macros_tmp_path).unlink(missing_ok=True)

        # 2. Prepare rpmbuild directories
        container.exec(cid, ['mkdir', '-p', '/root/rpmbuild/SPECS'])
        container.exec(cid, ['mkdir', '-p', '/root/rpmbuild/SOURCES'])
        container.exec(cid, ['mkdir', '-p', '/root/rpmbuild/BUILD'])
        container.exec(cid, ['mkdir', '-p', '/root/rpmbuild/RPMS'])
        container.exec(cid, ['mkdir', '-p', '/root/rpmbuild/SRPMS'])
        container.exec(cid, ['mkdir', '-p', '/tmp'])

        # DEBUG SSL IN BUILD... TODO: do that in mkimage
        container.exec(cid, ['/bin/update-ca-trust', 'extract'])

        # 3. Copy source into container
        print(_("  Copying source..."))

        if source_path.suffix == '.rpm' and '.src.' in source_path.name:
            # Source RPM - install it to extract spec and sources
            if not container.cp(str(source_path), f"{cid}:/root/rpmbuild/SRPMS/"):
                return (source_path, False, "Failed to copy SRPM")

            print(_("  Installing SRPM..."))
            result = container.exec(cid, [
                'rpm', '-ivh', f'/root/rpmbuild/SRPMS/{source_path.name}'
            ])
            if result.returncode != 0:
                return (source_path, False, f"SRPM install failed: {result.stderr}")

            # Find spec file (name without version-release.src.rpm)
            name_parts = source_path.stem.replace('.src', '').rsplit('-', 2)
            spec_name = name_parts[0] + '.spec'
            spec_path = f'/root/rpmbuild/SPECS/{spec_name}'

        elif is_spec_build:
            # Spec file - need to copy spec and sources
            workspace, sources_dir, is_rpmbuild_layout = _find_workspace(source_path)

            # Copy spec file
            if not container.cp(str(source_path), f"{cid}:/root/rpmbuild/SPECS/"):
                return (source_path, False, "Failed to copy spec file")
            spec_path = f'/root/rpmbuild/SPECS/{source_path.name}'

            # Copy all sources (tar.gz, patches, license files, etc.)
            if sources_dir and sources_dir.exists():
                # Count files to copy
                source_files = [f for f in sources_dir.iterdir() if f.is_file()]
                print(ngettext(
                    "  Copying {count} source file from {path}...",
                    "  Copying {count} source files from {path}...",
                    len(source_files)).format(count=len(source_files), path=sources_dir))
                # Copy entire directory content at once
                container.cp(f"{sources_dir}/.", f"{cid}:/root/rpmbuild/SOURCES/")
            else:
                print(colors.warning(_("  Warning: No SOURCES directory found")))

        else:
            return (source_path, False, f"Unsupported source type: {source_path.suffix}")

        # 3a-bis. Media scoping, before the sync so it reflects the
        # requested perimeter.  Mirrors the shared-chain path in
        # ``helpers/build_chain.py`` — see ``apply_media_scope`` there
        # for why this goes through the container's own subcommands
        # rather than a new inner flag.
        from ..helpers.build_chain import apply_media_scope
        apply_media_scope(container, cid, enablemedia, disablemedia)

        # 3b. Update media and packages (unless --no-update)
        if not no_update:
            print(_("  Updating media..."))
            ret = container.exec_stream(cid, ['urpm', 'media', 'update'])
            if ret != 0:
                print(colors.warning(_("  Warning: media update failed, continuing...")))
            print(_("  Updating packages..."))
            ret = container.exec_stream(cid, ['urpm', 'upgrade', '--auto'])
            if ret != 0:
                print(colors.warning(_("  Warning: package update failed, continuing...")))

        # 4. Install rpm-build (provides rpmbuild)
        print(_("  Installing rpm-build..."))
        ret = container.exec_stream(cid, [
            'urpm', 'install', '--auto', '--without-recommends', '--sync', 'rpm-build'
        ])
        if ret != 0:
            return (source_path, False, "Failed to install rpm-build")

        # 4b. Install local RPMs (dependencies built locally)
        if with_rpms:
            print(ngettext(
                "  Installing {count} local RPM...",
                "  Installing {count} local RPMs...",
                len(with_rpms)).format(count=len(with_rpms)))
            # Create temp directory for local RPMs
            container.exec(cid, ['mkdir', '-p', '/tmp/local-rpms'])
            # Copy all local RPMs and build list of paths
            rpm_paths_in_container = []
            for rpm_path in with_rpms:
                if not container.cp(str(rpm_path), f"{cid}:/tmp/local-rpms/"):
                    return (source_path, False, f"Failed to copy {rpm_path.name}")
                rpm_paths_in_container.append(f"/tmp/local-rpms/{rpm_path.name}")
            # Install all local RPMs at once
            ret = container.exec_stream(cid, [
                'urpm', 'install', '--auto', '--without-recommends', '--sync', '--nosignature'
            ] + rpm_paths_in_container)
            if ret != 0:
                return (source_path, False, "Failed to install local RPMs")

        # 5. Install static build dependencies (those declared verbatim in the spec)
        print(_("  Installing BuildRequires..."))
        ret = container.exec_stream(cid, [
            'urpm', 'install', '--auto', '--without-recommends', '--sync', '--buildrequires', spec_path
        ])
        if ret != 0:
            return (source_path, False, f"BuildRequires install failed")

        # Get package name from spec for log naming (log.<Name>)
        result = container.exec(cid, ['rpmspec', '-q', '--srpm', '--qf', '%{name}', spec_path])
        pkg_name = result.stdout.strip() if result.returncode == 0 else source_path.stem
        container_log = f'/tmp/log.{pkg_name}'

        # 5b. Resolve dynamic BuildRequires (rpm 4.15+ %generate_buildrequires).
        #
        # ANTI-PATTERN — adopted reluctantly to align with the ecosystem.
        # ---------------------------------------------------------------
        # What we'd *like*: parse all BuildRequires from the spec once, install
        # them, then run rpmbuild. Done.
        #
        # What rpm forces us to do: modern PEP 517 / Cargo / Meson backends
        # declare their dependencies programmatically (e.g. poetry-core reads
        # pyproject.toml at runtime to enumerate them). To learn what a project
        # needs you must execute its build backend; to execute the backend the
        # backend must already be installed. So rpm 4.15 introduced
        # %generate_buildrequires: rpmbuild runs the backend, writes newly
        # discovered BuildRequires into a *.buildreqs.nosrc.rpm sidecar, and
        # exits with code 11. The build tool installs those, retries, repeats
        # until convergence (typically 1-2 passes for Python).
        #
        # This is a retry-on-failure loop using an exit code as control flow.
        # It is the exact pattern documented by rpm upstream and implemented by
        # mock(1) and koji. We do not have a cleaner option if
        # we want to build mainstream Python/Rust packages without forcing
        # every packager to duplicate pyproject.toml/Cargo.toml deps by hand
        # in their .spec — which would drift and rot.
        #
        # Refs:
        #   https://rpm-software-management.github.io/rpm/manual/dynamic_build_dependencies.html
        #   rpm source: RPMRC_MISSINGBUILDREQUIRES = 11
        import re
        RPMBUILD_MISSING_BR = 11        # rpm's documented "more BRs needed" exit code
        MAX_DYNBR_PASSES = 16           # safety cap; real builds converge in 1-3
        # No version-stripping regex here, deliberately: the deps read
        # from the sidecar go to ``urpm install`` verbatim (see the
        # comment at the read site).  One used to sit here unused, an
        # invitation to start stripping again.

        # Output discipline: the per-iteration `rpmbuild -br` runs are an
        # implementation detail of dynamic BR resolution, not output we want
        # to surface. They are captured (not streamed) and appended to the
        # build log for post-mortem. The actual `urpm install` of the
        # discovered deps stays visible — that's a real install with progress
        # the user expects to see.

        for dynbr_pass in range(MAX_DYNBR_PASSES):
            # `rpmbuild -br` runs only %prep + %generate_buildrequires (cheap:
            # no %build, no %install). `set -o pipefail` so we observe
            # rpmbuild's exit code, not tee's. Output captured + logged.
            result = container.exec(cid, [
                'bash', '-c',
                f'set -o pipefail; {net_wrap}rpmbuild {smp_define}{bcond_args}-br {spec_path} 2>&1 | tee -a {container_log}'
            ])
            rc = result.returncode
            if rc == 0:
                break  # all BRs satisfied (or %generate_buildrequires absent)
            if rc != RPMBUILD_MISSING_BR:
                # Real failure — surface the captured output so the user
                # sees what broke without having to open the log.
                if result.stdout:
                    print(result.stdout, end='')
                return (source_path, False,
                        _("rpmbuild -br failed before %build (rc={rc}, see log)").format(rc=rc))

            # Read newly-required deps from the .buildreqs.nosrc.rpm sidecar.
            result = container.exec(cid, ['bash', '-c',
                'rpm -qp --requires /root/rpmbuild/SRPMS/*.buildreqs.nosrc.rpm 2>/dev/null'])
            if result.returncode != 0:
                return (source_path, False,
                        _("rpmbuild reported missing BRs but .buildreqs.nosrc.rpm could not be read"))

            # Preserve version constraints (``... >= 46``) verbatim:
            # they are essential for resolution.  Stripping them turned
            # an unsatisfiable build (a missing version, not a missing
            # capability) into an infinite "Nothing to do" loop because
            # ``urpm install`` resolved the bare capability to whatever
            # older version was on the mirror, while ``rpmbuild -br``
            # kept rejecting it.  ``urpm install`` accepts the full
            # ``name op version`` syntax directly.
            new_deps = []
            for line in result.stdout.splitlines():
                dep = line.strip()
                if dep and not dep.startswith('rpmlib('):
                    new_deps.append(dep)
            # Sort + dedupe for readable display.
            new_deps = sorted(set(new_deps))
            if not new_deps:
                return (source_path, False,
                        _("rpmbuild requested more BRs but emitted no installable requirements"))

            # Header in warning/orange; each dep on its own indented line.
            # Light purple for the dep names. Real packages stay at normal
            # intensity, virtual provides (anything containing '(' — i.e.
            # pkgconfig(), python3dist(), typelib(), …) are dimmed so the
            # eye latches onto the actual installable packages first.
            print(colors.warning(
                _("Getting dynamic buildrequires (round {n}), found :").format(
                    n=dynbr_pass + 1)))
            for dep in new_deps:
                if '(' in dep:
                    print("  " + colors.dim(colors.light_purple(dep)))
                else:
                    print("  " + colors.light_purple(dep))
            # Stream the install so the user sees the live progress
            # display.  On failure we re-query each requested dep
            # with ``urpm whatprovides`` to build the want/have report
            # — much cleaner than trying to parse the streamed output
            # with its ANSI cursor-control codes.
            ret = container.exec_stream(cid, [
                'urpm', 'install', '--auto', '--without-recommends', '--sync'
            ] + new_deps)
            if ret != 0:
                _diagnose_unsatisfied_buildrequires(cid, container, new_deps)
                return (source_path, False,
                        _("Dynamic BuildRequires install failed"))
        else:
            return (source_path, False,
                    _("Dynamic BuildRequires did not converge in {n} passes").format(n=MAX_DYNBR_PASSES))

        # 6. Build the package
        print(_("  Building..."))
        result = container.exec_stream(cid, [
            'bash', '-c', f'set -o pipefail; {net_wrap}rpmbuild {smp_define}{bcond_args}{nocheck_arg}-ba {spec_path} 2>&1 | tee -a {container_log}'
        ])
        build_failed = result != 0

        # 7. Copy results out
        # Determine output location
        if is_spec_build and workspace:
            # For spec builds, output to workspace/{RPMS,SRPMS}
            rpms_dir = workspace / 'RPMS'
            srpms_dir = workspace / 'SRPMS'
            log_dir = workspace / 'SPECS'
        else:
            # For SRPM builds, output to specified output_dir
            pkg_output = output_dir / source_path.stem.replace('.src', '')
            pkg_output.mkdir(parents=True, exist_ok=True)
            rpms_dir = pkg_output / 'RPMS'
            srpms_dir = pkg_output / 'SRPMS'
            log_dir = pkg_output

        rpms_dir.mkdir(parents=True, exist_ok=True)
        srpms_dir.mkdir(parents=True, exist_ok=True)

        # Copy build log (always, even on failure)
        log_file = log_dir / f"log.{pkg_name}"
        if container.cp(f"{cid}:{container_log}", str(log_file)):
            print(_("  Build log: {path}").format(path=log_file))

        if build_failed:
            return (source_path, False, f"rpmbuild failed (see {log_file})")

        print(_("  Copying RPMs to {path}/").format(path=rpms_dir))
        container.cp(f"{cid}:/root/rpmbuild/RPMS/.", str(rpms_dir))

        print(_("  Copying SRPMs to {path}/").format(path=srpms_dir))
        container.cp(f"{cid}:/root/rpmbuild/SRPMS/.", str(srpms_dir))

        # Count built packages
        rpm_count = len(list(rpms_dir.rglob('*.rpm')))
        srpm_count = len(list(srpms_dir.rglob('*.rpm')))

        return (source_path, True, f"{rpm_count} RPMs, {srpm_count} SRPMs")

    except Exception as e:
        return (source_path, False, str(e))

    finally:
        # Always cleanup container unless --keep-container
        if cid and not keep_container:
            container.rm(cid)


def _diagnose_unsatisfied_buildrequires(
    cid: str, container, requested_deps: list[str],
) -> None:
    """Print a want/have report after a failed BuildRequires install.

    The resolver's terse ``Package not found: X`` line tells the user
    which capability could not be resolved, but not what *is*
    available.  In the most common failure mode — a Mageia mirror
    that hasn't yet rebuilt the upstream package with the required
    version — the actionable information is exactly that comparison:
    "I want ``python3dist(cryptography) >= 46`` but the medium ships
    45".

    We rerun ``urpm whatprovides`` inside the container for each
    requested dep that carries a version constraint, plus any bare
    capability that resolves to nothing, and print the highest
    priority provider next to the original request.

    Args:
        cid: Container id to run the diagnostic queries inside.
        container: ContainerRunner instance.
        requested_deps: the deps passed to the failing ``urpm install``.
    """
    import re as _re
    _ver_re = _re.compile(r'\s*(?:>=|<=|=>|=<|[><=!])\s*\S+')

    from .. import colors
    print()
    print(colors.error(_("Dynamic BuildRequires cannot be satisfied:")))

    for dep in requested_deps:
        if _is_rich_dep(dep):
            _report_rich_dep(cid, container, dep)
            continue
        bare = _ver_re.sub('', dep).strip()
        has_constraint = (dep != bare)
        wp = container.exec(cid, ['urpm', 'whatprovides', bare])
        available = (wp.stdout or '').strip()

        if available:
            # ``whatprovides`` may list one provider per arch / medium;
            # the first line is the highest-priority candidate.
            first = available.splitlines()[0].strip()
            if has_constraint:
                # The dep carries a version constraint and the bare
                # capability resolves to *something* — show both so
                # the user can spot the version gap.
                print(f"  {colors.warning(_('want'))}: {dep}")
                print(f"  {colors.dim(_('have'))}: {first}")
            # Bare capability that resolves to something is implicitly
            # satisfied: omit it from the diagnostic to keep the noise
            # down.
        else:
            print(f"  {colors.warning(dep)} → "
                  + colors.error(_("no provider in any enabled medium")))


#: A boolean dependency, which RPM 4.13+ writes parenthesised.
#: Recognising one is all this module needs to know about the grammar:
#: everything that has to *understand* it goes through libsolv's
#: parser (see :func:`urpm.core.resolver.parse_rich_dep`).
def _is_rich_dep(dep: str) -> bool:
    return dep.lstrip().startswith('(')


#: Capability-shaped tokens inside a boolean dependency : a name,
#: optionally with its own parenthesised argument as ``python3dist()``
#: and ``pkgconfig()`` have.  Used to *find* what to query, never to
#: interpret the expression — the operators and versions around them
#: are left to libsolv.
_CAPABILITY_TOKEN = re.compile(r'[A-Za-z][\w.+-]*(?:\([^()]*\))?')

#: The keywords of that grammar, which are not capabilities.
_RICH_KEYWORDS = frozenset({
    "and", "or", "if", "else", "with", "without", "unless",
})


def _report_rich_dep(cid: str, container, dep: str) -> None:
    """Report a boolean dependency without taking it apart.

    Version-stripping a boolean dependency produced a diagnostic that
    said more than it knew : ``(python3dist(gitdb) < 5~~ with
    python3dist(gitdb) >= 4.0.1)`` was reported as « No package
    provides '(python3dist(gitdb) with python3dist(gitdb)' », an
    unbalanced string nobody had asked for, and the operator was left
    to wonder whether the missing constraints were the cause.

    So the request is shown verbatim, and each capability it names is
    queried on its own.  That is the actionable part: it says which of
    them has a provider and at what version, leaving the reader to see
    which side of the expression is out of range.
    """
    from .. import colors
    print(f"  {colors.warning(_('want'))}: {dep}")

    seen = []
    for match in _CAPABILITY_TOKEN.finditer(dep):
        token = match.group(0)
        if token in _RICH_KEYWORDS or token in seen:
            continue
        seen.append(token)

    for token in seen:
        wp = container.exec(cid, ['urpm', 'whatprovides', token])
        available = (wp.stdout or '').strip()
        if available:
            first = available.splitlines()[0].strip()
            print(f"  {colors.dim(_('have'))}: {token} → {first}")
        else:
            print(f"  {colors.dim(_('have'))}: {token} → "
                  + colors.error(_("no provider in any enabled medium")))


def _extract_buildrequires(path: str) -> list[str] | None:
    """Extract BuildRequires package names from a .spec or .src.rpm file.

    Delegates the actual parsing to
    :func:`urpm.core.buildrequires.parse_buildrequires_from_spec`
    (which uses ``rpmspec -q --buildrequires``) for .spec files, and
    :func:`urpm.core.buildrequires.parse_buildrequires_from_srpm`
    (which uses ``rpm -qp --requires``) for .src.rpm files.  Both
    honour ``%if`` / ``%{?flag:…}`` / macros the way rpmbuild does at
    build time — a previous per-file regex implementation here
    silently pulled every literal ``BuildRequires:`` regardless of
    the surrounding conditional block.

    Post-processes the rpmspec output to what install callers expect:
    strip version constraints, drop rpmlib(...) meta-provides, keep
    pkgconfig(...) wrappers verbatim, deduplicate preserving order.

    Returns:
        List of package names, or None on failure (unreachable file,
        rpmspec absent, etc.).
    """
    import re
    from ...core.buildrequires import (
        parse_buildrequires_from_spec,
        parse_buildrequires_from_srpm,
    )

    src = Path(path)
    if not src.exists():
        return None

    try:
        if src.suffix == '.spec':
            raw_deps = parse_buildrequires_from_spec(src)
        elif '.src.rpm' in src.name or src.name.endswith('.src.rpm'):
            raw_deps = parse_buildrequires_from_srpm(src)
        else:
            return None
    except (RuntimeError, FileNotFoundError, subprocess.CalledProcessError):
        return None

    # Post-process: strip version constraints, drop rpmlib(...) noise,
    # keep pkgconfig(...) wrappers (rpm resolves them on its own),
    # dedupe preserving order.
    #
    # A boolean dependency goes through untouched.  Neither step below
    # is safe on one: splitting on commas would cut an ``(A or B)``
    # that happens to contain one, and removing the version
    # constraints leaves an expression that means something else — or
    # nothing, since a greedy ``\S+`` takes the closing parenthesis
    # with the version.  ``urpm install`` evaluates them with
    # libsolv's own parser, so passing them verbatim is both simpler
    # and correct.
    packages = []
    ver_re = re.compile(r'\s*(?:>=|<=|=>|=<|[><=!])\s*\S+')
    for raw in raw_deps:
        if _is_rich_dep(raw):
            packages.append(raw.strip())
            continue
        for dep in raw.split(','):
            dep = dep.strip()
            if not dep or dep.startswith('#'):
                continue
            dep = ver_re.sub('', dep).strip()
            if dep and not dep.startswith('rpmlib('):
                packages.append(dep)

    return list(dict.fromkeys(packages))


def cmd_image_list(args, db: 'PackageDatabase') -> int:
    """List available container images."""
    from ...core.container import detect_runtime, Container
    from .. import colors

    runtime_name = getattr(args, 'runtime', None)

    try:
        runtime = detect_runtime(runtime_name)
    except RuntimeError as e:
        print(colors.error(str(e)))
        return 1

    container = Container(runtime)
    images = container.images()

    if not images:
        print(_("No container images found."))
        return 0

    # Display as a table
    print(f"{'TAG':<40} {'ID':<14} {'SIZE':>10}")
    print(f"{'─' * 40} {'─' * 14} {'─' * 10}")
    for img in images:
        tag = img.get('tag', '<none>')
        img_id = img.get('id', '')[:12]
        size = img.get('size', '?')
        print(f"{tag:<40} {img_id:<14} {size:>10}")

    print(ngettext(
        "\n{count} image",
        "\n{count} images",
        len(images)).format(count=len(images)))
    return 0


def cmd_image_delete(args, db: 'PackageDatabase') -> int:
    """Delete a container image."""
    from ...core.container import detect_runtime, Container
    from .. import colors

    runtime_name = getattr(args, 'runtime', None)
    tags = args.tags
    force = getattr(args, 'force', False)

    try:
        runtime = detect_runtime(runtime_name)
    except RuntimeError as e:
        print(colors.error(str(e)))
        return 1

    container = Container(runtime)
    errors = 0

    for tag in tags:
        if not container.image_exists(tag):
            print(colors.warning(
                _("Image not found: {tag}").format(tag=tag)))
            errors += 1
            continue

        if container.rmi(tag, force=force):
            print(_("Deleted: {tag}").format(tag=tag))
        else:
            print(colors.error(
                _("Failed to delete: {tag}").format(tag=tag)))
            errors += 1

    return 1 if errors else 0


def cmd_image_update(args, db: 'PackageDatabase') -> int:
    """Update a container image in-place (sync media + upgrade packages).

    Starts a temporary container from the image, runs ``urpm media update``
    and ``urpm upgrade --auto``, then commits the result as the same tag,
    replacing the old image.
    """
    from ...core.container import detect_runtime, Container
    from .. import colors

    tag = args.tag
    runtime_name = getattr(args, 'runtime', None)

    try:
        runtime = detect_runtime(runtime_name)
    except RuntimeError as e:
        print(colors.error(str(e)))
        return 1

    container = Container(runtime)

    if not container.image_exists(tag):
        print(colors.error(
            _("Image not found: {tag}").format(tag=tag)))
        return 1

    # Remember old image ID so we can prune it after commit
    old_images = container.images(filter_name=tag)
    old_id = old_images[0]['id'] if old_images else None

    print(_("Updating image {tag}...").format(tag=tag))
    cid = None
    try:
        # Start temporary container
        cid = container.run(
            tag, ['sleep', 'infinity'],
            detach=True, rm=False, network='host',
        )
        print(_("  Container: {cid}").format(cid=cid[:12]))

        # Sync media
        print(_("  Updating media..."))
        ret = container.exec_stream(cid, ['urpm', 'media', 'update'])
        if ret != 0:
            print(colors.warning(
                _("  Warning: media update failed")))

        # Ensure urpm-ng-core has coverage: images built before the
        # media-inclusion fix (SPEC_IMAGE_URPM_NG_INCLUSION) have no
        # media providing urpm-ng-core, so ``urpm upgrade`` below
        # silently skips it.  Patch it in place: dev-local RPM wins,
        # else replicate the host repo, else warn.
        from ...core.image_urpm_ng import ensure_urpm_ng_in_container
        ensure_urpm_ng_in_container(
            container, cid,
            host_db=db,
            source=getattr(args, 'urpm_ng_source', 'auto'),
            explicit_rpm=getattr(args, 'urpm_ng_core', None),
            allow_disttag_mismatch=getattr(args, 'allow_disttag_mismatch', False),
            log=print,
        )

        # Upgrade packages
        print(_("  Upgrading packages..."))
        ret = container.exec_stream(cid, ['urpm', 'upgrade', '--auto'])
        if ret != 0:
            print(colors.warning(
                _("  Warning: package update returned {code}").format(
                    code=ret)))

        # Purge caches inside the container so they don't bloat the new
        # layer.  ``.rpm`` payloads freshly downloaded by ``urpm upgrade``
        # and synthesis/files.xml metadata add ~150 MB per update if
        # left in, and resolution runs off ``packages.db`` without
        # them.  Same two-code-path claim as in
        # ``_cleanup_chroot_for_image``, where it is spelled out.
        print(_("  Cleaning caches..."))
        container.exec(cid, ['sh', '-c',
            'find /var/lib/urpm/medias -type f -delete 2>/dev/null; '
            'rm -rf /var/cache/urpmi/* /tmp/* /var/tmp/* /var/log/* '
            '/root/.bash_history 2>/dev/null; '
            'true'])

        # Compact the SQLite databases inside the container (same rationale
        # as ``_cleanup_chroot_for_image``: an untended WAL grows to ~90 MB
        # per update cycle).  Run via ``python3`` since urpm-ng-core is
        # already installed and pulls in ``lib64python3.13-stdlib`` which
        # ships ``sqlite3``.
        print(_("  Compacting SQLite databases..."))
        container.exec(cid, ['python3', '-c', (
            'import os, sqlite3\n'
            'for db in ("packages.db", "files.db"):\n'
            '    p = "/var/lib/urpm/" + db\n'
            '    if not os.path.isfile(p): continue\n'
            '    try:\n'
            '        c = sqlite3.connect(p)\n'
            '        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")\n'
            '        c.execute("PRAGMA journal_mode=DELETE")\n'
            '        c.execute("VACUUM")\n'
            '        c.close()\n'
            '        for s in ("-wal", "-shm", "-journal"):\n'
            '            side = p + s\n'
            '            if os.path.isfile(side): os.remove(side)\n'
            '    except sqlite3.Error as e:\n'
            '        print("compact", db, "failed:", e)\n'
        )])

        # Stop the container before committing
        container.exec(cid, ['sh', '-c', 'kill 1 2>/dev/null || true'])

        # Commit as same tag (overwrites).  ``squash=True`` collapses all
        # prior copy-on-write layers so successive updates don't snowball
        # the on-disk footprint (was: 4 layers -> 1.6 GB on a 550 MB
        # rootfs; now: 1 layer, same as ``du -sh /`` inside).
        print(_("  Committing (squashed)..."), end='', flush=True)
        if not container.commit(cid, tag, squash=True,
                                tmpdir=getattr(args, 'workdir', None)):
            print()
            print(colors.error(_("Failed to commit image")))
            return 1
        print(_(" done"))

        # Remove old image layer if ID changed
        new_images = container.images(filter_name=tag)
        new_id = new_images[0]['id'] if new_images else None
        if old_id and new_id and old_id != new_id:
            container.rmi(old_id, force=True)

        # Show result
        size = new_images[0]['size'] if new_images else '?'
        print(colors.success(
            _("\nImage {tag} updated ({size})").format(
                tag=tag, size=size)))
        return 0

    except Exception as e:
        print(colors.error(
            _("Error: {error}").format(error=e)))
        return 1

    finally:
        if cid:
            container.rm(cid)
