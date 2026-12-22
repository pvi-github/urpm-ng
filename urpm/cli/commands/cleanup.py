"""Package cleanup commands: autoremove, mark, hold, unhold, cleandeps."""

from typing import TYPE_CHECKING

from ...i18n import _, ngettext, confirm_yes
if TYPE_CHECKING:
    from ...core.database import PackageDatabase

from ..helpers.kernel import (
    get_blacklist as _get_blacklist,
    get_redlist as _get_redlist,
    find_old_kernels as _find_old_kernels,
    find_faildeps as _find_faildeps,
)
from ..helpers.package import extract_pkg_name as _extract_pkg_name
from ..helpers.failure_report import print_errors


def _split_by_protection(names):
    """Sort package names into (blocked, warned, safe).

    The blacklist and the redlist used to be read in exactly one place,
    ``cmd_autoremove``.  Every other path that removes orphans, the
    interactive triage and ``cleandeps``, was free to offer a package
    the classic path refuses to touch, which is how a blacklist meant
    to keep a system bootable stopped applying to the flow most likely
    to be used after a distupgrade.

    Args:
        names: iterable of package names.

    Returns:
        ``(blocked, warned, safe)``, three lists in the input order.
    """
    blacklist = _get_blacklist()
    redlist = _get_redlist()
    blocked, warned, safe = [], [], []
    for name in names:
        if name in blacklist:
            blocked.append(name)
        elif name in redlist:
            warned.append(name)
        else:
            safe.append(name)
    return blocked, warned, safe


def _report_rescued(resolver, to_remove, kept_names, colors):
    """Pull back from *to_remove* whatever the survivors still need.

    Returns the filtered removal list.  Prints what was rescued, and
    why, so it reaches the operator before the confirmation rather than
    as an rpm rejection after it.
    """
    rescued = resolver.needed_by_kept(set(to_remove), kept_names)
    if not rescued:
        return to_remove
    print("\n  " + colors.info(ngettext(
        "{count} package kept as well, needed by the packages above:",
        "{count} packages kept as well, needed by the packages above:",
        len(rescued)).format(count=len(rescued))))
    for name in sorted(rescued):
        print(f"    {colors.info(name)}")
    return [n for n in to_remove if n not in rescued]


def cmd_autoremove(args, db: 'PackageDatabase') -> int:
    """Handle autoremove command - unified cleanup."""
    import platform
    import signal

    from .. import colors
    from ...core.resolver import Resolver, format_size
    from ...auth.privileges import require_privileges
    from ...core.background_install import (
        check_background_error, clear_background_error,
        InstallLock
    )
    from ...core.transaction_queue import TransactionQueue, TransactionProgress, TransactionPhase

    # Check for previous background errors
    prev_error = check_background_error()
    if prev_error:
        print(colors.warning(_("Warning: Previous background operation had an error:")))
        print(colors.warning(f"  {prev_error}"))
        print(colors.dim(_("  (This message will not appear again)")))
        clear_background_error()

    # Determine which selectors are active
    do_orphans = getattr(args, 'orphans', False)
    do_kernels = getattr(args, 'kernels', False)
    do_faildeps = getattr(args, 'faildeps', False)
    do_builddeps = getattr(args, 'buildrequires', False)
    do_all = getattr(args, 'all', False)
    interactive = getattr(args, 'interactive', False)

    # --all enables everything
    if do_all:
        do_orphans = do_kernels = do_faildeps = do_builddeps = True

    # --interactive implies --orphans and refuses to combine with the
    # other selectors : the triage flow is orphan-specific by design.
    if interactive:
        do_orphans = True
        if do_kernels or do_faildeps or do_builddeps or do_all:
            from .. import colors
            print(colors.error(_(
                "--interactive only triages orphans ; drop --kernels / "
                "--faildeps / --buildrequires / --all.")))
            return 2

    # Default to --orphans if no selector specified
    if not (do_orphans or do_kernels or do_faildeps or do_builddeps):
        do_orphans = True

    arch = platform.machine()
    root = getattr(args, 'root', None)
    urpm_root = getattr(args, 'urpm_root', None)
    resolver = Resolver(db, arch=arch, root=root, urpm_root=urpm_root)

    # Interactive orphan triage : delegates to a distinct flow that
    # asks per-package decisions and returns two sets (to_remove,
    # to_keep) to apply.  Reuses the existing erase pipeline for the
    # actual apply.
    if interactive:
        return _cmd_autoremove_interactive(args, db, resolver, root, urpm_root)

    # Collect packages to remove from each selector
    packages_to_remove = []  # List of (name, nevra, size, reason)
    faildeps_trans_ids = []  # Transaction IDs to mark as cleaned

    # --orphans: orphaned packages
    if do_orphans:
        print(_("Searching for orphaned packages..."))
        orphans = resolver.find_all_orphans()
        for o in orphans:
            packages_to_remove.append((o.name, o.nevra, o.size, 'orphan'))
        if orphans:
            print("  " + ngettext(
                "Found {count} orphaned package",
                "Found {count} orphaned packages",
                len(orphans)).format(count=colors.warning(str(len(orphans)))))
        else:
            print(colors.success(_("  No orphaned packages found")))

    # --kernels: old kernels
    if do_kernels:
        print(_("Searching for old kernels..."))
        old_kernels = _find_old_kernels(keep_count=2)
        for name, nevra, size in old_kernels:
            packages_to_remove.append((name, nevra, size, 'old-kernel'))
        if old_kernels:
            print("  " + ngettext(
                "Found {count} old kernel package",
                "Found {count} old kernel packages",
                len(old_kernels)).format(count=colors.warning(str(len(old_kernels)))))
        else:
            print(colors.success(_("  No old kernels found")))

    # --faildeps: orphan deps from interrupted transactions
    if do_faildeps:
        print(_("Searching for failed dependencies..."))
        faildeps, faildeps_trans_ids = _find_faildeps(db)
        for name, nevra in faildeps:
            packages_to_remove.append((name, nevra, 0, 'faildep'))
        if faildeps:
            print("  " + ngettext(
                "Found {count} failed dependency package",
                "Found {count} failed dependency packages",
                len(faildeps)).format(count=colors.warning(str(len(faildeps)))))
        else:
            print(colors.success(_("  No failed dependencies found")))

    # --buildrequires: packages installed as build dependencies
    if do_builddeps:
        print(_("Searching for build dependency packages..."))
        bd_orphans = resolver.find_all_builddep_orphans()
        for o in bd_orphans:
            packages_to_remove.append((o.name, o.nevra, o.size, 'builddep'))
        if bd_orphans:
            print("  " + ngettext(
                "Found {count} build dependency package",
                "Found {count} build dependency packages",
                len(bd_orphans)).format(count=colors.warning(str(len(bd_orphans)))))
        else:
            print(colors.success(_("  No build dependency packages found")))

    # Remove duplicates (keep first occurrence)
    seen = set()
    unique_packages = []
    for name, nevra, size, reason in packages_to_remove:
        if name not in seen:
            seen.add(name)
            unique_packages.append((name, nevra, size, reason))
    packages_to_remove = unique_packages

    if not packages_to_remove:
        print(colors.success(_("\nNothing to remove.")))
        return 0

    # Apply blacklist and redlist protection
    by_name = {pkg[0]: pkg for pkg in packages_to_remove}
    blocked_n, warned_n, safe_n = _split_by_protection(by_name)
    blocked = [by_name[n] for n in blocked_n]
    warned = [by_name[n] for n in warned_n]
    safe = [by_name[n] for n in safe_n]

    # Report blocked packages
    if blocked:
        print("\n  " + colors.error(_("BLOCKED ({count})").format(count=len(blocked))) + " - " + _("critical system packages:"))
        for name, nevra, _s, _r in blocked:
            print(f"    {colors.error(nevra)}")
        print(colors.error(_("  These packages cannot be removed (system would be unusable)")))

    # Handle warned packages
    warned_kept = bool(warned)
    if warned and not getattr(args, 'auto', False):
        print("\n  " + colors.warning(_("WARNING ({count})").format(count=len(warned))) + " - " + _("generally useful packages:"))
        for name, nevra, _s, _r in warned:
            print(f"    {colors.warning(nevra)}")
        try:
            response = input(_("\n  Remove these warned packages anyway? [y/N] "))
            if confirm_yes(response):
                safe.extend(warned)
                warned_kept = False
            else:
                print(_("  Warned packages will be kept"))
        except (KeyboardInterrupt, EOFError):
            print(_("\n  Warned packages will be kept"))
    elif warned:
        # ``--auto``: no prompt, so the redlist keeps them silently.
        pass

    # Everything we just took out of the list stays installed, and what
    # it depends on must stay too.  Without this, keeping dhcp-client
    # while removing dhcp-common hands rpm a transaction it can only
    # refuse, after the operator has already confirmed it.
    kept_names = {pkg[0] for pkg in blocked}
    if warned_kept:
        kept_names.update(pkg[0] for pkg in warned)
    kept_safe = _report_rescued(
        resolver, [pkg[0] for pkg in safe], kept_names, colors)
    safe = [pkg for pkg in safe if pkg[0] in set(kept_safe)]

    packages_to_remove = safe

    if not packages_to_remove:
        print(colors.success(_("\nNothing safe to remove.")))
        return 0

    # Display summary
    total_size = sum(size for _n, _v, size, _r in packages_to_remove)
    print("\n" + colors.bold(ngettext(
        "The following package will be removed:",
        "The following {count} packages will be removed:",
        len(packages_to_remove)).format(count=len(packages_to_remove))))
    from .. import display

    # Group by reason for display
    by_reason = {}
    for name, nevra, size, reason in packages_to_remove:
        if reason not in by_reason:
            by_reason[reason] = []
        by_reason[reason].append(nevra)

    reason_labels = {
        'orphan': _('Orphaned packages'),
        'old-kernel': _('Old kernels'),
        'faildep': _('Failed dependencies'),
        'builddep': _('Build dependencies'),
    }

    for reason, nevras in by_reason.items():
        label = reason_labels.get(reason, reason)
        print("\n  " + colors.error(_("{label} ({count}):").format(label=label, count=len(nevras))))
        display.print_package_list(sorted(nevras), indent=4, color_func=colors.error)

    print("\n" + _("Disk space to free: {size}").format(size=format_size(total_size)))

    # Confirmation
    if not getattr(args, 'auto', False):
        try:
            response = input(_("\nRemove these packages? [y/N] "))
            if not confirm_yes(response):
                print(_("Aborted."))
                return 0
        except (KeyboardInterrupt, EOFError):
            print(_("\nAborted."))
            return 130

    # Check root (not required for chroot operations)
    allow_no_root = getattr(args, 'allow_no_root', False)
    if not allow_no_root:
        require_privileges(action_id="org.mageia.urpm.remove")

    # Build command line for history
    cmd_parts = ["urpm", "autoremove"]
    if do_orphans and not do_all:
        cmd_parts.append("--orphans")
    if do_kernels and not do_all:
        cmd_parts.append("--kernels")
    if do_faildeps and not do_all:
        cmd_parts.append("--faildeps")
    if do_builddeps and not do_all:
        cmd_parts.append("--buildrequires")
    if do_all:
        cmd_parts.append("--all")
    cmd_line = " ".join(cmd_parts)

    transaction_id = db.begin_transaction('autoremove', cmd_line)

    # Record packages
    for name, nevra, size, reason in packages_to_remove:
        db.record_package(transaction_id, nevra, name, 'remove', reason)

    # Setup interrupt handler
    interrupted = [False]
    original_handler = signal.getsignal(signal.SIGINT)

    def sigint_handler(signum, frame):
        if interrupted[0]:
            print(_("\n\nForce abort!"))
            db.abort_transaction(transaction_id)
            signal.signal(signal.SIGINT, original_handler)
            raise KeyboardInterrupt
        else:
            interrupted[0] = True
            print(_("\n\nInterrupt requested - finishing current package..."))

    signal.signal(signal.SIGINT, sigint_handler)

    try:
        print("\n" + ngettext(
            "Removing {count} package...",
            "Removing {count} packages...",
            len(packages_to_remove)).format(count=len(packages_to_remove)))
        package_names = [name for name, _v, _s, _r in packages_to_remove]

        # Check if another operation is in progress
        install_root = getattr(args, 'root', None) or getattr(args, 'urpm_root', None)
        lock = InstallLock(root=install_root)
        if not lock.acquire(blocking=False):
            print(colors.warning(_("  RPM database is locked by another process.")))
            print(colors.dim(_("  Waiting for lock... (Ctrl+C to cancel)")))
            lock.acquire(blocking=True)
        lock.release()  # Release - child will acquire its own lock

        last_erase_shown = [None]

        # Build transaction queue
        from ...core.config import get_rpm_root
        rpm_root = get_rpm_root(getattr(args, 'root', None), getattr(args, 'urpm_root', None))
        use_userns = bool(allow_no_root and rpm_root)
        queue = TransactionQueue(root=rpm_root or "/", use_userns=use_userns)
        queue.add_erase(package_names, operation_id="autoremove")

        # Progress callback
        def queue_progress(tp: TransactionProgress):
            if tp.phase in (TransactionPhase.VERIFY, TransactionPhase.PREPARE):
                return
            if tp.phase == TransactionPhase.SCRIPT:
                print(f"\r\033[K  [{tp.packages_done}/{tp.packages_total}] Running: {tp.script_name}", end='', flush=True)
            elif last_erase_shown[0] != tp.package_name:
                print(f"\r\033[K  [{tp.packages_done}/{tp.packages_total}] {tp.package_name}", end='', flush=True)
                last_erase_shown[0] = tp.package_name

        # Execute the queue
        sync_mode = getattr(args, 'sync', False)
        queue_result = queue.execute(progress_callback=queue_progress, full_sync=sync_mode)

        # Print done
        # Claim completion only when the transaction actually ran:
        # rpm can reject at ts.check(), before touching a package.
        print("\r\033[K", end='')
        if queue_result.success:
            print(f"  [{len(package_names)}/{len(package_names)}] " + _("done"))

        if not queue_result.success:
            print(colors.error("\n" + _("Removal failed:")))
            print_errors(queue_result.collect_errors(), limit=0)
            db.abort_transaction(transaction_id)
            return 1

        if interrupted[0]:
            print(colors.warning("\n  " + _("Autoremove interrupted")))
            db.abort_transaction(transaction_id)
            return 130

        # The verdicts before the announcement: rpm keeps a package
        # whose ``%preun`` failed, and the count used to be what was
        # handed over rather than what really left.
        from ...core.operations import PackageOperations
        from ..helpers.outcome_report import (
            erased_count, record_outcomes, report_dropped)
        outcomes = record_outcomes(PackageOperations(db), transaction_id,
                                   queue_result, root=rpm_root or "/")

        removed_count = erased_count(
            outcomes,
            queue_result.operations[0].count
            if queue_result.operations else len(package_names))
        print(colors.success("  " + ngettext(
            "{count} package removed",
            "{count} packages removed",
            removed_count).format(count=removed_count)))

        exit_code = report_dropped(outcomes)

        # Mark faildeps transactions as cleaned
        if faildeps_trans_ids:
            for tid in faildeps_trans_ids:
                db.conn.execute(
                    "UPDATE history SET status = 'cleaned' WHERE id = ?",
                    (tid,)
                )
            db.conn.commit()

        db.complete_transaction(transaction_id)

        # Update installed-through-deps.list for urpmi compatibility
        resolver.unmark_packages(package_names)

        # Update builddeps tracking list
        resolver.unmark_builddep_packages(package_names)

        return exit_code

    except Exception as e:
        db.abort_transaction(transaction_id)
        raise
    finally:
        signal.signal(signal.SIGINT, original_handler)


def _cmd_autoremove_interactive(
    args, db: 'PackageDatabase', resolver, root, urpm_root
) -> int:
    """Interactive orphan triage flow (kept / removed / skipped per pkg).

    Splits into three phases :

    1. **Discovery** — reuses ``resolver.find_all_orphans()`` and enriches
       every survivor into an :class:`OrphanInfo` for the TUI to display.
    2. **Session** — hands off to :class:`TriageSession`, which is
       exercised by unit tests via scripted stdin.  It returns a
       :class:`TriageResult` : which names to erase, which to promote
       explicit.
    3. **Apply** — ``keep`` names go through :meth:`Resolver.mark_as_explicit`
       (no rpm transaction — just the tracking file).  ``remove`` names
       are handed to the same ``TransactionQueue`` pipeline the classic
       ``--orphans`` flow uses, so we inherit its lock handling, root
       privilege check, progress display and history recording.
    """
    import platform
    import signal
    import sys

    from .. import colors
    from ...core.resolver import format_size
    from ...auth.privileges import require_privileges
    from ...core.background_install import InstallLock
    from ...core.transaction_queue import (
        TransactionQueue, TransactionProgress, TransactionPhase,
    )
    from ...core.config import get_rpm_root
    from ...core.resolution.orphan_classify import current_distmajor
    from ..helpers.orphans_triage import TriageSession

    if not sys.stdin.isatty():
        print(colors.error(_(
            "--interactive requires a TTY on stdin. "
            "Use 'urpm autoremove --orphans' for non-interactive mode.")))
        return 2

    print(_("Searching for orphaned packages..."))
    orphan_actions = resolver.find_all_orphans()
    if not orphan_actions:
        print(colors.success(_("No orphaned packages found.")))
        return 0

    # Apply the protection lists before the triage sees anything: a
    # blacklisted package must never be offered, and a redlisted one
    # needs the same confirmation the classic path asks for.
    blocked, warned, safe_names = _split_by_protection(
        [a.name for a in orphan_actions])
    if blocked:
        print("\n  " + colors.error(_("BLOCKED ({count})").format(
            count=len(blocked))) + " - " + _("critical system packages:"))
        for name in blocked:
            print(f"    {colors.error(name)}")
        print(colors.error(_(
            "  These packages cannot be removed (system would be unusable)")))
    if warned:
        print("\n  " + colors.warning(_("WARNING ({count})").format(
            count=len(warned))) + " - " + _("generally useful packages:"))
        for name in warned:
            print(f"    {colors.warning(name)}")
        try:
            if confirm_yes(input(_(
                    "\n  Triage these warned packages too? [y/N] "))):
                safe_names.extend(warned)
                warned = []
            else:
                print(_("  Warned packages will be kept"))
        except (KeyboardInterrupt, EOFError):
            print(_("\n  Warned packages will be kept"))

    if not safe_names:
        print(colors.success(_("\nNothing safe to triage.")))
        return 0

    print(_("  Enriching metadata for {n} orphans...").format(
        n=len(safe_names)))
    names = safe_names
    infos = resolver.enrich_orphans(names)
    if not infos:
        print(colors.error(_("Could not enrich orphan metadata.")))
        return 1

    session = TriageSession(
        orphans=infos,
        current_major=current_distmajor(root=root or "/"),
        initial_filters=getattr(args, 'filter', None) or [],
    )
    result = session.run()

    if not (result.to_remove or result.to_keep):
        print(_("No decisions made ; nothing applied."))
        return 0

    # Phase 3a — promote 'keep' names to explicit.  No rpm transaction :
    # this only rewrites installed-through-deps.list so future
    # autoremove runs stop proposing them.
    if result.to_keep:
        resolver.mark_as_explicit(result.to_keep)
        print(colors.success(
            _("Marked {n} packages as kept (explicit).").format(
                n=len(result.to_keep))))

    if not result.to_remove:
        return 0

    # Everything that stays installed and still needs something we are
    # about to remove has to pull it back.  Keeping part of the set is
    # the whole point of a triage, so this is the normal case here, not
    # an edge one: the run that surfaced it kept 40 packages and queued
    # the three pcre libraries one of them requires.
    #
    # Only orphans need to be considered as survivors: a non-orphan
    # requiring one of these would have kept it out of the orphan list
    # in the first place.
    kept_names = ({p.name for p in infos} - set(result.to_remove)
                  | set(blocked) | set(warned))
    result.to_remove = _report_rescued(
        resolver, result.to_remove, kept_names, colors)
    if not result.to_remove:
        print(colors.success(_("\nNothing left to remove.")))
        return 0

    # Phase 3b — erase pipeline.  Mirrors the classic --orphans branch
    # in cmd_autoremove : same lock, same privilege check, same
    # TransactionQueue, same history recording.
    allow_no_root = getattr(args, 'allow_no_root', False)
    if not allow_no_root:
        require_privileges(action_id="org.mageia.urpm.remove")

    total_size = sum(p.size for p in infos if p.name in set(result.to_remove))
    print("\n" + ngettext(
        "The following package will be removed:",
        "The following {count} packages will be removed:",
        len(result.to_remove)).format(count=len(result.to_remove)))
    for name in result.to_remove:
        print(f"  {colors.error(name)}")
    print("\n" + _("Disk space to free: {size}").format(
        size=format_size(total_size)))

    cmd_line = "urpm autoremove --interactive"
    transaction_id = db.begin_transaction('autoremove', cmd_line)
    for name in result.to_remove:
        info = next((p for p in infos if p.name == name), None)
        db.record_package(
            transaction_id,
            info.nevra if info else name,
            name, 'remove', 'orphan')

    interrupted = [False]
    original_handler = signal.getsignal(signal.SIGINT)

    def sigint_handler(signum, frame):
        if interrupted[0]:
            print(_("\n\nForce abort!"))
            db.abort_transaction(transaction_id)
            signal.signal(signal.SIGINT, original_handler)
            raise KeyboardInterrupt
        else:
            interrupted[0] = True
            print(_("\n\nInterrupt requested - finishing current package..."))

    signal.signal(signal.SIGINT, sigint_handler)

    try:
        install_root = root or urpm_root
        lock = InstallLock(root=install_root)
        if not lock.acquire(blocking=False):
            print(colors.warning(_("  RPM database is locked by another process.")))
            print(colors.dim(_("  Waiting for lock... (Ctrl+C to cancel)")))
            lock.acquire(blocking=True)
        lock.release()  # child re-acquires

        rpm_root = get_rpm_root(root, urpm_root)
        use_userns = bool(allow_no_root and rpm_root)
        queue = TransactionQueue(root=rpm_root or "/", use_userns=use_userns)
        queue.add_erase(result.to_remove, operation_id="autoremove")

        last_shown = [None]

        def queue_progress(tp: TransactionProgress):
            if tp.phase in (TransactionPhase.VERIFY, TransactionPhase.PREPARE):
                return
            if tp.phase == TransactionPhase.SCRIPT:
                print(f"\r\033[K  [{tp.packages_done}/{tp.packages_total}] "
                      f"Running: {tp.script_name}", end='', flush=True)
            elif last_shown[0] != tp.package_name:
                print(f"\r\033[K  [{tp.packages_done}/{tp.packages_total}] "
                      f"{tp.package_name}", end='', flush=True)
                last_shown[0] = tp.package_name

        sync_mode = getattr(args, 'sync', False)
        queue_result = queue.execute(
            progress_callback=queue_progress, full_sync=sync_mode)

        # Claim completion only when the transaction actually ran:
        # rpm can reject at ts.check(), before touching a package.
        print("\r\033[K", end='')
        if queue_result.success:
            print(f"  [{len(result.to_remove)}/{len(result.to_remove)}] " + _("done"))

        if not queue_result.success:
            print(colors.error("\n" + _("Removal failed:")))
            print_errors(queue_result.collect_errors(), limit=0)
            db.abort_transaction(transaction_id)
            return 1

        if interrupted[0]:
            print(colors.warning("\n  " + _("Autoremove interrupted")))
            db.abort_transaction(transaction_id)
            return 130

        # Same as the classic path: judge against the rpm database
        # before saying anything about the result.
        from ...core.operations import PackageOperations
        from ..helpers.outcome_report import (
            erased_count, record_outcomes, report_dropped)
        outcomes = record_outcomes(PackageOperations(db), transaction_id,
                                   queue_result, root=rpm_root or "/")

        removed = erased_count(
            outcomes,
            queue_result.operations[0].count
            if queue_result.operations else len(result.to_remove))
        print(colors.success("  " + ngettext(
            "{count} package removed",
            "{count} packages removed",
            removed).format(count=removed)))

        exit_code = report_dropped(outcomes)

        db.complete_transaction(transaction_id)
        resolver.unmark_packages(result.to_remove)
        return exit_code

    except Exception:
        db.abort_transaction(transaction_id)
        raise
    finally:
        signal.signal(signal.SIGINT, original_handler)


def _resolve_installed_specs(packages):
    """Pair each spec the operator typed with the Name it designates.

    The second element is ``None`` when nothing installed answers to
    it.  Every spelling rpm prints is accepted, so a spec pasted out of
    ``rpm -q`` or ``rpm -qa`` names its package instead of being
    reported absent — see
    :func:`urpm.core.rpmdb.resolve_installed`.

    Raises when the rpm bindings are missing, which the callers turn
    into their own message.
    """
    from ...core import rpmdb
    return [(spec, rpmdb.resolve_installed(spec)) for spec in packages]


def _hold_targets(packages):
    """Pair each spec with the installed build a hold would freeze.

    Returns ``(spec, name, evr)`` triples.  ``name`` is ``None`` when
    nothing installed answers to the spec, which is the one case
    ``hold add`` must refuse: :meth:`~urpm.core.resolver.Resolver.
    _add_hold_locks` only locks names that are installed, so a hold
    recorded under any other spelling protects nothing while the list
    shows it as active.

    ``evr`` is ``None`` when several builds answer to the name
    (``kernel``): the lock is posted on the name, so recording one of
    them would misrepresent what it covers.

    Raises when the rpm bindings are missing, which the caller reports.
    """
    from ...core import rpmdb
    targets = []
    for spec in packages:
        name = rpmdb.resolve_installed(spec)
        if name is None:
            targets.append((spec, None, None))
            continue
        builds = rpmdb.query_by_name(name)
        evr = builds[0].evr if len(builds) == 1 else None
        targets.append((spec, name, evr))
    return targets


def cmd_mark(args, db: 'PackageDatabase') -> int:
    """Handle mark command - mark packages as manual or auto-installed."""
    from .. import colors
    from ...auth.privileges import require_privileges
    from ...core.resolver import Resolver

    # ``urpm mark show`` is read-only, so the privilege check is gated
    # on the mutation subcommands.  Any other command falls through to
    # the usage hint and never touches the DB.
    if args.mark_command in ('manual', 'm', 'explicit', 'auto', 'a', 'dep'):
        require_privileges(action_id="org.mageia.urpm.media-manage")

    resolver = Resolver(db)

    if args.mark_command in ('manual', 'm', 'explicit'):
        # Mark packages as explicitly installed (remove from unrequested)
        packages = args.packages
        unrequested = resolver._get_unrequested_packages()

        marked = []
        already_manual = []
        not_installed = []

        # rpmdb access via urpm.core.rpmdb — never open a librpm handle
        # in the parent (module contract).  The ``unrequested`` table
        # stores lowercased names, hence the comparison below.
        try:
            resolved = _resolve_installed_specs(packages)
        except Exception:
            print(colors.error(_("Error: rpm module not available")))
            return 1

        for spec, name in resolved:
            if name is None:
                not_installed.append(spec)
            elif name.lower() not in unrequested:
                already_manual.append(name)
            else:
                marked.append(name)

        if not_installed:
            print(colors.warning(_("Not installed: {packages}").format(packages=', '.join(not_installed))))

        if already_manual:
            print(_("Already manual: {packages}").format(packages=', '.join(already_manual)))

        if marked:
            resolver.mark_as_explicit(marked)
            print(colors.success(_("Marked as manual: {packages}").format(packages=', '.join(marked))))
            print(_("These packages are now protected from autoremove."))

        return 0 if marked or already_manual else 1

    elif args.mark_command in ('auto', 'a', 'dep'):
        # Mark packages as auto-installed (add to unrequested)
        packages = args.packages
        unrequested = resolver._get_unrequested_packages()

        marked = []
        already_auto = []
        not_installed = []

        # rpmdb access via urpm.core.rpmdb — never open a librpm
        # handle in the parent (module contract).
        try:
            resolved = _resolve_installed_specs(packages)
        except Exception:
            print(colors.error(_("Error: rpm module not available")))
            return 1

        for spec, name in resolved:
            if name is None:
                not_installed.append(spec)
            elif name.lower() in unrequested:
                already_auto.append(name)
            else:
                marked.append(name)

        if not_installed:
            print(colors.warning(_("Not installed: {packages}").format(packages=', '.join(not_installed))))

        if already_auto:
            print(_("Already auto: {packages}").format(packages=', '.join(already_auto)))

        if marked:
            resolver.mark_as_dependency(marked)
            print(colors.success(_("Marked as auto: {packages}").format(packages=', '.join(marked))))
            print(_("These packages can now be autoremoved if no longer needed."))

        return 0 if marked or already_auto else 1

    elif args.mark_command in ('show', 's', 'list'):
        # Show install reason for packages
        unrequested = resolver._get_unrequested_packages()

        # rpmdb access via urpm.core.rpmdb — never open a librpm
        # handle in the parent (module contract).  We need both the
        # lowercased key (for the ``unrequested`` lookup) and the
        # original case (to display back to the user — Perl module
        # packages are mixed-case).
        try:
            from ...core import rpmdb
            installed = {n.lower(): n for n in rpmdb.list_installed_names()}
        except Exception:
            print(colors.error(_("Error: rpm module not available")))
            return 1

        # With arguments, each one is resolved like the mutating
        # subcommands do; without, the whole installed set is listed
        # and there is nothing to resolve.
        if args.packages:
            try:
                entries = _resolve_installed_specs(args.packages)
            except Exception:
                print(colors.error(_("Error: rpm module not available")))
                return 1
        else:
            entries = [(name, name)
                       for _lower, name in sorted(installed.items())]

        manual_count = 0
        auto_count = 0

        for spec, name in entries:
            if name is None:
                print(f"{spec}: {colors.warning(_('not installed'))}")
            elif name.lower() in unrequested:
                print(f"{name}: {colors.info(_('auto'))}")
                auto_count += 1
            else:
                print(f"{name}: {colors.success(_('manual'))}")
                manual_count += 1

        if not args.packages:
            print("\n" + _("Total: {manual} manual, {auto} auto").format(manual=manual_count, auto=auto_count))

        return 0

    else:
        print(_("Usage: urpm mark <manual|auto|show> [packages...]"))
        return 1


def cmd_hold(args, db: 'PackageDatabase') -> int:
    """``urpm hold`` : freeze installed packages.

    A hold freezes a package **installed** in the state it is in. It
    is not a skip: masking candidates from the media is what
    ``urpm skip`` does, and the two answer different questions, « does
    it move » against « do we offer it ».
    """
    action = getattr(args, "hold_command", None)
    if action == "list":
        return _hold_list(args, db)
    if action == "add":
        return _hold_add(args, db)
    if action == "remove":
        return _hold_remove(args, db)
    return 1


def _hold_list(args, db: 'PackageDatabase') -> int:
    from .. import colors
    from datetime import datetime

    holds = db.list_holds()
    if not holds:
        print(_("No packages are held."))
        return 0

    # What is installed now, so a hold can say when the build it froze
    # is no longer the one on the machine.  urpm cannot move a locked
    # package, but an ``rpm -U`` behind its back can, and a hold that
    # predates a release upgrade ends up pointing at a build that is
    # gone.  Optional: the list still prints without the bindings.
    try:
        from ...core import rpmdb
    except ImportError:
        rpmdb = None

    print(_("Held packages ({count}):").format(count=len(holds)) + "\n")
    for hold in holds:
        ts = datetime.fromtimestamp(hold['added_timestamp'])
        reason = f" - {hold['reason']}" if hold['reason'] else ""
        name = hold['package_name']
        evr = hold.get('held_evr')
        print(f"  {colors.warning(name)}{reason}")
        if evr:
            print("    " + _("(frozen at {evr}, held since {date})").format(
                evr=evr, date=ts.strftime('%Y-%m-%d %H:%M')))
        else:
            print("    " + _("(held since {date})").format(
                date=ts.strftime('%Y-%m-%d %H:%M')))
        if rpmdb is None:
            continue
        installed = {build.evr for build in rpmdb.query_by_name(name)}
        if not installed:
            print("    " + colors.warning(_(
                "no longer installed, so this hold protects nothing")))
        elif evr and evr not in installed:
            print("    " + colors.warning(_(
                "the installed build is now {evr}").format(
                    evr=", ".join(sorted(installed)))))
    return 0


def _hold_add(args, db: 'PackageDatabase') -> int:
    from .. import colors
    from ...auth.privileges import require_privileges

    require_privileges(action_id="org.mageia.urpm.media-manage")

    # A hold freezes an installed build, so the spec has to name one.
    # Recording anything else was a silent no-op: a lock is only posted
    # for a name that is installed, and the list showed the hold as
    # active all the same.
    try:
        targets = _hold_targets(args.packages)
    except Exception:
        print(colors.error(_("Error: rpm module not available")))
        return 1

    added = []
    already_held = []
    not_installed = []

    for spec, name, evr in targets:
        if name is None:
            not_installed.append(spec)
        elif db.add_hold(name, getattr(args, "reason", None), evr=evr):
            added.append(name)
        else:
            already_held.append(name)

    if not_installed:
        print(colors.warning(_(
            "Not installed, so nothing to hold: {packages}"
        ).format(packages=', '.join(not_installed))))

    if already_held:
        print(_("Already held: {packages}").format(
            packages=', '.join(already_held)))

    if added:
        print(colors.success(_("Held: {packages}").format(
            packages=', '.join(added))))
        print(_("These packages will not be upgraded, nor replaced or "
                "removed by a package that obsoletes them.  Removing "
                "one by name still works."))

    return 0 if added or already_held else 1


def _hold_remove(args, db: 'PackageDatabase') -> int:
    from .. import colors
    from ...auth.privileges import require_privileges

    require_privileges(action_id="org.mageia.urpm.media-manage")

    removed = []
    not_held = []

    for pkg in args.packages:
        if db.remove_hold(pkg):
            removed.append(pkg)
        else:
            not_held.append(pkg)

    if not_held:
        print(_("Not held: {packages}").format(packages=', '.join(not_held)))

    if removed:
        print(colors.success(_("Unheld: {packages}").format(
            packages=', '.join(removed))))
        print(_("These packages can now be upgraded, and a package that "
                "obsoletes them may replace or remove them."))

    return 0 if removed else 1


def cmd_unhold(args, db: 'PackageDatabase') -> int:
    """``urpm unhold`` : kept, and says where the grammar went.

    The verb everybody knows keeps working.  It has no ambiguity of
    its own, unlike ``urpm hold <package>``, which argparse cannot
    tell from a subcommand.
    """
    from .. import colors

    print(colors.dim(_(
        "Note: the grammar changed, this is now `urpm hold remove`.")))
    return _hold_remove(args, db)


def cmd_cleandeps(args, db: 'PackageDatabase') -> int:
    """Handle cleandeps command - remove orphan deps from interrupted transactions."""
    import signal
    import platform
    from ...auth.privileges import require_privileges
    from ...core.resolver import Resolver
    from ...core.transaction_queue import TransactionQueue, TransactionProgress, TransactionPhase
    from ...core.background_install import InstallLock
    from .. import colors

    interrupted = db.get_interrupted_transactions()

    if not interrupted:
        print(_("No interrupted transactions found"))
        return 0

    # Collect all orphan deps
    all_orphans = []
    interrupted_ids = []
    for trans in interrupted:
        orphans = db.get_orphan_deps(trans['id'])
        if orphans:
            all_orphans.extend(orphans)
            interrupted_ids.append(trans['id'])

    if not all_orphans:
        print(_("No orphan dependencies to clean"))
        return 0

    # Remove duplicates while preserving order
    seen = set()
    unique_orphans = []
    for nevra in all_orphans:
        if nevra not in seen:
            seen.add(nevra)
            unique_orphans.append(nevra)
    all_orphans = unique_orphans

    print("\n" + _("Found {count} orphan dependencies from {trans} interrupted transaction(s):").format(
        count=len(all_orphans), trans=len(interrupted)))
    from .. import display
    display.print_package_list(all_orphans, max_lines=10)

    if not args.auto:
        try:
            answer = input(_("\nRemove these packages? [y/N] "))
            if not confirm_yes(answer):
                print(_("Aborted"))
                return 1
        except EOFError:
            print(_("\nAborted"))
            return 1

    # Check root
    require_privileges(action_id="org.mageia.urpm.remove")

    # Record transaction
    cmd_line = 'urpm cleandeps'
    transaction_id = db.begin_transaction('cleandeps', cmd_line)

    # Setup Ctrl+C handler
    interrupted_flag = [False]
    original_handler = signal.getsignal(signal.SIGINT)

    def sigint_handler(signum, frame):
        if interrupted_flag[0]:
            print(_("\n\nForce abort!"))
            db.abort_transaction(transaction_id)
            signal.signal(signal.SIGINT, original_handler)
            raise KeyboardInterrupt
        else:
            interrupted_flag[0] = True
            print(_("\n\nInterrupt requested - finishing current package..."))

    signal.signal(signal.SIGINT, sigint_handler)

    try:
        # Extract package names from NEVRAs for removal
        # Same protection lists as every other removal path.  This one
        # used to have none, so an interrupted transaction could take a
        # blacklisted package down with it.
        by_name = {}
        for nevra in all_orphans:
            by_name.setdefault(_extract_pkg_name(nevra), nevra)
        blocked, warned, safe_names = _split_by_protection(by_name)
        if blocked:
            print("\n  " + colors.error(_("BLOCKED ({count})").format(
                count=len(blocked))) + " - " + _("critical system packages:"))
            for name in blocked:
                print(f"    {colors.error(name)}")
        if warned:
            print("\n  " + colors.warning(_("WARNING ({count})").format(
                count=len(warned))) + " - " + _("generally useful packages:"))
            for name in warned:
                print(f"    {colors.warning(name)}")
            try:
                if confirm_yes(input(_(
                        "\n  Remove these warned packages anyway? [y/N] "))):
                    safe_names.extend(warned)
                    warned = []
                else:
                    print(_("  Warned packages will be kept"))
            except (KeyboardInterrupt, EOFError):
                print(_("\n  Warned packages will be kept"))

        safe_names = _report_rescued(
            resolver, safe_names, set(blocked) | set(warned), colors)
        if not safe_names:
            print(colors.success(_("\nNothing safe to remove.")))
            return 0

        packages_to_erase = []
        for name in safe_names:
            packages_to_erase.append(name)
            db.record_package(transaction_id, by_name[name], name,
                              'remove', 'cleandeps')

        # Check if another operation is in progress
        install_root = getattr(args, 'root', None) or getattr(args, 'urpm_root', None)
        lock = InstallLock(root=install_root)
        if not lock.acquire(blocking=False):
            print(colors.warning(_("  RPM database is locked by another process.")))
            print(colors.dim(_("  Waiting for lock... (Ctrl+C to cancel)")))
            lock.acquire(blocking=True)
        lock.release()  # Release - child will acquire its own lock

        # Erase packages
        print("\n" + ngettext(
            "Erasing {count} orphan dependency...",
            "Erasing {count} orphan dependencies...",
            len(packages_to_erase)).format(count=len(packages_to_erase)))

        last_erase_shown = [None]

        # Build transaction queue
        from ...core.config import get_rpm_root
        rpm_root = get_rpm_root(getattr(args, 'root', None), getattr(args, 'urpm_root', None))
        queue = TransactionQueue(root=rpm_root or "/")
        queue.add_erase(packages_to_erase, operation_id="cleandeps")

        # Progress callback
        def queue_progress(tp: TransactionProgress):
            if tp.phase in (TransactionPhase.VERIFY, TransactionPhase.PREPARE):
                return
            if tp.phase == TransactionPhase.SCRIPT:
                print(f"\r\033[K  [{tp.packages_done}/{tp.packages_total}] Running: {tp.script_name}", end='', flush=True)
            elif last_erase_shown[0] != tp.package_name:
                print(f"\r\033[K  [{tp.packages_done}/{tp.packages_total}] {tp.package_name}", end='', flush=True)
                last_erase_shown[0] = tp.package_name

        # Execute the queue
        sync_mode = getattr(args, 'sync', False)
        queue_result = queue.execute(progress_callback=queue_progress, full_sync=sync_mode)

        # Print done
        # Claim completion only when the transaction actually ran:
        # rpm can reject at ts.check(), before touching a package.
        print("\r\033[K", end='')
        if queue_result.success:
            print(f"  [{len(packages_to_erase)}/{len(packages_to_erase)}] " + _("done"))

        if not queue_result.success:
            print(colors.error("\n" + _("Erase failed:")))
            print_errors(queue_result.collect_errors(), limit=0)
            db.abort_transaction(transaction_id)
            return 1

        if interrupted_flag[0]:
            erased_count = queue_result.operations[0].count if queue_result.operations else 0
            print(colors.warning("\n  " + _("Erase interrupted after {count} packages").format(count=erased_count)))
            db.abort_transaction(transaction_id)
            return 130

        # Same as the other two removal paths: the rpm database says
        # what left, not the list handed to the child.
        from ...core.operations import PackageOperations
        from ..helpers.outcome_report import (
            erased_count as _erased_count, record_outcomes, report_dropped)
        outcomes = record_outcomes(PackageOperations(db), transaction_id,
                                   queue_result, root=rpm_root or "/")

        erased_count = _erased_count(
            outcomes,
            queue_result.operations[0].count
            if queue_result.operations else len(packages_to_erase))
        print(colors.success("  " + ngettext(
            "{count} package erased",
            "{count} packages erased",
            erased_count).format(count=erased_count)))

        exit_code = report_dropped(outcomes)

        # Mark interrupted transactions as cleaned
        for tid in interrupted_ids:
            db.conn.execute(
                "UPDATE history SET status = 'cleaned' WHERE id = ?",
                (tid,)
            )
        db.conn.commit()

        db.complete_transaction(transaction_id)

        # Update installed-through-deps.list for urpmi compatibility
        if packages_to_erase:
            arch = platform.machine()
            resolver = Resolver(db, arch=arch)
            resolver.unmark_packages(packages_to_erase)

        return exit_code

    except Exception as e:
        db.abort_transaction(transaction_id)
        raise
    finally:
        signal.signal(signal.SIGINT, original_handler)
