"""Package upgrade command."""

from typing import TYPE_CHECKING

from ...i18n import _, ngettext, confirm_yes
if TYPE_CHECKING:
    from ...core.database import PackageDatabase

from ..helpers.hold import confirm_hold_override
from ..helpers.resolver import create_resolver as _create_resolver
from ..helpers.alternatives import (
    PreferencesMatcher,
    _resolve_with_alternatives,
)
from .install import _apply_config_policy


def cmd_upgrade(args, db: 'PackageDatabase') -> int:
    """Handle upgrade command - upgrade packages."""
    import platform
    import time

    from .. import colors
    from ..helpers.security import emit_blacklist_alert_if_any
    from ...core.background_install import (
        check_background_error, clear_background_error,
    )
    from ...core.operations import PackageOperations, InstallOptions

    # Re-display the security banner if anything is blacklisted
    # (bug #3 iteration B).
    emit_blacklist_alert_if_any(db)

    # Check for previous background install errors
    prev_error = check_background_error()
    if prev_error:
        print(colors.warning(_("Warning: Previous background operation had an error:")))
        print(colors.warning(f"  {prev_error}"))
        print(colors.dim(_("  (This message will not appear again)")))
        clear_background_error()

    from ...core.resolver import Resolver, format_size, set_solver_debug
    from ...auth.privileges import require_privileges
    from pathlib import Path
    from ...core.rpm import (
        is_local_rpm, is_remote_rpm, local_rpm_path, read_rpm_header,
    )
    from ...core.download import verify_rpm_signature

    # Set up debug if requested
    _debug = getattr(args, 'debug', None) or ''
    _debug_parts = {d.strip() for d in _debug.split(',')} if _debug else set()
    if 'all' in _debug_parts:
        _debug_parts.update(('solver', 'tsrun', 'timing', 'orphans'))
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
    if 'orphans' in _debug_parts:
        from ...core.resolution.orphans import set_orphan_debug
        set_orphan_debug(enabled=True)

    # Determine what to upgrade
    packages = getattr(args, 'packages', []) or []
    # No packages = full system upgrade (apt-style: urpm upgrade = upgrade all)
    upgrade_all = not packages

    # Separate local RPM files from package names
    local_rpm_paths = []
    local_rpm_infos = []
    package_names = []
    verify_sigs = not getattr(args, 'nosignature', False)

    for pkg in packages:
        # A URL is fetched first, then treated exactly like a file
        # that was already on disk. ``install`` does the same.
        if is_remote_rpm(pkg):
            from .install import _fetch_remote_rpm
            path = _fetch_remote_rpm(pkg)
            if path is None:
                return 1
        elif is_local_rpm(pkg):
            path = local_rpm_path(pkg)
            if not path.exists():
                print(colors.error(_("Error: file not found: {pkg}").format(pkg=pkg)))
                return 1
        else:
            package_names.append(pkg)
            continue

        info = read_rpm_header(path)
        if not info:
            print(colors.error(_("Error: cannot read RPM file: {pkg}").format(pkg=pkg)))
            return 1
        if verify_sigs:
            valid, error = verify_rpm_signature(path)
            if not valid:
                print(colors.error(_("Error: signature verification failed for {pkg}").format(pkg=pkg)))
                print(colors.error(f"  {error}"))
                print(colors.dim(_("  Use --nosignature to skip verification (not recommended)")))
                return 1
        local_rpm_paths.append(str(path.resolve()))
        local_rpm_infos.append(info)

    # If we have local RPMs, show what we're upgrading
    if local_rpm_infos:
        print(_("Local RPM files ({count}):").format(count=len(local_rpm_infos)))
        for info in local_rpm_infos:
            print(f"  {info['nevra']}")

    download_only = getattr(args, 'download_only', False)

    # Check root (not required for --download-only or chroot installs)
    allow_no_root = getattr(args, 'allow_no_root', False)
    if not download_only and not allow_no_root:
        require_privileges(action_id="org.mageia.urpm.upgrade")

    # Resolve upgrades
    # For upgrades, don't install recommends by default (unlike install)
    # This matches urpmi --auto-update behavior
    install_recommends = getattr(args, 'with_recommends', False)
    resolver = _create_resolver(db, args, install_recommends=install_recommends)

    # Add local RPMs to resolver pool before resolution
    if local_rpm_infos:
        resolver.add_local_rpms(local_rpm_infos)
        # Add local package names to the list
        for info in local_rpm_infos:
            package_names.append(info['name'])

    # Naming a held package overrides its hold, which the resolver
    # implements by leaving it out of the locks.  Ask first: the hold
    # may be months old and its reason forgotten, and this is the one
    # command that can undo it without saying so.
    if package_names and not confirm_hold_override(
            db, package_names, auto=getattr(args, 'auto', False),
            operation="upgrade"):
        return 1

    atomic = bool(getattr(args, 'atomic', False))
    if upgrade_all:
        print(_("Resolving system upgrade..."))
        result = resolver.resolve_upgrade(atomic=atomic)
    else:
        print(_("Resolving upgrade for: {packages}").format(packages=', '.join(package_names)))
        # Build set of local package names for special handling
        local_pkg_names = {info['name'] for info in local_rpm_infos}
        result = resolver.resolve_upgrade(package_names, local_packages=local_pkg_names,
                                          atomic=atomic)

    if not result.success:
        print(colors.error(_("Resolution failed:")))
        for prob in result.problems:
            print(f"  {colors.error(prob)}")
        return 1

    # Show warnings for held packages
    held_count = 0
    if hasattr(resolver, '_held_upgrade_warnings') and resolver._held_upgrade_warnings:
        held_count += len(resolver._held_upgrade_warnings)
    if hasattr(resolver, '_held_obsolete_warnings') and resolver._held_obsolete_warnings:
        held_count += len(resolver._held_obsolete_warnings)

    if held_count > 0:
        print(colors.warning("\n" + _("Held packages ({count}) skipped:").format(count=held_count)))
        if hasattr(resolver, '_held_upgrade_warnings') and resolver._held_upgrade_warnings:
            for held_pkg in resolver._held_upgrade_warnings:
                print("  " + colors.warning(held_pkg) + " " + _("(upgrade skipped)"))
        if hasattr(resolver, '_held_obsolete_warnings') and resolver._held_obsolete_warnings:
            for held_pkg, obsoleting_pkg in resolver._held_obsolete_warnings:
                print("  " + colors.warning(held_pkg) + " " + _("(would be obsoleted by {pkg})").format(pkg=obsoleting_pkg))
        print("\n  " + _("Use '{cmd}' to allow changes.").format(cmd=colors.dim('urpm hold remove <package>')))

    # Render skipped-jobs report (best-effort partial transactions).
    # Exit code 2 is reserved for "transaction completed but at least
    # one package was dropped" — see ``urpm.1`` ``EXIT CODES``.
    from .. import display as _display
    _display.print_skipped_jobs(
        list(result.skipped or []),
        show_all=_display.get_show_all(),
        command_hint="urpm upgrade",
        operation="upgrade",
    )
    partial_exit = 2 if result.skipped else 0

    if not result.actions:
        if not result.skipped:
            print(colors.success(_("All packages are up to date.")))
        return partial_exit

    # Find orphaned dependencies (unless --noerase-orphans)
    # Pass all actions so orphan detection can simulate the full
    # post-transaction state.
    orphans = []
    cancelled_new_versions: set = set()
    if not getattr(args, 'noerase_orphans', False):
        plan = resolver.find_upgrade_orphans(
            result.actions, obsoleted_names=result.obsoleted_names,
        )

        # Pre-existing REMOVE actions already destined for erasure — don't
        # list the same name twice in the orphan summary.
        already_removed = {
            a.name for a in result.actions if a.action.value == 'remove'
        }
        orphans = [o for o in plan.removes if o.name not in already_removed]
        cancelled_new_versions = plan.cancelled_new_versions

        # Project ``cancelled_new_versions`` onto the transaction plan:
        # these are "orphan-on-arrival" packages whose new version must
        # not land in the rpmdb.  Emitting a REMOVE for a name that is
        # simultaneously INSTALL-planned would cause rpm's transaction
        # engine to silently no-op both sides (cf. test_auto_select_f),
        # so we drop the incoming action here and skip the matching
        # downloaded RPM further below.
        if cancelled_new_versions:
            from ...core.resolver import TransactionType
            _cancel_types = {
                TransactionType.INSTALL,
                TransactionType.UPGRADE,
                TransactionType.DOWNGRADE,
                TransactionType.REINSTALL,
            }
            result.actions = [
                a for a in result.actions
                if not (a.action in _cancel_types
                        and a.name.lower() in cancelled_new_versions)
            ]

    # --with-suggests: iterate ``find_available_suggests`` and inject the
    # resulting SUGGESTED actions into ``result.actions`` so the
    # transaction summary and the download layer both see them.
    # Historically the flag was parsed but never consumed on the upgrade
    # path — see helpers/suggests.py for the shared implementation.
    if getattr(args, 'with_suggests', False):
        from ..helpers.suggests import (
            SuggestsAborted,
            resolve_iterative_suggests,
        )
        try:
            extra_suggests, _leftover = resolve_iterative_suggests(
                resolver,
                initial_actions=result.actions,
                choices={},
                # ``--prefer`` is not exposed on upgrade today, so the
                # matcher has no user hints — providers are still filtered
                # by installed-arch and by ``--arch``.
                preferences=PreferencesMatcher(None),
                auto=getattr(args, 'auto', False),
            )
        except SuggestsAborted:
            return 1
        if extra_suggests:
            result.actions.extend(extra_suggests)

    # Categorize actions (after the orphan projection above)
    upgrades = [a for a in result.actions if a.action.value == 'upgrade']
    installs = [a for a in result.actions if a.action.value == 'install']
    removes = [a for a in result.actions if a.action.value == 'remove']
    downgrades = [a for a in result.actions if a.action.value == 'downgrade']

    # Build NEVRA list for packages replaced via Obsoletes.
    # SHOW_ACTIVE hides them from result.actions, so we look up their
    # installed version from the rpmdb.
    obsoleted_nevras = []
    if result.obsoleted_names:
        try:
            from ...core import rpmdb
            for oname in sorted(result.obsoleted_names):
                for pkg in rpmdb.query_by_name(oname):
                    obsoleted_nevras.append(pkg.nevra)
        except Exception:
            # rpmdb unreadable — fall back to the plain name list so
            # the caller still gets *something* to display.
            obsoleted_nevras = sorted(result.obsoleted_names)

    # Show packages by category
    from .. import colors, display
    print("\n" + colors.bold(_("Transaction summary:")))
    if upgrades:
        print("\n  " + colors.info(_("Upgrade ({count}):").format(count=len(upgrades))))
        pkg_names = [a.nevra for a in sorted(upgrades, key=lambda x: x.name.lower())]
        display.print_package_list(pkg_names, indent=4, color_func=colors.info)
    if installs:
        print("\n  " + colors.success(_("Install ({count}) - new dependencies:").format(count=len(installs))))
        pkg_names = [a.nevra for a in sorted(installs, key=lambda x: x.name.lower())]
        display.print_package_list(pkg_names, indent=4, color_func=colors.success)
    # Merge explicit REMOVE actions with Obsoletes-replaced packages
    _obs_names = result.obsoleted_names or set()
    non_obs_removes = [a for a in removes if a.name not in _obs_names]
    obsoleted_all = [a.nevra for a in sorted(non_obs_removes, key=lambda x: x.name.lower())] + obsoleted_nevras
    if obsoleted_all:
        print("\n  " + colors.error(_("Remove ({count}) - obsoleted:").format(count=len(obsoleted_all))))
        display.print_package_list(obsoleted_all, indent=4, color_func=colors.error)
    if downgrades:
        print("\n  " + colors.warning(_("Downgrade ({count}):").format(count=len(downgrades))))
        pkg_names = [a.nevra for a in sorted(downgrades, key=lambda x: x.name.lower())]
        display.print_package_list(pkg_names, indent=4, color_func=colors.warning)
    if orphans:
        print("\n  " + colors.error(_("Remove ({count}) - orphaned dependencies:").format(count=len(orphans))))
        pkg_names = [a.nevra for a in sorted(orphans, key=lambda x: x.name.lower())]
        display.print_package_list(pkg_names, indent=4, color_func=colors.error)

    # The items are built here, before the prompt, so the summary can
    # say how much of the payload is already on the disk.  Enlarging
    # the mirror pool stays after the prompt — it writes server rows
    # and probes latencies — and the items pick the new mirrors up via
    # ``refresh_item_servers``.
    import dataclasses

    from ..helpers.transaction_sizes import compute_sizes, format_totals

    ops = PackageOperations(db)
    download_items, local_action_paths = ops.build_download_items(
        result.actions, resolver, local_rpm_infos
    )
    sizes = dataclasses.replace(
        compute_sizes(result.actions),
        cached=ops.cached_payload_bytes(
            download_items, urpm_root=getattr(args, 'urpm_root', None)))
    if sizes.download or sizes.installed or sizes.freed:
        print("\n" + format_totals(sizes, count=len(result.actions)))

    # Confirmation
    if not getattr(args, 'auto', False):
        try:
            if download_only:
                prompt = _("\nProceed with download? [y/N] ")
            else:
                prompt = _("\nProceed with upgrade? [y/N] ")
            response = input(prompt)
            if not confirm_yes(response):
                print(_("Aborted."))
                return 0
        except (KeyboardInterrupt, EOFError):
            print(_("\nAborted."))
            return 130

    if getattr(args, 'test', False):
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

    dl_results = []
    downloaded = 0

    if download_items:
        print("\n" + ngettext(
            "Downloading {count} package...",
            "Downloading {count} packages...",
            len(download_items)).format(count=len(download_items)))
        dl_opts = InstallOptions(
            use_peers=not getattr(args, 'no_peers', False),
            only_peers=getattr(args, 'only_peers', False),
            payload_dir=getattr(args, 'download_dir', '') or '',
        )

        # Multi-line progress display using DownloadProgressDisplay
        from .. import display
        progress_display = display.DownloadProgressDisplay(
            num_workers=get_settings().download.parallel)

        def progress(name, pkg_num, pkg_total, bytes_done, bytes_total,
                     item_bytes=None, item_total=None, slots_status=None,
                     coordinator_speed=0.0):
            # Use the coordinator's time-windowed cumulative speed —
            # see comment in install.py progress callback.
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

        # Check failures
        failed = [r for r in dl_results if not r.success]
        if failed:
            print(colors.error("\n" + ngettext(
                "{count} download failed:",
                "{count} downloads failed:",
                len(failed)).format(count=len(failed))))
            for r in failed[:5]:
                print(f"  {colors.error(r.item.name)}: {r.error}")
            return 1

        # Download summary with provenance and timing
        cache_str = colors.warning(str(cached)) if cached > 0 else colors.dim(str(cached))
        sources = display.format_download_sources(peer_stats)
        time_str = display.format_duration(download_elapsed)
        if sources:
            print("  " + _("{downloaded} ({sources}), {cached} from cache in {time}").format(
                downloaded=colors.success(_("{count} downloaded").format(count=downloaded)),
                sources=sources, cached=cache_str, time=time_str))
        else:
            print("  " + _("{downloaded}, {cached} from cache in {time}").format(
                downloaded=colors.success(_("{count} downloaded").format(count=downloaded)),
                cached=cache_str, time=time_str))

        if downloaded > 0:
            PackageOperations.notify_urpmd_cache_invalidate()

    # --download-only: stop here, do not install
    if download_only:
        print(colors.success(_("\nPackages downloaded to cache. Use 'urpm upgrade' to install them later.")))
        return partial_exit

    rpm_paths = [r.path for r in dl_results if r.success and r.path]
    rpm_paths.extend(local_action_paths)

    # Set correct reasons on actions for transaction history
    from ...core.resolver import InstallReason
    explicit_names = set(p.lower() for p in package_names) if package_names else set()
    for action in result.actions:
        if action.name.lower() in explicit_names or upgrade_all:
            action.reason = InstallReason.EXPLICIT
        else:
            action.reason = InstallReason.DEPENDENCY

    # Names needed later for history and the resilient_install call.
    orphan_names = [a.name for a in orphans] if orphans else []

    # Skip downloaded RPMs whose new version has been cancelled — these
    # are the "orphan-on-arrival" packages whose INSTALL/UPGRADE action
    # was dropped above.  Matching is done on a lowercased basename
    # prefix to tolerate any case drift between package names and
    # on-disk filenames.
    if cancelled_new_versions:
        import os
        rpm_paths = [
            p for p in rpm_paths
            if not any(os.path.basename(p).lower().startswith(f"{n}-")
                       for n in cancelled_new_versions)
        ]

    # Include orphans in transaction recording (with 'orphan' reason)
    all_record_actions = list(result.actions)
    if orphans:
        for o in orphans:
            o.reason = 'orphan'
        all_record_actions.extend(orphans)

    # Record transaction
    if upgrade_all:
        cmd_line = "urpm upgrade"
    else:
        cmd_line = "urpm update " + " ".join(package_names)
    transaction_id = ops.begin_transaction('upgrade', cmd_line, all_record_actions)

    from ...core.config import get_rpm_root
    rpm_root = get_rpm_root(getattr(args, 'root', None), getattr(args, 'urpm_root', None))
    upgrade_opts = InstallOptions(
        verify_signatures=not getattr(args, 'nosignature', False),
        force=getattr(args, 'force', False),
        test=getattr(args, 'test', False),
        root=rpm_root or "/",
        use_userns=bool(getattr(args, 'allow_no_root', False) and rpm_root),
        config_policy=getattr(args, 'config_policy', 'keep'),
        payload_dir=getattr(args, 'download_dir', '') or '',
    )

    remove_names = [a.name for a in removes] if removes else []

    if not rpm_paths and not remove_names and not orphan_names:
        ops.complete_transaction(transaction_id)
        return 0

    # Determine transaction mode: smart sync (default) or full sync (--sync)
    # Full sync also required for --config-policy (needs rpmnew_files from ts.run).
    full_sync = getattr(args, 'sync', False)
    if getattr(args, 'config_policy', 'keep') != 'keep':
        full_sync = True

    # Force full sync if any package provides should-restart:system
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
                _("System restart required ({packages}) — forcing full sync.").format(
                    packages=pkgs,
                )
            ))

    all_erase_names = list(remove_names)
    if orphan_names:
        all_erase_names.extend(orphan_names)

    def _unmark_orphans(_qr):
        """``after_complete`` hook: announce the orphans we just took
        the time to remove and drop them from the deps list."""
        if orphan_names:
            print(colors.dim("  " + ngettext(
                "{count} orphaned package removed",
                "{count} orphaned packages removed",
                len(orphan_names)).format(count=len(orphan_names))))
            resolver.unmark_packages(orphan_names)

    from ._install_pipeline import run_install_transaction
    exit_code = run_install_transaction(
        args, ops, resolver,
        mode="upgrade",
        result=result,
        rpm_paths=rpm_paths,
        download_items=download_items,
        transaction_id=transaction_id,
        install_opts=upgrade_opts,
        full_sync=full_sync,
        restart_info=restart_info,
        header_template=ngettext(
            "Upgrading {count} package...",
            "Upgrading {count} packages...",
            len(rpm_paths) if rpm_paths else 1,
        ),
        success_message_kind="upgraded",
        erase_names=all_erase_names,
        orphan_names=None,
        after_complete=_unmark_orphans,
    )
    if exit_code != 0:
        return exit_code

    # Post-success unmarks specific to upgrade: REMOVE actions also
    # drop from the explicit deps list (the helper's
    # mark_dependencies only handles install/upgrade actions).
    removed = [a.name for a in result.actions if a.action.value == 'remove']
    if removed:
        resolver.unmark_packages(removed)

    return partial_exit


