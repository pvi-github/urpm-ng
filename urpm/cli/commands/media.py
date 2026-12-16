"""Media management commands."""

import logging
from pathlib import Path
from typing import TYPE_CHECKING

logger = logging.getLogger(__name__)

from ...i18n import _, ngettext, confirm_yes
if TYPE_CHECKING:
    from ...core.database import PackageDatabase

from ..helpers.media import (
    KNOWN_VERSIONS,
    KNOWN_ARCHES,
    KNOWN_CLASSES,
    KNOWN_TYPES,
    MediaNameCollision,
    disambiguate_media_name,
    generate_media_name as _generate_media_name,
    generate_short_name as _generate_short_name,
    generate_server_name as _generate_server_name,
    parse_mageia_media_url,
    parse_custom_media_url,
    fetch_media_pubkey as _fetch_media_pubkey,
    get_gpg_key_info as _get_gpg_key_info,
    is_key_in_rpm_keyring as _is_key_in_rpm_keyring,
    import_gpg_key as _import_gpg_key,
)
from ..helpers.package import resolve_target_arch, system_arch


def _parse_release_arg(release_arg: str) -> tuple:
    """Split a ``--release`` argument into (identity, explicit_numeric).

    Three syntaxes:

    * ``'10'`` (or any digit sequence) — a numeric stable release.
      Identity and numeric are the same value.
    * ``'cauldron'`` — the moving development tree.  Identity is
      ``'cauldron'``; the numeric is left ``None`` so the caller
      triggers a ``media.cfg`` probe (or falls back).
    * ``'cauldron:11'`` — cauldron with an explicit numeric target.
      Identity is ``'cauldron'``; the numeric is what the user
      declared, no probe needed.  Useful offline and as an override
      when the ``media.cfg`` on the mirror lies (typical during a
      flip window where infra hasn't caught up).

    Returns:
        A tuple ``(identity, numeric_or_None)``.
    """
    if not release_arg:
        return (None, None)
    if ':' in release_arg:
        identity, numeric = release_arg.split(':', 1)
        return (identity.strip().lower() or None,
                numeric.strip() or None)
    return (release_arg.strip().lower(), None)


def _probe_cauldron_numeric(base_url: str, timeout: int = 5) -> str:
    """Fetch cauldron's top-level ``media.cfg`` and return the
    ``[media_info].version=`` value.

    Best-effort: any failure (network, HTTP error, missing key,
    malformed content) returns ``""`` so the caller can degrade
    gracefully rather than blocking a bootstrap that would otherwise
    run fine offline once the numeric has been cached elsewhere.

    Args:
        base_url: URL of the cauldron ``<arch>/media/`` root that
            hosts ``media_info/media.cfg``.  Usually derived from the
            first mirror picked at init time.
        timeout: Per-connection timeout (seconds).

    Returns:
        The numeric string (``"11"``) on success, ``""`` on any
        failure — never raises.
    """
    try:
        from ...core.media_cfg import fetch_media_cfg, parse_media_cfg
        raw = fetch_media_cfg(base_url, timeout=timeout)
        info, _medias = parse_media_cfg(raw, base_url)
        if info and info.version and info.version.isdigit():
            return info.version
    except Exception:
        # Offline, DNS lookup, HTTP 5xx, malformed cfg — all fine to
        # swallow: the numeric is optional metadata, we fall back to
        # explicit ``cauldron:N`` or ``/etc/mageia-release`` at read
        # time.  The caller warns; we don't want to spam here.
        pass
    return ""


def _release_of_this_database(db) -> str:
    """Which release the media of this database belong to.

    Asked when a custom media's URL carries no release of its own, so
    the row has to be tagged with something.  It used to be tagged with
    this machine's release *number*, and that is wrong twice over.

    Wrong on a cauldron, where the release is called ``cauldron`` and
    the number is what it will be called later: a local media tagged
    ``11`` among ``cauldron`` media made
    :func:`~urpm.core.config.get_accepted_versions` refuse to resolve
    anything, « both 11 and cauldron media are enabled ».  A chain
    build inside a cauldron image hit exactly that, on the media it
    creates for its own output.

    Wrong on a foreign root, where this machine's release says nothing
    about the tree being configured.

    So the media already configured answer first: they are what the
    resolution will compare this row against, and a release they agree
    on is the bucket this one belongs in.  They are also the only
    answer available in a chroot that has no release file yet, which is
    every chroot until ``mageia-release-common`` lands in it.  Falling
    back to the identity of the root, then of this machine, for a
    database that has no media at all.
    """
    from ...core.config import get_system_identity

    versions = {m.get('mageia_version') for m in db.list_media()
                if m.get('enabled') and m.get('mageia_version')
                and m.get('mageia_version') != 'unknown'}
    if len(versions) == 1:
        return versions.pop()
    return get_system_identity(root=db.urpm_root) or get_system_identity() or ''


def _relocation_lines(relocation) -> list:
    """Say that a medium had to be pointed somewhere else to work.

    Empty for the ordinary sync, which is every sync but the one
    following a release's move: the lines exist to explain a host that
    suddenly changed, not to narrate a mechanism.

    The wording is here rather than in :mod:`urpm.core.archive` because
    this is where the translations are.  Three cases, and the
    differences matter to whoever reads it: mirrors purging a release
    one by one is ordinary and leaves the medium working, an archived
    release is a permanent state of the distribution, and a renewed
    mirror list only says our own copy had aged.
    """
    if relocation is None:
        return []
    from ...core.archive import (RELOCATION_ARCHIVED, RELOCATION_PRUNED)
    from .. import colors
    host = _shorten_host(relocation.host)
    if relocation.kind == RELOCATION_PRUNED:
        # The ordinary case, and the one that needs no alarm: part of
        # the mirror pool purged this release, the rest still serves it.
        # Naming the hosts matters, it is the only place an operator
        # learns which of their servers was set aside and why.
        return ["    " + colors.dim(_(
            "Mageia {release} is gone from {dropped}, this medium now "
            "reads from {host}"
        ).format(release=relocation.release, host=host,
                 dropped=_host_list(relocation.dropped)))]
    if relocation.kind == RELOCATION_ARCHIVED:
        return ["    " + colors.warning(_(
            "Mageia {release} is archived, this medium now reads from {host}"
        ).format(release=relocation.release, host=host))]
    return ["    " + colors.dim(_(
        "The mirror list for Mageia {release} was renewed, this medium now "
        "reads from {host}"
    ).format(release=relocation.release, host=host))]


def _host_list(hosts: list, most: int = 3) -> str:
    """Name a few hosts, and count the rest.

    A survey can set aside more servers than a line can carry: the pool
    of a release being archived purges by the dozen.  Naming three and
    counting the others keeps the line readable and still tells the
    operator where to look, ``urpm server`` carrying the full verdict.
    """
    shown = [_shorten_host(h) for h in hosts[:most]]
    left = len(hosts) - len(shown)
    if left > 0:
        shown.append(ngettext("{n} other", "{n} others", left).format(n=left))
    return ", ".join(shown)


def _shorten_host(host: str) -> str:
    """Trim ``www.``, ``ftp.`` and other noise for compact display.

    A full FQDN like ``mageia.mirror.garr.it`` compresses to
    ``garr.it`` — enough to identify the mirror when the same media
    update line is compared across syncs, without swallowing half
    the terminal.  Falls back to the input unchanged when the host
    is a bare hostname or an IP.
    """
    if not host:
        return ""
    h = host.lower()
    # Numeric IPs stay verbatim — no meaningful "org" to keep.
    if all(seg.isdigit() for seg in h.split(".")):
        return h
    for prefix in ("www.", "ftp.", "ftp-", "us.", "mirror.", "mirrors."):
        if h.startswith(prefix):
            h = h[len(prefix):]
    # For long FQDNs, keep the last two labels — that's usually the
    # organisation ("garr.it", "kernel.org", "cicku.me").
    parts = h.split(".")
    if len(parts) > 2:
        h = ".".join(parts[-2:])
    return h


def _seed_stub_os_release(urpm_root: str, identity: str) -> None:
    """Write a stub ``<urpm_root>/etc/os-release`` carrying ``VERSION_ID``.

    Cross-version chroots and mkimage bootstraps need
    :func:`urpm.core.config.get_system_version` to report the chroot's
    own identity from the very first resolver call, well before
    ``mageia-release-common`` gets installed there.  The stub is
    minimalist (just ``ID`` + ``VERSION_ID``) so it isn't confused
    with a fully-populated os-release, and the real package's
    ``%post`` will overwrite it later without any special handling.

    Best-effort : silent if the write fails (unusual mounts, quota),
    since the media pipeline surfaces the mismatch downstream.
    """
    try:
        etc = Path(urpm_root) / "etc"
        etc.mkdir(parents=True, exist_ok=True)
        (etc / "os-release").write_text(
            f'ID=mageia\nVERSION_ID="{identity}"\n',
            encoding="utf-8",
        )
    except OSError:
        pass


def cmd_media_list(args, db: 'PackageDatabase') -> int:
    """Handle media list command."""
    from .. import colors

    show_all = getattr(args, 'all', False)
    media_list = db.list_media()

    if not media_list:
        print(_("No media configured"))
        return 0

    # Filter to enabled only unless --all
    disabled_count = sum(1 for m in media_list if not m['enabled'])
    if not show_all:
        media_list = [m for m in media_list if m['enabled']]
        if not media_list:
            print(_("No enabled media (use --all to see disabled)"))
            return 0

    # Find max lengths for alignment (on raw text, before coloring)
    max_name = max(len(m['name']) for m in media_list)
    max_path = max(len(m.get('relative_path') or '') for m in media_list)

    for m in media_list:
        # Get servers for this media
        servers = db.get_servers_for_media(m['id'], enabled_only=False)

        # Status: [x] enabled, [D] disabled — ``[D]`` is far more readable
        # than the previous ``[ ]`` placeholder when scanning the column
        # (Bug 3).  The label still uses dim styling to keep the disabled
        # rows visually de-emphasised.
        status = colors.success(_("[x]")) if m['enabled'] else colors.dim(_("[D]"))

        # Update flag: U or space
        update_flag = colors.info(_("U")) if m['update_media'] else " "

        # Name - pad first, then apply color
        name_raw = m['name']
        name_padded = f"{name_raw:{max_name}}"
        name = colors.dim(name_padded) if not m['enabled'] else name_padded

        # Relative path - pad first, then apply color if needed
        rel_path_raw = m.get('relative_path') or ''
        rel_path_padded = f"{rel_path_raw:{max_path}}"
        rel_path = colors.dim(rel_path_padded) if not m['enabled'] else rel_path_padded

        # Server hosts (green if enabled, dim if disabled)
        if servers:
            server_strs = []
            for s in servers:
                if s['protocol'] == 'file':
                    # Local filesystem - show [local] or path
                    display = f"[local:{s['base_path'][:20]}]" if s['base_path'] else "[local]"
                else:
                    display = s['host']
                if s['enabled']:
                    server_strs.append(colors.success(display))
                else:
                    server_strs.append(colors.dim(display))
            servers_display = " ".join(server_strs)
        else:
            servers_display = colors.warning(_("(no server)"))

        print(f"  {status} {update_flag} {name}  {rel_path}  {servers_display}")

    # Hint when there are disabled media we did not show
    if not show_all and disabled_count:
        print(colors.dim(_("({n} disabled media hidden — use --all to see them)").format(n=disabled_count)))

    return 0


def cmd_init(args, db: 'PackageDatabase') -> int:
    """Initialize urpm setup with standard Mageia media from mirrorlist.

    Creates database and adds all standard media (core, nonfree, tainted × release, updates)
    using mirrors from the provided mirrorlist URL.
    """
    from .. import colors
    from .server import autoconfig_servers
    import re

    mirrorlist_url = args.mirrorlist
    distrib_url = getattr(args, 'distrib', None)
    release_arg = getattr(args, 'release', None)
    # Parse `--release cauldron:11` into identity + explicit numeric.
    identity, explicit_numeric = _parse_release_arg(release_arg)
    arch = resolve_target_arch(args)

    # A distribution tree named outright answers what the mirror API
    # usually answers, so no list is fetched — and the release can be
    # read off the URL, since ``.../distrib/9/x86_64`` says 9 as plainly
    # as ``--release 9`` does.  An explicit ``--release`` still wins: a
    # mirror may serve a release under another name, which is what a
    # freeze does when it serves 11 under ``cauldron``.
    if distrib_url and not identity:
        from urllib.parse import urlparse
        from ...core.media_pipeline import split_release_arch_tail
        # Only the identity is wanted here; the server root is derived
        # again, from the same function, when the server row is built.
        url_identity = split_release_arch_tail(
            urlparse(distrib_url).path, arch)[1]
        if url_identity:
            identity = url_identity
            print(_("Release read from the URL: {identity}").format(
                identity=identity))

    # If no mirrorlist but --release provided, auto-construct URL.
    # Only the identity segment matters for the mirrorlist URL —
    # `cauldron:11` still hits `mageia.cauldron.<arch>.list`.
    #
    # Both branches are skipped when a tree was named: there is no list
    # to build, and the identity has been settled above or will fall
    # back to the host's, exactly as for a custom mirrorlist.
    if not mirrorlist_url and not distrib_url:
        if identity:
            mirrorlist_url = f"https://mirrors.mageia.org/api/mageia.{identity}.{arch}.list"
            print(_("Using mirrorlist: {url}").format(url=mirrorlist_url))
        else:
            print(colors.error(_("Either --mirrorlist or --release is required")))
            print(colors.dim(_("Examples:")))
            print(colors.dim(_("  urpm init --release 10")))
            print(colors.dim(_("  urpm init --release cauldron")))
            print(colors.dim(_("  urpm init --release cauldron:11  (explicit numeric)")))
            print(colors.dim(_("  urpm init --mirrorlist 'https://mirrors.mageia.org/api/mageia.10.x86_64.list'")))
            return 1
    elif mirrorlist_url and (not identity or not arch):
        # Try to extract identity and arch from mirrorlist URL if not provided.
        # URL format: https://mirrors.mageia.org/api/mageia.10.x86_64.list
        match = re.search(r'mageia\.([^.]+)\.([^.]+)\.list', mirrorlist_url)
        if match:
            if not identity:
                identity = match.group(1).lower()
            if not arch:
                arch = match.group(2)

    # Fallback to the system's own identity when nothing was asked for.
    #
    # Not ``VERSION_ID`` alone: a cauldron announces the version it is
    # *becoming*, so reading it built media under ``11/x86_64/…`` while
    # every mirror still served ``cauldron/x86_64/…``.  The path existed
    # nowhere, no server could be attached, and the media were listed
    # with none.  ``get_system_identity`` asks /etc/version for the
    # branch first and only falls back to the number.
    if not identity:
        from ...core.config import get_system_identity
        identity = (get_system_identity() or '').lower()

    if not identity:
        print(colors.error(_("Cannot determine Mageia version")))
        print(colors.dim(_("Use --release to specify (e.g., --release 10 or --release cauldron)")))
        return 1

    # Cross-version chroots (mga9 init on a mga10 host, cauldron init
    # on a stable host…) need ``get_system_version`` to return the
    # chroot's own identity from the very first resolver call — even
    # though ``mageia-release-common`` hasn't been installed yet.
    # Seed a stub ``<chroot>/etc/os-release`` carrying VERSION_ID so
    # the DB owner's identity is knowable pre-bootstrap ; the real
    # ``mageia-release-common`` scriptlet will overwrite it later
    # without complaining.  Skipped for host DBs.
    urpm_root = getattr(args, 'urpm_root', None)
    if urpm_root:
        _seed_stub_os_release(urpm_root, identity)

    # Retained for callers below that still read ``version`` — the
    # variable used to double as both identity and numeric before
    # the split.  Keeping the alias avoids a broader rename here.
    version = identity

    # Determine the target's effective numeric — the value used to
    # render ``.mgaN`` release tags, seed ``/etc/mageia-release`` in
    # generated images, and expose ``%mgaversion`` inside build
    # containers.  Three sources, in priority order:
    #
    #   1. Explicit user syntax ``--release cauldron:N``.  Wins over
    #      everything so the packager can work offline and override
    #      infra during a flip window.
    #   2. Identity itself when numeric (``--release 10`` implies
    #      numeric = 10).
    #   3. Best-effort probe of the top-level ``media.cfg`` on the
    #      first mirror we pick.  Only fires for bare ``cauldron``;
    #      deferred to after mirror discovery so we have a URL to
    #      probe.  Any failure is swallowed so offline inits still
    #      succeed.
    #
    # ``system-numeric`` may stay unset if none of the three yields
    # a value.  Consumers (rpmbuild, mkimage seed) then fall back to
    # ``/etc/mageia-release`` inside the chroot / container.
    numeric: str = ''
    if explicit_numeric and explicit_numeric.isdigit():
        numeric = explicit_numeric
        print(_("Target numeric version: {n} (explicit)").format(n=numeric))
    elif identity.isdigit():
        numeric = identity
    if numeric:
        db.set_config('system-numeric', numeric)

    urpm_root = getattr(args, 'urpm_root', None)
    if urpm_root:
        print(_("Initializing urpm in {path}").format(path=f"{urpm_root}/var/lib/urpm/"))
        import subprocess
        import os
        import stat

        # Prepare chroot filesystem structure
        print(_("Preparing chroot filesystem..."))
        root_path = Path(urpm_root)

        # Create only the directories that no package will provide:
        #  - /dev, /proc, /sys : mount targets (external to any RPM)
        #  - /etc              : for pre-install writes (resolv.conf, mtab)
        #  - /tmp, /var/tmp    : rpm scratch space at extract time
        #  - /var/lib/rpm      : target of the ``rpm --initdb`` call below
        # Everything else (/usr/{bin,sbin,lib,lib64} + UsrMove symlinks,
        # /run, /etc subtree) is created by the ``filesystem`` package's
        # %pretrans Lua when it installs — nothing to anticipate here.
        #
        # ``tmp`` was left out of this list while the chmod two lines
        # below still assumed it: ``init`` on a root nobody had prepared
        # died on ``[Errno 2] .../tmp``.  mkimage hid it by creating the
        # directory itself before calling, so only a hand-run init ever
        # saw it.
        essential_dirs = [
            'dev', 'dev/pts', 'dev/shm',
            'proc', 'sys',
            'etc', 'tmp', 'var/tmp', 'var/lib/rpm',
        ]
        for d in essential_dirs:
            (root_path / d).mkdir(parents=True, exist_ok=True)

        # Set proper permissions for /tmp and /var/tmp
        (root_path / 'tmp').chmod(0o1777)
        (root_path / 'var/tmp').chmod(0o1777)

        # Skip mount operations if no_mount flag is set (used by mkimage)
        # Container runtimes handle /dev and /proc mounting internally
        no_mount = getattr(args, 'no_mount', False)

        # Check if filesystem supports device nodes (nodev mount option)
        def is_nodev_filesystem(path: Path) -> bool:
            """Check if path is on a filesystem mounted with nodev."""
            try:
                with open('/proc/mounts', 'r') as f:
                    # Find the mount point for this path
                    best_match = None
                    best_len = 0
                    for line in f:
                        parts = line.split()
                        if len(parts) >= 4:
                            mount_point = parts[1]
                            options = parts[3]
                            # Check if this mount point is a prefix of our path
                            try:
                                if str(path.resolve()).startswith(mount_point):
                                    if len(mount_point) > best_len:
                                        best_len = len(mount_point)
                                        best_match = options
                            except (OSError, ValueError):
                                pass
                    if best_match and 'nodev' in best_match.split(','):
                        return True
            except (OSError, IOError):
                pass
            return False

        # Bind mount /dev from host (works on any filesystem including nodev)
        chroot_dev = root_path / 'dev'
        dev_mounted = False

        # Check if already mounted
        def is_dev_mounted(chroot_dev: Path) -> bool:
            try:
                with open('/proc/mounts', 'r') as f:
                    chroot_dev_str = str(chroot_dev.resolve())
                    for line in f:
                        parts = line.split()
                        if len(parts) >= 2 and parts[1] == chroot_dev_str:
                            return True
            except (OSError, IOError):
                pass
            return False

        if no_mount:
            print(_("  Skipping mount operations (image chroot)"))
        elif not is_dev_mounted(chroot_dev):
            if is_nodev_filesystem(root_path):
                print(_("  Filesystem has nodev - bind mounting /dev from host..."))
            else:
                print(_("  Bind mounting /dev from host..."))

            result = subprocess.run(
                ['mount', '--bind', '/dev', str(chroot_dev)],
                capture_output=True, text=True
            )
            if result.returncode == 0:
                dev_mounted = True
                print(colors.dim(_("  (unmount with: umount {path})").format(path=chroot_dev)))
            else:
                print(colors.warning(_("  Failed to mount /dev: {error}").format(error=result.stderr.strip())))
                # Fall back to creating device nodes if mount failed
                print(_("  Falling back to creating device nodes..."))
                old_umask = os.umask(0)
                try:
                    dev_nodes = [
                        ('null', stat.S_IFCHR | 0o666, 1, 3),
                        ('zero', stat.S_IFCHR | 0o666, 1, 5),
                        ('random', stat.S_IFCHR | 0o666, 1, 8),
                        ('urandom', stat.S_IFCHR | 0o666, 1, 9),
                        ('console', stat.S_IFCHR | 0o600, 5, 1),
                        ('tty', stat.S_IFCHR | 0o666, 5, 0),
                    ]
                    for name, mode, major, minor in dev_nodes:
                        dev_path = root_path / 'dev' / name
                        if not dev_path.exists():
                            try:
                                os.mknod(str(dev_path), mode, os.makedev(major, minor))
                            except (PermissionError, OSError):
                                pass
                finally:
                    os.umask(old_umask)
        else:
            print(_("  /dev already mounted"))
            dev_mounted = True

        # Create /dev/fd symlink (only if not using bind mount and not container mode)
        if not no_mount:
            fd_link = root_path / 'dev/fd'
            if not dev_mounted and not fd_link.exists():
                try:
                    fd_link.symlink_to('/proc/self/fd')
                except OSError:
                    pass

            # Create /dev/stdin, stdout, stderr symlinks (only if not using bind mount)
            if not dev_mounted:
                for i, name in enumerate(['stdin', 'stdout', 'stderr']):
                    link_path = root_path / 'dev' / name
                    if not link_path.exists():
                        try:
                            link_path.symlink_to(f'/proc/self/fd/{i}')
                        except OSError:
                            pass

            # Mount /proc (needed by many scriptlets)
            chroot_proc = root_path / 'proc'
            def is_proc_mounted(chroot_proc: Path) -> bool:
                try:
                    with open('/proc/mounts', 'r') as f:
                        chroot_proc_str = str(chroot_proc.resolve())
                        for line in f:
                            parts = line.split()
                            if len(parts) >= 2 and parts[1] == chroot_proc_str:
                                return True
                except (OSError, IOError):
                    pass
                return False

            if not is_proc_mounted(chroot_proc):
                print(_("  Mounting /proc..."))
                result = subprocess.run(
                    ['mount', '-t', 'proc', 'proc', str(chroot_proc)],
                    capture_output=True, text=True
                )
                if result.returncode == 0:
                    print(colors.dim(_("  (unmount with: umount {path})").format(path=chroot_proc)))
                else:
                    print(colors.warning(_("  Failed to mount /proc: {error}").format(error=result.stderr.strip())))
            else:
                print(_("  /proc already mounted"))

            # Create /etc/mtab symlink to /proc/mounts
            mtab_link = root_path / 'etc/mtab'
            if not mtab_link.exists():
                try:
                    mtab_link.symlink_to('/proc/mounts')
                except OSError:
                    pass

        # Copy /etc/resolv.conf for DNS resolution
        resolv_src = Path('/etc/resolv.conf')
        resolv_dst = root_path / 'etc/resolv.conf'
        if resolv_src.exists() and not resolv_dst.exists():
            try:
                import shutil
                shutil.copy2(str(resolv_src), str(resolv_dst))
            except (OSError, IOError):
                pass

        # /etc/passwd and /etc/group are shipped by the ``setup`` RPM
        # (via %files, with the correct Mageia UIDs/GIDs baked in).  The
        # first installs (filesystem + makedev in --noscripts) ship only
        # root-owned files, so RPM extraction resolves UIDs to 0 by
        # default and does not need a pre-seeded passwd file.

        # Initialize empty rpmdb in the chroot
        rpmdb_dir = root_path / "var/lib/rpm"
        print(_("Initializing rpmdb..."))
        # Hermetic env so the operator's ``~/.rpmmacros`` / XDG dirs
        # don't reach the bootstrap ``rpm`` (see
        # :mod:`urpm.core.userns_env` for the rationale).
        from ...core.userns_env import bootstrap_env
        boot_env = bootstrap_env(urpm_root)
        result = subprocess.run(
            ['rpm', '--root', urpm_root, '--initdb'],
            capture_output=True, text=True, env=boot_env,
        )
        if result.returncode != 0:
            print(colors.error(_("Failed to initialize rpmdb: {error}").format(error=result.stderr)))
            return 1

        # Import Mageia GPG key into the chroot
        print(_("Importing Mageia GPG key..."))
        # Try to copy host's Mageia key to chroot
        key_paths = [
            '/etc/pki/rpm-gpg/RPM-GPG-KEY-Mageia',
            '/usr/share/distribution-gpg-keys/mageia/RPM-GPG-KEY-Mageia'
        ]
        key_imported = False
        for key_path in key_paths:
            if Path(key_path).exists():
                result = subprocess.run(
                    ['rpm', '--root', urpm_root, '--import', key_path],
                    capture_output=True, text=True, env=boot_env,
                )
                if result.returncode == 0:
                    print(_("  Imported key from {path}").format(path=key_path))
                    key_imported = True
                    break
        if not key_imported:
            print(colors.warning(_("  Could not import GPG key (use --nosignature if needed)")))
    else:
        print(_("Initializing urpm for Mageia {version} ({arch})").format(version=version, arch=arch))

    # Check if media already exist
    existing_media = db.list_media()
    if existing_media:
        print(colors.warning(_("Warning: {count} media already configured").format(count=len(existing_media))))
        auto = getattr(args, 'auto', False)
        if not auto:
            try:
                response = input(_("Continue and add more? [y/N] "))
                if not confirm_yes(response):
                    print(_("Aborted"))
                    return 1
            except (KeyboardInterrupt, EOFError):
                print(_("\nAborted"))
                return 1

    # Discover and add best mirrors via autoconfig_servers
    servers_added = autoconfig_servers(
        db, version, arch,
        count=3,
        custom_mirrorlist=getattr(args, 'mirrorlist', None) or None,
        distrib_url=distrib_url,
    )

    if not servers_added:
        print(colors.error(_("No servers could be added")))
        return 1

    # Best-effort cauldron numeric probe — only fires when the user
    # said ``--release cauldron`` without ``:N`` and neither the
    # identity itself nor the explicit override yielded a numeric.
    # We hit the ``media_info/media.cfg`` sitting at the first
    # mirror's cauldron root; it reliably carries the ``version=N``
    # Mageia infra advertises for the next release.
    if not numeric and identity == 'cauldron':
        # ``build_server_url`` isn't imported at this scope yet —
        # pulled in locally so the probe stays self-contained.
        from ...core.config import build_server_url as _build_srv_url
        base_url = _build_srv_url(servers_added[0]).rstrip('/') + \
                   f"/{identity}/{arch}/media"
        probed = _probe_cauldron_numeric(base_url)
        if probed:
            numeric = probed
            db.set_config('system-numeric', numeric)
            print(_("Target numeric version: {n} (probed from {url})").format(
                n=numeric, url=base_url))
        else:
            print(colors.warning(_(
                "Could not probe cauldron numeric — build/mkimage will "
                "fall back to /etc/mageia-release at read time.  Re-run "
                "with '--release cauldron:N' when online to set it "
                "explicitly.")))

    # Discover and add media from each mirror's real catalogue.
    #
    # ``upsert_media_tree`` fetches ``<server>/<version>/<arch>/media_info/media.cfg``,
    # parses the manifest, and — for each media it advertises — creates a
    # DB row (if new) and links the server. Reconcile mode adopts any
    # pre-existing placeholder rows (legacy imports) instead of skipping
    # them, so ``urpm init`` on an already-populated DB self-heals.
    #
    # Iterating over every discovered server ensures each server ends
    # up linked to exactly the media it hosts (subsequent servers hit
    # the ``relinked``/``noop`` branches for media the first server
    # already inserted).
    print(_("\nDiscovering media for Mageia {version} ({arch})...").format(version=version, arch=arch))
    from ...core.media_pipeline import upsert_media_tree, MediaTreeError
    from ...core.config import build_server_url

    media_by_id: dict[int, dict] = {}
    tally = {"created": 0, "relinked": 0, "noop": 0, "skipped": 0}

    for server in servers_added:
        srv_url = build_server_url(server)
        # The real Mageia catalogue lives at ``<srv>/<url_segment>/<arch>/media/``
        # (with the trailing ``/media/`` — the manifest ``media.cfg`` sits
        # in ``media/media_info/media.cfg``).  Dropping that segment probes
        # the wrong path and every mirror 404s.  The URL segment is the
        # mirror-specific ``url_version`` when known (e.g. ``cauldron``
        # for a mirror asked for release ``11`` during freeze); we fall
        # back to the release identity for pre-v32 rows and custom
        # servers with no detected Mageia layout.
        url_segment = server.get('url_version') or version
        catalogue_url = f"{srv_url.rstrip('/')}/{url_segment}/{arch}/media/"
        try:
            result = upsert_media_tree(db, catalogue_url, mode='reconcile')
        except MediaTreeError as exc:
            print(colors.warning(_("  {name}: {error}").format(name=server['name'], error=exc)))
            continue
        for outcome in result.outcomes:
            tally[outcome.action] = tally.get(outcome.action, 0) + 1
            if outcome.media_id is not None and outcome.media_id not in media_by_id:
                media_by_id[outcome.media_id] = {
                    'id': outcome.media_id,
                    'name': outcome.media_name,
                    'short_name': outcome.short_name,
                }

    media_added = list(media_by_id.values())

    if not media_added:
        print(colors.error(_("No media could be added")))
        return 1

    for m in media_added:
        print(_("  {name} (id={id})").format(name=m['name'], id=m['id']))

    print(colors.success(_(
        "\nInitialized with {servers} server(s) and {media} media"
    ).format(servers=len(servers_added), media=len(media_added))))

    # Fill the server↔media mesh for the official topology.  Discovery
    # only linked (server, media) pairs whose catalogue-lookup succeeded
    # at that specific server, which leaves holes whenever a mirror's
    # catalogue timed out or dropped a sub-tree.  Downloads then get
    # stranded on the narrow subset of servers that *did* advertise the
    # affected media — a single hard 404 from that subset kills the
    # transaction even though other mirrors would have served the file
    # fine.  Filling the mesh restores the assumption that any official
    # mirror carries the full Mageia tree at the same relative path.
    mesh_added = db.link_official_mesh()
    if mesh_added:
        print(colors.dim(_(
            "  Mesh-linked {n} extra server↔media pairs.").format(
            n=mesh_added)))

    # Two paths depending on the media's ``enabled`` bit:
    #  - ENABLED media get a full sync (metadata download).  Success or
    #    failure of the sync itself is the availability signal.
    #  - DISABLED media get a HEAD probe against every linked server.
    #    No download — just a lightweight liveness check that builds
    #    (or confirms) the ``server_media`` link table for the media
    #    the user has NOT yet asked to sync.
    #
    # HEADs are parallelised per-server, sequential within each server:
    # one worker per mirror, walking that mirror's linked media in
    # order.  This keeps the load-per-mirror low (no burst that could
    # trigger rate-limit / IPS counter-measures) while still exploiting
    # the fact that different mirrors are independent hosts.
    if not getattr(args, 'no_sync', False):
        enabled_rows = []
        disabled_rows = []
        for m in media_added:
            row = db.get_media(m['name'])
            if row is None:
                continue
            (enabled_rows if row.get('enabled', 1) else disabled_rows).append(row)

        # ── Enabled: full sync ──────────────────────────────────────
        if enabled_rows:
            from ...core.sync import sync_media
            print(_("\nSyncing metadata for {n} enabled media...").format(
                n=len(enabled_rows)))
            for row in enabled_rows:
                short_name = row.get('short_name') or row['name']
                print(_("  Syncing {name}...").format(name=short_name),
                      end=' ', flush=True)
                try:
                    result = sync_media(db, row['name'], urpm_root=urpm_root)
                    if result.success:
                        print(ngettext(
                            "{count} package", "{count} packages",
                            result.packages_count
                        ).format(count=result.packages_count))
                    else:
                        print(colors.warning(_("failed: {error}").format(
                            error=result.error or 'unknown')))
                except Exception as e:
                    print(colors.warning(_("failed: {error}").format(error=e)))

        # ── Disabled: per-server HEAD probe ─────────────────────────
        orphans = []               # media with no linked server at all
        partial_failures = []      # (media_name, [failed_server_names])
        if disabled_rows:
            from concurrent.futures import ThreadPoolExecutor, as_completed
            from urllib.request import Request, urlopen

            from ...core.config import build_server_url

            # Group probes by server so each mirror sees sequential HEADs
            # coming from us, never a burst.  ``per_server[server_id]``
            # holds ``(server_row, [media_row, ...])``.
            per_server: dict[int, tuple[dict, list[dict]]] = {}
            for row in disabled_rows:
                servers = db.get_servers_for_media(row['id'], enabled_only=True)
                if not servers:
                    orphans.append(row['name'])
                    continue
                for srv in servers:
                    slot = per_server.setdefault(srv['id'], (srv, []))
                    slot[1].append(row)

            def _probe_one_server(srv: dict, rows: list[dict]) -> list[tuple[dict, bool]]:
                base_url = build_server_url(srv)
                out = []
                for row in rows:
                    url = f"{base_url}/{row['relative_path']}/media_info/MD5SUM"
                    try:
                        urlopen(Request(url, method='HEAD'), timeout=3)
                        out.append((row, True))
                    except Exception:
                        out.append((row, False))
                return out

            print(_(
                "\nProbing mirror availability for {n} disabled media "
                "({s} mirrors, HEAD only, no download)..."
            ).format(n=len(disabled_rows), s=len(per_server)))

            # media_id -> { server_id -> bool } — the coverage matrix
            matrix: dict[int, dict[int, bool]] = {}
            with ThreadPoolExecutor(max_workers=max(1, len(per_server))) as ex:
                futures = {
                    ex.submit(_probe_one_server, srv, rows): srv
                    for srv, rows in per_server.values()
                }
                for fut in as_completed(futures):
                    srv = futures[fut]
                    for row, ok in fut.result():
                        matrix.setdefault(row['id'], {})[srv['id']] = ok

            # Aggregate: covered / orphan / partial (mixed 200 + 404).
            covered = 0
            for row in disabled_rows:
                statuses = matrix.get(row['id'], {})
                if not statuses:
                    continue  # was already appended to orphans above
                oks = [sid for sid, ok in statuses.items() if ok]
                fails = [sid for sid, ok in statuses.items() if not ok]
                if not oks:
                    orphans.append(row['name'])
                else:
                    covered += 1
                    if fails:
                        fail_names = [
                            per_server[sid][0]['name'] for sid in fails
                        ]
                        partial_failures.append((row['name'], fail_names))

            print("  " + colors.success(_(
                "{n}/{total} disabled media covered by at least one mirror"
            ).format(n=covered, total=len(disabled_rows))))
            # Partial coverage: some mirrors 404'd. Kept as links; a
            # future urpmd job (see doc/TODO_LATER.md, "stale server_media
            # link cleanup") will accumulate repeated 404s across probes
            # and prune the link when the threshold is crossed, then
            # notify the user.
            for name, fail_names in partial_failures:
                print(colors.dim("  " + _(
                    "{name}: 404 on {srv} (kept for retry)"
                ).format(name=name, srv=", ".join(fail_names))))

        # ── Orphan report: invariant (a) violation ──────────────────
        if orphans:
            print("\n  " + colors.warning(ngettext(
                "{n} orphan media (no mirror hosts them):",
                "{n} orphan media (no mirror hosts them):",
                len(orphans),
            ).format(n=len(orphans))))
            for name in orphans:
                print("    " + colors.warning(name))

    print(colors.success(_("\nDone! You can now install packages.")))
    if urpm_root:
        print(colors.dim(_("Example: urpm --urpm-root {root} --root {root} install basesystem-minimal").format(root=urpm_root)))

    return 0


def cmd_media_add(args, db: 'PackageDatabase') -> int:
    """Handle media add command.

    Supports two modes:
    1. Official Mageia media: urpm media add <url>
       Auto-parses URL to extract version, arch, class, type
    2. Custom media: urpm media add --custom <url>
       ``--name`` and ``--shortname`` are optional overrides; left out,
       both are derived from the URL.  The URL is the only positional
       this command takes.

    Uses v8 schema with server/media/server_media tables.
    Falls back to legacy mode if URL parsing fails.
    """
    from .. import colors
    from ...auth.privileges import require_privileges

    url = args.url
    is_custom = bool(getattr(args, 'custom', False))
    explicit_name = getattr(args, 'name', None)
    explicit_shortname = getattr(args, 'shortname', None)

    # Parse URL based on mode
    if is_custom:
        # Custom mode : name and short_name auto-generated from the
        # URL (see urpm.cli.helpers.short_names for the ruleset), with
        # optional --name / --shortname overrides.
        import platform
        from ...core.config import get_system_identity
        from ..helpers.short_names import generate_media_names

        parsed = parse_custom_media_url(url)
        if not parsed:
            print(colors.error(_("Error: could not parse URL: {url}").format(url=url)))
            return 1

        machine = platform.machine()
        primary_arch = machine if machine in KNOWN_ARCHES else 'x86_64'
        current_release = _release_of_this_database(db)

        generated = generate_media_names(
            url,
            current_release=current_release,
            primary_arch=primary_arch,
            override_name=explicit_name,
            override_shortname=explicit_shortname,
        )
        if not generated["name"] or not generated["short_name"]:
            print(colors.error(_(
                "Error: could not derive a name/short_name from URL: "
                "{url}").format(url=url)))
            print(_(
                "Pass --name and --shortname explicitly to bypass the "
                "auto-generator."))
            return 1
        parsed['name'] = generated["name"]
        parsed['short_name'] = generated["short_name"]

        # Version priority: --version flag > detected from URL >
        # generator > system version
        explicit_version = getattr(args, 'version', None)
        if explicit_version:
            parsed['version'] = explicit_version
        elif not parsed.get('version'):
            parsed['version'] = generated["version"] or current_release
        parsed['arch'] = parsed.get('arch') or generated["arch"] or primary_arch

    else:
        # Official mode: auto-parse URL
        parsed = parse_mageia_media_url(url)

        if not parsed:
            # SRPMS trees do not carry an ``arch`` segment (their layout
            # is ``.../version/SRPMS/class/type/``) so the official
            # parser rightly rejects them.  But the generic message
            # sends the user hunting for a URL formatting bug instead
            # of telling them SRPMS are not installable to begin with.
            if '/SRPMS/' in url or url.rstrip('/').endswith('/SRPMS'):
                print(colors.error(_(
                    "Error: SRPMS URLs point to source packages, not to "
                    "installable binary media.")))
                print(_(
                    "SRPMS are used by tools like 'urpm build' to rebuild "
                    "packages from source; they are not added as install "
                    "media.  If you really need to track this tree "
                    "(for example to mirror it), pass --custom with an "
                    "explicit name and short_name."))
                return 1
            print(colors.error(_("Error: URL not recognized as official Mageia media")))
            print(_("For official media, URL must contain: .../version/arch/media/class/type/"))
            print(_("For custom media, use: urpm media add --custom <url>\n"
                "  (--name and --shortname are optional; both are derived from\n"
                "  the URL when left out)"))
            return 1

        # ``--name`` is the user's explicit override.  Previously it was
        # silently dropped on official URLs because ``parsed['name']``
        # always won, hiding the collision behind a generic UNIQUE error.
        explicit_name = getattr(args, 'name', None)
        if explicit_name:
            parsed['name'] = explicit_name

    # Extract parsed values
    protocol = parsed['protocol']
    host = parsed['host']
    base_path = parsed['base_path']
    relative_path = parsed['relative_path']
    name = parsed['name']
    short_name = parsed['short_name']
    version = parsed['version']
    arch = parsed['arch']
    is_official = parsed['is_official']

    # Check --allow-unsigned is only used with custom media
    allow_unsigned = getattr(args, 'allow_unsigned', False)
    if allow_unsigned and is_official:
        print(colors.error(_("Error: --allow-unsigned can only be used with custom media")))
        return 1

    # GPG key import (optional, only with --import-key)
    # Signature verification happens at package install time, not here
    import_key = getattr(args, 'import_key', False)

    if import_key and protocol != 'file':
        # ``fetch_media_pubkey`` strips the trailing slash before
        # appending the path; announce the URL it will actually
        # request rather than the raw argument, which otherwise
        # shows a doubled slash whenever the user typed one.
        print(_("Fetching GPG key from {url}/media_info/pubkey...").format(
            url=url.rstrip('/')))
        try:
            key_data = _fetch_media_pubkey(url)
        except Exception as e:
            print(colors.error(_("Error: could not fetch pubkey: {error}").format(error=e)))
            return 1

        if not key_data:
            print(colors.error(_("Error: no pubkey found at media")))
            return 1

        key_info = _get_gpg_key_info(key_data)
        if not key_info:
            print(colors.error(_("Error: could not parse pubkey")))
            return 1

        keyid = key_info['keyid']
        print(_("  Key ID:      {keyid}").format(keyid=key_info.get('keyid_long', keyid)))
        if key_info.get('fingerprint'):
            fp = key_info['fingerprint']
            fp_formatted = ' '.join([fp[i:i+4] for i in range(0, len(fp), 4)])
            print(_("  Fingerprint: {fingerprint}").format(fingerprint=fp_formatted))
        if key_info.get('uid'):
            print(_("  User ID:     {uid}").format(uid=key_info['uid']))

        if _is_key_in_rpm_keyring(keyid):
            print(colors.success(_("  Key {keyid} already in keyring").format(keyid=keyid)))
        else:
            # Import the key
            auto = getattr(args, 'auto', False)
            if not auto:
                try:
                    response = input(_("\nImport this key? [y/N] "))
                    if not confirm_yes(response):
                        print(_("Aborted"))
                        return 1
                except (KeyboardInterrupt, EOFError):
                    print(_("\nAborted"))
                    return 1

            require_privileges(action_id="org.mageia.urpm.media-manage")

            if _import_gpg_key(key_data):
                print(colors.success(_("  Key {keyid} imported").format(keyid=keyid)))
            else:
                print(colors.error(_("  Failed to import key")))
                return 1

    # --- Pre-check: explicit --name collision is a hard error ---
    # The primitive's ``disambiguate_media_name`` would happily suffix
    # an auto-derived name with " ({arch})" when a foreign-arch sibling
    # already owns the canonical form.  That convenience is wrong when
    # the user explicitly typed --name X — we must refuse, not silently
    # rename.  Detect this pre-emptively at the CLI layer where we know
    # the name came from --name (not from URL parsing).
    explicit_name = (
        not is_custom and getattr(args, 'name', None)
    )
    if explicit_name:
        existing_by_name = db.get_media(name)
        if existing_by_name:
            print(colors.error(_(
                "Error: media name {name!r} already taken by "
                "media #{id} ({existing}); pass a different "
                "--name").format(
                    name=name, id=existing_by_name['id'],
                    existing=existing_by_name['name'])))
            return 1

    # --- Delegate to the canonical primitive ---
    # The primitive enforces the invariants (no orphan media, no
    # placeholder values persisted, single-source display name
    # resolution).  Build a hint dict that carries the CLI overrides
    # (-‍-name / --custom / --version / --disabled / --update /
    # --allow-unsigned) and let ``upsert_single_media`` do the rest.
    from ...core.media_pipeline import (
        MediaTreeAttributeError,
        MediaTreeFetchError,
        upsert_single_media,
    )

    hint = {
        "name": name,
        "short_name": short_name,
        "version": version,
        "arch": arch,
        "relative_path": relative_path,
        "is_official": is_official,
        "allow_unsigned": allow_unsigned,
        "enabled": not getattr(args, "disabled", False),
        "update_media": getattr(args, "update", False),
    }

    try:
        result = upsert_single_media(db, url, hint=hint, mode="discover")
    except MediaTreeFetchError as exc:
        print(colors.error(_("Error: URL not recognized as a media tree.")))
        print(_("For official media, URL must contain: .../version/arch/media/class/type/"))
        print(_("For custom media, use: urpm media add --custom <url>\n"
                "  (--name and --shortname are optional; both are derived from\n"
                "  the URL when left out)"))
        print(colors.dim(f"  {exc}"))
        return 1
    except MediaTreeAttributeError as exc:
        print(colors.error(_("Cannot determine {field} for this media — {exc}").format(
            field=exc.field, exc=exc)))
        return 1

    outcome = result.outcomes[0]

    # Re-fetch the row so we can show its current state (and react to
    # the disabled-on-disk case below).
    media_row = (
        db.get_media_by_version_arch_shortname(version, arch, short_name)
        or {"id": outcome.media_id, "name": outcome.media_name, "enabled": 1}
    )
    final_name = media_row["name"]

    if result.server_was_created:
        print(_("  Created server '{name}' (id={id})").format(
            name=result.server_name, id=result.server_id))
    else:
        print(_("  Using existing server '{name}' (id={id})").format(
            name=result.server_name, id=result.server_id))

    if outcome.action == "skipped":
        # Display-name collision the primitive declined to resolve
        # silently.  Surface it as a clear error and exit non-zero so
        # the user knows nothing was added.
        print(colors.error("  " + outcome.reason))
        print(colors.dim(_("Pass --name to choose a different display name, "
                           "or remove the colliding media first.")))
        return 1

    if outcome.action == "created":
        print(_("  Created media '{name}' (id={id})").format(
            name=final_name, id=outcome.media_id))
    else:
        print(_("  Using existing media '{name}' (id={id})").format(
            name=final_name, id=outcome.media_id))

    # Re-enable a previously-disabled media when the user re-adds it
    # explicitly (without --disabled).  The primitive's discover mode
    # doesn't touch the ``enabled`` flag on existing rows; the
    # re-enable on re-add is a deliberate CLI affordance.
    media_reactivated = False
    if outcome.action in ("noop", "relinked", "updated") and not media_row.get("enabled"):
        if not getattr(args, "disabled", False):
            db.enable_media(media_row["name"], enabled=True)
            media_reactivated = True
            print(colors.success(_("  Media '{name}' re-enabled (was disabled)").format(
                name=final_name)))

    if outcome.action in ("created", "updated", "relinked"):
        print(_("  Linked server '{server}' -> media '{media}'").format(
            server=result.server_name, media=final_name))
    else:  # noop
        print(_("  Link already exists: server '{server}' -> media '{media}'").format(
            server=result.server_name, media=final_name))

    # ── Summary line ─────────────────────────────────────────────────
    print()
    server_created = result.server_was_created
    media_created = outcome.action == "created"
    if server_created and media_created:
        print(colors.success(_("Added media '{name}' with new server").format(name=final_name)))
    elif media_created:
        print(colors.success(_("Added media '{name}' to existing server").format(name=final_name)))
    elif server_created:
        print(colors.success(_("Added new server for existing media '{name}'").format(name=final_name)))
    elif media_reactivated:
        print(colors.success(_("Re-enabled existing media '{name}'").format(name=final_name)))
    else:
        print(colors.success(_("Linked existing server to existing media '{name}'").format(name=final_name)))

    return 0


def _require_media_management(args) -> None:
    """Gate a media-mutating command on root, unless it runs rootless.

    ``--rootless`` is the operator saying they are driving a tree they
    own, which is the whole point of ``--urpm-root``: a query root
    under ``/tmp`` or in a home directory needs no privilege at all.
    ``media update`` already read the flag this way; enable, disable
    and remove did not, so re-enabling a medium in such a root asked
    for root while *adding* the very same medium did not.
    """
    from ...auth.privileges import require_privileges

    require_privileges(
        action_id="org.mageia.urpm.media-manage",
        allow_skip=getattr(args, 'allow_no_root', False),
    )


def cmd_media_remove(args, db: 'PackageDatabase') -> int:
    """Handle media remove command.

    Two modes:
      - Named removal (``urpm media remove <name>...``): removes the
        listed media.  This is the default and preserves the
        legacy behaviour.
      - Bulk removal (``urpm media remove --all``): removes every
        configured media.  Requires an explicit confirmation unless
        ``-y`` / ``--auto`` is passed.

    After removals, any server that no longer hosts any media is
    dropped as well, so the DB doesn't retain orphan server rows
    that would just clutter ``urpm server list``.
    """
    from .. import colors

    _require_media_management(args)

    remove_all = getattr(args, 'all', False)
    distupgraded = getattr(args, 'distupgraded', False)
    auto = getattr(args, 'auto', False)
    names_arg = list(args.name or [])

    if sum(bool(x) for x in (remove_all, distupgraded, names_arg)) > 1:
        print(colors.error(_(
            "--all, --distupgraded and an explicit list of names are "
            "mutually exclusive")))
        return 1

    if remove_all:
        all_media = db.list_media()
        if not all_media:
            print(_("No media to remove"))
            return 0
        if not auto:
            print(colors.warning(_(
                "About to remove ALL {n} media sources").format(n=len(all_media))))
            try:
                resp = input(_("Proceed? [y/N] ")).strip().lower()
            except (KeyboardInterrupt, EOFError):
                print(_("\nAborted"))
                return 1
            if not confirm_yes(resp):
                print(_("Aborted"))
                return 1
        targets = [m['name'] for m in all_media]
    elif distupgraded:
        # Rows Stage 1 disabled as ``distupgrade`` — the mga N originals
        # replaced by their mga N+1 counterpart.  Orphans
        # (``distupgrade_orphan``) are LEFT alone by design : the user
        # still needs to see them.
        conn = db._get_connection()
        rows = conn.execute(
            "SELECT name FROM media WHERE disabled_by = 'distupgrade' "
            "ORDER BY name"
        ).fetchall()
        if not rows:
            print(_("No distupgrade-migrated media to remove"))
            return 0
        targets = [r['name'] for r in rows]
        if not auto:
            print(colors.warning(_(
                "About to remove {n} distupgrade-migrated media").format(
                    n=len(targets))))
            for t in targets[:15]:
                print(f"  {colors.dim(t)}")
            if len(targets) > 15:
                print(colors.dim(_(
                    "  (+ {n} more)").format(n=len(targets) - 15)))
            try:
                resp = input(_("Proceed? [y/N] ")).strip().lower()
            except (KeyboardInterrupt, EOFError):
                print(_("\nAborted"))
                return 1
            if not confirm_yes(resp):
                print(_("Aborted"))
                return 1
    elif names_arg:
        targets = names_arg
    else:
        print(colors.error(_(
            "Missing media name; pass one or more names, or --all to "
            "remove everything, or --distupgraded to remove migrated "
            "media only")))
        return 1

    rc = 0
    for name in targets:
        if not db.get_media(name):
            print(_("Media '{name}' not found").format(name=name))
            rc = 1
            continue
        db.remove_media(name)
        print(_("Removed media '{name}'").format(name=name))

    # Cascade: any server whose media list is now empty is orphan
    # (no media served → the server has no reason to remain in the
    # pool).  This keeps the state tidy after a bulk removal or after
    # a targeted removal that happened to drain a mirror.
    orphan_servers = [
        s for s in db.list_servers()
        if not db.get_media_for_server(s['id'])
    ]
    for srv in orphan_servers:
        db.remove_server(srv['name'])
        print(colors.dim(_(
            "Removed orphan server '{name}' (no media left)"
        ).format(name=srv['name'])))

    return rc


def _resolve_media_or_report(db, identifier: str):
    """Resolve *identifier* to a media row, or print why not and return None.

    Accepts the short name (``core_backports``) as readily as the display
    name (``Core Backports``) — typing a spaced, quoted display name for
    every media operation is the friction short names exist to remove.
    On failure, names what could have been typed instead rather than a
    bare « not found ».
    """
    media = db.resolve_media(identifier)
    if media is not None:
        return media
    print(_("Media '{name}' not found").format(name=identifier))
    suggestions = db.suggest_media_names(identifier)
    if suggestions:
        print(_("  Did you mean: {names}?").format(
            names=", ".join(suggestions)))
    return None


def cmd_media_enable(args, db: 'PackageDatabase') -> int:
    """Handle media enable command."""
    _require_media_management(args)

    media = _resolve_media_or_report(db, args.name)
    if media is None:
        return 1
    name = media['name']

    db.enable_media(name, enabled=True)
    print(_("Enabled media '{name}'").format(name=name))
    return 0


def cmd_media_disable(args, db: 'PackageDatabase') -> int:
    """Handle media disable command."""
    _require_media_management(args)

    media = _resolve_media_or_report(db, args.name)
    if media is None:
        return 1
    name = media['name']

    db.enable_media(name, enabled=False)
    print(_("Disabled media '{name}'").format(name=name))
    return 0


def cmd_media_update(args, db: 'PackageDatabase') -> int:
    """Handle media update command."""
    from .. import colors
    from ..helpers.security import emit_blacklist_alert_if_any
    from ...core.sync import sync_media, sync_all_media
    from ...auth.privileges import require_privileges
    from ...core.sync_lock import SyncLock
    import threading

    # Re-display the security banner if anything is blacklisted
    # (bug #3 iteration B): media update could otherwise re-fetch
    # synthesis from the bad server before the user has acted.
    emit_blacklist_alert_if_any(db)

    # Check root privileges (media update writes to database).
    # ``allow_no_root`` skips the check for callers that operate on a
    # foreign root (mkimage bootstrap syncing the freshly-added mgabiz
    # media in a chroot the caller already owns).
    require_privileges(
        action_id="org.mageia.urpm.refresh",
        allow_skip=getattr(args, 'allow_no_root', False),
    )

    # Prevent concurrent media syncs (CLI or daemon).  Skip when running
    # in a foreign chroot: the sync_lock lives at ``/run/urpm/`` on the
    # host, which is unwritable from rootless podman-unshare, and the
    # mkimage pipeline is single-threaded within its own chroot -- there
    # is no CLI or daemon to race against.
    if getattr(args, 'allow_no_root', False):
        return _do_media_update(args, db, sync_lock=None)

    sync_lock = SyncLock()
    acquired, holder_pid = sync_lock.try_acquire()
    if not acquired:
        if holder_pid:
            print(colors.warning(
                _("Media update already in progress (PID {pid}).").format(pid=holder_pid)
            ))
        else:
            print(colors.warning(_("Media update already in progress.")))
        print(colors.dim(_("Waiting for lock... (Ctrl+C to cancel)")))
        # Block until lock is released, retrying every second
        import time
        while not acquired:
            time.sleep(1)
            acquired, holder_pid = sync_lock.try_acquire()

    try:
        return _do_media_update(args, db, sync_lock)
    except Exception as e:
        if 'database is locked' in str(e):
            print(colors.error(_("Database is busy. Another operation may be in progress.")))
            print(colors.dim(_("Please retry in a few moments.")))
            return 1
        raise
    finally:
        sync_lock.release()


def _finish_media_tail(db, results, skip_appstream, args,
                       limit_to=None) -> None:
    """Get the deferred half done, by whoever can.

    ``urpmd`` first: it is already running, it is off the operator's
    clock, and the endpoint answers as soon as it has queued the work.
    If nothing answers — not installed, not started, stopped on purpose
    — we do it here rather than leave the file index rotting, because
    the fetch is conditional on its own MD5 and nobody else will come
    back for it.  ``urpm f`` reading a stale index does not fail, it
    answers « nothing found », which is worse.

    Which media go through it is :func:`media_ids_needing_tail`'s
    decision, taken in ``core/`` where every driver of a sync can read
    the same rule: the ones just re-synced, plus the ones with no file
    index on disk at all.  The second half of that answer is what this
    function used to miss, which left a medium whose index had been
    lost beyond the reach of ``urpm media update`` for good.

    The sweep stays on this operator-initiated path and is deliberately
    *not* added to ``urpmd``'s hourly metadata check: a medium whose
    mirror publishes no ``files.xml.lzma`` at all would be probed once
    an hour, for ever, on every machine running the daemon.  One
    ``MD5SUM`` when the operator asks for an update is the right price;
    the same fetch times every hour times every client is not.

    *limit_to* narrows the missing-index sweep to the media the
    operator named, so ``urpm media update <name>`` stays the targeted
    intent it reads as.
    """
    from .. import colors
    from ...core.config import get_base_dir
    from ...core.operations import PackageOperations
    from ...core.sync import media_ids_needing_tail, sync_media_tail

    urpm_root = getattr(args, 'urpm_root', None)
    base_dir = get_base_dir(urpm_root=urpm_root) if urpm_root else None

    by_name = {m['name']: m['id'] for m in db.list_media()}
    resynced = [by_name[name] for name, result in results
                if result.success and not result.skipped and name in by_name]

    media_ids = media_ids_needing_tail(
        db, resynced, base_dir=base_dir, limit_to=limit_to)
    if not media_ids:
        return

    # The daemon only ever works on this system's root, and the ids it
    # would be handed index another database entirely, so a foreign
    # root is finished here rather than delegated.
    if not urpm_root and PackageOperations.notify_urpmd_media_tail(media_ids):
        print(colors.dim("  " + _(
            "File index and application catalogue refreshing in the "
            "background.")))
        return

    print(colors.dim("  " + _("Refreshing the file index...")))
    for media_id in media_ids:
        sync_media_tail(db, media_id, base_dir=base_dir,
                        skip_appstream=skip_appstream)


def _do_media_update(args, db: 'PackageDatabase', sync_lock) -> int:
    """Execute media update (called with sync lock held)."""
    from .. import colors
    from ...core.sync import sync_media, sync_all_media
    from ...i18n import _, ngettext
    import threading

    skip_appstream = getattr(args, 'no_appstream', False)

    def progress(media_name, stage, current, total):
        # Clear line with ANSI escape code, then print
        if total > 0:
            msg = f"  {media_name}: {stage} ({current}/{total})"
        else:
            msg = f"  {media_name}: {stage}"
        print(f"\r\033[K{msg}", end='', flush=True)

    if args.name:
        # Update specific media
        media = db.get_media(args.name)
        if not media:
            print(colors.error(_("Media '{name}' not found").format(name=args.name)))
            return 1

        print(_("Updating {name}...").format(name=args.name))

        def single_progress(stage, current, total):
            progress(args.name, stage, current, total)

        urpm_root = getattr(args, 'urpm_root', None)
        force = getattr(args, 'force', False)
        result = sync_media(db, args.name, single_progress, force=force,
                           urpm_root=urpm_root, skip_appstream=skip_appstream)
        print()  # newline after progress

        if result.success:
            if result.skipped:
                print("  " + colors.info(_("up-to-date")))
                # Up to date says the synthesis did not move.  It says
                # nothing about a file index that was never written, and
                # a named medium is exactly where an operator comes to
                # repair one, so look before returning.  A medium that
                # *was* re-synced had its tail run inside ``sync_media``
                # already.
                _finish_media_tail(db, [], skip_appstream, args,
                                   limit_to={media['id']})
            else:
                print(colors.success(ngettext("  {count} package", "  {count} packages", result.packages_count).format(count=result.packages_count)))
            for line in _relocation_lines(result.relocation):
                print(line)
            return 0
        else:
            print("  " + colors.error(_("Error")) + ": " + str(result.error))
            return 1
    else:
        # Update all media in parallel
        import time
        print(_("Updating all media (parallel)..."))

        # Helper to format elapsed time
        def format_elapsed(seconds):
            mins = int(seconds // 60)
            secs = int(seconds % 60)
            if mins > 0:
                return f"{mins}m{secs}s"
            else:
                return f"{secs}s"

        # Track status for each media
        media_status = {}
        status_lock = threading.Lock()
        media_list = [m['name'] for m in db.list_media() if m['enabled']]
        num_lines = 0

        def parallel_progress(media_name, stage, current, total):
            nonlocal num_lines
            with status_lock:
                # Update status
                if total > 0:
                    media_status[media_name] = f"{stage} ({current}/{total})"
                else:
                    media_status[media_name] = stage

                # Redraw all status lines
                if num_lines > 0:
                    print(f"\033[{num_lines}F", end='', flush=True)

                for name in media_list:
                    status = media_status.get(name, "waiting...")
                    print(f"\033[K  {name}: {status}")

                num_lines = len(media_list)

        # The file index and the AppStream catalogue built from it are
        # nine tenths of the bytes a refresh moves and nothing a
        # resolution reads, so they do not belong on the critical path
        # of a bare ``urpm media update`` — which three times out of
        # four is the prelude to an install.  Naming a medium is a
        # targeted intent and stays fully synchronous; so does a chroot
        # run, where returning before the tree is complete would make a
        # container build non-deterministic.
        defer_tail = not getattr(args, 'allow_no_root', False)

        sync_start = time.time()
        results = sync_all_media(db, parallel_progress,
                                 force=getattr(args, 'force', False),
                                 urpm_root=getattr(args, 'urpm_root', None),
                                 skip_appstream=skip_appstream,
                                 defer_tail=defer_tail)
        sync_elapsed = time.time() - sync_start

        # Clear progress lines
        if num_lines > 0:
            print(f"\033[{num_lines}F", end='', flush=True)
            for _i in range(num_lines):
                print("\033[K", end='')
                print("\033[1B", end='')
            print(f"\033[{num_lines}F", end='', flush=True)

        total_packages = 0
        skipped_count = 0
        errors = 0

        for name, result in results:
            if not result.success:
                print("  " + colors.error(name) + ": " + _("ERROR - {error}").format(error=result.error))
                errors += 1
                continue
            # Compact host suffix so a user hunting a stale mirror
            # (or one that's failing over) can spot who actually
            # served each media without reading the daemon logs.
            host_suffix = ""
            if getattr(result, 'server_host', None):
                host_suffix = " " + colors.dim(
                    f"[{_shorten_host(result.server_host)}]")
            if result.skipped:
                # HEAD/MD5 check determined nothing changed — distinguish
                # this from a genuinely-empty re-parse (which keeps the
                # explicit "0 packages" label) so users can spot a working
                # conditional sync at a glance.
                print("  " + colors.info(name) + ": "
                      + colors.dim(_("up-to-date")) + host_suffix)
                skipped_count += 1
            else:
                count = result.packages_count
                count_str = (colors.success(str(count)) if count > 0
                             else str(count))
                print("  " + colors.info(name) + ": " + count_str + " "
                      + ngettext("package", "packages", count) + host_suffix)
                total_packages += count

            # Said after the result rather than instead of it: the
            # medium works, and this explains why it is suddenly
            # served by somewhere else.
            for line in _relocation_lines(result.relocation):
                print(line)

        # The sweep for an index that is missing from disk runs either
        # way: that is the whole repair, and ``defer_tail`` is False
        # exactly where nothing else would ever come back for it.  The
        # re-synced media are handed over only when their tail was
        # deferred, since otherwise ``sync_media`` has just done it.
        _finish_media_tail(db, results if defer_tail else [],
                           skip_appstream, args)

        # Summary: only show the package total when something was
        # actually re-parsed.  Pure-skip runs get the compact form.
        if errors:
            print("\n" + colors.info(_("Total")) + ": " + colors.success(str(total_packages)) + " " + _("packages from {count} media in {elapsed} ({errors} errors)").format(count=len(results), elapsed=format_elapsed(sync_elapsed), errors=colors.error(str(errors))))
        elif skipped_count == len(results):
            print("\n" + colors.info(_("Total")) + ": " + _("all {count} media up-to-date in {elapsed}").format(count=len(results), elapsed=format_elapsed(sync_elapsed)))
        else:
            print("\n" + colors.info(_("Total")) + ": " + colors.success(str(total_packages)) + " " + _("packages from {count} media in {elapsed}").format(count=len(results), elapsed=format_elapsed(sync_elapsed)))

        return 1 if errors else 0


def parse_urpmi_cfg(filepath: str) -> list:
    """Parse urpmi.cfg file and return list of media configurations.

    Returns:
        List of dicts with keys: name, url, enabled, update, uses_mirrorlist
    """
    import re

    media_list = []

    with open(filepath, 'r') as f:
        content = f.read()

    # Pattern 1: Media with URL on same line
    # Name\ With\ Spaces URL {
    #   options...
    # }
    pattern_with_url = r'([^\s{]+(?:\\ [^\s{]+)*)\s+((?:https?|file)://[^\s{]+|/[^\s{]+)\s*\{([^}]*)\}'

    # Pattern 2: Media without URL (uses mirrorlist)
    # Name\ With\ Spaces {
    #   mirrorlist: $MIRRORLIST
    #   with-dir: media/core/release
    # }
    # Must NOT match the global empty block at start
    pattern_no_url = r'([^\s{]+(?:\\ [^\s{]+)+)\s*\{([^}]*)\}'

    matched_names = set()

    # First pass: media with direct URLs
    for match in re.finditer(pattern_with_url, content):
        raw_name = match.group(1)
        url_or_path = match.group(2)
        options_block = match.group(3)

        # Normalize local paths to file:// URLs
        if url_or_path.startswith('/') and not url_or_path.startswith('//'):
            url = f'file://{url_or_path}'
        else:
            url = url_or_path

        # Unescape the name (replace '\ ' with ' ')
        name = raw_name.replace('\\ ', ' ')
        matched_names.add(name)

        # Parse options
        enabled = True
        update = False

        for line in options_block.split('\n'):
            line = line.strip()
            if line == 'ignore':
                enabled = False
            elif line == 'update':
                update = True

        media_list.append({
            'name': name,
            'url': url,
            'enabled': enabled,
            'update': update,
            'uses_mirrorlist': False,
        })

    # Second pass: media without URL (mirrorlist-based)
    for match in re.finditer(pattern_no_url, content):
        raw_name = match.group(1)
        options_block = match.group(2)

        # Unescape the name
        name = raw_name.replace('\\ ', ' ')

        # Skip if already matched with URL or if it's an empty/global block
        if name in matched_names:
            continue

        # Check if this uses mirrorlist
        has_mirrorlist = 'mirrorlist:' in options_block
        with_dir = None

        # Parse options
        enabled = True
        update = False

        for line in options_block.split('\n'):
            line = line.strip()
            if line == 'ignore':
                enabled = False
            elif line == 'update':
                update = True
            elif line.startswith('with-dir:'):
                with_dir = line.split(':', 1)[1].strip()

        if has_mirrorlist:
            media_list.append({
                'name': name,
                'url': None,
                'enabled': enabled,
                'update': update,
                'uses_mirrorlist': True,
                'with_dir': with_dir,
            })

    return media_list


def _import_single_media(db: 'PackageDatabase', media: dict, colors) -> bool:
    """Import a single URL-direct media from urpmi.cfg via the primitive.

    Args:
        db: Database instance.
        media: Dict from parse_urpmi_cfg with ``name``, ``url``,
            ``enabled``, ``update``.
        colors: Colours module (kept for signature compatibility;
            error rendering is now the caller's responsibility).

    Returns:
        True if the media was ingested (created / already present),
        False on hard failure.

    Raises:
        Nothing.  Errors are logged via the primitive's exception
        chain but converted to a False return here for backwards
        compatibility with the existing ``cmd_media_import`` loop.
    """
    from ...core.media_pipeline import (
        MediaTreeError,
        upsert_single_media,
    )

    url = media["url"]
    name = media["name"]
    # For URL-based urpmi.cfg entries, the section (short_name) is not
    # discoverable from the URL when it doesn't match the standard
    # Mageia layout (e.g. ``MLO_core``, ``mgabiz``).  The name IS the
    # identifier by urpmi.cfg convention, so sanitise it into a
    # short_name to satisfy the primitive's invariants.
    short_name = name.strip().lower().replace(" ", "_").replace("/", "_")
    hint = {
        "name": name,
        "short_name": short_name,
        "enabled": media["enabled"],
        "update_media": media["update"],
    }

    try:
        upsert_single_media(db, url, hint=hint, mode="reconcile")
    except MediaTreeError as exc:
        # Surface the reason so the caller's loop can classify it as
        # an error.  There is deliberately no placeholder-row fallback:
        # the primitive's refusal is the whole point of the invariants.
        raise RuntimeError(str(exc)) from exc
    return True


def cmd_media_import(args, db: 'PackageDatabase') -> int:
    """Handle media import command - import from urpmi.cfg."""
    from .. import colors
    from ...auth.privileges import require_privileges
    import os

    require_privileges(action_id="org.mageia.urpm.media-manage")

    filepath = args.file

    if not os.path.exists(filepath):
        print(colors.error(_("File not found: {path}").format(path=filepath)))
        return 1

    try:
        media_list = parse_urpmi_cfg(filepath)
    except Exception as e:
        print(colors.error(_("Failed to parse {path}: {error}").format(path=filepath, error=e)))
        return 1

    if not media_list:
        print(colors.warning(_("No media found in file")))
        return 0

    # Separate mirrorlist-based media from direct URL media
    mirrorlist_media = [m for m in media_list if m.get('uses_mirrorlist', False)]
    direct_media = [m for m in media_list if not m.get('uses_mirrorlist', False)]

    # Get existing media names
    existing = {m['name'].lower(): m['name'] for m in db.list_media()}

    # Resolve target identity + arch for mirrorlist entries.  urpmi.cfg
    # carries neither on mirrorlist-based media, so: --release flag,
    # else the system's own identity; --arch flag, else the machine's.
    #
    # The identity, never the number.  This line used to read
    # /etc/mageia-release itself and keep « 11 » out of « Mageia release
    # 11 (Cauldron) », which stamped every imported medium with
    # 11/x86_64/… — a tree no mirror serves.  The server probe then
    # answered 404 for all forty-five and not one link was created, so a
    # fresh cauldron install ended up with every medium listed as having
    # no server.
    release_hint = getattr(args, "release", None)
    arch_hint = getattr(args, "arch", None) or system_arch()
    if not release_hint:
        from ...core.config import get_system_identity
        release_hint = get_system_identity()

    # Categorize direct URL media
    to_add = []
    to_skip = []
    to_replace = []

    for media in direct_media:
        if media['name'].lower() in existing:
            if args.replace:
                to_replace.append(media)
            else:
                to_skip.append(media)
        else:
            to_add.append(media)

    # Categorize mirrorlist media (all considered to-add: even if the
    # canonical key already exists the primitive's noop path handles
    # it idempotently).
    mirrorlist_to_add = list(mirrorlist_media)
    mirrorlist_unresolvable = []
    if mirrorlist_media and not release_hint:
        # Without a version we cannot build a relative_path and thus
        # cannot let ``urpm server autoconfig`` link a server later.
        mirrorlist_unresolvable = mirrorlist_to_add
        mirrorlist_to_add = []

    # Show summary
    print("\n" + colors.bold(_("Import from:")) + " " + filepath)
    print("  " + _("Found: {total} media ({direct} with URL, {mirrorlist} mirrorlist-based)").format(total=len(media_list), direct=len(direct_media), mirrorlist=len(mirrorlist_media)))

    if mirrorlist_unresolvable:
        print("\n  " + colors.warning(_("Cannot resolve version for {n} mirrorlist media").format(n=len(mirrorlist_unresolvable))))
        print(colors.dim(_("    Pass --release <version> so the target Mageia version is known.")))

    if mirrorlist_to_add:
        print("\n  " + colors.success(_("Mirrorlist-based to add (server links via `urpm server autoconfig`):")) + " " + str(len(mirrorlist_to_add)))
        for m in mirrorlist_to_add:
            status = ""
            if not m['enabled']:
                status = " (disabled)"
            if m['update']:
                status += " [update]"
            print(f"    {m['name']}{status}")

    if to_add:
        print("\n  " + colors.success(_("To add:")) + " " + str(len(to_add)))
        for m in to_add:
            status = ""
            if not m['enabled']:
                status = " (disabled)"
            if m['update']:
                status += " [update]"
            print(f"    {m['name']}{status}")

    if to_replace:
        print("\n  " + colors.warning(_("To replace:")) + " " + str(len(to_replace)))
        for m in to_replace:
            print(f"    {m['name']}")

    if to_skip:
        print("\n  " + colors.info(_("Skipped (already exist):")) + " " + str(len(to_skip)))
        for m in to_skip:
            print(f"    {m['name']}")

    if not to_add and not to_replace and not mirrorlist_to_add:
        print(colors.info(_("\nNothing to import")))
        return 0

    # Confirmation
    if not args.auto:
        total_to_import = len(to_add) + len(to_replace) + len(mirrorlist_to_add)
        try:
            response = input("\n" + _("Import {count} media? [y/N] ").format(count=total_to_import))
            if not confirm_yes(response):
                print(_("Aborted."))
                return 0
        except (KeyboardInterrupt, EOFError):
            print(_("\nAborted."))
            return 130

    # Import media
    added = 0
    replaced = 0
    errors = 0

    for media in to_replace:
        try:
            # Remove existing first
            orig_name = existing[media['name'].lower()]
            db.remove_media(orig_name)
            _import_single_media(db, media, colors)
            replaced += 1
            print("  " + colors.warning(_("Replaced:")) + " " + media['name'])
        except Exception as e:
            print("  " + colors.error(_("Error:")) + " " + media['name'] + ": " + str(e))
            errors += 1

    for media in to_add:
        try:
            _import_single_media(db, media, colors)
            added += 1
            print("  " + colors.success(_("Added:")) + " " + media['name'])
        except Exception as e:
            print("  " + colors.error(_("Error:")) + " " + media['name'] + ": " + str(e))
            errors += 1

    # Import mirrorlist entries into the pending state (media rows
    # with no server link yet — ``urpm server autoconfig`` will link
    # them via HEAD MD5SUM scan on relative_path).
    from ...core.media_pipeline import (
        MediaTreeError,
        insert_pending_mirrorlist_media,
    )
    mirrorlist_added = 0
    for media in mirrorlist_to_add:
        try:
            outcome = insert_pending_mirrorlist_media(
                db,
                with_dir=media.get("with_dir") or "",
                version=release_hint,
                arch=arch_hint,
                name=media["name"],
                enabled=media["enabled"],
                update=media["update"],
                is_official=True,
            )
            if outcome.action == "created":
                mirrorlist_added += 1
                print("  " + colors.success(_("Pending:")) + " " + media["name"])
            elif outcome.action == "noop":
                print("  " + colors.dim(_("Already present:") + " " + media["name"]))
            elif outcome.action == "skipped":
                print("  " + colors.warning(_("Skipped:")) + " "
                      + media["name"] + " — " + outcome.reason)
                errors += 1
        except MediaTreeError as exc:
            print("  " + colors.error(_("Error:")) + " " + media["name"] + ": " + str(exc))
            errors += 1

    print("\n" + colors.bold(_("Summary:")) + " " + _(
        "{added} added, {mirrorlist} mirrorlist-based, "
        "{replaced} replaced, {errors} errors"
    ).format(added=added, mirrorlist=mirrorlist_added,
             replaced=replaced, errors=errors))

    if mirrorlist_added:
        print(colors.info(_(
            "Next step: run 'urpm server autoconfig' to attach servers to "
            "the {n} mirrorlist-based media"
        ).format(n=mirrorlist_added)))

    # Probe all enabled servers that lack bandwidth data — covers servers
    # just imported from urpmi.cfg that were never probed.
    if added + replaced + mirrorlist_added > 0:
        from ...core.server_pool import _probe_bandwidth
        servers_to_probe = []
        for s in db.list_servers(enabled_only=True):
            if not s.get('bandwidth_kbps'):
                servers_to_probe.append((s['id'], s['name']))
        if servers_to_probe:
            print("\n" + _("Probing {count} servers...").format(
                count=len(servers_to_probe)))
            _probe_bandwidth(db, servers_to_probe)
            for s_id, s_name in servers_to_probe:
                srv = db.get_server(s_name)
                if srv and srv.get('bandwidth_kbps'):
                    bw = srv['bandwidth_kbps']
                    if bw >= 1024:
                        print(f"  {s_name}: {bw / 1024:.1f} MB/s")
                    else:
                        print(f"  {s_name}: {bw} KB/s")

        print(colors.info(_("\nRun 'urpm media update' to fetch package lists")))

    return 1 if errors else 0


def cmd_media_set(args, db: 'PackageDatabase') -> int:
    """Handle media set command - modify media settings."""
    from .. import colors
    from ...auth.privileges import require_privileges
    from datetime import datetime

    require_privileges(action_id="org.mageia.urpm.media-manage")

    # ``name`` is now mandatory (argparse enforces it); kept here for
    # safety only.
    if not args.name:
        print(colors.error(_("Media name required")))
        return 1

    media = db.get_media(args.name)
    if not media:
        print(colors.error(_("Media '{name}' not found").format(name=args.name)))
        return 1

    changes = []

    # Parse and apply changes
    shared = None
    if args.shared:
        shared = args.shared == 'yes'
        changes.append(f"shared: {'yes' if shared else 'no'}")

    replication_policy = None
    replication_seeds = None
    if args.replication:
        if args.replication in ('none', 'on_demand', 'seed'):
            replication_policy = args.replication
            changes.append(f"replication: {replication_policy}")
        else:
            print(colors.error(_("Invalid replication policy: {policy}").format(policy=args.replication)))
            print(_("Valid values: none, on_demand, seed"))
            return 1

    if hasattr(args, 'seeds') and args.seeds:
        # Parse comma-separated sections
        replication_seeds = [s.strip() for s in args.seeds.split(',')]
        changes.append(f"seeds: {', '.join(replication_seeds)}")

    quota_mb = None
    if args.quota:
        # Parse size like 5G, 500M
        size_str = args.quota.upper()
        try:
            if size_str.endswith('G'):
                quota_mb = int(float(size_str[:-1]) * 1024)
            elif size_str.endswith('M'):
                quota_mb = int(float(size_str[:-1]))
            elif size_str.endswith('K'):
                quota_mb = max(1, int(float(size_str[:-1]) / 1024))
            else:
                quota_mb = int(size_str)
            changes.append(f"quota: {quota_mb} MB")
        except ValueError:
            print(colors.error(_("Invalid size format: {size}").format(size=args.quota)))
            return 1

    retention_days = args.retention
    if retention_days is not None:
        changes.append(f"retention: {retention_days} days")

    priority = args.priority
    if priority is not None:
        changes.append(f"priority: {priority}")

    if not changes:
        print(colors.warning(_("No changes specified")))
        print(_("Use --shared, --replication, --seeds, --quota, --retention or --priority"))
        return 1

    # Apply mirror settings
    if any([shared is not None, replication_policy, replication_seeds is not None,
            quota_mb is not None, retention_days is not None]):
        db.update_media_mirror_settings(
            media['id'],
            shared=shared,
            replication_policy=replication_policy,
            replication_seeds=replication_seeds,
            quota_mb=quota_mb,
            retention_days=retention_days
        )

    # Apply priority separately (it's in the base media table)
    if priority is not None:
        db.conn.execute(
            "UPDATE media SET priority = ? WHERE id = ?",
            (priority, media['id'])
        )
        db.conn.commit()

    print(colors.success(_("Updated '{name}':").format(name=args.name)))
    for change in changes:
        print(f"  - {change}")

    return 0


def cmd_media_seed_info(args, db: 'PackageDatabase') -> int:
    """Show seed set info for a media."""
    from .. import colors
    import json
    from pathlib import Path
    from ...core.rpmsrate import RpmsrateParser, DEFAULT_RPMSRATE_PATH

    media = db.get_media(args.name)
    if not media:
        print(colors.error(_("Media '{name}' not found").format(name=args.name)))
        return 1

    policy = media.get('replication_policy', 'on_demand')
    if policy != 'seed':
        print(colors.warning(_("Media '{name}' has replication_policy='{policy}', not 'seed'").format(name=args.name, policy=policy)))
        print(_("Use: urpm media set <name> --replication=seed --seeds=INSTALL,CAT_PLASMA5,..."))
        return 1

    # Default sections (same as DVD content)
    DEFAULT_SEED_SECTIONS = [
        'INSTALL',
        # Desktop environments
        'CAT_PLASMA5', 'CAT_GNOME', 'CAT_XFCE', 'CAT_MATE', 'CAT_LXDE', 'CAT_LXQT',
        'CAT_X', 'CAT_GRAPHICAL_DESKTOP',
        # Core system
        'CAT_SYSTEM', 'CAT_ARCHIVING', 'CAT_FILE_TOOLS', 'CAT_TERMINALS',
        'CAT_EDITORS', 'CAT_MINIMAL_DOCS', 'CAT_CONFIG',
        # Multimedia
        'CAT_AUDIO', 'CAT_VIDEO', 'SOUND', 'BURNER', 'SCANNER', 'PHOTO',
        # Applications
        'CAT_OFFICE', 'CAT_GRAPHICS', 'CAT_GAMES',
        # Network
        'CAT_NETWORKING_WWW', 'CAT_NETWORKING_WWW_SERVER',
        'CAT_NETWORKING_FILE', 'CAT_NETWORKING_REMOTE_ACCESS',
        'CAT_NETWORKING_MAIL', 'CAT_NETWORKING_IRC',
        # Development
        'CAT_DEVELOPMENT',
        # Other
        'CAT_PRINTER', 'CAT_ACCESSIBILITY', 'CAT_SPELLCHECK', 'CAT_MONITORING',
    ]

    # Parse seeds
    seeds_json = media.get('replication_seeds')
    if seeds_json:
        try:
            sections = json.loads(seeds_json)
        except json.JSONDecodeError:
            print(colors.error(_("Invalid replication_seeds JSON in database")))
            return 1
    else:
        sections = DEFAULT_SEED_SECTIONS

    print(_("Media: {name}").format(name=colors.bold(args.name)))
    print(_("Sections: {sections}").format(sections=', '.join(sections)))

    # Check rpmsrate-raw
    if not DEFAULT_RPMSRATE_PATH.exists():
        print(colors.warning(_("\nrpmsrate-raw not found at {path}").format(path=DEFAULT_RPMSRATE_PATH)))
        print(_("Install the meta-task package to enable seed-based replication"))
        return 1

    # Parse rpmsrate
    try:
        parser = RpmsrateParser(DEFAULT_RPMSRATE_PATH)
        parser.parse()
    except Exception as e:
        print(colors.error(_("Error parsing rpmsrate-raw: {error}").format(error=e)))
        return 1

    # Get active categories
    active_categories = [s for s in sections if s.startswith('CAT_')]

    # Get seed packages
    seed_packages = parser.get_packages(
        sections=sections,
        active_categories=active_categories,
        ignore_conditions=['DRIVER', 'HW', 'HW_CAT'],
        min_priority=4
    )

    print("\n" + _("Packages from rpmsrate: {count}").format(count=colors.count(len(seed_packages))))

    # Count how many are in this media
    all_packages = db.get_packages_for_media(media['id'])
    media_pkg_names = {p['name'] for p in all_packages}
    matching = seed_packages & media_pkg_names

    print(_("Matching in this media: {count}").format(count=colors.count(len(matching))))

    # Note: 'size' is installed size, not RPM download size (typically ~3x smaller)
    seed_size = sum(p.get('size', 0) or 0 for p in all_packages if p['name'] in seed_packages)
    print(_("Installed size (seeds only): {size} GB").format(size=colors.bold(f'{seed_size / 1024 / 1024 / 1024:.1f}')))

    # Collect dependencies (not resolve - we want all packages for replication, conflicts OK)
    missing_seeds = seed_packages - media_pkg_names
    if missing_seeds:
        print(colors.dim("  (" + _("{count} seeds not in media: {names}...").format(count=len(missing_seeds), names=', '.join(sorted(missing_seeds)[:5])) + ")"))

    print(colors.dim(_("\nCollecting dependencies...")))
    try:
        # Use collect_dependencies which ignores conflicts (for DVD/mirror replication)
        result = db.collect_dependencies(seed_packages)

        full_set = result['packages']
        not_found = result['not_found']
        total_size = result['total_size']

        print(_("With dependencies: {count} packages").format(count=colors.count(len(full_set))))
        est_download = total_size / 3
        print(_("Estimated download: ~{download} GB (installed: {installed:.1f} GB)").format(download=colors.bold(f'{est_download / 1024 / 1024 / 1024:.1f}'), installed=total_size / 1024 / 1024 / 1024))

        # Show breakdown
        deps_only = full_set - seed_packages
        print(_("  - Seeds: {seeds}, Dependencies: {deps}").format(seeds=len(seed_packages & full_set), deps=len(deps_only)))

        if not_found:
            print(colors.dim("  - " + _("Not found: {count} ({names}...)").format(count=len(not_found), names=', '.join(sorted(not_found)[:5]))))

    except Exception as e:
        print(colors.warning(_("Dependency collection failed: {error}").format(error=e)))
        import traceback
        traceback.print_exc()

    # Show some examples
    if matching:
        print("\n" + _("Example seed packages: {packages}...").format(packages=', '.join(sorted(matching)[:10])))

    return 0


def cmd_media_link(args, db: 'PackageDatabase') -> int:
    """Handle media link command - link/unlink servers to a media."""
    from .. import colors
    from ...auth.privileges import require_privileges
    from ...core.config import build_server_url
    import urllib.request
    from pathlib import Path

    require_privileges(action_id="org.mageia.urpm.media-manage")

    # Find media
    media = db.get_media(args.name)
    if not media:
        print(colors.error(_("Media '{name}' not found").format(name=args.name)))
        return 1

    media_id = media['id']
    relative_path = media.get('relative_path', '')
    added = []
    removed = []
    skipped = []
    errors = []

    # Get all servers for +all/-all
    all_servers = db.list_servers()

    def try_add_server(server: dict) -> bool:
        """Try to add a server after MD5 verification, returns True if added."""
        if db.server_media_link_exists(server['id'], media_id):
            return False  # Already linked

        from ...core.server_pool import verify_media_match
        srv_url = build_server_url(server)
        if not verify_media_match(srv_url, media, db):
            skipped.append(server['name'])
            return False

        db.link_server_media(server['id'], media_id)
        added.append(server['name'])
        return True

    for change in args.changes:
        if change == '+all':
            # Link all servers that have the media
            print(_("Checking {count} servers...").format(count=len(all_servers)), flush=True)
            for server in all_servers:
                try_add_server(server)

        elif change == '-all':
            # Unlink all servers
            for server in all_servers:
                if db.server_media_link_exists(server['id'], media_id):
                    db.unlink_server_media(server['id'], media_id)
                    removed.append(server['name'])

        elif change.startswith('+'):
            server_name = change[1:]
            server = db.get_server(server_name)
            if not server:
                errors.append(f"Server '{server_name}' not found")
                continue
            if db.server_media_link_exists(server['id'], media_id):
                errors.append(f"Server '{server_name}' already linked")
                continue
            from ...core.server_pool import verify_media_match
            if not verify_media_match(build_server_url(server), media, db):
                skipped.append(server_name)
                continue
            db.link_server_media(server['id'], media_id)
            added.append(server_name)

        elif change.startswith('-'):
            server_name = change[1:]
            server = db.get_server(server_name)
            if not server:
                errors.append(f"Server '{server_name}' not found")
                continue
            if not db.server_media_link_exists(server['id'], media_id):
                errors.append(f"Server '{server_name}' not linked")
                continue
            db.unlink_server_media(server['id'], media_id)
            removed.append(server_name)

        else:
            errors.append(f"Invalid change '{change}' - use +server or -server")

    # Report results
    if added:
        print(colors.success(_("Added: {names}").format(names=', '.join(added))))
    if removed:
        print(_("Removed: {names}").format(names=', '.join(removed)))
    if skipped:
        print(colors.warning(_("Skipped (media not available): {names}").format(names=', '.join(skipped))))
    if errors:
        for err in errors:
            print(colors.error(err))
        return 1

    # Show current servers
    servers = db.get_servers_for_media(media_id, enabled_only=False)
    if servers:
        print("\n" + _("Servers for '{name}':").format(name=args.name))
        for s in servers:
            status = colors.success(_("[x]")) if s['enabled'] else colors.dim(_("[ ]"))
            print(f"  {status} {s['name']} (priority: {s['priority']})")
    else:
        print(colors.dim("\n" + _("No servers linked to '{name}'").format(name=args.name)))

    return 0


def cmd_media_autoconfig(args, db: 'PackageDatabase') -> int:
    """Handle media autoconfig command - auto-add official Mageia media for a release."""
    from .. import colors
    from ...auth.privileges import require_privileges
    from urllib.request import urlopen, Request
    from urllib.error import URLError, HTTPError
    from urllib.parse import urlparse
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from ...core.mirrorlist import fetch_mirrors
    import time
    import re

    # Get release and arch
    release = args.release
    arch = resolve_target_arch(args)
    dry_run = getattr(args, 'dry_run', False)
    no_nonfree = getattr(args, 'no_nonfree', False)
    no_tainted = getattr(args, 'no_tainted', False)

    # Privilege check is gated on actually mutating the DB; ``--dry-run``
    # only inspects mirrorlists and prints what *would* happen, so it
    # remains usable unprivileged for previewing autoconfig.
    if not dry_run:
        require_privileges(action_id="org.mageia.urpm.media-manage")

    print(_("Auto-configuring media for Mageia {release} ({arch})").format(release=release, arch=arch))

    # Define media types to add
    # Format: (type, repo, name_suffix)
    media_types = [
        ('core', 'release', 'Core Release'),
        ('core', 'updates', 'Core Updates'),
    ]
    if not no_nonfree:
        media_types.extend([
            ('nonfree', 'release', 'Nonfree Release'),
            ('nonfree', 'updates', 'Nonfree Updates'),
        ])
    if not no_tainted:
        media_types.extend([
            ('tainted', 'release', 'Tainted Release'),
            ('tainted', 'updates', 'Tainted Updates'),
        ])

    # Fetch mirror list (with geo filtering from [server] settings)
    print(_("Fetching mirrorlist..."), end=' ', flush=True)

    try:
        mirrors = fetch_mirrors(release, arch, timeout=30)
    except (URLError, HTTPError) as e:
        print(colors.error(_("failed: {error}").format(error=e)))
        return 1

    if not mirrors:
        print(colors.warning(_("no http/https mirrors found")))
        return 1

    mirror_urls = [m.url for m in mirrors]
    _mirror_country = {m.url: m.country for m in mirrors}
    print(ngettext("{count} http(s) mirror", "{count} http(s) mirrors", len(mirror_urls)).format(count=len(mirror_urls)))

    # Test a few mirrors to find a fast one
    print(_("Testing mirror latency..."), end=' ', flush=True)

    def test_mirror(url):
        """Test mirror latency by fetching a small file."""
        try:
            # URL is like: https://host/path/distrib/<release>/<arch>
            # Append /media/core/release/ and test with HEAD
            test_url = url.rstrip('/') + '/media/core/release/'
            req = Request(test_url, method='HEAD')
            req.add_header('User-Agent', 'urpm-ng')
            start = time.time()
            with urlopen(req, timeout=5) as response:
                latency = time.time() - start
                return (latency, url)
        except Exception:
            return (float('inf'), url)

    # Test first 15 mirrors (prefer https)
    https_mirrors = [u for u in mirror_urls if u.startswith('https://')]
    http_mirrors = [u for u in mirror_urls if u.startswith('http://') and not u.startswith('https://')]
    test_urls = (https_mirrors[:10] + http_mirrors[:5])[:15]

    latencies = []
    with ThreadPoolExecutor(max_workers=5) as executor:
        futures = {executor.submit(test_mirror, url): url for url in test_urls}
        for future in as_completed(futures):
            result = future.result()
            if result[0] < float('inf'):
                latencies.append(result)

    if not latencies:
        print(colors.warning(_("all mirrors unreachable")))
        return 1

    # Sort by latency and pick top N (3 by default — gives parallel
    # download targets without depending on a single host).
    latencies.sort(key=lambda x: x[0])
    best_mirrors = latencies[:3]
    print(_("best: {latency:.0f}ms").format(latency=best_mirrors[0][0]*1000))

    # ── Delegate to the canonical primitive ──────────────────────────
    # Replace the historic hardcoded media-types loop (which
    # synthesised ugly names like ``mga{release}-{class}-{type}``)
    # with a call to ``upsert_media_tree`` per mirror.  The primitive
    # fetches ``media_info/media.cfg`` from each chosen mirror, so
    # display names come from the upstream catalogue (e.g. ``Core
    # Release``) — the single source of truth required by invariant
    # (b).  Each subsequent mirror after the first re-links the
    # already-created media, so all best_mirrors end up wired to the
    # full set (this also closes the historic bug where only the
    # single best mirror was attached as a server).
    from ...core.media_pipeline import (
        MediaTreeAttributeError,
        MediaTreeFetchError,
        upsert_media_tree,
    )

    # Apply --no-nonfree / --no-tainted via the primitive's
    # media_filter hook.  The filter inspects the parsed
    # ``DiscoveredMedia`` from the catalogue, not a hardcoded list.
    def _wanted(m):
        if no_nonfree and m.is_nonfree:
            return False
        if no_tainted and m.is_tainted:
            return False
        # Don't pick SRPMs / debug media in autoconfig — users who
        # want them go through ``urpm media discover --sources / --debug``.
        if m.is_srpms or m.is_debug:
            return False
        # Backports / testing are noauto in catalogue and stay disabled,
        # but they end up in the DB so users can flip them on later.
        return True

    if dry_run:
        # Surface what would happen without writing to the database.
        # We do a single fetch to preview the catalogue from the
        # primary best mirror.
        from ...core.media_cfg import fetch_media_cfg, parse_media_cfg
        primary = best_mirrors[0][1].rstrip('/') + '/media/'
        try:
            content = fetch_media_cfg(primary)
        except Exception as exc:
            print(colors.error(_("Failed to fetch catalogue: {error}").format(error=exc)))
            return 1
        info, all_media = parse_media_cfg(
            content, f"{release}/{arch}/media",
        )
        wanted = [m for m in all_media if _wanted(m)]
        print(_("Dry run — would attach {n} media from {n_mirrors} mirror(s):").format(
            n=len(wanted), n_mirrors=len(best_mirrors)))
        for m in wanted:
            print(f"    {m.name} ({m.architecture})")
        return 0

    # Iterate over the best mirrors.  First call creates media +
    # links the first server; subsequent calls re-link the same
    # media to additional servers.
    added = 0
    relinked = 0
    server_count = 0

    for latency, mirror_url in best_mirrors:
        catalogue_url = mirror_url.rstrip('/') + '/media/'
        try:
            result = upsert_media_tree(
                db,
                catalogue_url,
                mode="discover",
                media_filter=_wanted,
            )
        except MediaTreeFetchError as exc:
            print(colors.warning(_("  Skipping {url}: {exc}").format(
                url=mirror_url, exc=exc)))
            continue
        except MediaTreeAttributeError as exc:
            print(colors.warning(_("  Skipping {url}: missing {field}").format(
                url=mirror_url, field=exc.field)))
            continue

        if result.server_was_created:
            server_count += 1
            print(_("  Added server: {name} ({lat:.0f}ms)").format(
                name=result.server_name, lat=latency * 1000))

        for outcome in result.outcomes:
            if outcome.action == "created":
                added += 1
            elif outcome.action == "relinked":
                relinked += 1
            elif outcome.action == "skipped":
                print(colors.warning("  " + outcome.reason))

    # Summary
    print()
    print(colors.success(_(
        "Added {servers} server(s), {added} new media, {relinked} re-linked"
    ).format(servers=server_count, added=added, relinked=relinked)))
    if added or relinked:
        print(colors.dim(_("Run 'urpm media update' to sync metadata")))

    return 0



def cmd_media_discover(args, db: 'PackageDatabase') -> int:
    """Discover and add media from a repository's media.cfg.

    Fetches ``media_info/media.cfg`` from the given URL, parses all declared
    media, and creates the corresponding database entries (server, media,
    links).  Works with official Mageia mirrors and community repositories
    (e.g. MLO).

    Enable logic (mirrors urpmi's ``needed_extra_media``):
        - Media without ``noauto`` → enabled
        - ``noauto`` nonfree → enabled if nonfree packages installed
        - ``noauto`` tainted → enabled if tainted packages installed
        - ``noauto`` 32-bit  → enabled if 32-bit packages installed
        - ``--nonfree`` / ``--no-nonfree`` override auto-detection
        - ``--tainted`` / ``--no-tainted`` override auto-detection
        - ``--enable`` forces everything on (except SRPMS/debug/testing)
        - Backports, testing, debug, SRPMS → always disabled
    """
    from .. import colors
    from ...auth.privileges import require_privileges
    from ...core.media_cfg import (
        fetch_media_cfg, parse_media_cfg, filter_media, decompose_url,
        detect_installed_categories, should_enable,
    )

    url = args.url
    dry_run = getattr(args, 'dry_run', False)
    include_srpms = getattr(args, 'sources', False)
    include_debug = getattr(args, 'debug', False)

    # Privilege check is gated on actually mutating the DB; ``--dry-run``
    # only fetches and parses media.cfg to print a preview, so it stays
    # usable unprivileged.  ``allow_no_root`` skips the check for callers
    # that operate on a foreign root (mkimage bootstrap replicating the
    # host's mgabiz media into a fresh chroot).
    if not dry_run:
        require_privileges(
            action_id="org.mageia.urpm.media-manage",
            allow_skip=getattr(args, 'allow_no_root', False),
        )

    # Parse --with / --without into per-category overrides
    with_cats = set()
    without_cats = set()
    raw_with = getattr(args, 'with_categories', None)
    raw_without = getattr(args, 'without_categories', None)
    if raw_with:
        with_cats = {c.strip().lower() for c in raw_with.split(',')}
    if raw_without:
        without_cats = {c.strip().lower() for c in raw_without.split(',')}

    enable_all = 'all' in with_cats

    # None = auto-detect, True = force on, False = force off
    force_nonfree = None
    if 'nonfree' in with_cats or enable_all:
        force_nonfree = True
    elif 'nonfree' in without_cats:
        force_nonfree = False

    force_tainted = None
    if 'tainted' in with_cats or enable_all:
        force_tainted = True
    elif 'tainted' in without_cats:
        force_tainted = False

    force_32bit = None
    if '32bit' in with_cats or enable_all:
        force_32bit = True
    elif '32bit' in without_cats:
        force_32bit = False

    # ── Fetch and parse media.cfg ────────────────────────────────────
    print(colors.info(_("Fetching media.cfg from {url}...").format(url=url)))
    try:
        content = fetch_media_cfg(url)
    except RuntimeError as e:
        print(colors.error(str(e)))
        return 1

    # First parse to get version/arch from [media_info]
    scheme, host, base_path, media_root = decompose_url(url, '', '')
    info, _unused = parse_media_cfg(content, media_root)

    if not info.version:
        print(colors.error(_("media.cfg has no version — cannot proceed")))
        return 1

    # Re-decompose with real version/arch
    scheme, host, base_path, media_root = decompose_url(
        url, info.version, info.arch)

    # Re-parse with correct media_root
    info, all_media = parse_media_cfg(content, media_root)

    # ── Filter (drop SRPMS/debug) ────────────────────────────────────
    media_list = filter_media(
        all_media,
        include_srpms=include_srpms,
        include_debug=include_debug,
    )

    if not media_list:
        print(colors.warning(_("No media found in media.cfg")))
        return 0

    # ── Detect installed categories for smart enable ─────────────────
    if not dry_run or not enable_all:
        try:
            installed = detect_installed_categories()
            if installed.nonfree:
                print(colors.dim(_("  Detected nonfree packages installed")))
            if installed.tainted:
                print(colors.dim(_("  Detected tainted packages installed")))
            if installed.has_32bit:
                print(colors.dim(_("  Detected 32-bit packages installed")))
        except Exception as e:
            logger.warning("Failed to detect installed categories: %s", e)
            installed = type('Obj', (), {
                'nonfree': False, 'tainted': False, 'has_32bit': False})()

    # ── Warn if repo version differs from local system ────────────────
    # Read the identity from the DB's own ``/etc/os-release`` (host
    # for a normal DB, chroot's own for a mkimage bootstrap where
    # ``cmd_init`` seeded a stub earlier).  This is what makes
    # ``mkimage --release 10`` from a mga9 host stop emitting a false
    # "these media are for Mageia 10, this system runs Mageia 9"
    # warning when the mga10 media are exactly what the caller asked
    # for : the chroot's seeded VERSION_ID matches info.version.
    from ...core.config import get_system_version
    local_version = get_system_version(root=db.urpm_root) or ''
    if local_version and info.version and info.version != local_version:
        print(colors.warning(
            _("Warning: these media are for Mageia {repo_ver}, "
              "this system runs Mageia {local_ver}").format(
                repo_ver=info.version, local_ver=local_version)))
        print(colors.dim(
            _("  They will only be served to LAN peers, not used locally.")))

    # ── Display plan ─────────────────────────────────────────────────
    print(colors.bold(
        _("Found {n} media for {branch} {version} ({arch}):").format(
            n=len(media_list),
            branch=info.branch or '?',
            version=info.version,
            arch=info.arch or 'multi',
        )))

    skipped_srpms = sum(1 for m in all_media if m.is_srpms) if not include_srpms else 0
    skipped_debug = sum(1 for m in all_media if m.is_debug) if not include_debug else 0

    for m in media_list:
        enabled = should_enable(
            m, installed,
            force_nonfree=force_nonfree,
            force_tainted=force_tainted,
            force_32bit=force_32bit,
            force_enable_all=enable_all,
        )
        state = _("enabled") if enabled else _("disabled")
        tag = ""
        if m.is_testing:
            tag = colors.dim(" [testing]")
        elif m.is_update:
            tag = colors.dim(" [updates]")
        marker = colors.success("  + ") if enabled else colors.dim("  - ")
        print(f"{marker}{m.name} ({m.architecture}) [{state}]{tag}")

    if skipped_srpms:
        print(colors.dim(_("  ({n} source media hidden, use --sources to include)").format(n=skipped_srpms)))
    if skipped_debug:
        print(colors.dim(_("  ({n} debug media hidden, use --debug to include)").format(n=skipped_debug)))

    if dry_run:
        print(colors.warning(_("\nDry run — no changes made")))
        return 0

    def _enabled_for(m):
        return should_enable(
            m, installed,
            force_nonfree=force_nonfree,
            force_tainted=force_tainted,
            force_32bit=force_32bit,
            force_enable_all=enable_all,
        )

    # ── GPG key import (--import-keys) ──────────────────────────────
    # Walk every enabled media, fetch its pubkey, and offer to import
    # each *unique* key once (dedup by keyid).  Community mirrors
    # usually share one key across all their channels — we still
    # probe every media in case the catalogue mixes signers.  A
    # missing / unfetchable pubkey per-media is a warning, not an
    # error : partially-signed catalogues stay usable.  Only an
    # explicit user abort at the prompt stops the discover before
    # any DB mutation.
    if getattr(args, 'import_keys', False) and scheme in ('http', 'https', 'ftp'):
        enabled_media = [m for m in media_list if _enabled_for(m)]
        if not enabled_media:
            print(colors.warning(_(
                "--import-keys: no enabled media to sample a pubkey from")))
        else:
            seen_keyids: set[str] = set()
            for m in enabled_media:
                media_url = f"{scheme}://{host}{base_path.rstrip('/')}/{m.relative_path}"
                try:
                    key_data = _fetch_media_pubkey(media_url)
                except Exception as exc:  # noqa: BLE001
                    print(colors.warning(_(
                        "  {media}: could not fetch pubkey ({error})").format(
                            media=m.name, error=exc)))
                    continue
                if not key_data:
                    print(colors.dim(_(
                        "  {media}: no pubkey published").format(media=m.name)))
                    continue
                key_info = _get_gpg_key_info(key_data)
                if not key_info:
                    print(colors.warning(_(
                        "  {media}: could not parse pubkey").format(media=m.name)))
                    continue
                keyid = key_info['keyid']
                if keyid in seen_keyids:
                    continue
                seen_keyids.add(keyid)

                print(_("\nKey advertised by {media}:").format(media=m.name))
                print(_("  Key ID:      {keyid}").format(
                    keyid=key_info.get('keyid_long', keyid)))
                if key_info.get('fingerprint'):
                    fp = key_info['fingerprint']
                    fp_formatted = ' '.join([fp[i:i+4] for i in range(0, len(fp), 4)])
                    print(_("  Fingerprint: {fingerprint}").format(
                        fingerprint=fp_formatted))
                if key_info.get('uid'):
                    print(_("  User ID:     {uid}").format(uid=key_info['uid']))
                if _is_key_in_rpm_keyring(keyid):
                    print(colors.success(_(
                        "  Key {keyid} already in keyring").format(keyid=keyid)))
                    continue
                try:
                    response = input(_("\nImport this key? [y/N] "))
                    if not confirm_yes(response):
                        print(_("Aborted"))
                        return 1
                except (KeyboardInterrupt, EOFError):
                    print(_("\nAborted"))
                    return 1
                if _import_gpg_key(key_data):
                    print(colors.success(_(
                        "  Key {keyid} imported").format(keyid=keyid)))
                else:
                    print(colors.error(_("  Failed to import key")))
                    return 1

    # ── Delegate to the canonical primitive ──────────────────────────
    # The primitive handles server upsert, per-media decision tree,
    # display-name resolution (single source of truth), invariant
    # enforcement (no orphan media, no ugly synthesized names).
    # We supply:
    #   * the already-parsed catalogue (avoids a second fetch);
    #   * a per-media enabled policy that applies smart-enable rules
    #     from detected installed categories + CLI overrides.
    from ...core.media_pipeline import (
        MediaTreeAttributeError,
        MediaTreeFetchError,
        upsert_media_tree,
    )

    try:
        result = upsert_media_tree(
            db,
            url,
            mode="discover",
            catalogue=(info, media_list),
            raw_catalogue=content,
            enabled_policy=_enabled_for,
        )
    except MediaTreeFetchError as exc:
        print(colors.error(str(exc)))
        return 1
    except MediaTreeAttributeError as exc:
        print(colors.error(_(
            "Cannot determine {field} for media — {exc}").format(
                field=exc.field, exc=exc)))
        return 1

    server = {"id": result.server_id, "name": result.server_name}
    if result.server_was_created:
        print(colors.info(_("  Server: {name} (new)").format(name=server["name"])))
    else:
        print(colors.info(_("  Server: {name} (existing)").format(name=server["name"])))

    # Surface any skipped entries so the user knows what was not
    # ingested and why.
    for outcome in result.outcomes:
        if outcome.action == "skipped":
            print(colors.error("  " + outcome.reason))

    added = sum(1 for o in result.outcomes if o.action == "created")
    existed = sum(
        1 for o in result.outcomes
        if o.action in ("noop", "relinked", "updated")
    )

    # ── Link other enabled servers (MD5 verified) ─────────────────────
    other_servers = [s for s in db.list_servers(enabled_only=True)
                     if s['id'] != server['id']]
    if other_servers and added > 0:
        from ...core.server_pool import verify_media_match
        from ...core.config import build_server_url
        linked_count = 0
        all_new_media = []
        for m in media_list:
            entry = db.get_media_by_version_arch_shortname(
                m.version, m.architecture, m.short_name)
            if entry:
                all_new_media.append(entry)
        for srv in other_servers:
            srv_url = build_server_url(srv)
            for media_entry in all_new_media:
                if db.server_media_link_exists(srv['id'], media_entry['id']):
                    continue
                if verify_media_match(srv_url, media_entry, db):
                    db.link_server_media(srv['id'], media_entry['id'])
                    linked_count += 1
        if linked_count:
            print(_("{count} additional server-media links (MD5 verified)").format(
                count=linked_count))

    # ── Summary ──────────────────────────────────────────────────────
    print(colors.success(
        _("\n{added} media added, {existed} already existed").format(
            added=added, existed=existed)))
    if added > 0:
        print(colors.dim(_("Run 'urpm media update' to sync metadata")))

    return 0


def cmd_media_add_cdrom(args, db: 'PackageDatabase') -> int:
    """Record a mounted disc as a source for the media it carries.

    No URL and no mount point are asked for.  A pressing has no stable
    location — the same disc is under ``/run/media/<user>/<label>``
    with a desktop session and on ``/mnt/cdrom`` when mounted by
    hand — so what gets stored is the disc's identity, and the mount
    is looked up again every time the disc is actually used.  All the
    operator has to do is make the disc readable, which is also the
    one thing we refuse to do for them (see
    :mod:`urpm.core.removable`).

    The media the disc carries are the ones already configured, when
    they are: a Mageia 10 DVD holds 4488 package names, all at
    versions identical to the mirror's ``Core Release``, so it is a
    cheaper origin and not a separate catalogue.  Media that do not
    exist yet are created with the mirror's own attributes, which is
    what makes this usable with no network at all and still
    convergent when mirrors are added later.
    """
    from .. import colors
    from ...auth.privileges import require_privileges
    from ...core.removable_catalogue import (
        DiscCatalogueError, attach_disc, read_catalogue,
    )
    from ...core.removable import mounted_removable

    dry_run = getattr(args, 'dry_run', False)
    if not dry_run:
        require_privileges(action_id="org.mageia.urpm.media-manage")

    mounts = mounted_removable()
    if not mounts:
        print(colors.error(_("No disc is mounted.")))
        print(colors.dim(_(
            "Insert the disc. On a desktop session it is mounted for you; "
            "otherwise mount it yourself, then run this command again.")))
        return 1

    # One disc at a time, by decision (doc/NOTES_AMOVIBLE_MEDIA.md §8):
    # Mageia ships one DVD per architecture, and urpmi's sorted
    # multi-disc claim loop is an inheritance from four-CD sets.
    catalogues = []
    for mount in mounts:
        try:
            catalogues.append(read_catalogue(mount))
        except DiscCatalogueError as exc:
            # A mounted data disc is not an error, it is just not a
            # source.  Said out loud because the operator inserted
            # *something* and is owed an explanation of why it was
            # passed over.
            print(colors.dim(_("{path}: not a Mageia media disc ({reason})")
                             .format(path=mount.path, reason=exc)))

    if not catalogues:
        print(colors.error(_("No mounted disc carries Mageia media.")))
        return 1

    if len(catalogues) > 1:
        print(colors.warning(_(
            "Several media discs are mounted; add them one at a time:")))
        for found in catalogues:
            print("  " + str(found.mount.path))
        return 1

    catalogue = catalogues[0]
    print(colors.bold(_("{label}, Mageia {version} {arch}").format(
        label=catalogue.mount.path.name,
        version=catalogue.info.version,
        arch=catalogue.info.arch)))
    for media in catalogue.media:
        print("  " + _("{name} at {path}").format(
            name=media.name,
            path=catalogue.disc_paths.get(media.section, "")))

    if dry_run:
        print(colors.dim(_("Nothing written (--dry-run).")))
        return 0

    result = attach_disc(db, catalogue)

    linked = 0
    created = 0
    for outcome in result.outcomes:
        if outcome.action == "created":
            created += 1
            print(colors.success(_("{name} created, served by this disc")
                                 .format(name=outcome.media_name)))
        elif outcome.action in ("relinked", "noop"):
            linked += 1
            print(colors.success(_("{name} is now also served by this disc")
                                 .format(name=outcome.media_name)))
        else:
            print(colors.warning(_("{name} skipped: {reason}").format(
                name=outcome.media_name, reason=outcome.reason or "")))

    if created:
        # Created media have no package metadata yet, and on the
        # offline path the disc is the only thing that can provide it.
        print(colors.dim(_("Run 'urpm media update' to read the metadata "
                           "off the disc")))
    return 0 if (linked or created) else 1
