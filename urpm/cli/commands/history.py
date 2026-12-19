"""Transaction history management commands."""

import signal
import platform
import re
from datetime import datetime
from typing import TYPE_CHECKING

from ...i18n import _, ngettext, confirm_yes
from ..helpers.failure_report import print_errors
if TYPE_CHECKING:
    from ...core.database import PackageDatabase


def _parse_date(date_str: str) -> int:
    """Parse a date string and return timestamp.

    Supports formats:
    - DD/MM/YYYY
    - DD/MM/YYYY HH:MM
    - YYYY-MM-DD
    - YYYY-MM-DD HH:MM
    """
    formats = [
        '%d/%m/%Y %H:%M',
        '%d/%m/%Y',
        '%Y-%m-%d %H:%M',
        '%Y-%m-%d',
    ]

    for fmt in formats:
        try:
            dt = datetime.strptime(date_str, fmt)
            return int(dt.timestamp())
        except ValueError:
            continue

    raise ValueError(f"Cannot parse date: {date_str}")


def cmd_history(args, db: 'PackageDatabase') -> int:
    """Handle history command."""
    from .. import colors
    from .. import display

    def _color_action(action):
        """Color an action string."""
        action_stripped = action.strip()
        if action_stripped in ('install', 'reinstall'):
            return colors.success(action)
        elif action_stripped in ('remove', 'erase', 'autoremove'):
            return colors.error(action)
        elif action_stripped in ('upgrade', 'update'):
            return colors.info(action)
        elif action_stripped == 'downgrade':
            return colors.warning(action)
        elif action_stripped == 'undo':
            return colors.warning(action)
        elif action_stripped == 'rollback':
            return colors.warning(action)
        return action

    def _color_status(status):
        """Color a status string.

        Values match the enum written by ``db/history.py`` :
        ``'running'``, ``'complete'``, ``'interrupted'``, plus the
        prefix ``'undone-by-N'`` for rolled-back rows.  Historical
        code compared to ``'completed'`` / ``'aborted'`` which never
        matched — every transaction rendered uncolored (Phase A TA.4
        SPEC_DISTUPGRADE §3.B).
        """
        status_stripped = status.strip()
        if status_stripped == 'complete':
            return colors.success(status)
        elif status_stripped == 'interrupted':
            return colors.error(status)
        elif status_stripped == 'running':
            return colors.info(status)
        elif status_stripped.startswith('undone'):
            return colors.dim(status)
        return status

    # Delete specific transactions
    if getattr(args, 'delete', None):
        deleted = 0
        for tid in args.delete:
            # Check if transaction exists
            trans = db.get_transaction(tid)
            if not trans:
                print(colors.error(_("Transaction #{tid} not found").format(tid=tid)))
                continue

            # Clear undone_by references to this transaction FIRST
            db.conn.execute("UPDATE history SET undone_by = NULL WHERE undone_by = ?", (tid,))
            # Delete from history_packages (foreign key)
            db.conn.execute("DELETE FROM history_packages WHERE history_id = ?", (tid,))
            # Delete from history
            db.conn.execute("DELETE FROM history WHERE id = ?", (tid,))
            deleted += 1
            print(_("Deleted transaction #{tid}").format(tid=tid))

        db.conn.commit()
        print(colors.success("\n" + ngettext(
            "{count} transaction deleted",
            "{count} transactions deleted",
            deleted).format(count=deleted)))
        return 0

    # Show details of specific transaction
    if args.detail:
        trans = db.get_transaction(args.detail)
        if not trans:
            print(colors.error(_("Transaction #{tid} not found").format(tid=args.detail)))
            return 1

        dt = datetime.fromtimestamp(trans['timestamp'])
        trans_id = trans['id']
        print("\n" + colors.bold(_("Transaction #{tid}").format(tid=trans_id)) + " - " + dt.strftime('%Y-%m-%d %H:%M'))
        print("  " + colors.bold(_("Action:")) + " " + _color_action(trans['action']))
        print("  " + colors.bold(_("Status:")) + " " + _color_status(trans['status']))
        if trans['command']:
            print("  " + colors.bold(_("Command:")) + " " + trans['command'])
        if trans['undone_by']:
            print("  " + colors.bold(_("Undone by:")) + " #" + str(trans['undone_by']))

        if trans['explicit']:
            exp_count = len(trans['explicit'])
            print("\n  " + colors.bold(_("Explicit ({count}):").format(count=exp_count)) + " ")
            for p in trans['explicit']:
                action = p['action']
                print(f"    {_color_action(f'{action:10}')} {p['pkg_nevra']}")

        if trans['dependencies']:
            dep_count = len(trans['dependencies'])
            print("\n  " + colors.bold(_("Dependencies ({count}):").format(count=dep_count)) + " ")
            show_all = display.get_show_all()
            deps_to_show = trans['dependencies'] if show_all else trans['dependencies'][:20]
            for p in deps_to_show:
                action = p['action']
                print(f"    {_color_action(f'{action:10}')} {colors.dim(p['pkg_nevra'])}")
            if dep_count > 20 and not show_all:
                print(colors.dim("    " + _("... and {count} more").format(count=dep_count - 20)))

        # Scriptlet outputs (persisted since v0.7.7)
        try:
            scriptlet_outputs = db.get_scriptlet_output(trans_id)
        except Exception:
            scriptlet_outputs = []
        if scriptlet_outputs:
            print("\n  " + colors.bold(
                _("Scriptlet output ({count}):").format(count=len(scriptlet_outputs))))
            for entry in scriptlet_outputs:
                # ``get_scriptlet_output`` unifies v34 (``history_scriptlets``)
                # and legacy (``history_scriptlet_output``) rows behind a
                # single ``status`` field : 'ok' / 'failed' / 'started'.
                # The legacy ``is_error`` flag is no longer exposed
                # (see ``urpm.core.db.history:get_scriptlet_output``).
                color_fn = (colors.error if entry.get('status') == 'failed'
                            else colors.dim)
                label = entry['pkg_name'] or _("(pre-install)")
                print(color_fn(f"    {label}:"))
                for line in (entry.get('output') or "").splitlines():
                    print(color_fn(f"      {line}"))

        # Actions a post-operation rule owed and carried out, or not,
        # once this process was gone.  The operator never sees them
        # happen, by construction, and until this block the table they
        # are written to had no reader at all: an action that failed
        # after everybody stopped looking was recorded and never shown.
        lister = getattr(db, 'list_deferred_actions', None)
        deferred = lister(trans_id) if lister else []
        if deferred:
            print("\n  " + colors.bold(
                _("Deferred actions ({count}):").format(count=len(deferred))))
            for entry in deferred:
                status = entry.get('status') or ''
                if status == 'failed':
                    paint = colors.error
                elif status == 'deferred':
                    # Still owed: either the moment has not come yet, or
                    # nobody ever came back for it.  Not an error, and
                    # not a success either, so it is not dimmed away.
                    paint = colors.warning
                else:
                    paint = colors.dim
                line = f"    {status:9} {entry.get('action') or ''}"
                if entry.get('subject'):
                    line += f" {entry['subject']}"
                print(paint(line) + colors.dim(
                    _("  (rule {rule})").format(rule=entry.get('rule') or '?')))
                for detail in (entry.get('detail') or "").splitlines():
                    print(paint(f"      {detail}"))

        print()
        return 0

    # List history
    action_filter = None
    if args.install:
        action_filter = 'install'
    elif args.remove:
        action_filter = 'remove'

    history = db.list_history(limit=args.count, action_filter=action_filter)

    if not history:
        print(colors.info(_("No transaction history")))
        return 0

    print(f"\n{colors.bold('  ' + _('ID'))} | {colors.bold(_('Date') + '      ')} | {colors.bold(_('Action') + '  ')} | {colors.bold(_('Status') + '     ')} | {colors.bold(_('Packages'))}")
    print("-" * 70)

    for h in history:
        dt = datetime.fromtimestamp(h['timestamp'])
        date_str = dt.strftime('%Y-%m-%d')
        explicit = h['explicit_pkgs'] or ''
        if len(explicit) > 30:
            explicit = explicit[:27] + '...'

        status = h['status']
        if h['undone_by']:
            status = f"undone(#{h['undone_by']})"

        pkg_info = explicit
        if h['pkg_count'] > 1 and explicit:
            dep_count = h['pkg_count'] - len(explicit.split(','))
            if dep_count > 0:
                pkg_info += colors.dim(" " + _("(+{count} deps)").format(count=dep_count))

        action = h['action']
        print(f"{h['id']:>4} | {date_str:10} | {_color_action(f'{action:8}')} | {_color_status(f'{status:11}')} | {pkg_info}")

    print()
    return 0


def cmd_undo(args, db: 'PackageDatabase') -> int:
    """Handle undo command - undo last or specific transaction."""
    from ...auth.privileges import require_privileges
    from ...core.resolver import Resolver
    from ...core.transaction_queue import TransactionQueue, TransactionProgress, TransactionPhase
    from ...core.background_install import InstallLock
    from ...core.download import Downloader, DownloadItem
    from ...core.config import get_base_dir, get_rpm_root
    from .. import colors

    # Check root
    require_privileges(action_id="org.mageia.urpm.install")

    # Determine which transaction to undo
    if args.transaction_id is None:
        # No ID: find last complete, non-undone transaction
        history = db.list_history(limit=20)
        target_id = None
        for h in history:
            trans = db.get_transaction(h['id'])
            if trans and trans['status'] == 'complete' and not trans['undone_by']:
                target_id = h['id']
                break
        if target_id is None:
            print(colors.warning(_("No undoable transaction found in history")))
            return 1
    else:
        target_id = args.transaction_id

    trans = db.get_transaction(target_id)
    if not trans:
        print(colors.error(_("Transaction #{tid} not found").format(tid=target_id)))
        return 1

    if trans['status'] != 'complete':
        print(colors.error(_("Transaction #{tid} is not complete (status: {status})").format(tid=target_id, status=trans['status'])))
        return 1

    if trans['undone_by']:
        print(colors.warning(_("Transaction #{tid} was already undone by #{undone_by}").format(tid=target_id, undone_by=trans['undone_by'])))
        return 1

    # Build reverse actions for THIS transaction only
    to_remove = []   # Names of packages to remove
    to_install = []  # NEVRAs to reinstall

    for pkg in trans['packages']:
        action = pkg['action']
        nevra = pkg['pkg_nevra']
        name = pkg['pkg_name']
        previous = pkg.get('previous_nevra')

        if action == 'install':
            to_remove.append(name)
        elif action == 'remove':
            to_install.append(nevra)
        elif action == 'upgrade':
            to_remove.append(name)
            if previous:
                to_install.append(previous)
        elif action == 'downgrade':
            to_remove.append(name)
            if previous:
                to_install.append(previous)

    # Show summary
    print("\n" + colors.bold(_("Undo transaction #{tid}").format(tid=target_id)) + " (" + colors.warning(trans['action']) + ")")

    if to_remove:
        print("\n" + colors.warning(_("Packages to remove ({count}):").format(count=len(to_remove))))
        for name in sorted(to_remove):
            print(f"  {colors.pkg_remove('-')} {name}")

    if to_install:
        print("\n" + colors.success(_("Packages to reinstall ({count}):").format(count=len(to_install))))
        for nevra in sorted(to_install):
            print(f"  {colors.pkg_install('+')} {nevra}")

    if not to_remove and not to_install:
        print(colors.info(_("Nothing to undo")))
        return 0

    if not args.auto:
        try:
            answer = input(_("\nProceed? [y/N] "))
            if not confirm_yes(answer):
                print(_("Aborted"))
                return 1
        except EOFError:
            print(_("\nAborted"))
            return 1

    # Handle Ctrl+C
    interrupted = False
    def handle_sigint(sig, frame):
        nonlocal interrupted
        interrupted = True
        print(_("\nInterrupted! Finishing current operation..."))

    old_handler = signal.signal(signal.SIGINT, handle_sigint)

    # Start undo transaction
    undo_trans_id = db.begin_transaction('undo', f'urpm undo {target_id}')
    # 2 when something was asked for and did not happen; see
    # urpm(1) EXIT CODES.
    exit_code = 0

    try:
        # First remove packages that were installed (all at once for dependency handling)
        if to_remove and not interrupted:
            # Check if another operation is in progress
            lock = InstallLock()
            if not lock.acquire(blocking=False):
                print(colors.warning(_("  RPM database is locked by another process.")))
                print(colors.dim(_("  Waiting for lock... (Ctrl+C to cancel)")))
                lock.acquire(blocking=True)
            lock.release()  # Release - child will acquire its own lock

            print(colors.info("\n" + ngettext(
                "Removing {count} package...",
                "Removing {count} packages...",
                len(to_remove)).format(count=len(to_remove))))

            last_erase_shown = [None]

            # Build transaction queue
            rpm_root = get_rpm_root(getattr(args, 'root', None), getattr(args, 'urpm_root', None))
            queue = TransactionQueue(root=rpm_root or "/")
            queue.add_erase(to_remove, operation_id="undo_remove")

            # Progress callback
            def queue_progress(tp: TransactionProgress):
                if tp.phase == TransactionPhase.SCRIPT:
                    label = _("Running: {script_name}").format(script_name=tp.script_name)
                else:
                    label = tp.package_name
                if last_erase_shown[0] != label:
                    print(f"\r\033[K  [{tp.packages_done}/{tp.packages_total}] {label}", end='', flush=True)
                    last_erase_shown[0] = label

            # Execute the queue
            queue_result = queue.execute(progress_callback=queue_progress)

            # Print done
            # Claim completion only when the transaction actually ran:
            # rpm can reject at ts.check(), before touching a package.
            print("\r\033[K", end='')
            if queue_result.success:
                print(f"  [{len(to_remove)}/{len(to_remove)}] " + _("done"))

            if not queue_result.success:
                print(colors.error(_("\nErase failed:")))
                print_errors(queue_result.collect_errors(), limit=10)
                db.abort_transaction(undo_trans_id)
                return 1

            if interrupted:
                erased_count = queue_result.operations[0].count if queue_result.operations else 0
                db.abort_transaction(undo_trans_id)
                print(colors.warning("\n" + ngettext(
                    "Undo interrupted after {count} package",
                    "Undo interrupted after {count} packages",
                    erased_count).format(count=erased_count)))
                return 130

            # Record removed packages
            for name in to_remove:
                db.record_package(undo_trans_id, name, name, 'remove', 'explicit')

            # Then judge them against the rpm database, like every
            # other removal path: rpm keeps a package whose ``%preun``
            # failed, and the child's count does not know that.
            from ...core.operations import PackageOperations
            from ..helpers.outcome_report import (
                erased_count as _erased_count, record_outcomes,
                report_dropped)
            outcomes = record_outcomes(
                PackageOperations(db), undo_trans_id, queue_result,
                root=rpm_root or "/")

            erased_count = _erased_count(
                outcomes,
                queue_result.operations[0].count
                if queue_result.operations else len(to_remove))
            print(colors.success("  " + ngettext(
                "{count} package removed",
                "{count} packages removed",
                erased_count).format(count=erased_count)))
            exit_code = report_dropped(outcomes)

        # Then reinstall packages that were removed
        if to_install and not interrupted:
            print(colors.info("\n" + ngettext(
                "Reinstalling {count} package...",
                "Reinstalling {count} packages...",
                len(to_install)).format(count=len(to_install))))

            download_items = []
            not_found = []

            # Cache media and servers lookups
            media_cache = {}
            servers_cache = {}

            for nevra in to_install:
                # Parse NEVRA: name-[epoch:]version-release.arch
                if '.' in nevra:
                    name_evr, arch = nevra.rsplit('.', 1)
                else:
                    name_evr = nevra
                    arch = platform.machine()

                # Split name from evr
                match = re.match(r'^(.+)-(\d+:)?([^-]+-[^-]+)$', name_evr)
                if match:
                    name = match.group(1)
                    epoch = match.group(2).rstrip(':') if match.group(2) else None
                    ver_rel = match.group(3)
                    version, release = ver_rel.rsplit('-', 1)
                    evr = f"{epoch}:{version}-{release}" if epoch else f"{version}-{release}"
                else:
                    # Fallback: try simpler parsing
                    parts = name_evr.rsplit('-', 2)
                    if len(parts) >= 3:
                        name = parts[0]
                        version = parts[1]
                        release = parts[2]
                        evr = f"{version}-{release}"
                    else:
                        print("  " + colors.warning(_("Warning:")) + " " + _("cannot parse NEVRA: {nevra}").format(nevra=nevra))
                        not_found.append(nevra)
                        continue

                # Find package in database
                pkg = db.find_package_by_nevra(name, evr, arch)
                if not pkg:
                    # Try without epoch in evr
                    if ':' in evr:
                        evr_no_epoch = evr.split(':', 1)[1]
                        pkg = db.find_package_by_nevra(name, evr_no_epoch, arch)

                if not pkg:
                    print("  " + colors.warning(_("Warning:")) + " " + _("{nevra} not found in repositories").format(nevra=nevra))
                    not_found.append(nevra)
                    continue

                # Get media info
                media_id = pkg['media_id']
                if media_id not in media_cache:
                    media_cache[media_id] = db.get_media_by_id(media_id)
                media = media_cache[media_id]

                if not media:
                    print("  " + colors.warning(_("Warning:")) + " " + _("media not found for {nevra}").format(nevra=nevra))
                    not_found.append(nevra)
                    continue

                # Get servers for this media
                if media_id not in servers_cache:
                    servers_cache[media_id] = [dict(s) for s in db.get_servers_for_media(media_id, enabled_only=True)]

                servers = servers_cache[media_id]

                # Build download item
                dl_evr = evr
                if ':' in dl_evr:
                    dl_evr = dl_evr.split(':', 1)[1]  # Remove epoch for filename
                dl_version, dl_release = dl_evr.rsplit('-', 1) if '-' in dl_evr else (dl_evr, '1')

                if media.get('relative_path'):
                    download_items.append(DownloadItem(
                        name=name,
                        version=dl_version,
                        release=dl_release,
                        arch=arch,
                        media_id=media_id,
                        relative_path=media['relative_path'],
                        is_official=bool(media.get('is_official', 1)),
                        servers=servers,
                        media_name=media.get('name', ''),
                        size=pkg.get('size', 0)
                    ))
                elif media.get('url'):
                    download_items.append(DownloadItem(
                        name=name,
                        version=dl_version,
                        release=dl_release,
                        arch=arch,
                        media_url=media['url'],
                        media_name=media.get('name', ''),
                        size=pkg.get('filesize', 0)
                    ))
                else:
                    print("  " + colors.warning(_("Warning:")) + " " + _("no URL or servers for {nevra}").format(nevra=nevra))
                    not_found.append(nevra)

            # Download packages
            rpm_paths = []
            if download_items:
                urpm_root = getattr(args, 'urpm_root', None)
                cache_dir = get_base_dir(urpm_root=urpm_root)
                downloader = Downloader(cache_dir=cache_dir, use_peers=True, db=db)

                # Simple progress for undo
                def progress(name, pkg_num, pkg_total, bytes_done, bytes_total,
                             item_bytes=None, item_total=None,
                             slots_status=None, coordinator_speed=0.0):
                    pct = int(bytes_done * 100 / bytes_total) if bytes_total else 0
                    print(f"\r\033[K  {_('Downloading')} [{pkg_num}/{pkg_total}] {name} {pct}%", end='', flush=True)

                dl_results, downloaded, cached, _unused = downloader.download_all(download_items, progress)
                print(f"\r\033[K  " + _("{downloaded} downloaded, {cached} from cache").format(downloaded=downloaded, cached=cached))

                # Collect successful downloads
                for result in dl_results:
                    if result.success and result.path:
                        rpm_paths.append(result.path)
                    else:
                        print("  " + colors.error(_("Failed:")) + " " + f"{result.name}: {result.error}")

            # Install downloaded packages
            if rpm_paths and not interrupted:
                print(colors.info("  " + ngettext(
                    "Installing {count} package...",
                    "Installing {count} packages...",
                    len(rpm_paths)).format(count=len(rpm_paths))))

                # Check lock
                lock = InstallLock()
                if not lock.acquire(blocking=False):
                    print(colors.dim(_("  Waiting for RPM lock...")))
                    lock.acquire(blocking=True)
                lock.release()

                # Build transaction queue for install
                rpm_root = get_rpm_root(getattr(args, 'root', None), getattr(args, 'urpm_root', None))
                install_queue = TransactionQueue(root=rpm_root or "/")
                install_queue.add_install(rpm_paths, operation_id="undo_reinstall")

                last_install_shown = [None]

                def install_progress(tp: TransactionProgress):
                    if tp.phase == TransactionPhase.SCRIPT:
                        label = _("Running: {script_name}").format(script_name=tp.script_name)
                    else:
                        label = tp.package_name
                    if last_install_shown[0] != label:
                        print(f"\r\033[K  [{tp.packages_done}/{tp.packages_total}] {label}", end='', flush=True)
                        last_install_shown[0] = label

                install_result = install_queue.execute(progress_callback=install_progress)
                # Claim completion only when the transaction actually ran:
                # rpm can reject at ts.check(), before touching a package.
                print("\r\033[K", end='')
                if install_result.success:
                    print(f"  [{len(rpm_paths)}/{len(rpm_paths)}] " + _("done"))

                if not install_result.success:
                    print(colors.error(_("  Reinstall failed:")))
                    print_errors(install_result.collect_errors(),
                                 limit=5, indent="    ")
                    # Don't fail the whole undo - removal was successful
                else:
                    # Record reinstalled packages
                    for nevra in to_install:
                        if nevra not in not_found:
                            name = nevra.rsplit('.', 1)[0].rsplit('-', 2)[0] if '.' in nevra else nevra.rsplit('-', 2)[0]
                            db.record_package(undo_trans_id, name, nevra, 'install', 'explicit')
                    installed_count = install_result.operations[0].count if install_result.operations else len(rpm_paths)
                    print(colors.success("  " + ngettext(
                        "{count} package reinstalled",
                        "{count} packages reinstalled",
                        installed_count).format(count=installed_count)))

            elif not_found and not rpm_paths:
                print(colors.warning("  " + _("Could not reinstall: packages not found in repositories")))

        if interrupted:
            db.abort_transaction(undo_trans_id)
            print(colors.warning(_("\nUndo interrupted")))
            return 130

        # Mark original transaction as undone
        db.mark_undone(target_id, undo_trans_id)

        db.complete_transaction(undo_trans_id)

        # Update installed-through-deps.list for urpmi compatibility
        if to_remove:
            arch = platform.machine()
            resolver = Resolver(db, arch=arch)
            resolver.unmark_packages(to_remove)

        print(colors.success("\n" + _("Undo complete (transaction #{tid})").format(tid=undo_trans_id)))
        return exit_code

    except Exception as e:
        db.abort_transaction(undo_trans_id)
        print(colors.error("\n" + _("Undo failed: {error}").format(error=e)))
        return 1

    finally:
        signal.signal(signal.SIGINT, old_handler)


def cmd_rollback(args, db: 'PackageDatabase') -> int:
    """Handle rollback command.

    Usage:
    - rollback         : rollback last transaction
    - rollback N       : rollback last N transactions
    - rollback to N    : rollback to state after transaction #N
    - rollback to DATE : rollback to state at DATE
    """
    from ...auth.privileges import require_privileges
    from ...core.resolver import Resolver
    from ...core.transaction_queue import TransactionQueue, TransactionProgress, TransactionPhase
    from ...core.background_install import InstallLock
    from ...core.config import get_rpm_root
    from .. import colors

    # Check root
    require_privileges(action_id="org.mageia.urpm.install")

    rollback_args = args.args if hasattr(args, 'args') else []

    # Parse arguments to determine mode and target
    mode = 'count'  # 'count' or 'to'
    count = 1
    target_id = None
    target_timestamp = None

    if not rollback_args:
        # No args: rollback 1
        count = 1
    elif rollback_args[0].lower() == 'to':
        # "rollback to ..."
        mode = 'to'
        if len(rollback_args) < 2:
            print(_("Usage: rollback to <transaction_id|date>"))
            return 1
        target_str = ' '.join(rollback_args[1:])
        # Try as transaction ID first
        try:
            target_id = int(target_str)
        except ValueError:
            # Try as date
            try:
                target_timestamp = _parse_date(target_str)
            except ValueError as e:
                print(colors.error(_("Error: {error}").format(error=e)))
                print(_("Usage: rollback to <transaction_id|date>"))
                print(_("Date formats: DD/MM/YYYY, DD/MM/YYYY HH:MM, YYYY-MM-DD"))
                return 1
    else:
        # "rollback N"
        try:
            count = int(rollback_args[0])
            if count < 1:
                print(colors.error(_("Count must be at least 1")))
                return 1
        except ValueError:
            print(colors.error(_("Invalid argument: {argument}").format(argument=rollback_args[0])))
            print(_("Usage: rollback [N] | rollback to <id|date>"))
            return 1

    # Get history
    history = db.list_history(limit=200)
    if not history:
        print(colors.warning(_("No transactions in history")))
        return 1

    # Determine which transactions to undo
    if mode == 'count':
        # Undo the last N transactions
        to_undo = [h for h in history if h['status'] == 'complete'][:count]
        if not to_undo:
            print(colors.info(_("No completed transactions to rollback")))
            return 0
        target_desc = f"last {count} transaction(s)"
    else:
        # mode == 'to'
        if target_id is not None:
            # Rollback to state after transaction #target_id
            to_undo = [h for h in history
                       if h['id'] > target_id and h['status'] == 'complete']
            if not to_undo:
                print(colors.info(_("Already at or before transaction #{tid}").format(tid=target_id)))
                return 0
            target_desc = f"state after transaction #{target_id}"
        else:
            # Rollback to state at target_timestamp
            to_undo = [h for h in history
                       if h['timestamp'] > target_timestamp and h['status'] == 'complete']
            if not to_undo:
                date_str = datetime.fromtimestamp(target_timestamp).strftime('%d/%m/%Y %H:%M')
                print(colors.info(_("No transactions after {date}").format(date=date_str)))
                return 0
            target_desc = f"state at {datetime.fromtimestamp(target_timestamp).strftime('%d/%m/%Y %H:%M')}"

    # Collect all actions to reverse
    to_install = []  # NEVRAs to reinstall
    to_remove = []   # Package names to remove

    for h in to_undo:
        trans_detail = db.get_transaction(h['id'])
        if not trans_detail:
            continue

        for pkg in trans_detail['packages']:
            action = pkg['action']
            nevra = pkg['pkg_nevra']
            name = pkg['pkg_name']
            previous = pkg.get('previous_nevra')

            if action == 'install':
                if name not in to_remove:
                    to_remove.append(name)
                to_install = [n for n in to_install if not n.startswith(name + '-')]

            elif action == 'remove':
                if nevra not in to_install:
                    to_install.append(nevra)
                if name in to_remove:
                    to_remove.remove(name)

            elif action == 'upgrade':
                if previous:
                    to_install.append(previous)
                    if name not in to_remove:
                        to_remove.append(name)

            elif action == 'downgrade':
                if previous:
                    to_install.append(previous)
                    if name not in to_remove:
                        to_remove.append(name)

    # Show summary
    print("\n" + colors.bold(_("Rollback to {target}").format(target=target_desc)))
    print("  " + colors.info(ngettext(
        "Undoing {count} transaction:",
        "Undoing {count} transactions:",
        len(to_undo)).format(count=len(to_undo))) + "\n")

    for h in to_undo:
        date_str = datetime.fromtimestamp(h['timestamp']).strftime('%d/%m/%Y %H:%M')
        action = h['action']
        action_color = colors.warning(action)
        print(f"    #{h['id']} {date_str} {action_color} - {h['explicit_pkgs'] or '(deps)'}")

    if to_remove:
        print("\n" + colors.warning(_("Packages to remove ({count}):").format(count=len(to_remove))))
        for name in sorted(to_remove):
            print(f"  {colors.pkg_remove('-')} {name}")

    if to_install:
        print("\n" + colors.success(_("Packages to reinstall ({count}):").format(count=len(to_install))))
        for nevra in sorted(to_install):
            print(f"  {colors.pkg_install('+')} {nevra}")

    if not to_remove and not to_install:
        print(colors.info(_("\nNothing to do")))
        return 0

    if not args.auto:
        try:
            answer = input(_("\nProceed? [y/N] "))
            if not confirm_yes(answer):
                print(_("Aborted"))
                return 1
        except EOFError:
            print(_("\nAborted"))
            return 1

    # Handle Ctrl+C
    interrupted = False
    def handle_sigint(sig, frame):
        nonlocal interrupted
        interrupted = True
        print(_("\nInterrupted! Finishing current operation..."))

    old_handler = signal.signal(signal.SIGINT, handle_sigint)

    # Start rollback transaction
    trans_id = db.begin_transaction('rollback', f'urpm rollback {" ".join(map(str, rollback_args)) or "1"}')
    # 2 when something was asked for and did not happen; see
    # urpm(1) EXIT CODES.
    exit_code = 0

    try:
        # First remove packages that were installed (all at once for dependency handling)
        if to_remove and not interrupted:
            # Check if another operation is in progress
            lock = InstallLock()
            if not lock.acquire(blocking=False):
                print(colors.warning(_("  RPM database is locked by another process.")))
                print(colors.dim(_("  Waiting for lock... (Ctrl+C to cancel)")))
                lock.acquire(blocking=True)
            lock.release()  # Release - child will acquire its own lock

            print(colors.info("\n" + ngettext(
                "Removing {count} package...",
                "Removing {count} packages...",
                len(to_remove)).format(count=len(to_remove))))

            last_erase_shown = [None]

            # Build transaction queue
            rpm_root = get_rpm_root(getattr(args, 'root', None), getattr(args, 'urpm_root', None))
            queue = TransactionQueue(root=rpm_root or "/")
            queue.add_erase(to_remove, operation_id="rollback_remove")

            # Progress callback
            def queue_progress(tp: TransactionProgress):
                if tp.phase == TransactionPhase.SCRIPT:
                    label = _("Running: {script_name}").format(script_name=tp.script_name)
                else:
                    label = tp.package_name
                if last_erase_shown[0] != label:
                    print(f"\r\033[K  [{tp.packages_done}/{tp.packages_total}] {label}", end='', flush=True)
                    last_erase_shown[0] = label

            # Execute the queue
            queue_result = queue.execute(progress_callback=queue_progress)

            # Print done
            # Claim completion only when the transaction actually ran:
            # rpm can reject at ts.check(), before touching a package.
            print("\r\033[K", end='')
            if queue_result.success:
                print(f"  [{len(to_remove)}/{len(to_remove)}] " + _("done"))

            if not queue_result.success:
                print(colors.error(_("\nErase failed:")))
                print_errors(queue_result.collect_errors(), limit=10)
                db.abort_transaction(trans_id)
                return 1

            if interrupted:
                erased_count = queue_result.operations[0].count if queue_result.operations else 0
                db.abort_transaction(trans_id)
                print(colors.warning("\n" + ngettext(
                    "Rollback interrupted after {count} package",
                    "Rollback interrupted after {count} packages",
                    erased_count).format(count=erased_count)))
                return 130

            # Record removed packages
            for name in to_remove:
                db.record_package(trans_id, name, name, 'remove', 'explicit')

            # And judge them, as every other removal path does.
            from ...core.operations import PackageOperations
            from ..helpers.outcome_report import (
                erased_count as _erased_count, record_outcomes,
                report_dropped)
            outcomes = record_outcomes(
                PackageOperations(db), trans_id, queue_result,
                root=rpm_root or "/")

            erased_count = _erased_count(
                outcomes,
                queue_result.operations[0].count
                if queue_result.operations else len(to_remove))
            print(colors.success("  " + ngettext(
                "{count} package removed",
                "{count} packages removed",
                erased_count).format(count=erased_count)))
            exit_code = report_dropped(outcomes)

        # Then reinstall packages that were removed
        if to_install and not interrupted:
            print(colors.info("\n" + ngettext(
                "Reinstalling {count} package...",
                "Reinstalling {count} packages...",
                len(to_install)).format(count=len(to_install))))
            for nevra in to_install:
                if interrupted:
                    break
                print("  " + colors.warning(_("Note:")) + " " + _("{nevra} needs to be downloaded/installed").format(nevra=nevra))
                # TODO: integrate with resolver/downloader for proper reinstall

        if interrupted:
            db.abort_transaction(trans_id)
            print(colors.warning(_("\nRollback interrupted")))
            return 130

        # Mark all undone transactions
        for h in to_undo:
            db.mark_undone(h['id'], trans_id)

        db.complete_transaction(trans_id)

        # Update installed-through-deps.list for urpmi compatibility
        if to_remove:
            arch = platform.machine()
            resolver = Resolver(db, arch=arch)
            resolver.unmark_packages(to_remove)

        print(colors.success("\n" + _("Rollback complete (transaction #{tid})").format(tid=trans_id)))
        return exit_code

    except Exception as e:
        db.abort_transaction(trans_id)
        print(colors.error("\n" + _("Rollback failed: {error}").format(error=e)))
        return 1

    finally:
        signal.signal(signal.SIGINT, old_handler)


def cmd_cleanup_legacy_scriptlets(args, db) -> int:
    """Migrate ``history_scriptlet_output`` → ``history_scriptlets``.

    Reached by ``urpm cleanup --legacy-scriptlets``.  It lives here and
    not beside the chroot half of that verb because it only ever
    touches history tables, and a machine without the container tools
    must still be able to migrate its own history.

    The verb and its flag are unchanged: only the code moved.
    Separating the two subjects at the level of the public verb
    belongs to the history rework, see ``doc/SPEC_REWORK_HISTORY.md``,
    which also records why this migration currently has nothing to
    migrate.

    SPEC_DISTUPGRADE §3.C TC.4.  Sanitizes each ``output`` with
    :func:`sanitize_scriptlet_output` before insertion so pre-Phase-C
    rows can never smuggle a bidi / control-char payload into the new
    table.  Runs in a single SQLite transaction — a mid-way crash
    leaves the DB either fully migrated or untouched, never in the
    middle.  Idempotent : after the source table is dropped, further
    invocations return with a discreet message.
    """
    from .. import colors
    from ...core.security import sanitize_scriptlet_output
    import sqlite3
    import time

    dry_run = getattr(args, 'dry_run', False)
    conn = db._get_connection()

    # Detect legacy table presence — idempotent short-circuit.
    exists = conn.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='table' AND name='history_scriptlet_output'"
    ).fetchone()
    if exists is None:
        print(colors.info(_(
            "history_scriptlet_output already migrated — nothing to do.")))
        return 0

    rows = conn.execute(
        "SELECT id, history_id, pkg_name, is_error, output "
        "FROM history_scriptlet_output "
        "ORDER BY id"
    ).fetchall()

    if not rows:
        print(colors.info(_(
            "history_scriptlet_output is empty — dropping the legacy "
            "table.")))
        if not dry_run:
            conn.execute("DROP TABLE history_scriptlet_output")
            conn.commit()
        return 0

    print(_("Migrating {n} legacy scriptlet row(s) → history_scriptlets"
            "{suffix}...").format(
                n=len(rows),
                suffix=_(" (dry-run)") if dry_run else ""))

    if dry_run:
        for r in rows[:5]:
            preview = (r["output"] or "")[:60].replace("\n", " ")
            print(f"  #{r['id']} pkg={r['pkg_name']!r} "
                  f"is_error={bool(r['is_error'])} "
                  f"output={preview!r}")
        if len(rows) > 5:
            print(_("  … and {n} more").format(n=len(rows) - 5))
        print(colors.info(_(
            "dry-run : source table would be dropped after successful "
            "migration.")))
        return 0

    now = int(time.time())
    try:
        with conn:  # atomic transaction — either all migrated or none
            for r in rows:
                clean = sanitize_scriptlet_output(r["output"])
                status = "failed" if r["is_error"] else "ok"
                conn.execute(
                    "INSERT INTO history_scriptlets "
                    "(history_id, pkg_name, script_type, status, "
                    " started_at, finished_at, exit_code, output) "
                    "VALUES (?, ?, '', ?, ?, ?, ?, ?)",
                    (r["history_id"], r["pkg_name"], status,
                     now, now,
                     1 if r["is_error"] else 0,
                     clean),
                )
            conn.execute("DROP TABLE history_scriptlet_output")
    except sqlite3.Error as exc:
        print(colors.error(_(
            "Migration failed (rolled back): {error}").format(error=exc)))
        return 1

    print(colors.success(_(
        "Migrated {n} row(s); legacy table dropped.").format(n=len(rows))))
    return 0
