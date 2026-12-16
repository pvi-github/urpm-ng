"""
Main CLI entry point for urpm

Provides a modern CLI with short aliases:
- urpm install / urpm i  (like rpm -i, urpmi)
- urpm erase / urpm e    (like rpm -e, urpme)
- urpm rollback / urpm r
- urpm search / urpm s / urpm query / urpm q  (like rpm -q)
- urpm history / urpm h
- urpm media / urpm m
- etc.
"""

import argparse
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .. import __version__
from ..i18n import _, ngettext
from ..core.database import PackageDatabase
from .helpers.package import (
    extract_pkg_name as _extract_pkg_name,
    extract_family as _extract_family,
    get_installed_families as _get_installed_families,
    resolve_virtual_package as _resolve_virtual_package,
)
from .helpers.debug import (
    notify_urpmd_cache_invalidate as _notify_urpmd_cache_invalidate,
)
from .helpers.kernel import (
    CONFIG_FILE,
    get_running_kernel as _get_running_kernel,
    get_root_fstype as _get_root_fstype,
    get_blacklist as _get_blacklist,
    get_redlist as _get_redlist,
    read_config as _read_config,
    write_config as _write_config,
    get_user_blacklist as _get_user_blacklist,
    get_user_redlist as _get_user_redlist,
    get_kernel_keep as _get_kernel_keep,
    is_running_kernel as _is_running_kernel,
    find_old_kernels as _find_old_kernels,
    find_faildeps as _find_faildeps,
)
from .helpers.resolver import (
    extract_version as _extract_version,
    group_by_version as _group_by_version,
    create_resolver as _create_resolver,
)
from .helpers.alternatives import (
    PreferencesMatcher,
    _resolve_with_alternatives,
    _handle_bloc_choice,
)
from .helpers.media import (
    KNOWN_VERSIONS,
    KNOWN_ARCHES,
    KNOWN_CLASSES,
    KNOWN_TYPES,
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
from .commands.cache import (
    cmd_cache_info,
    cmd_cache_clean,
    cmd_cache_flush,
    cmd_cache_rebuild,
    cmd_cache_stats,
)
from .commands.peer import cmd_peer
from .commands.config import cmd_config, cmd_key
from .commands.history import cmd_history, cmd_undo, cmd_rollback
from .commands.server import (
    cmd_server_list, cmd_server_add, cmd_server_remove,
    cmd_server_enable, cmd_server_disable, cmd_server_priority,
    cmd_server_test, cmd_server_ipmode, cmd_server_autoconfig, cmd_server_stats,
    cmd_server_status, cmd_server_unblacklist, cmd_server_ack_blacklist,
)
from .commands.mirror import (
    cmd_mirror_status, cmd_mirror_enable, cmd_mirror_disable,
    cmd_mirror_quota, cmd_mirror_disable_version, cmd_mirror_enable_version,
    cmd_mirror_clean, cmd_mirror_sync, cmd_mirror_ratelimit,
)
from .commands.media import (
    cmd_media_list, cmd_init, cmd_media_add, cmd_media_remove,
    cmd_media_enable, cmd_media_disable, cmd_media_update,
    cmd_media_import, cmd_media_set, cmd_media_seed_info,
    cmd_media_link, cmd_media_autoconfig, cmd_media_discover,
    cmd_media_add_cdrom, parse_urpmi_cfg,
)
from .commands.distupgrade import cmd_distupgrade
from .commands.recover import cmd_recover
from .commands.audit import cmd_audit
from .commands.query import (
    cmd_search, cmd_show, cmd_list, cmd_provides, cmd_whatprovides, cmd_find,
)
from .commands.install import (
    cmd_install, cmd_download,
)
from .commands.remove import (
    cmd_erase,
)
from .commands.upgrade import (
    cmd_upgrade,
)
from .commands.cleanup import (
    cmd_autoremove, cmd_mark, cmd_hold, cmd_unhold, cmd_cleandeps,
)
from .commands.skip import cmd_skip
from .commands.depends import (
    cmd_depends, cmd_rdepends, cmd_recommends, cmd_whatrecommends,
    cmd_suggests, cmd_whatsuggests, cmd_why,
)
from .commands.appstream import (
    cmd_appstream,
)
# NOTE: ``cmd_genmedia`` is imported lazily at dispatch time (see
# ``args.command == 'genmedia'`` below) — it lives in the
# ``urpm-ng-genmedia`` subpackage, which mirror-owners install
# on top of ``urpm-ng-core``.  A plain-user install without the
# genmedia sub-package must not fail to import ``urpm/cli/main``.


# Debug flag for preferences matching - set to True to enable debug output
DEBUG_PREFERENCES = False
DEBUG_MKIMAGE = False
DEBUG_BUILD = True
DEBUG_INSTALL = False


def _build_command(name: str):
    """Fetch a container verb from ``urpm-ng-build``, or say it is absent.

    The build side is a separate subpackage: it needs a container
    runtime an ordinary install has no use for.  The verbs stay listed
    in ``urpm --help`` either way, so the answer to « why does nothing
    happen » is a sentence naming the package rather than a traceback
    or a missing subcommand.

    Returns the callable, or ``None`` once the reason has been printed.
    """
    try:
        from .commands import build as _build
    except ImportError:
        from . import colors as _colors
        from ..auth.privileges import privileged_command
        print(_colors.error(_(
            "The container build tools are not installed on this system."
        )), file=sys.stderr)
        print(_("Install the urpm-ng-build subpackage:"), file=sys.stderr)
        print("  " + privileged_command('urpm install urpm-ng-build'),
              file=sys.stderr)
        return None
    return getattr(_build, name)


def check_dependencies() -> list:
    """Check that the runtime dependencies urpm truly cannot start without.

    Two hard dependencies:

    * ``python3-solv`` — libsolv bindings, no equivalent fallback exists.
    * A working zstd decompression path — exercised through
      :class:`urpm.core.compression._ZstdWrapper`, which itself tries the
      ``python3-zstandard`` cext, then its cffi backend, then
      ``zstdcat``.  We only complain if all three fail.

    Returns:
        List of ``(package_hint, purpose, detail)`` tuples for anything
        that failed.  ``detail`` carries the original exception string
        when the module was actually installed but blew up at import —
        typical case is an ABI mismatch after a ``lib64zstd1`` bump,
        which used to be reported as « missing » and sent people looking
        in the wrong direction.
    """
    missing = []

    try:
        import solv  # noqa: F401
    except ImportError as exc:
        missing.append((
            'python3-solv',
            'dependency resolution',
            str(exc) if str(exc) else None,
        ))

    try:
        from urpm.core.compression import _get_zstd
        _get_zstd()  # runs the full cext → cffi → zstdcat chain
    except ImportError as exc:
        missing.append((
            'python3-zstandard (+ python3-cffi as fallback) or zstd',
            'synthesis decompression',
            str(exc) if str(exc) else None,
        ))

    return missing


def print_missing_dependencies(missing: list):
    """Print a message that says *why* a dependency check failed."""
    print(_("ERROR: Missing or broken runtime dependencies:") + "\n",
          file=sys.stderr)
    for pkg, purpose, detail in missing:
        print(_("  - {pkg} ({purpose})").format(pkg=pkg, purpose=purpose),
              file=sys.stderr)
        if detail:
            print("      → " + detail, file=sys.stderr)
    print("\n" + _("Install with:"), file=sys.stderr)
    # Only pass the primary package name (before " (+" or " or ") to urpmi.
    def _primary(pkg_hint):
        for sep in (' (+', ' or '):
            if sep in pkg_hint:
                return pkg_hint.split(sep, 1)[0]
        return pkg_hint
    print("  urpmi {pkgs}".format(
        pkgs=' '.join(_primary(pkg) for pkg, _purpose, _detail in missing)),
        file=sys.stderr)


def print_quickstart_guide():
    """Print a quick start guide for new users with no media configured.

    Every step needs root.  Rather than hard-coding ``sudo``, which
    Mageia neither installs by default nor grants to the first user,
    each command is rendered with the escalation this machine can
    actually offer: ``sudo`` for a member of a sudoer group, ``su -c``
    otherwise.  A first-run guide that hands out a command which fails
    is worse than no guide.
    """
    from . import colors
    from ..auth.privileges import privileged_command

    print("""
{title}

{no_media}

{quickstart}

  1. {step1}
     {cmd1}

  2. {step2}
     {cmd2}

  3. {step3}
     {cmd3}

  4. {step4}
     {cmd4}

{docs}
  /usr/share/doc/urpm-ng/QUICKSTART.md

{more_help}
  urpm --help
""".format(
        title=colors.bold(_('urpm - Modern package manager for Mageia Linux')),
        no_media=colors.warning(_('No media configured yet!')),
        quickstart=colors.bold(_('Quick Start:')),
        step1=_('Import media from existing urpmi configuration:'),
        cmd1=colors.success(privileged_command('urpm media import')),
        step2=_('Or add media manually:'),
        cmd2=colors.success(
            privileged_command('urpm media add Core <mirror_url>')),
        step3=_('Start the daemon for P2P sharing and background sync:'),
        cmd3=colors.success(privileged_command('systemctl start urpmd')),
        step4=_('Install packages:'),
        cmd4=colors.success(privileged_command('urpm install <package>')),
        docs=colors.bold(_('Documentation:')),
        more_help=colors.bold(_('More help:')),
    ))


class AliasedSubParsersAction(argparse._SubParsersAction):
    """Custom action to support command aliases in argparse."""

    class _AliasedPseudoAction(argparse.Action):
        def __init__(self, name, aliases, help):
            dest = name
            if aliases:
                dest += f" ({', '.join(aliases)})"
            sup = super(AliasedSubParsersAction._AliasedPseudoAction, self)
            sup.__init__(option_strings=[], dest=dest, help=help)

    def add_parser(self, name, **kwargs):
        aliases = kwargs.pop('aliases', [])
        parser = super().add_parser(name, **kwargs)

        # Register aliases
        for alias in aliases:
            self._name_parser_map[alias] = parser

        return parser


def create_parser() -> argparse.ArgumentParser:
    """Create the main argument parser with all commands and aliases."""

    parser = argparse.ArgumentParser(
        prog='urpm',
        description=_('Modern package manager for Mageia Linux'),
        epilog=_('Use "urpm <command> --help" for command-specific help.'),
        add_help=False
    )

    parser.add_argument(
        '-h', '--help',
        action='help',
        default=argparse.SUPPRESS,
        help=_('Show this help message and exit')
    )

    parser.add_argument(
        '--version', '-V',
        action='version',
        version=f'urpm {__version__}',
        help=_("Show program's version number and exit")
    )

    parser.add_argument(
        '--verbose', '-v',
        action='store_true',
        help=_('Verbose output')
    )

    parser.add_argument(
        '--quiet', '-q',
        action='store_true',
        help=_('Quiet output')
    )

    parser.add_argument(
        '--nocolor',
        action='store_true',
        help=_('Disable colored output')
    )

    parser.add_argument(
        '--root',
        type=str,
        metavar='DIR',
        help=_('Use DIR as root for RPM install (chroot). urpm config from host system.')
    )

    parser.add_argument(
        '--urpm-root',
        type=str,
        metavar='DIR',
        dest='urpm_root',
        help=_('Use DIR as root for both urpm config and RPM install.')
    )

    parser.add_argument(
        '--rootless', '--allow-no-root',
        action='store_true',
        dest='allow_no_root',
        help=_('Run rootless : skip the euid=0 check and route rpm '
               'through ``podman unshare`` so a normal user can drive '
               'an install into a user-owned chroot (typically '
               '``--root ~/some-chroot``).  Used internally by '
               '``urpm image make`` / ``urpm build`` ; exposing it '
               'here lets you reproduce the same steps by hand for '
               'debugging or to iterate on a chroot without a full '
               'mkimage cycle.  ``--allow-no-root`` is a legacy alias '
               'kept for backward compatibility.')
    )

    # Parent parser for display options (inherited by subparsers)
    display_parent = argparse.ArgumentParser(add_help=False)
    display_parent.add_argument(
        '--json',
        action='store_true',
        help=_('JSON output for scripting')
    )
    display_parent.add_argument(
        '--flat',
        action='store_true',
        help=_('Flat output (one item per line, parsable)')
    )
    display_parent.add_argument(
        '--show-all',
        action=argparse.BooleanOptionalAction,
        default=None,
        help=_('Show all items without truncation. Defaults to the '
               '[display] show_all config key (false out of the box); '
               'pass --no-show-all to truncate again on a machine '
               'where that key is set.')
    )

    # Parent parser for debug options (inherited by install/upgrade/etc.)
    debug_parent = argparse.ArgumentParser(add_help=False)
    debug_parent.add_argument(
        '--debug',
        type=str,
        metavar='COMPONENT',
        help=_('Enable debug output (solver, tsrun, orphans, download, timing, distupgrade, all)')
    )
    debug_parent.add_argument(
        '--watched',
        type=str,
        metavar='PACKAGES',
        help=_('Watch specific packages during resolution (comma-separated)')
    )

    # Parent parser for --arch (inherited by init/download/image/media/...)
    arch_parent = argparse.ArgumentParser(add_help=False)
    arch_parent.add_argument(
        '--arch', metavar='ARCH',
        help=_('Target architecture (default: current system)'),
    )

    # Opt-in post-transaction integrity checks, shared by the three
    # verbs that change installed state.  A comma-separated selector
    # rather than one boolean flag per check, so adding a check to
    # ``urpm.core.audit`` needs no change here.  The help text lists
    # what is registered, so it stays accurate on its own.
    from ..core.audit import ALL as _CHECK_ALL, available_names
    check_parent = argparse.ArgumentParser(add_help=False)
    check_parent.add_argument(
        '--check', metavar='NAMES',
        help=_('Run integrity checks after the transaction. '
               'Comma-separated, or "{all_}". Available: {names}').format(
                   all_=_CHECK_ALL, names=', '.join(available_names())),
    )

    # Per-transaction media scoping.  Neither flag writes to the
    # database : the point is to reach into a normally-disabled media
    # for one operation without leaving it on afterwards, which today
    # takes three commands and an easily-forgotten cleanup.
    # Media are named by their short name (``core_backports``) or their
    # display name, in any case — see ``PackageDatabase.resolve_media``.
    # Where the .rpm payload is written, for this run.  Overrides the
    # ``download.payload_dir`` config key, which is the durable answer
    # for a machine whose /var is simply too small.  Only the payload
    # moves : database and media metadata stay in /var/lib/urpm.
    download_dir_parent = argparse.ArgumentParser(add_help=False)
    download_dir_parent.add_argument(
        '--download-dir', metavar='DIR',
        help=_('Write downloaded RPMs to DIR instead of the default '
               'cache. Overrides the download.payload_dir setting.'),
    )

    media_scope_parent = argparse.ArgumentParser(add_help=False)
    media_scope_parent.add_argument(
        '--enablemedia', metavar='MEDIA', action='append',
        help=_('Use a normally-disabled media for this transaction only. '
               'Repeatable, or comma-separated. The media stays disabled '
               'afterwards.'),
    )
    media_scope_parent.add_argument(
        '--disablemedia', metavar='MEDIA', action='append',
        help=_('Ignore an enabled media for this transaction only. '
               'Repeatable, or comma-separated.'),
    )

    # Register custom action for aliases
    parser.register('action', 'parsers', AliasedSubParsersAction)

    subparsers = parser.add_subparsers(
        dest='command',
        title='commands',
        metavar='<command>'
    )

    # Store parents for use by subparsers
    parser._display_parent = display_parent
    parser._debug_parent = debug_parent

    # =========================================================================
    # init - Initialize urpm setup (for bootstrap/chroot)
    # =========================================================================
    init_parser = subparsers.add_parser(
        'init',
        help=_('Initialize urpm setup (for bootstrap/chroot)'),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[arch_parent],
        description=_('''Initialize a new urpm setup with standard Mageia media.

Used for creating chroot environments or bootstrapping new systems.
Mirrors are selected from the Mageia mirror API; the [server] section
in /etc/urpm/conf.d/10-server.cfg controls geographic filtering
(country/continent whitelist/blacklist).

A release the API no longer lists, an archived one above all, is
reached by naming its tree with --distrib: the release is then read
off the URL, and no mirror is discovered or filtered.

Examples:
  urpm --urpm-root /tmp/rootfs init --release 10
  urpm --urpm-root /tmp/rootfs init --release cauldron --arch x86_64
  urpm init --mirrorlist 'https://mirrors.mageia.org/api/mageia.10.x86_64.list'
  urpm init --distrib https://mirror.example/Mageia-archive/distrib/9/x86_64
''')
    )
    init_source = init_parser.add_mutually_exclusive_group()
    init_source.add_argument(
        '--mirrorlist',
        metavar='URL',
        help=_('URL to fetch mirror list (auto-generated from --release if not provided)')
    )
    init_source.add_argument(
        '--distrib',
        metavar='URL',
        help=_('Use this distribution tree instead of discovering mirrors: '
               'the URL of the directory holding media/media_info/media.cfg, '
               'as in https://mirror.example/Mageia-archive/distrib/9/x86_64. '
               'The way in for a release the mirror API no longer lists.')
    )
    init_parser.add_argument(
        '--release',
        metavar='VERSION',
        help=_('Target Mageia version (default: detect from mirrorlist URL or system)')
    )
    init_parser.add_argument(
        '--auto', '-y',
        action='store_true',
        help=_('Non-interactive mode')
    )
    init_parser.add_argument(
        '--no-sync',
        action='store_true',
        help=_('Do not sync media after adding (just configure)')
    )

    # =========================================================================
    # cleanup - Unmount chroot filesystems
    # =========================================================================
    cleanup_parser = subparsers.add_parser(
        'cleanup',
        help=_('Unmount chroot filesystems or migrate legacy scriptlet rows'),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=_('''Cleanup tasks.

Without a flag, unmounts filesystems mounted by 'urpm init' in a
chroot (--urpm-root required).

With --legacy-scriptlets, migrates every row from the pre-v34
`history_scriptlet_output` table into `history_scriptlets`, applying
the sanitizer to their output on the way.  Idempotent.

Examples:
  urpm --urpm-root /tmp/rootfs cleanup
  urpm cleanup --legacy-scriptlets
  urpm cleanup --legacy-scriptlets --dry-run
''')
    )
    cleanup_parser.add_argument(
        '--legacy-scriptlets', action='store_true',
        help=_('Migrate history_scriptlet_output → history_scriptlets '
               '(SPEC_DISTUPGRADE §3.C)'),
    )
    cleanup_parser.add_argument(
        '--dry-run', action='store_true',
        help=_('Print what would be migrated without touching the DB'),
    )

    # =========================================================================
    # install / i
    # =========================================================================
    install_parser = subparsers.add_parser(
        'install', aliases=['i'],
        help=_('Install packages'),
        parents=[display_parent, debug_parent, arch_parent, check_parent,
                 media_scope_parent, download_dir_parent]
    )
    install_parser.add_argument(
        'packages', nargs='*',
        help=_('Package names to install (optional with --buildrequires)')
    )
    install_parser.add_argument(
        '--auto', '-y',
        action='store_true',
        help=_('No confirmation')
    )
    install_parser.add_argument(
        '--test',
        action='store_true',
        help=_('Dry run (simulation)')
    )
    install_parser.add_argument(
        '--without-recommends',
        action='store_true',
        help=_('Skip recommended packages')
    )
    install_parser.add_argument(
        '--with-suggests',
        action='store_true',
        help=_('Also install suggested packages')
    )
    install_parser.add_argument(
        '--all',
        action='store_true',
        help=_('Install for all matching families (e.g., both php8.4 and php8.5)')
    )
    install_parser.add_argument(
        '--prefer',
        type=str,
        help=_('Comma-separated preferences for alternatives (e.g., 8.5,fpm,nginx)')
    )
    install_parser.add_argument(
        '--nosignature',
        action='store_true',
        help=_('Skip GPG signature verification (not recommended)')
    )
    install_parser.add_argument(
        '--noscripts',
        action='store_true',
        help=_('Skip pre/post install scripts (for chroot/container builds)')
    )
    install_parser.add_argument(
        '--no-peers',
        action='store_true',
        help=_('Disable P2P download from LAN peers')
    )
    install_parser.add_argument(
        '--only-peers',
        action='store_true',
        help=_('Only download from LAN peers, no upstream mirrors')
    )
    install_parser.add_argument(
        '--force',
        action='store_true',
        help=_('Force install despite dependency problems or conflicts')
    )
    install_parser.add_argument(
        '--reinstall',
        action='store_true',
        help=_('Reinstall already installed packages (repair)')
    )
    install_parser.add_argument(
        '--download-only',
        action='store_true',
        help=_('Download packages to cache but do not install them')
    )
    install_parser.add_argument(
        '--nodeps',
        action='store_true',
        help=_('Skip dependency resolution (use with --download-only)')
    )
    install_parser.add_argument(
        '--buildrequires', '--builddeps', '--br', '-b',
        nargs='?',
        const='AUTO',
        metavar='SPEC_OR_SRPM',
        help=_('Install build dependencies from spec file or SRPM')
    )
    install_parser.add_argument(
        '--install-src',
        action='store_true',
        help=_('Install source RPM: extract .spec and sources to ~/rpmbuild/')
    )
    install_parser.add_argument(
        '--allow-arch',
        type=str,
        action='append',
        metavar='ARCH',
        help=_('Allow additional architectures (e.g., --allow-arch i686 for wine/steam). Can be repeated.')
    )
    install_parser.add_argument(
        '--sync', action='store_true', default=False,
        help=_('Wait for full completion including post-install triggers')
    )
    install_parser.add_argument(
        '--no-readme', action='store_true', default=False,
        dest='no_readme',
        help=_('Do not print post-install README notes '
               '(used inside mkimage / image update)')
    )
    install_parser.add_argument(
        '--config-policy',
        choices=['keep', 'replace', 'ask'],
        default='keep',
        help=_('Config file conflict policy: keep existing (default), replace with package version, or ask')
    )
    install_parser.add_argument(
        '--no-atomic',
        action='store_true',
        default=False,
        help=_("Mode best-effort : installer ce qui est possible et lister "
               "les paquets écartés avec leur raison (sortie 2 si écarts). "
               "Par défaut, install est atomique : tout ou rien.")
    )

    # =========================================================================
    # download / dl - Download packages without installing
    # =========================================================================
    download_parser = subparsers.add_parser(
        'download', aliases=['dl'],
        help=_('Download packages to cache without installing'),
        parents=[display_parent, debug_parent, arch_parent]
    )
    download_parser.add_argument(
        'packages', nargs='*',
        help=_('Package names to download (optional with --buildrequires)')
    )
    download_parser.add_argument(
        '--from-file',
        dest='from_file',
        metavar='FILE',
        help=_('Read package identifiers from FILE (one per line, blanks '
               'and lines starting with # ignored) and merge them with '
               'the positional arguments. Pair with `urpm distupgrade '
               '--export-plan` to preload a neighbour peer.'),
    )
    download_parser.add_argument(
        '--release', '-r',
        type=str,
        help=_('Target release (e.g., 10, cauldron). Downloads for this release.')
    )
    download_parser.add_argument(
        '--buildrequires', '--builddeps', '--br', '-b',
        nargs='?',
        const='AUTO',
        metavar='SPEC_OR_SRPM',
        help=_('Download build dependencies. Auto-detect .spec or specify path.')
    )
    download_parser.add_argument(
        '--auto', '-y',
        action='store_true',
        help=_('No confirmation')
    )
    download_parser.add_argument(
        '--without-recommends',
        action='store_true',
        help=_('Skip recommended packages')
    )
    download_parser.add_argument(
        '--no-peers',
        action='store_true',
        help=_('Do not use P2P downloads from peers')
    )
    download_parser.add_argument(
        '--only-peers',
        action='store_true',
        help=_('Only download from LAN peers, no upstream mirrors')
    )
    download_parser.add_argument(
        '--nodeps',
        action='store_true',
        help=_('Download only specified packages, no dependencies')
    )
    download_parser.add_argument(
        '--allow-arch',
        type=str,
        action='append',
        metavar='ARCH',
        help=_('Allow additional architectures (e.g., --allow-arch i686 for wine/steam)')
    )

    # =========================================================================
    # image / img - Container image management
    # =========================================================================
    image_parser = subparsers.add_parser(
        'image', aliases=['img'],
        help=_('Manage container images (make, update, list, delete)'),
    )
    image_subparsers = image_parser.add_subparsers(
        dest='image_command',
        metavar='<subcommand>',
    )

    # image make / m (formerly mkimage)
    image_make = image_subparsers.add_parser(
        'make', aliases=['m'],
        help=_('Create a minimal Docker/Podman image for RPM builds'),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[arch_parent],
        description=_('''Create a minimal Mageia Docker/Podman image for RPM builds.

The image contains a minimal system with urpm configured to use
the official Mageia mirrors. Use with 'urpm build' for isolated builds.

Profiles are loaded from:
  /usr/share/urpm/profiles/*.yaml (system)
  /etc/urpm/profiles/*.yaml (local additions)

Examples:
  urpm image make --release 10 --tag mageia:10-build
  urpm image make -r 10 -t mga10-build --buildrequires SPECS/foo.spec
  urpm image make -r cauldron -t mga-cauldron --profile ci
  urpm image make -r 9 -t mga9-build \\
      --distrib https://mirror.example/Mageia-archive/distrib/9/x86_64
''')
    )
    image_make.add_argument(
        '--release', '-r',
        required=True,
        help=_('Mageia release (e.g., 10, cauldron)')
    )
    image_make.add_argument(
        '--tag', '-t',
        required=True,
        help=_('Docker/Podman image tag (e.g., mageia:10-build)')
    )
    image_make.add_argument(
        '--profile',
        default='build',
        help=_('Package profile (default: build). See /usr/share/urpm/profiles/')
    )
    image_make.add_argument(
        '--packages', '-p',
        help=_('Additional packages to install (comma-separated)')
    )
    image_make.add_argument(
        '--buildrequires', '--br',
        metavar='SPEC_OR_SRPM',
        help=_('Pre-install BuildRequires from a .spec or .src.rpm file')
    )
    image_make.add_argument(
        '--runtime',
        choices=['docker', 'podman'],
        help=_('Container runtime (default: auto-detect, prefers podman)')
    )
    image_make.add_argument(
        '--keep-chroot',
        action='store_true',
        help=_('Keep temporary chroot directory after image creation')
    )
    image_make.add_argument(
        '--workdir', '-w',
        help=_('Working directory for chroot (default: ~/.cache/urpm/mkimage)')
    )
    image_make.add_argument(
        '--distrib',
        metavar='URL',
        help=_('Bootstrap phase 1 from this distribution tree instead of '
               'discovering mirrors: the URL of the directory holding '
               'media/media_info/media.cfg.  Required for a release the '
               'mirror API no longer lists, an archived one above all, '
               'since --addmedia only reaches phase 2.')
    )
    image_make.add_argument(
        '--addmedia',
        action='append',
        nargs=2,
        metavar=('NAME', 'URL'),
        default=[],
        help=_('Add a custom media in phase 2 (repeatable): --addmedia NAME URL')
    )
    image_make.add_argument(
        '--import-key',
        action='store_true',
        help=_('Automatically import GPG keys for --addmedia repositories')
    )
    image_make.add_argument(
        '--urpm-ng-source',
        choices=['auto', 'local', 'media'],
        default='auto',
        help=_('Where urpm-ng-core comes from: auto (waterfall: local '
               'match > host media), local (force a local RPM), '
               'media (force a host media).  Default: auto.'),
    )
    image_make.add_argument(
        '--urpm-ng-core',
        metavar='RPM_PATH',
        help=_('Install urpm-ng-core from this specific RPM file, '
               'overriding --urpm-ng-source and every waterfall rule.'),
    )
    image_make.add_argument(
        '--allow-disttag-mismatch',
        action='store_true',
        help=_('With --urpm-ng-source=local, accept a local RPM whose '
               'disttag doesn\'t match the target release/cauldron\'s '
               'N-1 window.  Use when you know what you\'re doing '
               '(cross-release Python noarch, etc.).'),
    )
    image_make.add_argument(
        '--forward-proxy',
        action=argparse.BooleanOptionalAction,
        default=None,
        help=_('Forward the host proxy environment (http_proxy, HTTPS_PROXY, '
               'no_proxy, all variants) into the image chroot. Defaults to '
               'the [image] forward_proxy config key (false out of the box) '
               '— the chroot otherwise runs with a hermetic environment. '
               'Turn on when the machine can only reach Mageia mirrors '
               'through an outbound HTTP proxy.'),
    )
    image_make.add_argument(
        '--exclude', '-x',
        action='append',
        default=[],
        metavar='PKG',
        help=_('Remove PKG from the finished image via '
               '``urpm erase --force --keep-orphans --sync``.  '
               'Repeatable.  Useful when a package a spec would refuse '
               'to build against ships as a hard dep of something we '
               'do want — canonical case: '
               '``--exclude python3-zstandard`` so firefox\'s mach '
               'does not trip on its own version pin against the '
               'system-installed one.'),
    )

    # image update / u
    image_update = image_subparsers.add_parser(
        'update', aliases=['u'],
        help=_('Update an existing image (sync media + upgrade packages)'),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=_('''Update a container image in-place.

Starts a temporary container, syncs media and upgrades packages,
then commits the result as the same tag (replaces the old image).

Examples:
  urpm image update mga10-build
''')
    )
    image_update.add_argument(
        'tag',
        help=_('Image tag to update')
    )
    image_update.add_argument(
        '--runtime',
        choices=['docker', 'podman'],
        help=_('Container runtime (default: auto-detect, prefers podman)')
    )
    image_update.add_argument(
        '--urpm-ng-source',
        choices=['auto', 'local', 'media'],
        default='auto',
        help=_('Where to source urpm-ng-core upgrades: auto (waterfall), '
               'local (force a local RPM), media (force a host media).  '
               'Default: auto.'),
    )
    image_update.add_argument(
        '--urpm-ng-core',
        metavar='RPM_PATH',
        help=_('Install urpm-ng-core from this specific RPM file, '
               'overriding --urpm-ng-source and every waterfall rule.'),
    )
    image_update.add_argument(
        '--allow-disttag-mismatch',
        action='store_true',
        help=_('With --urpm-ng-source=local, accept a local RPM whose '
               'disttag doesn\'t match the image\'s release/cauldron '
               'N-1 window.'),
    )

    # image list / l / ls
    image_list = image_subparsers.add_parser(
        'list', aliases=['l', 'ls'],
        help=_('List container images'),
    )
    image_list.add_argument(
        '--runtime',
        choices=['docker', 'podman'],
        help=_('Container runtime (default: auto-detect, prefers podman)')
    )

    # image delete / d / rm
    image_delete = image_subparsers.add_parser(
        'delete', aliases=['d', 'rm'],
        help=_('Delete container image(s)'),
    )
    image_delete.add_argument(
        'tags', nargs='+',
        help=_('Image tag(s) to delete')
    )
    image_delete.add_argument(
        '--force', '-f',
        action='store_true',
        help=_('Force removal')
    )
    image_delete.add_argument(
        '--runtime',
        choices=['docker', 'podman'],
        help=_('Container runtime (default: auto-detect, prefers podman)')
    )

    # mkimage kept as top-level alias for backward compatibility
    mkimage_parser = subparsers.add_parser(
        'mkimage',
        help=_('Alias for "image make" (deprecated)'),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[arch_parent],
        description=_('Deprecated: use "urpm image make" instead.\n\nSee: urpm image make --help')
    )
    mkimage_parser.add_argument('--release', '-r', required=True,
                                help=_('Mageia release'))
    mkimage_parser.add_argument('--tag', '-t', required=True,
                                help=_('Image tag'))
    mkimage_parser.add_argument('--profile', default='build',
                                help=_('Package profile'))
    mkimage_parser.add_argument('--packages', '-p',
                                help=_('Additional packages (comma-separated)'))
    mkimage_parser.add_argument('--buildrequires', '--br', metavar='SPEC_OR_SRPM',
                                help=_('Pre-install BuildRequires from .spec/.src.rpm'))
    mkimage_parser.add_argument('--runtime', choices=['docker', 'podman'],
                                help=_('Container runtime'))
    mkimage_parser.add_argument('--keep-chroot', action='store_true',
                                help=_('Keep chroot'))
    mkimage_parser.add_argument('--workdir', '-w',
                                help=_('Working directory'))
    mkimage_parser.add_argument('--distrib', metavar='URL',
                                help=_('Bootstrap phase 1 from this '
                                       'distribution tree instead of '
                                       'discovering mirrors'))
    mkimage_parser.add_argument('--addmedia', action='append', nargs=2,
                                metavar=('NAME', 'URL'), default=[],
                                help=_('Add a custom media in phase 2 (repeatable)'))
    mkimage_parser.add_argument('--import-key', action='store_true',
                                help=_('Auto-import GPG keys for --addmedia'))

    # =========================================================================
    # build - Build RPM packages in isolated container
    # =========================================================================
    build_parser = subparsers.add_parser(
        'build',
        help=_('Build RPM package(s) in isolated container'),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=_('''Build RPM packages in isolated containers.

Each build runs in a fresh container that is destroyed after completion,
ensuring a clean build environment. Media and packages are updated
automatically before building (use --no-update to skip).

Output locations:
  - .spec files: results go to workspace/RPMS/ and workspace/SRPMS/
  - .src.rpm files: results go to --output directory (default: ./build-output)

Examples:
  # Build a spec file (output to ./RPMS/ and ./SRPMS/)
  urpm build -i mageia:10-build SPECS/foo.spec

  # Build a SRPM (output to ./build-output/foo/)
  urpm build -i mageia:10-build foo-1.0-1.mga10.src.rpm

  # Build with local dependencies (e.g., libfoo built previously)
  urpm build -i mageia:10-build SPECS/bar.spec -w 'RPMS/x86_64/libfoo*.rpm'

  # Skip auto-update (image is already up to date)
  urpm build -i mageia:10-build --no-update SPECS/foo.spec
''')
    )
    build_parser.add_argument(
        'sources', nargs='+',
        help=_('Source RPM files (.src.rpm) or spec files (.spec) to build')
    )
    # Same two flags as install/upgrade, but they cannot share
    # ``media_scope_parent`` : there the identifier is resolved against
    # the host database, here it is handed to the container, which has
    # its own media and its own short names.  Distinct help text says so.
    build_parser.add_argument(
        '--enablemedia', metavar='MEDIA', action='append',
        help=_('Enable a media inside the build container for this build '
               'only. Repeatable, or comma-separated. Named as the '
               'container knows it, not the host.'),
    )
    build_parser.add_argument(
        '--disablemedia', metavar='MEDIA', action='append',
        help=_('Disable a media inside the build container for this build '
               'only. Repeatable, or comma-separated.'),
    )
    build_parser.add_argument(
        '--image', '-i',
        required=True,
        help=_('Docker/Podman image to use for builds')
    )
    build_parser.add_argument(
        '--output', '-o',
        default=None,
        help=_('Output directory for SRPM builds (default: ./build-output)')
    )
    build_parser.add_argument(
        '--with-rpms', '-w',
        action='append',
        default=[],
        metavar='PATTERN',
        help=_('Pre-install local RPMs in container before build (glob pattern, repeatable)')
    )
    build_parser.add_argument(
        '--no-update',
        action='store_true',
        help=_('Skip media sync and package update before building')
    )
    build_parser.add_argument(
        '--runtime',
        choices=['docker', 'podman'],
        help=_('Container runtime (default: auto-detect, prefers podman)')
    )
    build_parser.add_argument(
        '--parallel', '-j',
        type=int,
        default=1,
        help=_('Isolated multi-container builds (default: 1, otherwise '
               'specs chain in a single shared container).')
    )
    build_parser.add_argument(
        '--keep-container',
        action='store_true',
        help=_('Keep container after build (for debugging)')
    )
    build_parser.add_argument(
        '--subrel',
        metavar='TAG',
        help=_('Tag this build with a sub-release marker so output RPMs '
               'become NAME-VERSION-RELEASE.TAG.DIST.ARCH.rpm — useful '
               'for distinguishing third-party builds (e.g. "mlo") from '
               'the official ones in bugzilla and on package lists. '
               'Injected as %%subrel into the container build env, '
               'picked up automatically by Mageia specs using %%mkrel.')
    )
    build_parser.add_argument(
        '--rpmmacros',
        metavar='FILE',
        help=_('Inject FILE as /root/.rpmmacros inside the build container. '
               'Useful to override %%packager, %%vendor, %%dist or any other '
               'rpm macro without touching the spec. When combined with '
               '--subrel, the %%subrel line is appended last so it takes '
               'precedence.')
    )
    build_parser.add_argument(
        '--stop-on-fail',
        action='store_true',
        help=_('Stop the chain at the first failing spec instead of '
               'trying the remaining ones (default: continue).')
    )
    build_parser.add_argument(
        '--rollback-between-builds', '--rbb',
        action='store_true',
        help=_('Roll back each spec\'s BuildRequires after its build '
               'so the next spec starts from the same shared baseline. '
               'The base setup (urpm upgrade, rpm-build install) is '
               'kept — the rollback covers only per-spec deps. '
               'Off by default.')
    )
    build_parser.add_argument(
        '--build-cpus',
        type=int,
        metavar='N',
        help=_('Cap the build parallelism at N threads (translated to '
               'rpmbuild %%_smp_mflags = -jN). Default: max(1, nproc - 2), '
               'so the host keeps two cores free for interactive work. '
               'Use --full-throttle for the whole CPU.')
    )
    build_parser.add_argument(
        '--build-memory',
        metavar='SIZE',
        help=_('Cap the build container memory (e.g. 8G, 12000M, 16GB). '
               'Enforced as podman --memory / --memory-swap. Default: '
               'max(2G, MemTotal - 2G), so the host keeps ~2 GB free. '
               'Use --full-throttle to remove the cap entirely.')
    )
    build_parser.add_argument(
        '--full-throttle',
        action='store_true',
        help=_('Shortcut: no CPU cap, no memory cap. The build gets the '
               'whole host — expect it to be sluggish while running. '
               'Overrides --build-cpus and --build-memory.')
    )
    build_parser.add_argument(
        '--net-isolation',
        choices=['auto', 'strict', 'off'],
        default='auto',
        help=_('How to handle the network during the ``rpmbuild`` '
               'phase. ``auto`` (default) cuts it: the spec\'s %%prep '
               '/ %%build / %%install / %%check run under '
               '``unshare --net`` so a stray curl / pip install cannot '
               'sneak unaudited content into the final RPM, and the '
               'build falls back to an open network with a warning on '
               'a runtime that cannot isolate. ``strict`` refuses to '
               'build in that case. ``off`` leaves the network open, '
               'for specs that legitimately need it (upstream '
               'snapshots, tarball mirroring, …). Media update and '
               'BuildRequires install stay networked regardless.')
    )
    build_parser.add_argument(
        '--with-network',
        action='store_true',
        help=_('Alias for --net-isolation=off, kept for compatibility.')
    )
    build_parser.add_argument(
        '--auto', '-y',
        action='store_true',
        help=_('Answer every confirmation yes. Today that means the id '
               'delegation warning: the recommendation is still printed, '
               'the build just no longer stops to ask.')
    )
    build_parser.add_argument(
        '--nocheck',
        action='store_true',
        help=_('Skip the spec\'s %%check section entirely (passed to '
               'rpmbuild as --nocheck). All or nothing: rpmbuild has no '
               'notion of individual tests. Use when a test suite cannot '
               'pass in a rootless container — python\'s test_posix chowns '
               'to uid 2**31, which no rootless user namespace maps — or '
               'to shorten a development iteration. The package produced '
               'is untested: say so if you ship it.')
    )
    build_parser.add_argument(
        '--strict-memory',
        action='store_true',
        help=_('Tie --memory-swap to --build-memory so the container '
               'has no swap headroom (podman kills the process on '
               'reaching the RAM ceiling). Default is to leave swap '
               'unlimited — matches mock/systemd-nspawn behaviour. '
               'Use in CI where quiet swapping would masquerade as a '
               'timeout.')
    )
    build_parser.add_argument(
        '--with',
        action='append', default=[], dest='with_bconds',
        metavar='FEATURE',
        help=_('Enable a spec %%bcond, e.g. ``--with debug``. '
               'Passed to rpmbuild verbatim.  Repeatable.'),
    )
    build_parser.add_argument(
        '--without',
        action='append', default=[], dest='without_bconds',
        metavar='FEATURE',
        help=_('Disable a spec %%bcond, e.g. ``--without unified_build`` '
               'to force firefox\'s per-file translation units.  Passed '
               'to rpmbuild verbatim.  Repeatable.'),
    )

    # =========================================================================
    # genmedia - Generate media metadata (hdlist, synthesis, XML, AppStream)
    # =========================================================================
    genmedia_parser = subparsers.add_parser(
        'genmedia',
        help=_('Generate media metadata (requires the urpm-ng-genmedia sub-package)'),
        description=_(
            'Generate media metadata (hdlist, synthesis, XML, AppStream) '
            'from an RPM directory. Server-side tool: the code lives in '
            'the urpm-ng-genmedia sub-package. If it is not installed, '
            'the command prints an install hint.'),
    )
    genmedia_parser.add_argument(
        'rpms_dir',
        help=_('Directory containing *.rpm files'),
    )
    genmedia_parser.add_argument(
        '--media-info-dir', metavar='DIR',
        help=_('Output directory (default: rpms_dir/media_info)'),
    )
    genmedia_parser.add_argument(
        '--hdlist-filter', metavar='FILTER', default='.cz:gzip -9',
        help=_('Compression filter for hdlist (default: .cz:gzip -9)'),
    )
    genmedia_parser.add_argument(
        '--synthesis-filter', metavar='FILTER', default='.cz:xz -7',
        help=_('Compression filter for synthesis (default: .cz:xz -7)'),
    )
    genmedia_parser.add_argument(
        '--xml-info-filter', metavar='FILTER', default='.lzma:xz -7',
        help=_('Compression filter for XML info (default: .lzma:xz -7)'),
    )
    genmedia_parser.add_argument(
        '--no-hdlist', action='store_true',
        help=_('Do not generate hdlist.cz'),
    )
    genmedia_parser.add_argument(
        '--no-md5sum', action='store_true',
        help=_('Do not generate MD5SUM'),
    )
    genmedia_parser.add_argument(
        '--xml-info', action='store_true',
        help=_('Force generation of XML info files'),
    )
    genmedia_parser.add_argument(
        '--appstream-info', action='store_true',
        help=_('Generate AppStream metadata'),
    )
    genmedia_parser.add_argument(
        '--clean', action='store_true',
        help=_('Full rebuild (do not use incremental mode)'),
    )
    genmedia_parser.add_argument(
        '--versioned', action='store_true',
        help=_('Prefix output files with timestamp'),
    )
    genmedia_parser.add_argument(
        '--allow-empty-media', action='store_true',
        help=_('Allow empty media (no RPMs)'),
    )
    genmedia_parser.add_argument(
        '--nolock', action='store_true',
        help=_('Do not lock media_info/ directory'),
    )
    genmedia_parser.add_argument(
        '--no-bad-rpm', action='store_true',
        help=_('Skip bad RPMs instead of failing'),
    )
    genmedia_parser.add_argument(
        '--mageia-tree', action='store_true',
        help=_('Walk Mageia tree (sections/type)'),
    )
    genmedia_parser.add_argument(
        '-v', '--verbose', action='store_true',
        help=_('Verbose output'),
    )

    # =========================================================================
    # erase / e (like rpm -e, urpme)
    # =========================================================================
    erase_parser = subparsers.add_parser(
        'erase', aliases=['e'],
        help=_('Erase (remove) packages'),
        parents=[display_parent, arch_parent, check_parent]
    )
    erase_parser.add_argument(
        'packages', nargs='*',
        help=_('Package names to erase (optional with --auto-orphans)')
    )
    erase_parser.add_argument(
        '--auto', '-y',
        action='store_true',
        help=_('No confirmation')
    )
    erase_parser.add_argument(
        '--test',
        action='store_true',
        help=_('Dry run (simulation)')
    )
    erase_parser.add_argument(
        '--auto-orphans',
        action='store_true',
        help=_('Also remove orphan dependencies (implied by -y unless --keep-orphans)')
    )
    erase_parser.add_argument(
        '--keep-orphans',
        action='store_true',
        help=_('Do not remove orphan dependencies')
    )
    erase_parser.add_argument(
        '--force',
        action='store_true',
        help=_('Force erase despite dependency problems')
    )
    erase_parser.add_argument(
        '--erase-recommends',
        action='store_true',
        help=_('Also erase packages recommended by remaining packages')
    )
    erase_parser.add_argument(
        '--keep-suggests',
        action='store_true',
        help=_('Keep packages suggested by remaining packages')
    )
    erase_parser.add_argument(
        '--debug',
        choices=['solver', 'tsrun', 'all'],
        help=_('Enable debug output (solver, tsrun, all)')
    )
    erase_parser.add_argument(
        '--sync', action='store_true', default=False,
        help=_('Wait for full completion including post-install triggers')
    )

    # =========================================================================
    # distupgrade — full release-to-release migration (N → N+1)
    # =========================================================================
    distupgrade_parser = subparsers.add_parser(
        'distupgrade',
        help=_('Full release migration N → N+1 (Mageia dist-upgrade)'),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=_('''Migrate the whole system from Mageia N to N+1.

Start it and walk away: come back a few minutes, or a few tens of
minutes, later.  The system has either gone over or stopped on a clear
obstacle.

See doc/SPEC_DISTUPGRADE.md for the full contract.
'''),
        parents=[debug_parent],
    )
    distupgrade_parser.add_argument(
        '--resume', action='store_true',
        help=_('Resume a previously interrupted distupgrade'),
    )
    distupgrade_parser.add_argument(
        '--continue', dest='continue_', action='store_true',
        help=argparse.SUPPRESS,  # hidden : internal post-execvp handoff
    )
    distupgrade_parser.add_argument(
        '--abort', action='store_true',
        help=_('Abandon a running or interrupted distupgrade'),
    )
    distupgrade_parser.add_argument(
        '--to',
        help=_('Target release identity (e.g. 11, cauldron, cauldron:12)'),
    )
    distupgrade_parser.add_argument(
        '--dry-run', action='store_true',
        help=_('Run Stage 0 checks + refresh but skip Phase A upgrade '
               'and downstream mutations'),
    )
    distupgrade_parser.add_argument(
        '--show-all',
        action=argparse.BooleanOptionalAction,
        default=None,
        help=_('Show the full plan (installs, upgrades, removes, '
               'orphans...) without truncation to the first ~10 lines '
               'per bucket.  Handy on export-plan runs and for review '
               'before the Stage 2 confirmation prompt.  Defaults to '
               'the [display] show_all config key.'),
    )
    distupgrade_parser.add_argument(
        '-y', '--yes', '--auto', dest='auto', action='store_true',
        help=_('Skip the Stage 2 confirmation prompt and proceed '
               'straight to download/install'),
    )
    distupgrade_parser.add_argument(
        '--export-plan',
        metavar='FILE',
        help=_('Solve the target-release plan and write the NEVRAs to '
               'FILE (one per line), without downloading or mutating '
               'the system. Useful to preload a neighbour peer with '
               '`urpm download --from-file FILE`.'),
    )

    # =========================================================================
    # recover — reprise après crash / SIGKILL / coupure secteur
    # =========================================================================
    recover_parser = subparsers.add_parser(
        'recover',
        help=_('Reconcile transactions interrupted by crash/SIGKILL'),
    )

    # =========================================================================
    # audit
    # =========================================================================
    audit_parser = subparsers.add_parser(
        'audit',
        help=_('Report broken symlinks in system directories, '
               'grouped by owning package'),
        description=_('''Scan /usr/{lib,lib64,bin,sbin,libexec} for symlinks
whose target is missing, and group each finding by the rpm package
that owns it — reinstalling that package (``urpm i --reinstall <pkg>``)
usually restores the correct symlink.

Motivating regression : a mga9→mga10 distupgrade left
/usr/lib64/libproxy.so.1 pointing at a mga9-era name that mga10's
lib64proxy1 no longer ships. firefox died on startup with no
diagnostic short of running ldd by hand.
'''),
    )

    # =========================================================================
    # search / s / query / q
    # =========================================================================
    search_parser = subparsers.add_parser(
        'search', aliases=['s', 'query', 'q'],
        help=_('Search packages'),
        parents=[display_parent]
    )
    search_parser.add_argument(
        'pattern', nargs='?', default='',
        help=_('Search pattern (optional with --unavailable)')
    )
    search_parser.add_argument(
        '--installed',
        action='store_true',
        help=_('Search only installed packages')
    )
    search_parser.add_argument(
        '--unavailable',
        action='store_true',
        help=_('List installed packages not available in any media')
    )

    # =========================================================================
    # show / sh / info
    # =========================================================================
    show_parser = subparsers.add_parser(
        'show', aliases=['sh', 'info'],
        help=_('Show package details'),
        parents=[display_parent]
    )
    show_parser.add_argument(
        'package',
        help=_('Package name')
    )
    show_parser.add_argument(
        '--files',
        action='store_true',
        help=_('Show file list')
    )
    show_parser.add_argument(
        '--changelog',
        action='store_true',
        help=_('Show changelog')
    )

    # =========================================================================
    # list / l
    # =========================================================================
    list_parser = subparsers.add_parser(
        'list', aliases=['l'],
        help=_('List packages'),
        parents=[display_parent]
    )
    list_parser.add_argument(
        'filter',
        nargs='?',
        choices=['installed', 'available', 'updates', 'upgradable', 'all'],
        default='installed',
        help=_('Filter type (default: installed)')
    )

    # =========================================================================
    # provides / p
    # =========================================================================
    provides_parser = subparsers.add_parser(
        'provides', aliases=['p'],
        help=_('Show what a package provides'),
        parents=[display_parent]
    )
    provides_parser.add_argument(
        'package',
        help=_('Package name')
    )

    # =========================================================================
    # whatprovides / wp
    # =========================================================================
    whatprovides_parser = subparsers.add_parser(
        'whatprovides', aliases=['wp'],
        help=_('Find packages providing a capability'),
        parents=[display_parent]
    )
    whatprovides_parser.add_argument(
        'capability',
        help=_('Capability or file path to search')
    )

    # =========================================================================
    # find / f (search in files, compat with urpmf)
    # =========================================================================
    find_parser = subparsers.add_parser(
        'find', aliases=['f'],
        help=_('Find which package contains a file'),
        parents=[display_parent]
    )
    find_parser.add_argument(
        'pattern',
        help=_('File pattern')
    )
    find_parser.add_argument(
        '--available', '-a',
        action='store_true',
        help=_('Search only in available packages (default: search both)')
    )
    find_parser.add_argument(
        '--installed', '-i',
        action='store_true',
        help=_('Search only in installed packages (default: search both)')
    )
    find_parser.add_argument(
        '--all-versions',
        action='store_true',
        help=_('Show every version of every match (default: only the '
               'highest version per package, mimicking what would be '
               'installed)')
    )
    find_parser.add_argument(
        '--limit', '-l',
        type=int, default=100,
        help=_('Maximum number of results (default: 100)')
    )

    # =========================================================================
    # depends / d / requires
    # =========================================================================
    depends_parser = subparsers.add_parser(
        'depends', aliases=['d', 'requires', 'req'],
        help=_('Show package dependencies'),
    )
    depends_parser.add_argument(
        'package',
        help=_('Package name')
    )
    depends_parser.add_argument(
        '--tree',
        action='store_true',
        help=_('Show as recursive tree')
    )
    depends_parser.add_argument(
        '--all', '-a',
        action='store_true',
        help=_('Show all dependencies recursively (flat list)')
    )
    depends_parser.add_argument(
        '--legacy',
        action='store_true',
        help=_('Show raw capabilities (like urpmq)')
    )
    depends_parser.add_argument(
        '--prefer',
        type=str,
        help=_('Comma-separated list of preferences for alternatives (e.g., php8.5,nginx,fpm)')
    )
    depends_parser.add_argument(
        '--pager',
        action='store_true',
        help=_('Use pager for long output (less)')
    )
    depends_parser.add_argument(
        '--no-libs',
        action='store_true',
        help=_('Hide library packages (lib*, glibc) in tree view')
    )
    depends_parser.add_argument(
        '--depth',
        type=int,
        default=5,
        help=_('Maximum tree depth (default: 5, use --all for unlimited)')
    )
    depends_parser.add_argument(
        '--legend',
        action='store_true',
        help=_('Show symbol legend after tree display')
    )
    depends_parser.add_argument(
        '--hide-uninstalled',
        action='store_true',
        help=_('Only show dependencies that are already installed')
    )

    # =========================================================================
    # rdepends / rd / whatrequires
    # =========================================================================
    rdepends_parser = subparsers.add_parser(
        'rdepends', aliases=['rd', 'whatrequires', 'wr'],
        help=_('Show reverse dependencies'),
    )
    rdepends_parser.add_argument(
        'package',
        help=_('Package name')
    )
    rdepends_parser.add_argument(
        '--tree',
        action='store_true',
        help=_('Show as recursive tree')
    )
    rdepends_parser.add_argument(
        '--all', '-a',
        action='store_true',
        help=_('Show all reverse dependencies recursively (flat list)')
    )
    rdepends_parser.add_argument(
        '--depth',
        type=int,
        default=5,
        help=_('Maximum tree depth (default: 5, use --all for unlimited)')
    )
    rdepends_parser.add_argument(
        '--hide-uninstalled',
        action='store_true',
        help=_('Only show installed packages in tree')
    )
    rdepends_parser.add_argument(
        '--legend',
        action='store_true',
        help=_('Show symbol legend after tree display')
    )

    # =========================================================================
    # recommends
    # =========================================================================
    recommends_parser = subparsers.add_parser(
        'recommends',
        help=_('Show packages recommended by a package'),
        parents=[display_parent]
    )
    recommends_parser.add_argument(
        'package',
        help=_('Package name')
    )

    # =========================================================================
    # whatrecommends
    # =========================================================================
    whatrecommends_parser = subparsers.add_parser(
        'whatrecommends',
        help=_('Show packages that recommend a package'),
        parents=[display_parent]
    )
    whatrecommends_parser.add_argument(
        'package',
        help=_('Package name')
    )

    # =========================================================================
    # suggests
    # =========================================================================
    suggests_parser = subparsers.add_parser(
        'suggests',
        help=_('Show packages suggested by a package'),
        parents=[display_parent]
    )
    suggests_parser.add_argument(
        'package',
        help=_('Package name')
    )

    # =========================================================================
    # whatsuggests
    # =========================================================================
    whatsuggests_parser = subparsers.add_parser(
        'whatsuggests',
        help=_('Show packages that suggest a package'),
        parents=[display_parent]
    )
    whatsuggests_parser.add_argument(
        'package',
        help=_('Package name')
    )

    # =========================================================================
    # why
    # =========================================================================
    why_parser = subparsers.add_parser(
        'why',
        help=_('Explain why a package is installed'),
        parents=[display_parent]
    )
    why_parser.add_argument(
        'package',
        help=_('Package name')
    )

    # =========================================================================
    # update - metadata only (apt-style)
    # =========================================================================
    update_parser = subparsers.add_parser(
        'update',
        help=_('Update media metadata (apt-style: use "upgrade" for packages)'),
        parents=[display_parent, debug_parent]
    )
    update_parser.add_argument(
        'name', nargs='?',
        help=_('Media name to update (default: all)')
    )
    update_parser.add_argument(
        '--force', '-f',
        action='store_true',
        help=_('Re-download and re-parse even if metadata is unchanged')
    )

    # =========================================================================
    # upgrade / u
    # =========================================================================
    upgrade_parser = subparsers.add_parser(
        'upgrade', aliases=['u'],
        help=_('Upgrade packages (all if none specified)'),
        parents=[display_parent, debug_parent, arch_parent, check_parent,
                 media_scope_parent, download_dir_parent]
    )
    upgrade_parser.add_argument(
        'packages', nargs='*',
        help=_('Packages to upgrade (empty = all)')
    )
    upgrade_parser.add_argument(
        '--auto', '-y',
        action='store_true',
        help=_('No confirmation')
    )
    upgrade_parser.add_argument(
        '--download-only',
        action='store_true',
        help=_('Download packages to cache but do not install them')
    )
    upgrade_parser.add_argument(
        '--noerase-orphans',
        action='store_true',
        help=_('Keep orphaned dependencies (do not remove them)')
    )
    upgrade_parser.add_argument(
        '--test',
        action='store_true',
        help=_('Dry run - show what would be done')
    )
    upgrade_parser.add_argument(
        '--nosignature',
        action='store_true',
        help=_('Skip GPG signature verification (not recommended)')
    )
    upgrade_parser.add_argument(
        '--resume', action='store_true',
        help=_('Resume a previously interrupted upgrade (Phase D)'),
    )
    upgrade_parser.add_argument(
        '--with-recommends',
        action='store_true',
        help=_('Install recommended packages (not installed by default for upgrades)')
    )
    upgrade_parser.add_argument(
        '--with-suggests',
        action='store_true',
        help=_('Also install suggested packages')
    )
    upgrade_parser.add_argument(
        '--no-peers',
        action='store_true',
        help=_('Disable P2P download from LAN peers')
    )
    upgrade_parser.add_argument(
        '--only-peers',
        action='store_true',
        help=_('Only download from LAN peers, no upstream mirrors')
    )
    upgrade_parser.add_argument(
        '--force',
        action='store_true',
        help=_('Force upgrade despite dependency problems or conflicts')
    )
    upgrade_parser.add_argument(
        '--allow-arch',
        type=str,
        action='append',
        metavar='ARCH',
        help=_('Allow additional architectures (e.g., --allow-arch i686 for wine/steam)')
    )
    upgrade_parser.add_argument(
        '--config-policy',
        choices=['keep', 'replace', 'ask'],
        default='keep',
        help=_('Config file conflict policy: keep existing (default), replace with package version, or ask')
    )
    upgrade_parser.add_argument(
        '--sync', action='store_true', default=False,
        help=_('Wait for full completion including post-install triggers')
    )
    upgrade_parser.add_argument(
        '--atomic',
        action='store_true',
        default=False,
        help=_("Mode strict : annuler toute la transaction si un paquet ne "
               "peut pas être mis à jour. Par défaut, upgrade est best-effort : "
               "les paquets non mis à jour sont listés avec leur raison "
               "(sortie 2 si écarts). Recommandé sur serveurs.")
    )

    # =========================================================================
    # autoremove / ar
    # =========================================================================
    autoremove_parser = subparsers.add_parser(
        'autoremove', aliases=['ar'],
        help=_('Remove orphaned packages, old kernels, or failed deps'),
        parents=[display_parent]
    )
    autoremove_parser.add_argument(
        '--orphans', '-o',
        action='store_true',
        help=_('Remove orphaned packages (default if no selector)')
    )
    autoremove_parser.add_argument(
        '--kernels', '-k',
        action='store_true',
        help=_('Remove old kernels (keeps running + N recent)')
    )
    autoremove_parser.add_argument(
        '--faildeps', '-f',
        action='store_true',
        help=_('Remove orphan deps from interrupted transactions')
    )
    autoremove_parser.add_argument(
        '--all', '-a',
        action='store_true',
        help=_('All of the above')
    )
    autoremove_parser.add_argument(
        '--buildrequires', '--builddeps', '--br', '-b',
        action='store_true',
        help=_('Remove packages installed as build dependencies')
    )
    autoremove_parser.add_argument(
        '--auto', '-y',
        action='store_true',
        help=_('No confirmation')
    )
    autoremove_parser.add_argument(
        '--interactive', '-i',
        action='store_true',
        help=_('Interactive triage of orphans: keep/remove/skip per '
               'package, with categories (previous-release relics, '
               'SONAME sublibs, userland) and composable filters. '
               'Implies --orphans.')
    )
    autoremove_parser.add_argument(
        '--filter',
        action='append',
        default=[],
        metavar='EXPR',
        help=_('Filter expression for --interactive '
               '(repeatable, or comma-separated). '
               'Examples: disttag=mga9  kind=sublib  size>10M  '
               'installed<30d  name~=^lib64.*')
    )

    # =========================================================================
    # mark
    # =========================================================================
    mark_parser = subparsers.add_parser(
        'mark',
        help=_('Mark packages as manual or auto-installed'),
        parents=[display_parent]
    )
    mark_subparsers = mark_parser.add_subparsers(
        dest='mark_command',
        metavar='<subcommand>'
    )

    mark_manual = mark_subparsers.add_parser(
        'manual', aliases=['m', 'explicit'],
        help=_('Mark package as manually installed (protects from autoremove)')
    )
    mark_manual.add_argument(
        'packages', nargs='+', metavar='PACKAGE',
        help=_('Package names to mark as manual')
    )

    mark_auto = mark_subparsers.add_parser(
        'auto', aliases=['a', 'dep'],
        help=_('Mark package as auto-installed (can be autoremoved)')
    )
    mark_auto.add_argument(
        'packages', nargs='+', metavar='PACKAGE',
        help=_('Package names to mark as auto')
    )

    mark_show = mark_subparsers.add_parser(
        'show', aliases=['s', 'list'],
        help=_('Show install reason for packages')
    )
    mark_show.add_argument(
        'packages', nargs='*', metavar='PACKAGE',
        help=_('Package names to check (or all if empty)')
    )

    # =========================================================================
    # hold / unhold / skip
    #
    # Two mechanisms, two objects.  ``hold`` keeps an installed package
    # at the version it is at.  ``skip`` masks candidates from the
    # media, as if they were not declared in the synthesis, and is
    # stored in urpmi's own ``skip.list`` so both tools read the same
    # list.  That an installed and masked package stops moving is a
    # consequence, not the intention.
    #
    # One word per notion, in every message the user reads: a hold is
    # held and released, never frozen or unfrozen.  Three words for one
    # mechanism is a translator's trap and a user's.
    # =========================================================================
    hold_parser = subparsers.add_parser(
        'hold',
        help=_('Hold installed packages at the version they are at'),
        parents=[display_parent]
    )
    hold_sub = hold_parser.add_subparsers(
        dest='hold_command', metavar='<subcommand>', required=True)

    hold_add = hold_sub.add_parser(
        'add', help=_('Hold packages'), parents=[display_parent])
    hold_add.add_argument(
        'packages', nargs='+', metavar='PACKAGE',
        help=_('Installed package names to hold')
    )
    hold_add.add_argument(
        '-r', '--reason',
        help=_('Reason for holding the package')
    )

    hold_remove = hold_sub.add_parser(
        'remove', help=_('Release held packages'), parents=[display_parent])
    hold_remove.add_argument(
        'packages', nargs='+', metavar='PACKAGE',
        help=_('Package names to release')
    )

    hold_sub.add_parser(
        'list', help=_('List held packages'), parents=[display_parent])

    unhold_parser = subparsers.add_parser(
        'unhold',
        help=_('Remove hold from packages (alias of `hold remove`)'),
        parents=[display_parent]
    )
    unhold_parser.add_argument(
        'packages', nargs='+', metavar='PACKAGE',
        help=_('Package names to unhold')
    )

    skip_parser = subparsers.add_parser(
        'skip',
        help=_("Mask packages from the media, as urpmi's skip.list does"),
        parents=[display_parent]
    )
    skip_sub = skip_parser.add_subparsers(
        dest='skip_command', metavar='<subcommand>', required=True)

    for verb, helptext in (
            ('add', _('Mask packages')),
            ('remove', _('Stop masking packages')),
    ):
        sub = skip_sub.add_parser(verb, help=helptext,
                                  parents=[display_parent])
        sub.add_argument(
            'entries', nargs='+', metavar='ENTRY',
            help=_('A package name, or a regular expression between '
                   'slashes matched against name-version-release.arch')
        )
        sub.add_argument(
            '--file', metavar='PATH',
            help=_('List to edit (default: /etc/urpmi/skip.list)')
        )

    skip_list_parser = skip_sub.add_parser(
        'list', help=_('List masked entries'), parents=[display_parent])
    skip_list_parser.add_argument(
        '--file', metavar='PATH',
        help=_('List to read (default: /etc/urpmi/skip.list)')
    )

    # =========================================================================
    # media / m
    # =========================================================================
    media_parser = subparsers.add_parser(
        'media', aliases=['m'],
        help=_('Manage media sources'),
        parents=[display_parent]
    )
    media_subparsers = media_parser.add_subparsers(
        dest='media_command',
        metavar='<subcommand>'
    )

    # media list / l / ls
    media_list = media_subparsers.add_parser(
        'list', aliases=['l', 'ls'],
        help=_('List media sources')
    )
    media_list.add_argument(
        '--all', '-a',
        action='store_true',
        help=_('Show all media (including disabled)')
    )

    # media add / a
    media_add = media_subparsers.add_parser(
        'add', aliases=['a'],
        help=_('Add media source'),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=_('''Add a media source.

For official Mageia media, just provide the URL:
  urpm media add https://mirrors.mageia.org/mageia/9/x86_64/media/core/release/

For custom/third-party media, --custom auto-generates a display
name and short identifier from the URL :
  urpm media add --custom https://ftp.blogdrake.org/mageia/mageia10/free/x86_64/

Both can be overridden explicitly :
  urpm media add --custom https://example.com/repo/ --name "My Repo" --shortname myrepo
''')
    )
    media_add.add_argument('url', help=_('Media URL'))
    media_add.add_argument(
        '--name',
        help=_('Explicit display name (override auto-generation).')
    )
    media_add.add_argument(
        '--shortname',
        help=_('Explicit short identifier (override auto-generation).')
    )
    media_add.add_argument(
        '--custom',
        action='store_true',
        help=_('Add as custom media ; display name and short identifier '
               'are auto-generated from the URL unless --name / --shortname '
               'are given.')
    )
    media_add.add_argument(
        '--update',
        action='store_true',
        help=_('Mark as update media')
    )
    media_add.add_argument(
        '--disabled',
        action='store_true',
        help=_('Add as disabled')
    )
    media_add.add_argument(
        '--auto', '-y',
        action='store_true',
        help=_('Non-interactive mode (auto-confirm prompts)')
    )
    media_add.add_argument(
        '--import-key',
        action='store_true',
        help=_('Import GPG key from media')
    )
    media_add.add_argument(
        '--allow-unsigned',
        action='store_true',
        help=_('Allow unsigned packages (custom media only)')
    )
    media_add.add_argument(
        '--version',
        help=_('Target Mageia version (custom media only, e.g. 9, 10, cauldron)')
    )

    # media remove / r
    media_remove = media_subparsers.add_parser(
        'remove', aliases=['r'],
        help=_('Remove media source')
    )
    media_remove.add_argument(
        'name', nargs='*',
        help=_('Media name(s); optional when --all is passed'),
    )
    media_remove.add_argument(
        '--all',
        action='store_true',
        help=_('Remove every configured media source (asks for confirmation)'),
    )
    media_remove.add_argument(
        '--distupgraded',
        action='store_true',
        help=_('Remove every mga N media that distupgrade replaced by its '
               'mga N+1 counterpart (rows with disabled_by=distupgrade).  '
               'Orphan rows without a target counterpart are left alone.'),
    )
    media_remove.add_argument(
        '--auto', '-y',
        action='store_true',
        help=_('Skip the confirmation prompt'),
    )

    # media enable / e
    media_enable = media_subparsers.add_parser(
        'enable', aliases=['e'],
        help=_('Enable media source')
    )
    media_enable.add_argument('name', help=_('Media name'))

    # media disable / d
    media_disable = media_subparsers.add_parser(
        'disable', aliases=['d'],
        help=_('Disable media source')
    )
    media_disable.add_argument('name', help=_('Media name'))

    # media update / u
    media_update = media_subparsers.add_parser(
        'update', aliases=['u'],
        help=_('Update media metadata')
    )
    media_update.add_argument(
        'name', nargs='?',
        help=_('Media name (empty = all)')
    )
    media_update.add_argument(
        '--force', '-f',
        action='store_true',
        help=_('Re-download and re-parse even if metadata is unchanged')
    )
    media_update.add_argument(
        '--no-appstream',
        action='store_true',
        help=_('Skip AppStream metadata sync')
    )

    # media import
    media_import = media_subparsers.add_parser(
        'import',
        help=_('Import media from urpmi.cfg')
    )
    media_import.add_argument(
        'file', nargs='?',
        default='/etc/urpmi/urpmi.cfg',
        help=_('Path to urpmi.cfg (default: /etc/urpmi/urpmi.cfg)')
    )
    media_import.add_argument(
        '--replace',
        action='store_true',
        help=_('Replace existing media with same name')
    )
    media_import.add_argument(
        '--release', '-r',
        help=_('Mageia version for mirrorlist-based entries (default: /etc/mageia-release)')
    )
    media_import.add_argument(
        '--arch',
        help=_('Target architecture for mirrorlist-based entries (default: system arch)')
    )
    media_import.add_argument(
        '--auto', '-y',
        action='store_true',
        help=_('No confirmation')
    )

    # media set / s
    media_set = media_subparsers.add_parser(
        'set', aliases=['s'],
        help=_('Modify media settings')
    )
    media_set.add_argument('name', help=_('Media name'))
    media_set.add_argument(
        '--shared',
        choices=['yes', 'no'],
        help=_('Enable/disable sharing this media with peers')
    )
    media_set.add_argument(
        '--replication',
        metavar='POLICY',
        help=_('Replication policy: none, on_demand, seed')
    )
    media_set.add_argument(
        '--seeds',
        metavar='SECTIONS',
        help=_('rpmsrate sections for seed replication (comma-separated), e.g., INSTALL,CAT_PLASMA5,CAT_GNOME')
    )
    media_set.add_argument(
        '--quota',
        metavar='SIZE',
        help=_('Per-media quota (e.g., 5G, 500M)')
    )
    media_set.add_argument(
        '--retention',
        metavar='DAYS', type=int,
        help=_('Days to keep cached packages')
    )
    media_set.add_argument(
        '--priority',
        metavar='N', type=int,
        help=_('Media priority (higher = preferred)')
    )
    # ``--sync-files`` was removed in 0.7.x: files.xml.lzma now ships
    # with every ``urpm media update`` (conditional on MD5SUM), so the
    # opt-in toggle is obsolete.

    # media seed-info
    media_seed_info = media_subparsers.add_parser(
        'seed-info',
        help=_('Show seed set info for a media')
    )
    media_seed_info.add_argument(
        'name',
        help=_('Media name')
    )

    # media link
    media_link = media_subparsers.add_parser(
        'link',
        help=_('Link/unlink servers to a media'),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=_('''Link or unlink servers to a media source.

Use +server to add a server, -server to remove it.
Use +all/-all to add/remove all servers.

Examples:
  urpm media link "Core Release" +mirror1 +mirror2
  urpm media link "Core Updates" -oldserver
  urpm media link "Core Release" +newserver -oldserver
  urpm media link "Core Release" +all
  urpm media link "Core Release" -all +preferred_mirror
''')
    )
    media_link.add_argument('name', help=_('Media name'))
    media_link.add_argument(
        'changes', nargs='+', metavar='+/-server',
        help=_('Server changes: +name to add, -name to remove, +all/-all for all')
    )

    # media autoconfig / auto / ac
    media_autoconfig = media_subparsers.add_parser(
        'autoconfig', aliases=['auto', 'ac'],
        help=_('Auto-add official Mageia media for a release'),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[arch_parent],
        description=_('''Auto-configure all official Mageia media for a release.

Uses the Mageia mirror API to discover mirrors and adds all standard media:
- core/release, core/updates
- nonfree/release, nonfree/updates
- tainted/release, tainted/updates

Geographic filtering (country/continent whitelist/blacklist) is applied
from the [server] section in /etc/urpm/conf.d/10-server.cfg.

Examples:
  urpm media autoconfig --release 10 --arch x86_64
  urpm media autoconfig -r cauldron
  urpm media ac -r 10   # Short form
''')
    )
    media_autoconfig.add_argument(
        '--release', '-r',
        required=True,
        help=_('Mageia release (e.g., 10, cauldron)')
    )
    media_autoconfig.add_argument(
        '--dry-run', '-n',
        action='store_true',
        help=_('Show what would be added without making changes')
    )
    media_autoconfig.add_argument(
        '--no-nonfree',
        action='store_true',
        help=_('Skip nonfree media')
    )
    media_autoconfig.add_argument(
        '--no-tainted',
        action='store_true',
        help=_('Skip tainted media')
    )

    media_add_cdrom = media_subparsers.add_parser(
        'add-cdrom',
        help=_('Use a mounted disc as a source for the media it carries'),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=_('''Use a mounted disc as a media source.

Takes no URL and no mount point: a disc has no stable location, so what
is recorded is the disc itself and the mount is looked up again each time
it is needed.  Insert the disc, make sure it is mounted, and run:
  urpm media add-cdrom

A Mageia DVD carries the same packages as the mirrors, at the same
versions, so its trees are attached to the media already configured
rather than added again.  Media that are not configured yet are created,
which is what makes an install or an upgrade possible with no network.

  urpm media add-cdrom --dry-run    show what the disc carries, write nothing
''')
    )
    media_add_cdrom.add_argument(
        '--dry-run', '-n',
        action='store_true',
        help=_('Show what the disc carries without writing anything')
    )

    media_discover = media_subparsers.add_parser(
        'discover', aliases=['disc'],
        help=_('Discover media from a repository via media.cfg'),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=_('''Discover and add all media from a repository's media.cfg.

Fetches media_info/media.cfg from the given URL and creates all declared
media automatically.  Works with official Mageia mirrors and community
repositories (e.g. MLO).

By default, nonfree/tainted/32-bit media are auto-enabled based on what
is already installed (like urpmi).  Use --with / --without to override.

Categories: nonfree, tainted, 32bit, all

Examples:
  urpm media discover https://repository.mageialinux-online.org/9/x86_64/media/
  urpm media discover --with nonfree,tainted https://mirror.example.org/.../media/
  urpm media discover --without nonfree https://mirror.example.org/.../media/
  urpm media discover --with all https://mirror.example.org/.../media/
  urpm media disc -n https://mirror.example.org/.../media/
''')
    )
    media_discover.add_argument(
        'url',
        help=_('Media root URL (must contain media_info/media.cfg)')
    )
    media_discover.add_argument(
        '--with', dest='with_categories', metavar='CATEGORIES',
        help=_('Force-enable categories (comma-separated: nonfree,tainted,32bit,all)')
    )
    media_discover.add_argument(
        '--without', dest='without_categories', metavar='CATEGORIES',
        help=_('Force-disable categories (comma-separated: nonfree,tainted,32bit)')
    )
    media_discover.add_argument(
        '--sources',
        action='store_true',
        help=_('Include source (SRPMS) media')
    )
    media_discover.add_argument(
        '--debug',
        action='store_true',
        help=_('Include debug media')
    )
    media_discover.add_argument(
        '--dry-run', '-n',
        action='store_true',
        help=_('Show what would be added without making changes')
    )
    media_discover.add_argument(
        '--import-keys',
        action='store_true',
        help=_('Walk each discovered media, fetch its GPG pubkey, and '
               'offer to import every unique key before touching the DB')
    )

    # =========================================================================
    # server / srv
    # =========================================================================
    server_parser = subparsers.add_parser(
        'server', aliases=['srv'],
        help=_('Manage servers'),
        parents=[display_parent]
    )
    server_subparsers = server_parser.add_subparsers(
        dest='server_command',
        metavar='<subcommand>'
    )

    # server list / l / ls
    server_list = server_subparsers.add_parser(
        'list', aliases=['l', 'ls'],
        help=_('List servers')
    )
    server_list.add_argument(
        '--all', '-a',
        action='store_true',
        help=_('Show all servers (including disabled)')
    )

    # server add / a
    server_add = server_subparsers.add_parser(
        'add', aliases=['a'],
        help=_('Add a server'),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=_('''Add a mirror server.

Examples:
  urpm server add "Belnet" https://ftp.belnet.be/mageia/distrib/
  urpm server add "Local" file:///mnt/repo/
''')
    )
    server_add.add_argument('name', help=_('Server display name'))
    server_add.add_argument('url', help=_('Server base URL (https://host/path/ or file:///path/)'))
    server_add.add_argument(
        '--priority', '-p', type=int, default=50,
        help=_('Server priority (higher = preferred, default: 50)')
    )
    server_add.add_argument(
        '--disabled',
        action='store_true',
        help=_('Add as disabled')
    )
    server_add.add_argument(
        '--custom',
        action='store_true',
        help=_('Mark as non-official server')
    )

    # server remove / r / rm
    server_remove = server_subparsers.add_parser(
        'remove', aliases=['r', 'rm'],
        help=_('Remove a server')
    )
    server_remove.add_argument('name', nargs='+', help=_('Server name(s)'))

    # server enable / e
    server_enable = server_subparsers.add_parser(
        'enable', aliases=['e'],
        help=_('Enable a server')
    )
    server_enable.add_argument('name', help=_('Server name'))

    # server disable / d
    server_disable = server_subparsers.add_parser(
        'disable', aliases=['d'],
        help=_('Disable a server')
    )
    server_disable.add_argument('name', help=_('Server name'))

    # server priority
    server_priority = server_subparsers.add_parser(
        'priority',
        help=_('Set server priority')
    )
    server_priority.add_argument('name', help=_('Server name'))
    server_priority.add_argument('priority', type=int, help=_('Priority (higher = preferred)'))

    # server test / t
    server_test = server_subparsers.add_parser(
        'test', aliases=['t'],
        help=_('Test server connectivity and detect IP mode')
    )
    server_test.add_argument(
        'name', nargs='?',
        help=_('Server name (empty = test all enabled servers)')
    )

    # server ip-mode
    server_ipmode = server_subparsers.add_parser(
        'ip-mode',
        help=_('Set server IP mode manually')
    )
    server_ipmode.add_argument('name', help=_('Server name'))
    server_ipmode.add_argument(
        'mode', choices=['auto', 'ipv4', 'ipv6', 'dual'],
        help=_('IP mode: auto, ipv4, ipv6, or dual (dual = prefer ipv4)')
    )

    # server autoconfig
    server_stats = server_subparsers.add_parser(
        'stats',
        help=_('Show measured performance statistics for a server')
    )
    server_stats.add_argument('name', help=_('Server name'))

    server_status = server_subparsers.add_parser(
        'status',
        help=_('Show full status of a server including security '
               'blacklist and reputation history')
    )
    server_status.add_argument('name', help=_('Server name'))

    server_unblacklist = server_subparsers.add_parser(
        'unblacklist',
        help=_('Clear the security blacklist on a server (root, '
               'requires manual confirmation)')
    )
    server_unblacklist.add_argument('name', help=_('Server name'))

    server_ack_blacklist = server_subparsers.add_parser(
        'ack-blacklist',
        help=_('Acknowledge a blacklist alert so the persistent '
               'reminder stops nagging at every CLI invocation')
    )
    server_ack_blacklist.add_argument('name', help=_('Server name'))

    server_autoconfig = server_subparsers.add_parser(
        'autoconfig', aliases=['auto'],
        help=_('Auto-discover and add servers from Mageia mirrorlist'),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=_('''Auto-discover and add servers from the Mageia mirror API.

Geographic filtering (country/continent whitelist/blacklist) is applied
from the [server] section in /etc/urpm/conf.d/10-server.cfg.
Set auto_add = false to disable all automatic server addition.
''')
    )
    server_autoconfig.add_argument(
        '--dry-run', '-n',
        action='store_true',
        help=_('Show what would be added without making changes')
    )
    server_autoconfig.add_argument(
        '--release', '-r',
        help=_('Override detected Mageia version (e.g., 9)')
    )

    # =========================================================================
    # mirror (local package mirroring)
    # =========================================================================
    mirror_parser = subparsers.add_parser(
        'mirror',
        help=_('Manage local package mirroring'),
        aliases=['proxy'],  # backward compatibility
        parents=[display_parent]
    )
    mirror_subparsers = mirror_parser.add_subparsers(
        dest='mirror_command',
        metavar='<subcommand>'
    )

    # mirror status
    mirror_subparsers.add_parser('status', help=_('Show mirror status and quotas'))

    # mirror enable
    mirror_subparsers.add_parser('enable', help=_('Enable mirroring (serve packages to peers)'))

    # mirror disable
    mirror_subparsers.add_parser('disable', help=_('Disable mirroring'))

    # mirror quota
    mirror_quota = mirror_subparsers.add_parser('quota', help=_('Set global cache quota'))
    mirror_quota.add_argument(
        'size', nargs='?',
        help=_('Quota size (e.g., 10G, 500M) or empty to show current')
    )

    # mirror disable-version
    mirror_disable_ver = mirror_subparsers.add_parser(
        'disable-version',
        help=_('Stop serving a Mageia version to peers')
    )
    mirror_disable_ver.add_argument(
        'versions',
        help=_('Comma-separated version numbers (e.g., 8,9)')
    )

    # mirror enable-version
    mirror_enable_ver = mirror_subparsers.add_parser(
        'enable-version',
        help=_('Resume serving a Mageia version to peers')
    )
    mirror_enable_ver.add_argument(
        'versions',
        help=_('Comma-separated version numbers (e.g., 9)')
    )

    # mirror clean
    mirror_clean = mirror_subparsers.add_parser(
        'clean',
        help=_('Enforce quotas and retention policies')
    )
    mirror_clean.add_argument(
        '--dry-run', '-n', action='store_true',
        help=_('Show what would be deleted without deleting')
    )

    # mirror sync
    mirror_sync = mirror_subparsers.add_parser(
        'sync',
        help=_('Force sync according to replication policies')
    )
    mirror_sync.add_argument(
        'media', nargs='?',
        help=_('Specific media to sync (default: all with seed policy)')
    )
    mirror_sync.add_argument(
        '--latest-only', action='store_true',
        help=_('Only download latest version of each package (smaller, DVD-like)')
    )

    # mirror rate-limit
    mirror_ratelimit = mirror_subparsers.add_parser(
        'rate-limit',
        help=_('Configure rate limiting')
    )
    mirror_ratelimit.add_argument(
        'setting',
        nargs='?',
        help=_('on, off, or N/min (e.g., 60/min)')
    )

    # =========================================================================
    # cache / c
    # =========================================================================
    cache_parser = subparsers.add_parser(
        'cache', aliases=['c'],
        help=_('Manage cache'),
        parents=[display_parent]
    )
    cache_subparsers = cache_parser.add_subparsers(
        dest='cache_command',
        metavar='<subcommand>'
    )

    cache_subparsers.add_parser('info', help=_('Cache information'))

    cache_clean_parser = cache_subparsers.add_parser('clean', help=_('Clean orphan RPMs from cache'))
    cache_clean_parser.add_argument(
        '--dry-run', '-n', action='store_true',
        help=_('Show what would be removed without removing')
    )
    cache_clean_parser.add_argument(
        '--auto', '-y', action='store_true',
        help=_('Do not ask for confirmation')
    )
    cache_clean_parser.add_argument(
        '--verbose', '-v', action='store_true',
        help=_('List all orphan files')
    )

    cache_flush_parser = cache_subparsers.add_parser(
        'flush',
        help=_('Remove every cached RPM payload (keeps metadata)'))
    cache_flush_parser.add_argument(
        '--dry-run', '-n', action='store_true',
        help=_('Show what would be removed without removing'))
    cache_flush_parser.add_argument(
        '--auto', '-y', action='store_true',
        help=_('Do not ask for confirmation'))

    cache_subparsers.add_parser('rebuild', help=_('Rebuild database from synthesis files'))
    cache_subparsers.add_parser('stats', help=_('Detailed cache statistics'))

    # =========================================================================
    # history / h
    # =========================================================================
    history_parser = subparsers.add_parser(
        'history', aliases=['h'],
        help=_('Show transaction history'),
        parents=[display_parent]
    )
    history_parser.add_argument(
        'count', nargs='?', type=int, default=20,
        help=_('Number of transactions to show (default: 20)')
    )
    history_parser.add_argument(
        '--install', '-i', action='store_true',
        help=_('Show only install transactions')
    )
    history_parser.add_argument(
        '--remove', '-r', action='store_true',
        help=_('Show only remove transactions')
    )
    history_parser.add_argument(
        '--detail', '-d', type=int, metavar='ID',
        help=_('Show details of transaction ID')
    )
    history_parser.add_argument(
        '--delete', type=int, nargs='+', metavar='ID',
        help=_('Delete transaction(s) from history')
    )

    # =========================================================================
    # rollback / r
    # =========================================================================
    rollback_parser = subparsers.add_parser(
        'rollback', aliases=['r'],
        help=_('Rollback transactions: "rollback 5" (last 5), "rollback to 42" (to #42), "rollback to 26/11/2025"'),
        parents=[display_parent]
    )
    rollback_parser.add_argument(
        'args', nargs='*',
        help=_('N (last N transactions), or "to N" (to transaction #N), or "to DATE"')
    )
    rollback_parser.add_argument(
        '--auto', '-y', action='store_true',
        help=_('No confirmation')
    )

    # =========================================================================
    # undo / u
    # =========================================================================
    undo_parser = subparsers.add_parser(
        'undo',
        help=_('Undo last transaction, or a specific one'),
        parents=[display_parent]
    )
    undo_parser.add_argument(
        'transaction_id', nargs='?', type=int,
        help=_('Transaction ID to undo (default: last)')
    )
    undo_parser.add_argument(
        '--auto', '-y', action='store_true',
        help=_('No confirmation')
    )

    # =========================================================================
    # cleandeps / cd (alias for autoremove --faildeps)
    # =========================================================================
    cleandeps_parser = subparsers.add_parser(
        'cleandeps', aliases=['cd'],
        help=_('Remove orphan deps from interrupted transactions (alias: autoremove --faildeps)'),
        parents=[display_parent]
    )
    cleandeps_parser.add_argument(
        '--auto', '-y', action='store_true',
        help=_('No confirmation')
    )

    # =========================================================================
    # config - Configuration management
    # =========================================================================
    config_parser = subparsers.add_parser(
        'config', aliases=['cfg'],
        help=_('Manage urpm configuration'),
        parents=[display_parent]
    )
    config_subparsers = config_parser.add_subparsers(dest='config_cmd', metavar='COMMAND')

    # config blacklist
    blacklist_parser = config_subparsers.add_parser(
        'blacklist', aliases=['bl'],
        help=_('Manage blacklist (critical packages never removed)')
    )
    blacklist_subparsers = blacklist_parser.add_subparsers(dest='blacklist_cmd', metavar='ACTION')

    blacklist_subparsers.add_parser('list', aliases=['ls'], help=_('Show blacklist'))
    bl_add = blacklist_subparsers.add_parser('add', aliases=['a'], help=_('Add package to blacklist'))
    bl_add.add_argument('package', help=_('Package name to add'))
    bl_remove = blacklist_subparsers.add_parser('remove', aliases=['rm'], help=_('Remove package from blacklist'))
    bl_remove.add_argument('package', help=_('Package name to remove'))

    # config redlist
    redlist_parser = config_subparsers.add_parser(
        'redlist', aliases=['rl'],
        help=_('Manage redlist (packages requiring confirmation)')
    )
    redlist_subparsers = redlist_parser.add_subparsers(dest='redlist_cmd', metavar='ACTION')

    redlist_subparsers.add_parser('list', aliases=['ls'], help=_('Show redlist'))
    rl_add = redlist_subparsers.add_parser('add', aliases=['a'], help=_('Add package to redlist'))
    rl_add.add_argument('package', help=_('Package name to add'))
    rl_remove = redlist_subparsers.add_parser('remove', aliases=['rm'], help=_('Remove package from redlist'))
    rl_remove.add_argument('package', help=_('Package name to remove'))

    # config kernel-keep
    kernel_keep_parser = config_subparsers.add_parser(
        'kernel-keep', aliases=['kk'],
        help=_('Number of old kernels to keep (in addition to running)')
    )
    kernel_keep_parser.add_argument('count', nargs='?', type=int, help=_('Number of kernels to keep (show current if omitted)'))

    # config version-mode
    version_mode_parser = config_subparsers.add_parser(
        'version-mode', aliases=['vm'],
        help=_('Choose between system version and cauldron when both are enabled')
    )
    version_mode_parser.add_argument(
        'mode', nargs='?', choices=['system', 'cauldron', 'auto'],
        help=_('system=use system version, cauldron=use cauldron, auto=remove preference (show current if omitted)')
    )

    config_subparsers.add_parser(
        'show', help=_('Show effective configuration from config files')
    )

    # config gnome-auto-upgrades
    gnome_au_parser = config_subparsers.add_parser(
        'gnome-auto-upgrades', aliases=['gau'],
        help=_('Control GNOME Software automatic updates')
    )
    gnome_au_parser.add_argument(
        'auto_upgrade_value', nargs='?',
        choices=['yes', 'no', 'true', 'false', 'on', 'off'],
        help=_('yes/no (show current if omitted)')
    )

    # config discover-auto-upgrades
    discover_au_parser = config_subparsers.add_parser(
        'discover-auto-upgrades', aliases=['dau'],
        help=_('Control KDE Discover automatic updates')
    )
    discover_au_parser.add_argument(
        'auto_upgrade_value', nargs='?',
        choices=['yes', 'no', 'true', 'false', 'on', 'off'],
        help=_('yes/no (show current if omitted)')
    )

    # config packagekit-auto-upgrades
    pk_au_parser = config_subparsers.add_parser(
        'packagekit-auto-upgrades', aliases=['pau'],
        help=_('Control PackageKit offline automatic updates')
    )
    pk_au_parser.add_argument(
        'auto_upgrade_value', nargs='?',
        choices=['yes', 'no', 'true', 'false', 'on', 'off'],
        help=_('yes/no (show current if omitted)')
    )

    # config show-all
    show_all_parser = config_subparsers.add_parser(
        'show-all', aliases=['sa'],
        help=_('Print long lists whole by default ([display] show_all)')
    )
    show_all_parser.add_argument(
        'show_all_value', nargs='?',
        choices=['yes', 'no', 'true', 'false', 'on', 'off'],
        help=_('yes/no (show current if omitted)')
    )

    edit_parser = config_subparsers.add_parser(
        'edit', help=_('Edit config file with $EDITOR')
    )
    edit_parser.add_argument(
        'edit_file', nargs='?', default=None,
        help=_('Drop-in file to edit (e.g. 00-urpmi-compat); edits urpm.cfg if omitted')
    )

    # =========================================================================
    # key - GPG key management
    # =========================================================================
    key_parser = subparsers.add_parser(
        'key', aliases=['k'],
        help=_('Manage GPG keys for package verification'),
        parents=[display_parent]
    )
    key_subparsers = key_parser.add_subparsers(dest='key_cmd', metavar='COMMAND')

    key_subparsers.add_parser('list', aliases=['ls', 'l'], help=_('List installed GPG keys'))

    key_import = key_subparsers.add_parser('import', aliases=['i', 'add'], help=_('Import GPG key'))
    key_import.add_argument('keyfile', help=_('Path to key file or HTTPS URL'))

    key_remove = key_subparsers.add_parser('remove', aliases=['rm', 'del'], help=_('Remove GPG key'))
    key_remove.add_argument('keyid', help=_('Key ID to remove (e.g., 80420f66)'))

    # =========================================================================
    # system - export/import a machine's package + media/server profile
    # =========================================================================
    system_parser = subparsers.add_parser(
        'system',
        help=_('Export / import a machine profile (packages + media + servers)'),
        parents=[display_parent]
    )
    system_subparsers = system_parser.add_subparsers(
        dest='system_command',
        metavar='<subcommand>'
    )

    # system export
    system_export = system_subparsers.add_parser(
        'export',
        help=_('Write current system state to JSON')
    )
    system_export.add_argument(
        '--to', metavar='PATH',
        help=_('Destination file (default: '
               '~/system-<hostname>-<UTC-timestamp>.json)')
    )

    # system import
    system_import = system_subparsers.add_parser(
        'import',
        help=_('Reconcile this system against a profile JSON')
    )
    system_import.add_argument(
        '--from', dest='from_', metavar='PATH', required=True,
        help=_('Profile file to import')
    )
    system_import.add_argument(
        '--yes', '-y', dest='auto', action='store_true',
        help=_('Skip the confirmation prompt')
    )
    system_import.add_argument(
        '--no-backup', action='store_true',
        help=_('Skip the automatic backup of the current state')
    )
    system_import.add_argument(
        '--dry-run', action='store_true',
        help=_('Show the plan but do not apply anything')
    )
    system_import.add_argument(
        '--merge-media', action='store_true',
        help=_('Keep local media/servers not in the profile '
               '(default: replace — remove local extras)')
    )
    system_import.add_argument(
        '--force', action='store_true',
        help=_('Skip pre-flight gaps without interactive confirmation '
               '(packages in the profile that are not in the pool or '
               'not currently installed are silently dropped from the '
               'install / erase lists)')
    )
    system_import.add_argument(
        '--allow-incoherent', action='store_true',
        help=_('Reproduce the source profile literally even when it '
               'leaves kept packages with unmet deps.  Skips the '
               'dep-rescue safety net AND pushes the erase through '
               "with ``urpm erase --force`` (bypasses RPM's pre-check).  "
               'Intended for faithful bug reproduction ; the resulting '
               'system will have broken dependencies.')
    )
    system_import.add_argument(
        '--preserve-hw', action='store_true',
        help=_('Non-interactive mode : preserve hardware-specific '
               'packages (DKMS modules, X11 drivers, guest tools, '
               'firmware, microcode) even when they are absent from '
               'the source profile.  In interactive mode the same '
               'protection is already offered as a Y-default prompt ; '
               'this flag is the ``--auto`` counterpart.  Prevents '
               'the classic « cloned profile removes the target '
               'machine\'s vboxvideo / iwlwifi / nvidia driver, '
               'distupgrade brings a new kernel, no DKMS rebuild, '
               'graphics stack breaks » failure.')
    )

    # =========================================================================
    # peer - P2P peer management
    # =========================================================================
    peer_parser = subparsers.add_parser(
        'peer',
        help=_('Manage P2P peers (provenance, blacklist)'),
        parents=[display_parent]
    )
    peer_subparsers = peer_parser.add_subparsers(
        dest='peer_command',
        metavar='<subcommand>'
    )

    # peer list / ls - list known peers and their stats
    peer_list = peer_subparsers.add_parser(
        'list', aliases=['ls'],
        help=_('List peers and download statistics')
    )

    # peer downloads - list packages downloaded from peers
    peer_downloads = peer_subparsers.add_parser(
        'downloads', aliases=['dl'],
        help=_('List packages downloaded from peers')
    )
    peer_downloads.add_argument(
        'host', nargs='?',
        help=_('Filter by peer host (optional)')
    )
    peer_downloads.add_argument(
        '--limit', '-n', type=int, default=50,
        help=_('Max entries to show (default: 50)')
    )

    # peer blacklist - manage blacklist
    peer_blacklist = peer_subparsers.add_parser(
        'blacklist', aliases=['bl', 'block'],
        help=_('Blacklist a peer')
    )
    peer_blacklist.add_argument('host', help=_('Peer host to blacklist'))
    peer_blacklist.add_argument(
        '--port', '-p', type=int,
        help=_('Specific port (default: all ports)')
    )
    peer_blacklist.add_argument(
        '--reason', '-r',
        help=_('Reason for blacklisting')
    )

    # peer unblacklist - remove from blacklist
    peer_unblacklist = peer_subparsers.add_parser(
        'unblacklist', aliases=['unbl', 'unblock'],
        help=_('Remove peer from blacklist')
    )
    peer_unblacklist.add_argument('host', help=_('Peer host to unblacklist'))
    peer_unblacklist.add_argument(
        '--port', '-p', type=int,
        help=_('Specific port (default: all ports)')
    )

    # peer clean - delete files from a peer and purge records
    peer_clean = peer_subparsers.add_parser(
        'clean',
        help=_('Delete RPMs downloaded from a peer (use after blacklist)')
    )
    peer_clean.add_argument('host', help=_('Peer host to clean'))
    peer_clean.add_argument(
        '--yes', '-y',
        action='store_true',
        help=_('Do not prompt for confirmation')
    )
    peer_clean.add_argument(
        '--show-all', '-a',
        action=argparse.BooleanOptionalAction,
        default=None,
        help=_('Show all files (do not truncate list). Defaults to the '
               '[display] show_all config key.')
    )

    # =========================================================================
    # appstream
    # =========================================================================
    appstream_parser = subparsers.add_parser(
        'appstream',
        help=_('Manage AppStream metadata for software centers (Discover, GNOME Software)')
    )
    appstream_subparsers = appstream_parser.add_subparsers(
        dest='appstream_command',
        metavar='<subcommand>'
    )

    # appstream generate
    appstream_generate = appstream_subparsers.add_parser(
        'generate', aliases=['gen'],
        help=_('Generate AppStream catalog from package database')
    )
    appstream_generate.add_argument(
        '--output', '-o',
        help=_('Output file (default: /var/cache/swcatalog/xml/mageia-{version}.xml.gz)')
    )
    appstream_generate.add_argument(
        '--no-compress',
        action='store_true',
        help=_('Do not gzip the output file')
    )
    appstream_generate.add_argument(
        '--media', '-m',
        help=_('Generate for specific media only')
    )

    # appstream status
    appstream_status = appstream_subparsers.add_parser(
        'status',
        help=_('Show AppStream status for all media')
    )

    # appstream merge
    appstream_merge = appstream_subparsers.add_parser(
        'merge',
        help=_('Merge per-media AppStream files into unified catalog')
    )
    appstream_merge.add_argument(
        '--refresh', '-r',
        action='store_true',
        help=_('Also refresh system AppStream cache')
    )

    # appstream init-distro
    appstream_init = appstream_subparsers.add_parser(
        'init-distro',
        help=_('Create OS metainfo file for AppStream (required for Discover/GNOME Software)')
    )
    appstream_init.add_argument(
        '--force', '-f',
        action='store_true',
        help=_('Overwrite existing metainfo file')
    )

    # =========================================================================
    # progress
    # =========================================================================
    progress_parser = subparsers.add_parser(
        'progress',
        help=_('Show progress of background transaction'),
    )
    progress_parser.add_argument(
        '--watch', '-w', action='store_true',
        help=_('Continuously watch until completion'),
    )

    # =========================================================================
    # readme
    # =========================================================================
    readme_parser = subparsers.add_parser(
        'readme',
        help=_('Show README messages from transactions'),
    )
    readme_parser.add_argument(
        '--last', action='store_true', default=True,
        help=_('Show README from the last transaction (default)'),
    )
    readme_parser.add_argument(
        '--transaction', '-t', type=int, metavar='ID',
        help=_('Show README from a specific transaction ID'),
    )
    readme_parser.add_argument(
        '--list', '-l', action='store_true',
        help=_('List transactions that have README messages'),
    )

    return parser


# =============================================================================
# Command handlers
# =============================================================================

def cmd_not_implemented(args, db: PackageDatabase) -> int:
    """Placeholder for not yet implemented commands."""
    print(_("Command '{command}' not yet implemented").format(command=args.command))
    return 1


def _resolve_show_all(args) -> bool:
    """Whether long lists should be printed whole.

    ``--show-all`` / ``--no-show-all`` is a tri-state: ``None`` means
    the operator said nothing, in which case the ``[display] show_all``
    config key decides.  A missing config file or an unreadable one
    leaves the historical behaviour, which is to truncate.
    """
    asked = getattr(args, 'show_all', None)
    if asked is not None:
        return bool(asked)
    try:
        from ..core.settings import get_settings
        return get_settings().display.show_all
    except Exception:  # noqa: BLE001 — a broken config must not stop urpm
        return False


# =============================================================================
# Main entry point
# =============================================================================

def main(argv=None) -> int:
    """Main CLI entry point."""
    # Initialize i18n first, before any translatable output
    from urpm.i18n import init as init_i18n
    init_i18n()

    # Check required dependencies first
    missing = check_dependencies()
    if missing:
        print_missing_dependencies(missing)
        return 1

    parser = create_parser()
    # Use parse_known_args so unrecognized arguments don't trigger the
    # root parser's generic usage.  If there are leftovers, re-parse with
    # the full parser so the *subcommand* parser emits its own usage.
    args, remaining = parser.parse_known_args(argv)
    if remaining:
        # Find the subcommand parser and let it report the error
        cmd = getattr(args, 'command', None)
        if cmd:
            # Walk subparsers to find the right one
            for action in parser._subparsers._actions:
                if isinstance(action, argparse._SubParsersAction):
                    sub_parser = action._name_parser_map.get(cmd)
                    if sub_parser:
                        sub_parser.error(
                            _("unrecognized arguments: {args}").format(
                                args=' '.join(remaining)))
        # Fallback: let the root parser report
        parser.parse_args(argv)

    # Keep our own lines in order with our children's when the output
    # is a pipe.  Python buffers a redirected stdout in blocks, where a
    # container or an rpm scriptlet writes to the same descriptor
    # directly: everything urpm said then landed at the end of the file
    # in one lump, after output that happened long afterwards.  A log
    # read with ``| tee`` is how an operator reports a build, and it
    # told the story in the wrong order.  A terminal is already
    # line-buffered, so this changes nothing there.
    try:
        if not sys.stdout.isatty():
            sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError, OSError):
        # A replaced stdout that does not take reconfigure, which the
        # test suite does: nothing here is worth failing a command for.
        pass

    # Configure logging based on verbose flag
    if getattr(args, 'verbose', False):
        import logging
        logging.basicConfig(
            level=logging.DEBUG,
            format='%(name)s - %(levelname)s - %(message)s',
            stream=sys.stderr
        )

    # Initialize color support
    from . import colors
    colors.init(nocolor=getattr(args, 'nocolor', False))

    # Initialize display mode.  The effective show_all is resolved here
    # and nowhere else: a command that re-reads args.show_all would see
    # None when the flag was not passed and silently ignore the config
    # key, which is how half the commands would end up truncating while
    # the other half did not.  Commands ask display.get_show_all().
    from . import display
    if getattr(args, 'json', False):
        display.init(mode='json', show_all=True)  # JSON always shows all
    elif getattr(args, 'flat', False):
        display.init(mode='flat', show_all=True)  # Flat always shows all
    else:
        display.init(mode='columns', show_all=_resolve_show_all(args))

    # Get database path based on --urpm-root
    from ..core.config import get_db_path
    urpm_root = getattr(args, 'urpm_root', None)
    db_path = get_db_path(urpm_root=urpm_root)

    if not args.command:
        # Check if any media is configured
        try:
            db = PackageDatabase(db_path=db_path, urpm_root=urpm_root)
            media_list = db.list_media()
        except Exception:
            # Can't open database or no media - show quick start guide
            media_list = []

        if not media_list:
            # No media configured - show quick start guide
            print_quickstart_guide()
            return 0
        else:
            # Media exists - show normal help
            parser.print_help()
            return 1

    # Open database for command execution
    db = PackageDatabase(db_path=db_path, urpm_root=urpm_root)

    # SPEC_DISTUPGRADE §4.5 : universal Stage 5 post-boot fallback.
    # A distupgrade that reached Stage 4 leaves a marker.  On the
    # next `urpm` invocation post-reboot we execute any pending
    # post-boot script and clear the marker + ``.state``.  Silent if
    # the marker is absent — cheap check.  Runs *after* the DB is
    # open so ``.state`` (in the config table) is reachable.
    try:
        from ..core.distupgrade import run_stage5_if_pending
        run_stage5_if_pending(db)
    except Exception:  # noqa: BLE001
        # Never let a Stage 5 fallback failure block ordinary urpm
        # invocations.  Errors are logged inside the helper.
        pass

    # SPEC_DISTUPGRADE §4.4 : deferred cleanup of transposed old
    # media flagged ``disabled_by='pending_drop'`` at Stage 4.  Hot
    # path is a single indexed SELECT — no-op when nothing pending.
    # fcntl-serialized with urpmd's startup sweep so we don't collide.
    try:
        from ..core.deferred_cleanup import sweep_pending_drop
        sweep_pending_drop(db)
    except Exception:  # noqa: BLE001
        # Never block a normal urpm invocation on cleanup failure —
        # the pending rows stay flagged, retried at next trigger.
        pass

    # =========================================================================
    # Distupgrade mesh — refuse write commands while a distupgrade is
    # in progress or interrupted.  See SPEC_DISTUPGRADE §2.
    # The `urpm distupgrade` / `urpm recover` verbs and read-only
    # queries are exempt (they need to inspect state or resume).
    # =========================================================================
    from .helpers.distupgrade_mesh import (
        check_distupgrade_mesh, DistupgradeMeshRefusal,
    )
    _read_only_commands = {
        'search', 's', 'query', 'q',
        'show', 'sh', 'info',
        'list', 'l',
        'depends', 'deps',
        'whatrequires', 'wr',
        'whatrecommends', 'whatsuggests', 'whatprovides',
        'history', 'h',
        'rdepends', 'rdeps',
        'holds', 'hold',
        'config', 'cfg',
        'server', 'srv',
        'peer',
        'mirror', 'proxy',
        'cache', 'c',
        'readme',
        'audit',
    }
    _exempt_commands = {
        'distupgrade', 'recover',
        'init',
    }
    _escape_hatch_commands = {'install', 'i', 'erase', 'e', 'remove', 'rm'}

    def _is_escape_hatch_call(args) -> bool:
        """`install <one-pkg>` / `remove <one-pkg>` = ponctuel dépannage.

        Multi-package or `--auto` / `--all` flags disqualify.
        """
        packages = getattr(args, 'packages', None) or []
        if len(packages) != 1:
            return False
        if getattr(args, 'auto', False) or getattr(args, 'all', False):
            return False
        return True

    try:
        cmd = args.command
        if cmd in _exempt_commands:
            pass  # always allowed
        elif cmd in _read_only_commands:
            check_distupgrade_mesh(cmd, db, is_read_only=True)
        elif cmd in _escape_hatch_commands and _is_escape_hatch_call(args):
            check_distupgrade_mesh(cmd, db, is_escape_hatch=True)
        else:
            check_distupgrade_mesh(cmd, db)
    except DistupgradeMeshRefusal as refusal:
        print(colors.error(refusal.message))
        return 1

    try:
        # Route to command handler
        if args.command == 'init':
            return cmd_init(args, db)

        elif args.command == 'cleanup':
            # One verb, two unrelated jobs.  The history migration is
            # core's and must stay reachable without the container
            # tools; the chroot unmount belongs to the build side.
            # Separating them at the level of the verb belongs to the
            # history rework (doc/SPEC_REWORK_HISTORY.md).
            if getattr(args, 'legacy_scriptlets', False):
                from .commands.history import cmd_cleanup_legacy_scriptlets
                return cmd_cleanup_legacy_scriptlets(args, db)
            handler = _build_command('cmd_cleanup_chroot')
            return handler(args, db) if handler else 1

        elif args.command in ('install', 'i'):
            return cmd_install(args, db)

        elif args.command in ('download', 'dl'):
            return cmd_download(args, db)

        elif args.command in ('image', 'img'):
            if args.image_command in ('make', 'm'):
                name = 'cmd_mkimage'
            elif args.image_command in ('update', 'u'):
                name = 'cmd_image_update'
            elif args.image_command in ('list', 'l', 'ls', None):
                name = 'cmd_image_list'
            elif args.image_command in ('delete', 'd', 'rm'):
                name = 'cmd_image_delete'
            else:
                return cmd_not_implemented(args, db)
            handler = _build_command(name)
            return handler(args, db) if handler else 1

        elif args.command == 'mkimage':
            # Backward compatibility alias for 'image make'
            handler = _build_command('cmd_mkimage')
            return handler(args, db) if handler else 1

        elif args.command == 'build':
            handler = _build_command('cmd_build')
            return handler(args, db) if handler else 1

        elif args.command == 'genmedia':
            try:
                from .commands.genmedia import cmd_genmedia
            except ImportError:
                from . import colors as _colors
                print(_colors.error(_(
                    "urpm genmedia is not installed on this system."
                )), file=sys.stderr)
                from ..auth.privileges import privileged_command
                print(_(
                    "Install the urpm-ng-genmedia subpackage:"
                ), file=sys.stderr)
                print("  " + privileged_command(
                    'urpm install urpm-ng-genmedia'), file=sys.stderr)
                return 1
            return cmd_genmedia(args, db)

        elif args.command in ('erase', 'e'):
            return cmd_erase(args, db)

        elif args.command == 'update':
            # apt-style: update = metadata only
            return cmd_media_update(args, db)

        elif args.command in ('upgrade', 'u'):
            # SPEC_DISTUPGRADE §3.D TD.4 : `urpm upgrade --resume`
            # delegates to the shared recovery engine ; user-visible
            # verb stays the one they originally invoked.
            if getattr(args, 'resume', False):
                return cmd_recover(args, db)
            return cmd_upgrade(args, db)

        elif args.command in ('list', 'l'):
            return cmd_list(args, db)

        elif args.command == 'distupgrade':
            return cmd_distupgrade(args, db)
        elif args.command == 'recover':
            return cmd_recover(args, db)
        elif args.command == 'audit':
            return cmd_audit(args, db)
        elif args.command in ('search', 's', 'query', 'q'):
            return cmd_search(args, db)

        elif args.command in ('show', 'sh', 'info'):
            return cmd_show(args, db)

        elif args.command in ('media', 'm'):
            if args.media_command in ('list', 'l', 'ls', None):
                return cmd_media_list(args, db)
            elif args.media_command in ('add', 'a'):
                return cmd_media_add(args, db)
            elif args.media_command in ('remove', 'r'):
                return cmd_media_remove(args, db)
            elif args.media_command in ('enable', 'e'):
                return cmd_media_enable(args, db)
            elif args.media_command in ('disable', 'd'):
                return cmd_media_disable(args, db)
            elif args.media_command in ('update', 'u'):
                return cmd_media_update(args, db)
            elif args.media_command == 'import':
                return cmd_media_import(args, db)
            elif args.media_command in ('set', 's'):
                return cmd_media_set(args, db)
            elif args.media_command == 'seed-info':
                return cmd_media_seed_info(args, db)
            elif args.media_command == 'link':
                return cmd_media_link(args, db)
            elif args.media_command in ('autoconfig', 'auto', 'ac'):
                return cmd_media_autoconfig(args, db)
            elif args.media_command == 'add-cdrom':
                return cmd_media_add_cdrom(args, db)
            elif args.media_command in ('discover', 'disc'):
                return cmd_media_discover(args, db)
            else:
                return cmd_not_implemented(args, db)

        elif args.command in ('server', 'srv'):
            if args.server_command in ('list', 'l', 'ls', None):
                return cmd_server_list(args, db)
            elif args.server_command in ('add', 'a'):
                return cmd_server_add(args, db)
            elif args.server_command in ('remove', 'r', 'rm'):
                return cmd_server_remove(args, db)
            elif args.server_command in ('enable', 'e'):
                return cmd_server_enable(args, db)
            elif args.server_command in ('disable', 'd'):
                return cmd_server_disable(args, db)
            elif args.server_command == 'priority':
                return cmd_server_priority(args, db)
            elif args.server_command in ('test', 't'):
                return cmd_server_test(args, db)
            elif args.server_command == 'ip-mode':
                return cmd_server_ipmode(args, db)
            elif args.server_command in ('autoconfig', 'auto'):
                return cmd_server_autoconfig(args, db)
            elif args.server_command == 'stats':
                return cmd_server_stats(args, db)
            elif args.server_command == 'status':
                return cmd_server_status(args, db)
            elif args.server_command == 'unblacklist':
                return cmd_server_unblacklist(args, db)
            elif args.server_command == 'ack-blacklist':
                return cmd_server_ack_blacklist(args, db)
            else:
                return cmd_not_implemented(args, db)

        elif args.command in ('mirror', 'proxy'):
            if args.mirror_command == 'status' or args.mirror_command is None:
                return cmd_mirror_status(args, db)
            elif args.mirror_command == 'enable':
                return cmd_mirror_enable(args, db)
            elif args.mirror_command == 'disable':
                return cmd_mirror_disable(args, db)
            elif args.mirror_command == 'quota':
                return cmd_mirror_quota(args, db)
            elif args.mirror_command == 'disable-version':
                return cmd_mirror_disable_version(args, db)
            elif args.mirror_command == 'enable-version':
                return cmd_mirror_enable_version(args, db)
            elif args.mirror_command == 'clean':
                return cmd_mirror_clean(args, db)
            elif args.mirror_command == 'sync':
                return cmd_mirror_sync(args, db)
            elif args.mirror_command == 'rate-limit':
                return cmd_mirror_ratelimit(args, db)
            else:
                return cmd_not_implemented(args, db)

        elif args.command in ('cache', 'c'):
            if args.cache_command == 'info' or args.cache_command is None:
                return cmd_cache_info(args, db)
            elif args.cache_command == 'clean':
                return cmd_cache_clean(args, db)
            elif args.cache_command == 'flush':
                return cmd_cache_flush(args, db)
            elif args.cache_command == 'rebuild':
                return cmd_cache_rebuild(args, db)
            elif args.cache_command == 'stats':
                return cmd_cache_stats(args, db)
            else:
                return cmd_not_implemented(args, db)

        elif args.command in ('history', 'h'):
            return cmd_history(args, db)

        elif args.command in ('undo',):
            return cmd_undo(args, db)

        elif args.command in ('rollback', 'r'):
            return cmd_rollback(args, db)

        elif args.command in ('cleandeps', 'cd'):
            # Alias for autoremove --faildeps
            args.faildeps = True
            args.orphans = False
            args.kernels = False
            args.all = False
            return cmd_autoremove(args, db)

        elif args.command in ('autoremove', 'ar'):
            return cmd_autoremove(args, db)

        elif args.command == 'mark':
            return cmd_mark(args, db)

        elif args.command == 'hold':
            return cmd_hold(args, db)

        elif args.command == 'unhold':
            return cmd_unhold(args, db)

        elif args.command == 'skip':
            return cmd_skip(args, db)

        elif args.command in ('provides', 'p'):
            return cmd_provides(args, db)

        elif args.command in ('whatprovides', 'wp'):
            return cmd_whatprovides(args, db)

        elif args.command in ('find', 'f'):
            return cmd_find(args, db)

        elif args.command in ('depends', 'd', 'requires', 'req'):
            return cmd_depends(args, db)

        elif args.command in ('rdepends', 'rd', 'whatrequires', 'wr'):
            return cmd_rdepends(args, db)

        elif args.command == 'recommends':
            return cmd_recommends(args, db)

        elif args.command == 'whatrecommends':
            return cmd_whatrecommends(args, db)

        elif args.command == 'suggests':
            return cmd_suggests(args, db)

        elif args.command == 'whatsuggests':
            return cmd_whatsuggests(args, db)

        elif args.command == 'why':
            return cmd_why(args, db)

        elif args.command in ('config', 'cfg'):
            return cmd_config(args)

        elif args.command in ('key', 'k'):
            return cmd_key(args)

        elif args.command == 'system':
            from .commands.system import cmd_system_export, cmd_system_import
            if args.system_command == 'export':
                return cmd_system_export(args, db)
            elif args.system_command == 'import':
                return cmd_system_import(args, db)
            else:
                return cmd_not_implemented(args, db)

        elif args.command == 'peer':
            return cmd_peer(args, db)

        elif args.command == 'appstream':
            return cmd_appstream(args, db)

        elif args.command == 'progress':
            from .commands.progress import cmd_progress
            return cmd_progress(args, db)

        elif args.command == 'readme':
            from .commands.readme import cmd_readme
            return cmd_readme(args, db)

        else:
            return cmd_not_implemented(args, db)

    except KeyboardInterrupt:
        print("\n" + _("Interrupted"))
        return 130

    except Exception as e:
        if args.verbose:
            import traceback
            traceback.print_exc()
        else:
            print(_("Error: {error}").format(error=e))
        return 1

    finally:
        db.close()


if __name__ == '__main__':
    sys.exit(main())
