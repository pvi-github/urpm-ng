"""Package installation and download commands.

TODO: Add --config-policy=merge for interactive diff/merge of config files
"""

import logging
import os
import sys
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING, List, Optional

logger = logging.getLogger(__name__)

from ...i18n import _, ngettext, confirm_yes
from ...core.pseudo_media import LOCAL_RPMS
if TYPE_CHECKING:
    from ...core.database import PackageDatabase

from ..helpers.package import (
    extract_pkg_name as _extract_pkg_name,
    pick_arch_for_lookup,
    resolve_target_arch,
)
from ..helpers.debug import (
    notify_urpmd_cache_invalidate as _notify_urpmd_cache_invalidate,
)
from ..helpers.hold import confirm_hold_override
from ..helpers.resolver import (
    create_resolver as _create_resolver,
)
from ..helpers.alternatives import (
    PreferencesMatcher,
    _resolve_with_alternatives,
)
from ..helpers.package import (
    resolve_virtual_package as _resolve_virtual_package,
)

# Debug flag for install operations
DEBUG_INSTALL = False


def _apply_config_policy(rpmnew_files: List[str], policy: str) -> int:
    """Apply config policy to .rpmnew files created during this transaction.

    Args:
        rpmnew_files: List of .rpmnew file paths created during install
        policy: 'keep' (do nothing), 'replace' (use new configs), 'ask' (prompt)

    Returns:
        Number of config files processed
    """
    from .. import colors

    if policy == 'keep' or not rpmnew_files:
        return 0

    processed = 0

    for rpmnew in rpmnew_files:
        rpmnew_path = Path(rpmnew)
        if not rpmnew_path.exists():
            continue

        original = rpmnew_path.with_suffix('')  # Remove .rpmnew suffix
        rpmold = Path(str(original) + '.rpmold')

        if policy == 'replace':
            try:
                if original.exists():
                    original.rename(rpmold)
                rpmnew_path.rename(original)
                processed += 1
            except OSError as e:
                print(colors.warning("  " + _("Config: failed to replace {path}: {error}").format(path=original, error=e)))

        elif policy == 'ask':
            print("\n  " + _("Config conflict: {path}").format(path=original))
            print("    " + _("[k] Keep existing (new saved as .rpmnew)"))
            print("    " + _("[r] Replace with new (old saved as .rpmold)"))
            print("    " + _("[d] Show diff"))

            while True:
                choice = input(_("  Choice [k/r/d]: ")).strip().lower()
                if choice == 'k':
                    break
                elif choice == 'r':
                    try:
                        if original.exists():
                            original.rename(rpmold)
                        rpmnew_path.rename(original)
                        processed += 1
                    except OSError as e:
                        print(colors.warning("  " + _("Failed to replace: {error}").format(error=e)))
                    break
                elif choice == 'd':
                    subprocess.run(['diff', '-u', str(original), str(rpmnew_path)])
                else:
                    print(_("  Invalid choice"))

    if processed > 0 and policy == 'replace':
        print("  " + ngettext("{count} config file updated (old saved as .rpmold)", "{count} config files updated (old saved as .rpmold)", processed).format(count=processed))

    return processed


def _fetch_remote_rpm(url: str) -> Optional[Path]:
    """Fetch an ``.rpm`` named by a URL, or report why not.

    The file lands in the standalone download directory, outside the
    media tree: it belongs to no medium, and dropping it into one would
    leave that medium's cache holding a file its mirror never served.

    A one-line progress readout, because these are packages and a
    hundred megabytes of silence reads like a hang.

    Args:
        url: ``http``, ``https`` or ``ftp`` URL ending in ``.rpm``.

    Returns:
        The path on success, ``None`` after printing the reason.
    """
    from .. import colors
    from ...core.download import fetch_standalone_rpm
    from ..display import format_size

    name = url.rsplit('/', 1)[-1]
    print(_("Fetching {name}...").format(name=name))

    def progress(done: int, total: int) -> None:
        if total > 0:
            print(f"\r\033[K  {format_size(done)} / {format_size(total)}"
                  f" ({done * 100 // total}%)", end='', flush=True)
        else:
            print(f"\r\033[K  {format_size(done)}", end='', flush=True)

    path, reason = fetch_standalone_rpm(url, progress_callback=progress)
    print()

    if path is None:
        print(colors.error(
            _("Error: could not fetch {url}: {reason}").format(
                url=url, reason=reason)))
        return None
    return path


def _newer_in_media_than_installed(candidate: dict, root: str):
    """``(installed_evr, candidate_evr)`` when the media holds the newer one.

    ``None`` when the package is not installed at all, or when what is
    installed is already at least as new as *candidate*.  The installed
    side is the highest of every copy on the machine, so the answer only
    comes back when the candidate beats all of them: a package installed
    for two architectures must not look held back because one of them is
    older.

    Ordered by :func:`rpm.labelCompare`, never by string order, which is
    what keeps ``1.10`` above ``1.9``.
    """
    import rpm

    from ...core.rpmdb import query_by_name
    from ...core.resolution.depmatch import evr_tuple
    from ..helpers.alternatives import rpm_version_order

    installed = query_by_name(candidate['name'], root)
    if not installed:
        return None

    epoch = candidate.get('epoch', 0) or 0
    candidate_evr = (
        f"{epoch}:{candidate['version']}-{candidate['release']}" if epoch
        else f"{candidate['version']}-{candidate['release']}")
    highest = sorted((pkg.evr for pkg in installed),
                     key=rpm_version_order())[-1]

    if rpm.labelCompare(evr_tuple(candidate_evr), evr_tuple(highest)) > 0:
        return highest, candidate_evr
    return None


def cmd_install(args, db: 'PackageDatabase') -> int:
    """Handle install command."""
    from ...core.resolver import Resolver, Resolution, format_size, set_solver_debug, PackageAction, TransactionType
    from ...core.operations import PackageOperations, InstallOptions
    from ...core.background_install import (
        check_background_error, clear_background_error,
    )
    from .. import colors
    from ..helpers.security import emit_blacklist_alert_if_any

    # Re-display the security banner at every privileged invocation
    # while a blacklist is unresolved (bug #3 iteration B): the user
    # may have scrolled past the original alert at install time, or
    # the alert was set by an ``urpmd`` background run.
    emit_blacklist_alert_if_any(db)

    # Set up debug if requested
    _debug = getattr(args, 'debug', None) or ''
    _debug_parts = {d.strip() for d in _debug.split(',')} if _debug else set()
    if 'all' in _debug_parts:
        _debug_parts.update(('solver', 'tsrun', 'timing'))
    debug_solver = 'solver' in _debug_parts
    debug_timing = 'timing' in _debug_parts
    watched_pkgs = getattr(args, 'watched', None)
    if watched_pkgs:
        watched_pkgs = [p.strip() for p in watched_pkgs.split(',')]
    if debug_solver or watched_pkgs or debug_timing:
        set_solver_debug(enabled=debug_solver, watched=watched_pkgs,
                         timing=debug_timing)
    if 'tsrun' in _debug_parts:
        from ...core.transaction_queue import set_tsrun_debug
        set_tsrun_debug(enabled=True)

    # Check for previous background install errors
    prev_error = check_background_error()
    if prev_error:
        print(colors.warning(_("Warning: Previous background operation had an error:")))
        print(colors.warning(f"  {prev_error}"))
        print(colors.dim(_("  (This message will not appear again)")))
        clear_background_error()

    # Check --nodeps flag.  Legitimate use case for both install and
    # download paths -- ``rpm -i --nodeps`` has always been supported;
    # the install path below (search for ``if nodeps:``) builds the
    # action list without a solver pass, mirroring that semantic.
    # Print a warning so the operator can't miss what they asked for.
    nodeps = getattr(args, 'nodeps', False)
    download_only = getattr(args, 'download_only', False)
    if nodeps:
        print(colors.warning(_(
            "  --nodeps: dependency resolution skipped"
            " (installing exactly the requested packages)")))

    # Check root privileges early (unless allowed to skip for mkimage)
    from ...auth.privileges import require_privileges
    allow_no_root = getattr(args, 'allow_no_root', False)
    if not download_only and not allow_no_root:
        require_privileges(action_id="org.mageia.urpm.install")

    # Handle --buildrequires option (install build dependencies from spec/SRPM)
    builddeps = getattr(args, 'buildrequires', None)
    if builddeps:
        from ...core.buildrequires import get_buildrequires, list_specs_in_workdir, rpm_dep_to_solver_format

        try:
            if builddeps == 'AUTO':
                # Auto-detect mode
                specs = list_specs_in_workdir()
                if len(specs) > 1:
                    print(colors.info(_("Multiple .spec files found:")))
                    for i, spec in enumerate(specs, 1):
                        print(f"  {i}. {spec.name}")
                    if getattr(args, 'auto', False):
                        print(colors.error(_("Error: Multiple .spec files found. Specify which one to use.")))
                        return 1
                    try:
                        choice = input(_("Select spec file (number): ")).strip()
                        idx = int(choice) - 1
                        if 0 <= idx < len(specs):
                            builddeps = str(specs[idx])
                        else:
                            print(colors.error(_("Invalid choice")))
                            return 1
                    except (ValueError, KeyboardInterrupt):
                        print(_("\nAborted."))
                        return 1
                else:
                    builddeps = 'AUTO'

            target = None if builddeps == 'AUTO' else builddeps
            # If target is a package name (not a file path), try to find
            # the .src.rpm in configured media
            if target and not Path(target).exists():
                resolved = _resolve_srpm_path(target, db)
                if resolved:
                    target = str(resolved)
            reqs, source = get_buildrequires(target)
            print(colors.info(_("Build dependencies from: {source}").format(source=source)))
            print("  " + _("Found {count} BuildRequires").format(count=len(reqs)))

            if not reqs:
                print(colors.info(_("Spec has no BuildRequires — nothing to install.")))
                return 0

            # Replace packages list with build requirements (convert to solver format)
            args.packages = [rpm_dep_to_solver_format(req) for req in reqs]

        except FileNotFoundError as e:
            print(colors.error(_("Error: {error}").format(error=e)))
            return 1
        except ValueError as e:
            print(colors.error(_("Error: {error}").format(error=e)))
            return 1

    # Handle --install-src option (extract source RPM to ~/rpmbuild/)
    install_src = getattr(args, 'install_src', False)
    if install_src:
        if not args.packages:
            print(colors.error(_("Error: No packages specified")))
            print(_("Usage: urpm install --install-src <srpm_file_or_package_name>"))
            return 1
        return _install_src(args, db)

    # Check that we have something to install
    if not args.packages and not builddeps:
        print(colors.error(_("Error: No packages specified")))
        print(_("Usage: urpm install <packages> or urpm install --buildrequires <spec>"))
        return 1

    # Separate local RPM files from package names
    from ...core.rpm import (
        is_local_rpm, is_remote_rpm, local_rpm_path, read_rpm_header,
    )
    from ...core.download import verify_rpm_signature

    local_rpm_paths = []
    local_rpm_infos = []
    package_names = []
    verify_sigs = not getattr(args, 'nosignature', False)

    for pkg in args.packages:
        if is_remote_rpm(pkg):
            path = _fetch_remote_rpm(pkg)
            if path is None:
                return 1
        elif is_local_rpm(pkg):
            path = local_rpm_path(pkg)
            if not path.exists():
                print(colors.error(_("Error: file not found: {path}").format(path=pkg)))
                return 1
        else:
            package_names.append(pkg)
            continue

        # From here a fetched RPM is treated exactly like one that was
        # already on disk: same header read, same signature check.  That
        # is the whole point of fetching it first rather than teaching
        # the resolver about URLs.
        info = read_rpm_header(path)
        if not info:
            print(colors.error(_("Error: cannot read RPM file: {path}").format(path=pkg)))
            return 1
        if verify_sigs:
            valid, error = verify_rpm_signature(path)
            if not valid:
                print(colors.error(_("Error: signature verification failed for {path}").format(path=pkg)))
                print(colors.error(f"  {error}"))
                print(colors.dim(_("  Use --nosignature to skip verification (not recommended)")))
                return 1
        local_rpm_paths.append(str(path.resolve()))
        local_rpm_infos.append(info)

    # Scan directories of local RPMs for sibling packages (potential dependencies)
    # Also scan sibling architecture directories (e.g., ../x86_64/, ../noarch/)
    sibling_rpm_infos = []
    if local_rpm_paths:
        scanned_dirs = set()
        explicit_paths = set(local_rpm_paths)
        for rpm_path in local_rpm_paths:
            parent_dir = Path(rpm_path).parent
            # Collect directories to scan: current + sibling arch dirs
            dirs_to_scan = [parent_dir]
            # Check if parent looks like RPMS/<arch>/ structure
            grandparent = parent_dir.parent
            if grandparent.name in ('RPMS', 'rpms'):
                # Scan all arch subdirectories
                for arch_dir in grandparent.iterdir():
                    if arch_dir.is_dir() and arch_dir not in dirs_to_scan:
                        dirs_to_scan.append(arch_dir)
            # Scan all directories
            for scan_dir in dirs_to_scan:
                if scan_dir in scanned_dirs:
                    continue
                scanned_dirs.add(scan_dir)
                # Find all .rpm files in this directory
                for rpm_file in scan_dir.glob('*.rpm'):
                    # Skip already-explicit RPMs and debuginfo/debugsource
                    if str(rpm_file.resolve()) in explicit_paths:
                        continue
                    if '-debuginfo-' in rpm_file.name or '-debugsource-' in rpm_file.name:
                        continue
                    # Read header
                    info = read_rpm_header(rpm_file)
                    if info:
                        sibling_rpm_infos.append(info)
        if sibling_rpm_infos:
            print(colors.dim(_("Found {count} sibling RPMs (available for dependencies)").format(count=len(sibling_rpm_infos))))

    # If we have local RPMs, show what we're installing
    if local_rpm_infos:
        print(_("Local RPM files ({count}):").format(count=len(local_rpm_infos)))
        for info in local_rpm_infos:
            print(f"  {info['nevra']}")

    # Resolve virtual packages to concrete packages
    # This handles cases like php-opcache → php8.5-opcache based on what's installed
    auto_mode = getattr(args, 'auto', False)
    install_all = getattr(args, 'all', False)

    resolved_packages = []
    # Initialize choices dict early to track virtual package resolutions
    # This prevents the resolver from asking again about already-resolved providers
    choices = {}
    # Add local RPM names to the list
    for info in local_rpm_infos:
        resolved_packages.append(info['name'])
    # Default arch for plain names: --arch flag if set, else system arch.
    # An explicit NEVRA on the command line keeps its own arch suffix
    # (handled by pick_arch_for_lookup).
    target_arch_for_lookup = resolve_target_arch(args)
    # Resolve virtual packages from command line
    for pkg in package_names:
        pkg_name = _extract_pkg_name(pkg)
        # Pick the arch hint for db.get_package() inside _resolve_virtual_package:
        # blocks multi-arch leaks where get_package() would return an i686 row
        # for a x86_64 request just because both arches share the same name.
        pkg_arch = pick_arch_for_lookup(pkg, target_arch_for_lookup)
        concrete = _resolve_virtual_package(db, pkg_name, auto_mode, install_all, arch=pkg_arch)
        # If virtual resolution changed the name, use that;
        # otherwise preserve the original string (may contain version info
        # like "firefox-release-147.0.3" that libsolv SELECTION_CANON can parse)
        if len(concrete) == 1 and concrete[0] == pkg_name and pkg != pkg_name:
            resolved_packages.append(pkg)
        else:
            resolved_packages.extend(concrete)
        # Record the choice so resolver doesn't ask again for this capability
        # Only record if single provider was selected (not "All")
        if len(concrete) == 1 and concrete[0] != pkg_name:
            choices[pkg_name] = concrete[0]

    # Remove duplicates while preserving order
    seen = set()
    unique_packages = []
    for p in resolved_packages:
        if p.lower() not in seen:
            seen.add(p.lower())
            unique_packages.append(p)
    resolved_packages = unique_packages

    if not resolved_packages:
        print(_("Aborted."))
        return 1

    from ...core.resolver import InstallReason

    # Get CLI options for recommends/suggests
    without_recommends = getattr(args, 'without_recommends', False)
    with_suggests = getattr(args, 'with_suggests', False)

    # Parse --prefer using PreferencesMatcher
    prefer_str = getattr(args, 'prefer', None)
    preferences = PreferencesMatcher(prefer_str)

    # Install recommends by default, opt-out with --without-recommends.
    # In interactive mode, the user will be asked to confirm (lines 620+).
    initial_recommends = not without_recommends

    resolver = _create_resolver(db, args, install_recommends=initial_recommends)
    # choices dict was initialized earlier (line ~4818) with virtual package resolutions

    # Add local RPMs to resolver pool before resolution
    if local_rpm_infos:
        resolver.add_local_rpms(local_rpm_infos)
    # Add sibling RPMs as potential dependency sources
    if sibling_rpm_infos:
        resolver.add_local_rpms(sibling_rpm_infos)

    # Naming a held package overrides its hold, here as in `urpm
    # upgrade`: an install of an already installed package is an
    # upgrade of it, so the same question has to be asked.
    if not confirm_hold_override(
            db, resolved_packages, auto=getattr(args, 'auto', False),
            operation="install"):
        return 1

    if nodeps:
        # --nodeps: build actions directly without dependency resolution
        from ...core.resolver import PackageAction, TransactionType, Resolution
        actions = []
        not_found = []
        for pkg_spec in resolved_packages:
            pkg = db.get_package_smart(pkg_spec)
            if not pkg:
                not_found.append(pkg_spec)
                continue
            media = db.get_media_by_id(pkg['media_id'])
            media_name = media.get('name', 'unknown') if media else 'unknown'
            epoch = pkg.get('epoch', 0) or 0
            evr = f"{epoch}:{pkg['version']}-{pkg['release']}" if epoch else f"{pkg['version']}-{pkg['release']}"
            actions.append(PackageAction(
                action=TransactionType.INSTALL,
                name=pkg['name'],
                evr=evr,
                arch=pkg['arch'],
                nevra=pkg['nevra'],
                size=pkg.get('filesize', 0) or 0,
                media_name=media_name,
                reason=InstallReason.EXPLICIT
            ))
        if not_found:
            print(colors.error(_("Packages not found ({count}):").format(count=len(not_found))))
            for p in not_found[:10]:
                print(f"  {p}")
            if len(not_found) > 10:
                print("  " + _("... and {count} more").format(count=len(not_found) - 10))
            return 1
        result = Resolution(success=True, actions=actions, problems=[])
        aborted = False
    else:
        # Normal resolution with user choices for alternatives
        # Build set of local package names for SOLVER_UPDATE
        local_pkg_names = {info['name'] for info in local_rpm_infos}
        result, aborted = _resolve_with_alternatives(
            resolver, resolved_packages, choices, args.auto, preferences,
            local_packages=local_pkg_names,
            atomic=not getattr(args, 'no_atomic', False),
            preserve_user_jobs=not args.auto,
        )
    if aborted:
        return 1

    if not result.success:
        print(colors.error(_("The requested package(s) cannot be installed:")))
        for p in result.problems:
            print(f"  {p}")
        # urpmi-style courtesy : offer a partial retry when we still have
        # a tty and the caller did not ask for full-auto.  Re-resolves in
        # ``atomic=False`` mode, which drops only the unsolvable requests
        # and installs whatever remains.  --auto users get a straight
        # exit — no surprises for scripts.
        atomic_ran = not getattr(args, 'no_atomic', False)
        interactive = (not args.auto) and sys.stdin.isatty() and sys.stdout.isatty()
        if atomic_ran and interactive:
            try:
                ans = input("\n" + _(
                    "Retry in partial mode (skip the unsolvable request(s) and install the rest) ? [y/N] ")).strip()
            except (EOFError, KeyboardInterrupt):
                ans = ""
            if confirm_yes(ans):
                result, aborted = _resolve_with_alternatives(
                    resolver, resolved_packages, choices, args.auto, preferences,
                    local_packages=local_pkg_names,
                    atomic=False,
                )
                if aborted or not result.success:
                    return 1
                # Fall through with the partial ``result`` — the
                # skipped-jobs report below surfaces what was dropped.
            else:
                return 1
        else:
            return 1

    # Render skipped-jobs report (--no-atomic).  Exit code 2 surfaces
    # "transaction completed but at least one package was dropped" —
    # see ``urpm.1`` ``EXIT CODES``.
    from .. import display as _display
    _display.print_skipped_jobs(
        list(result.skipped or []),
        show_all=_display.get_show_all(),
        command_hint="urpm install",
        operation="install",
    )
    partial_exit = 2 if result.skipped else 0

    # Handle --reinstall.  The resolver returns empty actions when a
    # requested package is already installed at the latest available
    # version ; --reinstall means "install it again anyway" (dnf-style
    # semantic).  We synthesise REINSTALL actions here for every
    # user-requested package the resolver skipped :
    # - Local RPM files (via ``local_rpm_infos``) : the local NEVRA is
    #   the reinstall target.
    # - Named packages (via ``resolved_packages``) : the latest media
    #   candidate is the reinstall target (matches the version the user
    #   would get with a plain ``urpm i`` on a fresh install).
    reinstall_mode = getattr(args, 'reinstall', False)
    if reinstall_mode:
        from ...core.resolver import PackageAction, TransactionType
        actions_names = {a.name for a in result.actions}
        local_names = {info['name'] for info in local_rpm_infos}

        # a) Local RPMs already installed at same NEVRA.
        for info in local_rpm_infos:
            if info['name'] not in actions_names:
                epoch = info.get('epoch', 0) or 0
                evr = f"{epoch}:{info['version']}-{info['release']}" if epoch else f"{info['version']}-{info['release']}"
                reinstall_action = PackageAction(
                    action=TransactionType.REINSTALL,
                    name=info['name'],
                    evr=evr,
                    arch=info['arch'],
                    nevra=info['nevra'],
                    size=info.get('filesize', 0) or 0,
                    media_name=LOCAL_RPMS,
                    reason=InstallReason.EXPLICIT,
                    solvable_id=resolver._localrpm_nevra_to_id.get(info['nevra']),
                )
                result.actions.append(reinstall_action)
                actions_names.add(info['name'])

        # b) Named packages already at latest — look up the media
        #    candidate and add a REINSTALL action pointing at it.
        for pkg_spec in resolved_packages:
            pkg_name = _extract_pkg_name(pkg_spec)
            if pkg_name in actions_names or pkg_name in local_names:
                continue
            wanted_arch = pick_arch_for_lookup(pkg_spec, target_arch_for_lookup)
            pkg = db.get_package(pkg_name, arch=wanted_arch)
            if not pkg:
                # Nothing available in the media — nothing to reinstall.
                continue
            epoch = pkg.get('epoch', 0) or 0
            evr = (f"{epoch}:{pkg['version']}-{pkg['release']}"
                   if epoch else f"{pkg['version']}-{pkg['release']}")
            reinstall_action = PackageAction(
                action=TransactionType.REINSTALL,
                name=pkg['name'],
                evr=evr,
                arch=pkg['arch'],
                nevra=pkg['nevra'],
                size=pkg.get('filesize', 0) or 0,
                media_name=pkg.get('media_name', ''),
                reason=InstallReason.EXPLICIT,
                solvable_id=None,
            )
            result.actions.append(reinstall_action)
            actions_names.add(pkg['name'])

    if not result.actions:
        # Distinguish "no-op" (already installed at latest) from "package
        # not available for the requested arch" (Bug 4).  When the user
        # passed ``--arch i686 lib64fuse2`` and the package only ships
        # for x86_64, the resolver returns an empty action list because
        # the SELECTION_NAME job matched nothing — but ``Nothing to do``
        # is misleading: the package is not installed, the request just
        # cannot be satisfied for that arch.  We surface this case
        # explicitly with the available archs so the user knows.
        unavailable = []  # list of (pkg_name, [archs_actually_available])
        for pkg in package_names:
            pkg_name = _extract_pkg_name(pkg)
            # If the user typed an explicit ``.arch`` NEVRA, trust their
            # arch; otherwise the install-wide target_arch_for_lookup.
            wanted_arch = pick_arch_for_lookup(pkg, target_arch_for_lookup)
            if db.get_package(pkg_name, arch=wanted_arch):
                continue
            # Not found at the requested arch: see if it exists at any arch.
            other = db.get_package(pkg_name)
            if other and other.get('arch') and other['arch'] != wanted_arch:
                # Collect ALL archs we know for this package name (not just
                # the latest) so the message is informative on multi-arch.
                cursor = db.conn.execute(
                    "SELECT DISTINCT arch FROM packages WHERE name_lower = ?",
                    (pkg_name.lower(),),
                )
                archs = sorted({r[0] for r in cursor if r[0]})
                unavailable.append((pkg, wanted_arch, archs))
        if unavailable:
            for pkg, wanted_arch, archs in unavailable:
                print(colors.error(
                    _("Error: package '{pkg}' is not available for arch '{arch}' "
                      "(available for: {archs})").format(
                        pkg=pkg, arch=wanted_arch, archs=', '.join(archs))
                ))
            return 1
        # Third case, and the one "Nothing to do" lies about: the media
        # carries a strictly newer build and the plan is empty anyway.
        # The solver is allowed to answer that by dropping the request,
        # and dropping a request is not a problem it reports, so nothing
        # upstream of here knows.  It happens when installing the newer
        # build would leave an installed package's requirement unmet and
        # no replacement for that package exists: a removal-time
        # scriptlet requirement does it, since rpm enforces those and
        # refuses the transaction.  Saying "Nothing to do" there tells
        # the operator their system is current when it is not.
        from ...core.config import get_rpm_root
        queried_root = get_rpm_root(getattr(args, 'root', None),
                                    getattr(args, 'urpm_root', None)) or "/"
        held_back = []
        for pkg_spec in package_names:
            candidate = db.get_package(
                _extract_pkg_name(pkg_spec),
                arch=pick_arch_for_lookup(pkg_spec, target_arch_for_lookup))
            if not candidate:
                continue
            versions = _newer_in_media_than_installed(
                candidate, queried_root)
            if versions:
                held_back.append((pkg_spec, *versions))
        if held_back:
            for pkg_spec, installed_evr, candidate_evr in held_back:
                print(colors.error(
                    _("Error: '{pkg}' stays at {installed}, although "
                      "{candidate} is available").format(
                        pkg=pkg_spec, installed=installed_evr,
                        candidate=candidate_evr)
                ))
                # The solver said nothing when it dropped the request,
                # so ask it again in a shape that cannot stay silent.
                reasons = resolver.explain_held_back(
                    _extract_pkg_name(pkg_spec),
                    arch=pick_arch_for_lookup(
                        pkg_spec, target_arch_for_lookup))
                for reason in reasons:
                    print(colors.warning(f"  {reason}"))
                if not reasons:
                    # Nothing to object to, asked that way either: say
                    # what is certain rather than invent a cause.
                    print(colors.warning("  " + _(
                        "No plan reaches it without leaving an installed "
                        "package's requirements unsatisfied.")))
            return 1
        # Promote user-requested packages to explicit even when already
        # installed (the resolver skips unchanged packages from its
        # action list, so mark_dependencies alone would miss them).
        if not builddeps:
            user_requested = list(package_names)
            for info in local_rpm_infos:
                user_requested.append(info['name'])
            if user_requested:
                resolver.mark_as_explicit(user_requested)
        print(_("Nothing to do"))
        return partial_exit

    # Categorize packages by install reason
    rec_pkgs = [a for a in result.actions if a.reason == InstallReason.RECOMMENDED]

    # Find available suggests only if --with-suggests is specified.
    # The full iterative pass lives in helpers/suggests.py (shared with
    # upgrade); we only handle the surrounding CLI state here.
    if with_suggests:
        from ..helpers.suggests import (
            SuggestsAborted,
            resolve_iterative_suggests,
        )
        try:
            suggests, suggest_alternatives = resolve_iterative_suggests(
                resolver,
                initial_actions=result.actions,
                choices=choices,
                preferences=preferences,
                auto=args.auto,
            )
        except SuggestsAborted:
            return 1
    else:
        suggests = []
        suggest_alternatives = []

    # Calculate sizes for initial display
    rec_size = sum(a.size for a in rec_pkgs)
    sug_size = sum(a.size for a in suggests)

    # Determine final recommends/suggests behavior
    install_recommends_final = initial_recommends
    install_suggests = with_suggests

    # In interactive mode: ask about recommends (unless --without-recommends)
    if rec_pkgs and not args.auto and not without_recommends:
        print("\n" + colors.success(_("Recommended packages ({count})").format(count=len(rec_pkgs))) + " - " + format_size(rec_size))
        from .. import display
        rec_names = [f"{a.name}-{a.evr}" for a in rec_pkgs]
        display.print_package_list(rec_names, max_lines=5)
        try:
            answer = input("\n" + _("Install recommended packages? [Y/n] "))
            install_recommends_final = answer.lower() not in ('n', 'no')
        except (EOFError, OSError):
            print(_("\nAborted"))
            return 1

    # In interactive mode with --with-suggests: ask about suggests
    if suggests and not args.auto:
        print("\n" + colors.warning(_("Suggested packages ({count})").format(count=len(suggests))) + " - " + format_size(sug_size))
        from .. import display
        sug_names = [f"{a.name}-{a.evr}" for a in suggests]
        display.print_package_list(sug_names, max_lines=5)
        try:
            answer = input("\n" + _("Install suggested packages? [Y/n] "))
            install_suggests = answer.lower() not in ('n', 'no')
        except (EOFError, OSError):
            print(_("\nAborted"))
            return 1

    # Re-resolve with final preferences (recommends + suggests)
    need_reresolve = False
    final_packages = list(resolved_packages)

    if not install_recommends_final and rec_pkgs:
        need_reresolve = True

    if install_suggests and suggests:
        suggest_names = [s.name for s in suggests]
        final_packages = resolved_packages + suggest_names
        need_reresolve = True

    if need_reresolve:
        resolver = _create_resolver(db, args, install_recommends=install_recommends_final)
        if local_rpm_infos:
            resolver.add_local_rpms(local_rpm_infos)
        if sibling_rpm_infos:
            resolver.add_local_rpms(sibling_rpm_infos)
        result, aborted = _resolve_with_alternatives(
            resolver, final_packages, choices, args.auto, preferences,
            local_packages=local_pkg_names,
            atomic=not getattr(args, 'no_atomic', False),
        )
        if aborted:
            return 1

        # If resolution failed and we have suggests, try removing problematic suggests
        skipped_suggests = {}  # suggest_name -> reason
        if not result.success and install_suggests and suggests:
            suggest_names_set = set(suggest_names)

            # Find suggests mentioned in problems and store the reason
            for prob in result.problems:
                prob_str = str(prob)
                for sug_name in suggest_names:
                    if sug_name in prob_str:
                        skipped_suggests[sug_name] = prob_str

            # If we found problematic suggests, retry without them
            if skipped_suggests:
                remaining_suggests = [s for s in suggest_names if s not in skipped_suggests]
                retry_packages = resolved_packages + remaining_suggests

                # Retry resolution
                resolver = _create_resolver(db, args, install_recommends=install_recommends_final)
                if local_rpm_infos:
                    resolver.add_local_rpms(local_rpm_infos)
                if sibling_rpm_infos:
                    resolver.add_local_rpms(sibling_rpm_infos)
                result, aborted = _resolve_with_alternatives(
                    resolver, retry_packages, choices, args.auto, preferences,
                    local_packages=local_pkg_names,
                    atomic=not getattr(args, 'no_atomic', False),
                )
                if aborted:
                    return 1

                # Update suggest_names for marking below
                suggest_names = remaining_suggests

        if not result.success:
            print(_("Resolution failed:"))
            for p in result.problems:
                print(f"  {p}")
            return 1

        # Show skipped suggests with reasons
        if skipped_suggests:
            from .. import colors
            print("\n" + colors.warning(_("Skipped suggests:")))
            for sug in sorted(skipped_suggests.keys()):
                reason = skipped_suggests[sug]
                print(f"  {colors.dim(sug)}: {reason}")

        # Mark the suggest packages with the right reason
        if install_suggests and suggests:
            for action in result.actions:
                if action.name in suggest_names:
                    action.reason = InstallReason.SUGGESTED

    final_actions = list(result.actions)

    # Separate packages being removed (obsoleted/conflicting) from installs
    remove_pkgs = [a for a in final_actions if a.action == TransactionType.REMOVE]
    remove_names = [a.name for a in remove_pkgs]
    install_actions = [a for a in final_actions if a.action != TransactionType.REMOVE]

    # Categorize install packages by install reason
    explicit_pkgs = [a for a in install_actions if a.reason == InstallReason.EXPLICIT]
    dep_pkgs = [a for a in install_actions if a.reason == InstallReason.DEPENDENCY]
    rec_pkgs = [a for a in install_actions if a.reason == InstallReason.RECOMMENDED]
    sug_pkgs = [a for a in install_actions if a.reason == InstallReason.SUGGESTED]

    # Build set of explicit package names for history recording
    explicit_names = set(a.name.lower() for a in explicit_pkgs)

    # Calculate final sizes
    explicit_size = sum(a.size for a in explicit_pkgs)
    dep_size = sum(a.size for a in dep_pkgs)
    rec_size = sum(a.size for a in rec_pkgs)
    sug_size = sum(a.size for a in sug_pkgs)

    # Show final transaction summary
    print("\n" + colors.bold(_("Transaction summary:")) + "\n")
    from .. import display

    if explicit_pkgs:
        print("  " + colors.info(_("Requested ({count})").format(count=len(explicit_pkgs))) + " - " + format_size(explicit_size))
        pkg_names = [f"{a.name}-{a.evr}" for a in explicit_pkgs]
        display.print_package_list(pkg_names, indent=4)

    if dep_pkgs:
        print("  " + colors.dim(_("Dependencies ({count})").format(count=len(dep_pkgs))) + " - " + format_size(dep_size))
        pkg_names = [f"{a.name}-{a.evr}" for a in dep_pkgs]
        display.print_package_list(pkg_names, indent=4)

    if rec_pkgs:
        print("  " + colors.success(_("Recommended ({count})").format(count=len(rec_pkgs))) + " - " + format_size(rec_size))
        pkg_names = [f"{a.name}-{a.evr}" for a in rec_pkgs]
        display.print_package_list(pkg_names, indent=4)

    if sug_pkgs:
        print("  " + colors.warning(_("Suggested ({count})").format(count=len(sug_pkgs))) + " - " + format_size(sug_size))
        pkg_names = [f"{a.name}-{a.evr}" for a in sug_pkgs]
        display.print_package_list(pkg_names, indent=4)

    if remove_pkgs:
        remove_size = sum(a.size for a in remove_pkgs)
        print("  " + colors.error(_("Obsoleted ({count})").format(count=len(remove_pkgs))) + " - " + format_size(remove_size))
        pkg_names = [f"{a.name}-{a.evr}" for a in remove_pkgs]
        display.print_package_list(pkg_names, indent=4)

    # Final confirmation
    # The parenthesised figure used to be `total_size` with no label at
    # all — an installed footprint that read as a download total to
    # anyone who assumed the usual meaning.  Both are named now.
    #
    # The download items are built here rather than after the prompt so
    # the summary can say how much of the payload is already on the
    # disk.  Announcing a full download to someone whose cache holds
    # most of it answers a question nobody asked.  Enlarging the mirror
    # pool stays after the prompt — it writes server rows and probes
    # latencies, which has no business happening for a transaction that
    # may still be refused — and the items pick the new mirrors up via
    # ``refresh_item_servers``.
    import dataclasses

    from ..helpers.transaction_sizes import compute_sizes, format_totals

    ops = PackageOperations(db)
    download_items, local_action_paths = ops.build_download_items(
        final_actions, resolver, local_rpm_infos
    )
    summary_sizes = dataclasses.replace(
        compute_sizes(final_actions),
        cached=ops.cached_payload_bytes(
            download_items, urpm_root=getattr(args, 'urpm_root', None)))
    if remove_pkgs:
        print("\n" + colors.bold(_("Total: {install} to install, {remove} to remove").format(install=len(install_actions), remove=len(remove_pkgs))))
    else:
        print("\n" + colors.bold(ngettext("Total: {count} package", "Total: {count} packages", len(install_actions)).format(count=len(install_actions))))
    print("  " + format_totals(summary_sizes, count=len(final_actions)))

    if not args.auto:
        try:
            answer = input(_("\nProceed with installation? [y/N] "))
            if not confirm_yes(answer):
                print(_("Aborted"))
                return 1
        except (EOFError, OSError):
            print(_("\nAborted"))
            return 1

    # Update result.actions with final list
    result = Resolution(
        success=True,
        actions=final_actions,
        problems=[],
        install_size=summary_sizes.installed
    )

    if args.test:
        print(_("\n(dry run - no changes made)"))
        return 0

    # Ensure server pool is large enough for parallel downloads
    # (must run BEFORE build_download_items so new servers appear in items)
    from ...core.settings import get_settings
    from ...core.server_pool import ensure_minimum_servers
    _pool = ensure_minimum_servers(db, get_settings().download.parallel)
    if _pool.added:
        print(colors.dim("\n  " + ngettext(
            "Auto-added {count} mirror for parallel downloads:",
            "Auto-added {count} mirrors for parallel downloads:",
            len(_pool.added)).format(count=len(_pool.added))))
        for name, latency in _pool.added:
            print(colors.dim(f"    {name} ({latency}ms)"))
    elif _pool.disabled_by_config:
        # Admin has explicitly set ``[server] auto_add = false`` —
        # this is a state, not a failure.  Say so factually.
        print(colors.dim("\n  " + _(
            "Not adding servers to reach {needed} (auto_add disabled)").format(
            needed=_pool.needed)))
    elif not _pool.sufficient and get_settings().download.parallel > 1:
        print(colors.warning("\n  " + _(
            "Not enough mirrors for {n} parallel downloads "
            "(have {had}, need {needed})").format(
            n=get_settings().download.parallel,
            had=_pool.had, needed=_pool.needed)))

    # The items were built before the prompt, for the cache figure in
    # the summary; fold in whatever mirrors the pool just gained.
    ops.refresh_item_servers(download_items)

    # Download remote packages (if any)
    dl_results = []
    downloaded = 0
    cached = 0
    peer_stats = {}

    if download_items:
        print(colors.info(_("\nDownloading packages...")))
        dl_opts = InstallOptions(
            use_peers=not getattr(args, 'no_peers', False),
            only_peers=getattr(args, 'only_peers', False),
        )

        # Multi-line progress display using DownloadProgressDisplay
        from .. import display
        progress_display = display.DownloadProgressDisplay(
            num_workers=get_settings().download.parallel)

        def progress(name, pkg_num, pkg_total, bytes_done, bytes_total,
                     item_bytes=None, item_total=None, slots_status=None,
                     coordinator_speed=0.0):
            # Use the coordinator's time-windowed cumulative speed.
            # Summing per-slot instantaneous speeds produced a "yo-yo"
            # display because each slot's 10-sample window empties when
            # a download completes and the next one ramps up.
            progress_display.update(
                pkg_num, pkg_total, bytes_done, bytes_total,
                slots_status or [], coordinator_speed
            )

        download_start = time.time()
        dl_results, downloaded, cached, peer_stats = ops.download_packages(
            download_items, options=dl_opts, progress_callback=progress,
            urpm_root=getattr(args, 'urpm_root', None)
        )
        download_elapsed = time.time() - download_start
        progress_display.finish()

        # A medium repointed mid-download, before anything else: an
        # archived release explains both the wait and the failures
        # below, and used to be reported nowhere.
        from ..helpers.relocation import relocation_lines
        for relocation in ops.last_relocations:
            for line in relocation_lines(relocation):
                print(line)

        # Check for failures
        failed = [r for r in dl_results if not r.success]
        if failed:
            print(colors.error("\n" + ngettext(
                "{count} download failed:",
                "{count} downloads failed:",
                len(failed)).format(count=len(failed))))
            for r in failed[:5]:
                print(f"  {colors.error(r.item.name)}: {r.error}")
            return 1

        # Download summary with provenance and timing.  The split is
        # shown whenever something was downloaded -- the short-form
        # fallback used to be surprising in mkimage logs ("39
        # downloaded" without saying where from).
        cache_str = colors.warning(str(cached)) if cached > 0 else colors.dim(str(cached))
        sources = display.format_download_sources(peer_stats)
        time_str = display.format_duration(download_elapsed)
        if sources:
            print("  " + _("{downloaded} ({sources}), {cached} from cache in {time}").format(
                downloaded=colors.success(_("{count} downloaded").format(count=downloaded)),
                sources=sources, cached=cache_str, time=time_str))
        else:
            print("  " + colors.success(_("{count} downloaded").format(count=downloaded))
                  + ", " + _("{cached} from cache in {time}").format(cached=cache_str, time=time_str))

        # Notify urpmd to invalidate cache index (so new downloads are visible to peers)
        if downloaded > 0:
            PackageOperations.notify_urpmd_cache_invalidate()

    # Handle --download-only mode
    download_only = getattr(args, 'download_only', False)
    if download_only:
        print(colors.success(_("\nPackages downloaded to cache. Use 'urpm install' to install them later.")))
        return 0

    # Collect RPM paths for installation (downloaded + local)
    rpm_paths = [r.path for r in dl_results if r.success and r.path]
    rpm_paths.extend(local_action_paths)  # Add local RPM files

    # DEBUG: show what packages are in rpm_paths
    if DEBUG_INSTALL:
        print(colors.dim(f"  DEBUG rpm_paths ({len(rpm_paths)}):"))
        for rp in rpm_paths:
            print(colors.dim(f"    {Path(rp).name}"))

    if not rpm_paths:
        print(_("No packages to install"))
        return 0

    # Begin transaction for history
    cmd_line = "urpm install " + " ".join(args.packages)
    transaction_id = ops.begin_transaction('install', cmd_line, result.actions)

    # Smart sync (default): parent waits for extraction, triggers run in background.
    # Full sync (--sync): parent waits for everything including triggers.
    # Full sync also required for --config-policy (needs rpmnew_files from ts.run).
    full_sync = getattr(args, 'sync', False)
    if getattr(args, 'config_policy', 'keep') != 'keep':
        full_sync = True

    # Check if any package provides should-restart:system — force full sync
    restart_info = {}
    if not full_sync:
        from ...core.needs_restart import check_needs_restart_from_actions
        restart_info = check_needs_restart_from_actions(
            result.actions, resolver,
        )
        if 'system' in restart_info:
            full_sync = True
            pkgs = ', '.join(restart_info['system'])
            print(colors.warning(
                _("System restart required ({packages}) — triggers will run in synchronous mode.").format(
                    packages=pkgs,
                )
            ))

    from ...core.config import get_rpm_root
    rpm_root = get_rpm_root(getattr(args, 'root', None), getattr(args, 'urpm_root', None))
    install_opts = InstallOptions(
        verify_signatures=not getattr(args, 'nosignature', False),
        force=getattr(args, 'force', False),
        test=getattr(args, 'test', False),
        reinstall=getattr(args, 'reinstall', False),
        noscripts=getattr(args, 'noscripts', False),
        nodeps=nodeps,
        root=rpm_root or "/",
        use_userns=bool(getattr(args, 'allow_no_root', False) and rpm_root),
        config_policy=getattr(args, 'config_policy', 'keep'),
        forward_proxy=getattr(args, 'forward_proxy', False),
        payload_dir=getattr(args, 'download_dir', '') or '',
    )

    def _show_readme_after_commit(qr):
        """``after_complete`` hook: display README messages between
        ``complete_transaction`` and the scriptlet-output dump.  Files
        are now on disk in sync mode, so README content extraction can
        happen here without racing the install.  Suppressed by the
        ``no_readme`` flag (used in mkimage context)."""
        if qr is None or not qr.operations or getattr(args, 'no_readme', False):
            return
        readme_msgs = qr.operations[0].readme_messages
        if not readme_msgs:
            return
        try:
            from ...core.readme import format_readme_output, ReadmeMessage
            messages = [ReadmeMessage(package=m['package'],
                                      content=m['content'])
                        for m in readme_msgs]
            output = format_readme_output(messages)
            if not output:
                return
            if args.auto:
                # Non-interactive (-y): print README content, no pager.
                print(output)
            else:
                # Interactive: display in pager for long output.
                import shutil, subprocess as _sp
                term_lines = shutil.get_terminal_size().lines
                if output.count('\n') > term_lines - 5:
                    pager = os.environ.get('PAGER', 'less')
                    try:
                        _sp.run([pager, '-R'], input=output,
                                text=True, check=False)
                    except FileNotFoundError:
                        print(output)
                else:
                    print(output)
        except Exception as exc:
            logger.warning(
                "README post-install display failed: %s",
                exc, exc_info=True,
            )

    from ._install_pipeline import run_install_transaction
    exit_code = run_install_transaction(
        args, ops, resolver,
        mode="install",
        result=result,
        rpm_paths=rpm_paths,
        download_items=download_items,
        transaction_id=transaction_id,
        install_opts=install_opts,
        full_sync=full_sync,
        restart_info=restart_info,
        header_template=ngettext(
            "Installing {count} package...",
            "Installing {count} packages...",
            len(rpm_paths),
        ),
        success_message_kind="installed",
        install_actions=result.actions,
        erase_names=remove_names,
        after_complete=_show_readme_after_commit,
    )
    if exit_code != 0:
        return exit_code

    # Promote user-requested packages to explicit even when already
    # installed (the resolver skips unchanged packages from its action
    # list, so the helper's mark_dependencies alone would miss them).
    if not builddeps:
        user_requested = list(package_names)
        for info in local_rpm_infos:
            user_requested.append(info['name'])
        if user_requested:
            resolver.mark_as_explicit(user_requested)

    # Track build dependencies for selective cleanup
    if builddeps:
        source_name = Path(builddeps).name if builddeps != 'AUTO' else source
        all_names = [a.name for a in result.actions]
        # BuildRequires get EXPLICIT reason in the solver but are not
        # user-explicit — mark them as auto-installed first so
        # mark_as_builddep() accepts them (it skips truly explicit pkgs).
        explicit_bd = [a.name for a in result.actions
                       if a.reason == InstallReason.EXPLICIT]
        if explicit_bd:
            resolver.mark_as_dependency(explicit_bd)
        resolver.mark_as_builddep(all_names, source_name)

    return partial_exit


def cmd_download(args, db: 'PackageDatabase') -> int:
    """Handle download command - download packages without installing.

    Downloads packages and their dependencies to the local cache.
    Uses ignore_installed=True to resolve all dependencies, even if already installed.
    """
    import time
    from pathlib import Path

    from ...core.resolver import Resolver, Resolution, format_size, set_solver_debug, PackageAction
    from ...core.download import Downloader, DownloadItem
    from ...core.config import get_base_dir
    from .. import colors
    from .. import display

    # Set up debug if requested
    _debug = getattr(args, 'debug', None) or ''
    _debug_parts = {d.strip() for d in _debug.split(',')} if _debug else set()
    if 'all' in _debug_parts:
        _debug_parts.update(('solver', 'tsrun', 'timing'))
    debug_solver = 'solver' in _debug_parts
    debug_timing = 'timing' in _debug_parts
    watched_pkgs = getattr(args, 'watched', None)
    if watched_pkgs:
        watched_pkgs = [p.strip() for p in watched_pkgs.split(',')]
    if debug_solver or watched_pkgs or debug_timing:
        set_solver_debug(enabled=debug_solver, watched=watched_pkgs,
                         timing=debug_timing)
    if 'tsrun' in _debug_parts:
        from ...core.transaction_queue import set_tsrun_debug
        set_tsrun_debug(enabled=True)

    # Collect packages to download
    packages = list(args.packages) if args.packages else []

    # --from-file : append identifiers from a plain-text file.  Blank
    # lines and lines starting with ``#`` are ignored (comments +
    # readable list files).  Paired with ``urpm distupgrade
    # --export-plan`` for preloading a neighbour peer.
    from_file = getattr(args, 'from_file', None)
    if from_file:
        try:
            with open(from_file, 'r', encoding='utf-8') as fh:
                for line in fh:
                    line = line.strip()
                    if line and not line.startswith('#'):
                        packages.append(line)
        except OSError as exc:
            print(colors.error(_(
                "Cannot read --from-file {path}: {err}").format(
                    path=from_file, err=exc)))
            return 1

    # Handle --buildrequires option
    builddeps = getattr(args, 'buildrequires', None)
    if builddeps:
        from ...core.buildrequires import get_buildrequires, list_specs_in_workdir, rpm_dep_to_solver_format

        try:
            if builddeps == 'AUTO':
                # Auto-detect mode
                specs = list_specs_in_workdir()
                if len(specs) > 1:
                    # Multiple specs found - ask user
                    print(colors.info(_("Multiple .spec files found:")))
                    for i, spec in enumerate(specs, 1):
                        print(f"  {i}. {spec.name}")
                    if getattr(args, 'auto', False):
                        print(colors.error(_("Error: Multiple .spec files found. Specify which one to use.")))
                        return 1
                    try:
                        choice = input(_("Select spec file (number): ")).strip()
                        idx = int(choice) - 1
                        if 0 <= idx < len(specs):
                            builddeps = str(specs[idx])
                        else:
                            print(colors.error(_("Invalid choice")))
                            return 1
                    except (ValueError, KeyboardInterrupt):
                        print(_("\nAborted."))
                        return 1
                else:
                    builddeps = 'AUTO'  # Let get_buildrequires handle it

            target = None if builddeps == 'AUTO' else builddeps
            # If target is a package name (not a file path), try to find
            # the .src.rpm in configured media
            if target and not Path(target).exists():
                resolved = _resolve_srpm_path(target, db)
                if resolved:
                    target = str(resolved)
            reqs, source = get_buildrequires(target)
            print(colors.info(_("Build dependencies from: {source}").format(source=source)))
            print("  " + _("Found {count} BuildRequires").format(count=len(reqs)))

            if not reqs and not packages:
                print(colors.info(_("Spec has no BuildRequires — nothing to download.")))
                return 0

            # Convert to solver format and add to packages
            packages.extend(rpm_dep_to_solver_format(req) for req in reqs)

        except FileNotFoundError as e:
            print(colors.error(_("Error: {error}").format(error=e)))
            return 1
        except ValueError as e:
            print(colors.error(_("Error: {error}").format(error=e)))
            return 1

    if not packages:
        print(colors.error(_("Error: No packages specified")))
        print(_("Usage: urpm download [packages...] [--buildrequires [spec]]"))
        return 1

    # Get target release/arch
    target_release = getattr(args, 'release', None)
    target_arch = resolve_target_arch(args)

    # Get CLI options
    without_recommends = getattr(args, 'without_recommends', False)
    nodeps = getattr(args, 'nodeps', False)
    auto_mode = getattr(args, 'auto', False)

    # ``--from-file`` is a pre-resolved plan (typically produced by
    # ``urpm distupgrade --export-plan`` on the source machine).  The
    # peer's job is to fetch those NEVRAs verbatim into its cache — no
    # re-resolution needed, and any NEVRA the peer's pool doesn't know
    # about (mirror divergence, disabled testing repos, third-party
    # media the peer doesn't share …) should skip rather than abort
    # the whole download.  Force the nodeps path and enable best-
    # effort semantics for it.
    _plan_best_effort = bool(from_file)
    if _plan_best_effort:
        nodeps = True

    # Show what we're downloading
    print(colors.info("\n" + _("Resolving packages for download...")))
    if target_release:
        print("  " + _("Target release: {release}").format(release=target_release))
    print("  " + _("Target arch: {arch}").format(arch=target_arch))
    print("  " + _("Packages: {packages}").format(packages=', '.join(packages[:5])) + (_(" ... (+{count} more)").format(count=len(packages)-5) if len(packages) > 5 else ""))

    # Create resolver with ignore_installed=True (resolves all deps)
    resolver = _create_resolver(
        db, args,
        arch=target_arch,
        install_recommends=not without_recommends,
        ignore_installed=True
    )

    if nodeps:
        # --nodeps: download only specified packages, no dependency resolution
        from ...core.resolver import PackageAction, TransactionType, Resolution, InstallReason
        actions = []
        not_found = []

        for pkg_spec in packages:
            # Clean package name (remove version constraints for lookup)
            pkg_name = pkg_spec.split()[0] if ' ' in pkg_spec else pkg_spec
            pkg = db.get_package_smart(pkg_name)
            if not pkg:
                not_found.append(pkg_spec)
                continue
            # Plan-mode strict NEVRA check : ``get_package_smart``
            # falls back to name-only lookup when the exact NEVRA
            # isn't in the peer's pool.  Downloading a different-EVR
            # package silently is worse than skipping — the source
            # peer that pulls from this cache asks for the exact
            # NEVRA and would treat any mismatch as cache miss.
            if _plan_best_effort and pkg.get('nevra') != pkg_spec:
                not_found.append(pkg_spec)
                continue

            media = db.get_media_by_id(pkg['media_id'])
            media_name = media.get('name', 'unknown') if media else 'unknown'
            epoch = pkg.get('epoch', 0) or 0
            evr = f"{epoch}:{pkg['version']}-{pkg['release']}" if epoch else f"{pkg['version']}-{pkg['release']}"
            actions.append(PackageAction(
                action=TransactionType.INSTALL,
                name=pkg['name'],
                evr=evr,
                arch=pkg['arch'],
                nevra=pkg['nevra'],
                size=pkg.get('filesize', 0) or 0,
                media_name=media_name,
                reason=InstallReason.EXPLICIT
            ))
            print(f"Insert {pkg['name']} {pkg.get('filesize',0)}")

        if not_found:
            # In plan-best-effort mode (``--from-file``), a missing
            # NEVRA is a warning, not a fatal error : we skip it and
            # download what the peer's pool DOES know.  Otherwise the
            # user asked explicitly for those packages by name and a
            # miss is a real failure.
            show_all = display.get_show_all()
            preview = not_found if show_all else not_found[:10]
            if _plan_best_effort:
                print(colors.warning(_(
                    "Skipping {count} NEVRA(s) not found in the peer's "
                    "pool (mirror divergence or disabled testing repos):"
                ).format(count=len(not_found))))
                for p in preview:
                    print(f"  {colors.dim(p)}")
                if not show_all and len(not_found) > 10:
                    print("  " + _(
                        "... and {count} more (use --show-all to list them)"
                    ).format(count=len(not_found) - 10))
                if not actions:
                    print(colors.error(_(
                        "No package from the plan could be resolved. "
                        "Check the peer's enabled media set.")))
                    return 1
            else:
                print(colors.error(_(
                    "Packages not found ({count}):").format(
                        count=len(not_found))))
                for p in preview:
                    print(f"  {p}")
                if not show_all and len(not_found) > 10:
                    print("  " + _(
                        "... and {count} more (use --show-all to list them)"
                    ).format(count=len(not_found) - 10))
                return 1

        result = Resolution(success=True, actions=actions, problems=[])
    else:
        # Normal resolution with alternatives handling
        result, aborted = _resolve_with_alternatives(resolver, packages, {}, auto_mode)
        if aborted:
            return 1

    if not result.success:
        print(colors.error(_("Resolution failed:")))
        for p in result.problems:
            print(f"  {p}")
        return 1

    # Filter to only install actions
    install_actions = [a for a in result.actions if a.action.name in ('INSTALL', 'UPGRADE', 'DOWNGRADE')]

    if not install_actions:
        print(colors.success(_("Nothing to download - all packages already available.")))
        return 0

    # Build download items via the canonical operations helper so the
    # cmd_install / cmd_upgrade / cmd_download paths agree on EVR
    # parsing, media lookup, and the legacy-URL vs new-schema branch.
    # The helper also picks ``action.filesize`` over ``action.size``
    # when the former is set — a small accuracy win over the older
    # inline code.
    #
    # Built before the summary so the cache figure can be shown while
    # the operator still has a choice.  Nothing enlarges the mirror
    # pool on this path, so there is no ordering constraint to respect.
    import dataclasses

    from ...core.operations import PackageOperations

    ops = PackageOperations(db)
    download_items, _local_paths = ops.build_download_items(
        install_actions, resolver,
    )

    # Calculate total size
    from ..helpers.transaction_sizes import compute_sizes, format_totals
    sizes = dataclasses.replace(
        compute_sizes(install_actions),
        cached=ops.cached_payload_bytes(
            download_items, urpm_root=getattr(args, 'urpm_root', None)))

    # Show summary
    print(colors.info("\n" + _("Packages to download ({count}):").format(count=len(install_actions))))
    show_all = display.get_show_all()
    preview = install_actions if show_all else install_actions[:20]
    for action in preview:
        size_str = format_size(action.size) if action.size else "?"
        print(f"  {action.nevra} ({size_str})")
    if not show_all and len(install_actions) > 20:
        print("  " + _("... and {count} more (use --show-all to list them)").format(
            count=len(install_actions) - 20))
    print("\n" + format_totals(sizes, count=len(install_actions)))

    # Confirm unless --auto
    if not auto_mode:
        try:
            confirm = input(_("\nProceed with download? [Y/n] ")).strip().lower()
            if confirm and not confirm_yes(confirm):
                print(_("Aborted."))
                return 0
        except KeyboardInterrupt:
            print(_("\nAborted."))
            return 0

    if not download_items:
        print(colors.error(_("No packages to download")))
        return 1

    # Download packages
    print(colors.info(_("\nDownloading packages...")))
    use_peers = not getattr(args, 'no_peers', False)
    only_peers = getattr(args, 'only_peers', False)
    cache_dir = get_base_dir(urpm_root=getattr(args, 'urpm_root', None))
    downloader = Downloader(cache_dir=cache_dir, use_peers=use_peers, only_peers=only_peers, db=db)

    # Progress display
    from .. import display
    from ...core.settings import get_settings
    progress_display = display.DownloadProgressDisplay(
            num_workers=get_settings().download.parallel)

    def progress(name, pkg_num, pkg_total, bytes_done, bytes_total,
                 item_bytes=None, item_total=None, slots_status=None,
                 coordinator_speed=0.0):
        # Use the coordinator's time-windowed cumulative speed —
        # see comment in outer progress callback.
        progress_display.update(
            pkg_num, pkg_total, bytes_done, bytes_total,
            slots_status or [], coordinator_speed
        )

    download_start = time.time()
    dl_results, downloaded, cached, peer_stats = downloader.download_all(download_items, progress)
    download_elapsed = time.time() - download_start
    progress_display.finish()

    # Check for failures
    failed = [r for r in dl_results if not r.success]
    if failed:
        print(colors.error("\n" + ngettext(
            "{count} download failed:",
            "{count} downloads failed:",
            len(failed)).format(count=len(failed))))
        for r in failed[:5]:
            print(f"  {colors.error(r.item.name)}: {r.error}")
        return 1

    # Verify signatures on downloaded RPMs
    if not getattr(args, 'nosignature', False):
        successful_paths = [r.path for r in dl_results if r.success and r.path]
        if successful_paths:
            from ...core.resilient_install import pre_verify_signatures, purge_failed_from_cache
            valid, sig_failed = pre_verify_signatures(successful_paths)
            if sig_failed:
                print(colors.warning("\n" + ngettext(
                    "{count} downloaded package failed signature verification:",
                    "{count} downloaded packages failed signature verification:",
                    len(sig_failed)).format(count=len(sig_failed))))
                for path, err in sig_failed:
                    print(f"  {colors.warning(path.name)}: {err}")
                purge_failed_from_cache([p for p, _ in sig_failed], db)
                print(colors.warning(
                    _("Corrupt files have been removed from cache.")))

    # Summary.  Same sentence as ``urpm install`` and ``urpm upgrade``
    # so the provenance reads identically whichever command pulled the
    # files.
    sources = display.format_download_sources(peer_stats)
    time_str = display.format_duration(download_elapsed)

    print("\n" + colors.success(_("Download complete")) + ":")
    if sources:
        print("  " + _("{downloaded} ({sources}), {cached} from cache in {time}").format(
            downloaded=colors.success(_("{count} downloaded").format(count=downloaded)),
            sources=sources, cached=cached, time=time_str))
    else:
        print("  " + _("{downloaded} downloaded, {cached} from cache in {time}").format(downloaded=downloaded, cached=cached, time=time_str))

    # Notify urpmd to invalidate cache index (so new downloads are visible to peers)
    if downloaded > 0:
        _notify_urpmd_cache_invalidate()

    print(colors.success("\n" + _("Packages saved to cache. Use 'urpm install' to install them.")))
    return 0


def _install_src(args, db: 'PackageDatabase') -> int:
    """Install source RPM(s): extract .spec and sources to ~/rpmbuild/.

    Handles two input modes:
    - Local .src.rpm file path: install directly via rpm -i
    - Package name: find the .src.rpm from configured SRPM media, then install

    Uses ``rpm -i`` which extracts spec files to ~/rpmbuild/SPECS/ and
    source archives to ~/rpmbuild/SOURCES/ without touching the RPM database.

    Args:
        args: Parsed CLI arguments with packages list and optional root.
        db: Package database for media lookups.

    Returns:
        0 on success, 1 on error.
    """
    from .. import colors

    root = getattr(args, 'root', None)
    failed = False

    for pkg in args.packages:
        srpm_path = _resolve_srpm_path(pkg, db)
        if srpm_path is None:
            print(colors.error(
                _("Error: cannot find source RPM for '{pkg}'").format(pkg=pkg)
            ))
            failed = True
            continue

        # Build the rpmbuild directory tree
        if root:
            rpmbuild_base = Path(root) / "root" / "rpmbuild"
        else:
            rpmbuild_base = Path.home() / "rpmbuild"
        rpmbuild_base.mkdir(parents=True, exist_ok=True)
        (rpmbuild_base / "SPECS").mkdir(exist_ok=True)
        (rpmbuild_base / "SOURCES").mkdir(exist_ok=True)

        srpm_name = Path(srpm_path).name
        print(colors.info(
            _("Extracting source RPM: {srpm}").format(srpm=srpm_name)
        ))

        # rpm -i with _topdir extracts spec → SPECS/ and sources → SOURCES/
        # No --root needed: source RPMs don't touch the RPM database.
        cmd = ["rpm", "-i",
               "--define", f"_topdir {rpmbuild_base}",
               str(srpm_path)]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            stderr = result.stderr.strip()
            print(colors.error(
                _("Error: rpm -i failed for {srpm}").format(srpm=srpm_name)
            ))
            if stderr:
                print(colors.warning(f"  {stderr}"))
            failed = True
            continue

        # Show what was extracted
        specs = list((rpmbuild_base / "SPECS").glob("*.spec"))
        sources = list((rpmbuild_base / "SOURCES").iterdir())
        print(colors.success(
            _("  Extracted {specs} spec file(s) and {sources} source file(s) to {dest}").format(
                specs=len(specs), sources=len(sources), dest=rpmbuild_base
            )
        ))

    return 1 if failed else 0


def _resolve_srpm_path(pkg: str, db: 'PackageDatabase') -> 'Path | None':
    """Resolve a package specification to a .src.rpm file path.

    Args:
        pkg: Either a local .src.rpm file path or a package name.
        db: Package database for media lookups.

    Returns:
        Path to the .src.rpm file, or None if not found.
    """
    from ...core.rpm import is_local_rpm, is_remote_rpm, local_rpm_path

    # Case 0: a URL.  Fetched first, then handled as the file it now
    # is.  Without this, ``--install-src`` would refuse a URL that
    # plain ``install`` accepts, for no reason a user could guess.
    if is_remote_rpm(pkg):
        return _fetch_remote_rpm(pkg)

    # Case 1: direct .src.rpm file path
    if pkg.endswith('.src.rpm'):
        p = local_rpm_path(pkg)
        return p if p.exists() else None

    # Case 2: local RPM file (non-source) — not valid for --install-src
    if is_local_rpm(pkg):
        return None

    # Case 3: package name — search in configured media for matching .src.rpm
    for media in db.list_media():
        # Resolve media directory from url or relative_path
        url = media.get('url') or ''
        rel_path = media.get('relative_path') or ''
        if url.startswith('file://'):
            media_dir = Path(url.removeprefix('file://'))
        elif rel_path:
            media_dir = Path('/') / rel_path
        else:
            continue
        if not media_dir.is_dir():
            continue
        for srpm in media_dir.glob(f"{pkg}-*.src.rpm"):
            return srpm

    return None
