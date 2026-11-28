"""Cache management commands."""

from collections import defaultdict
import time
import urllib.request
import urllib.error
import json
from typing import TYPE_CHECKING

from ...i18n import _, ngettext, confirm_yes
if TYPE_CHECKING:
    from ...core.database import PackageDatabase


def cmd_cache_info(args, db: 'PackageDatabase') -> int:
    """Handle cache info command."""
    stats = db.get_stats()

    print(f"\n{_('Cache:')} {stats['db_path']}")
    print(f"{_('Size:')}  {stats['db_size_mb']:.1f} MB")
    print(f"{_('Packages:')} {stats['packages']:,}")
    print(f"{_('Provides:')} {stats['provides']:,}")
    print(f"{_('Requires:')} {stats['requires']:,}")
    print(f"{_('Media:')}    {stats['media']}")
    print()

    return 0


def cmd_cache_clean(args, db: 'PackageDatabase') -> int:
    """Handle cache clean command - remove orphan RPMs from cache."""
    from .. import display

    # ``CacheManager`` knows where payloads actually live — under
    # ``get_base_dir()``, i.e. /var/lib/urpm/medias.  This used to be
    # ``Path.home()/".cache"/"urpm"/"medias"``, which does not exist:
    # the only thing under ``~/.cache/urpm`` is the mkimage chroots.
    # So the command reported « no RPM cache found » and did nothing,
    # on a machine holding several gigabytes of orphan payloads.
    from ...core.cache import CacheManager
    from ...core.config import get_base_dir

    base_dir = get_base_dir(urpm_root=getattr(args, 'urpm_root', None))
    payload_dirs = CacheManager(db, base_dir).payload_dirs

    if not payload_dirs:
        print(_("No RPM cache found"))
        return 0

    # Get all NEVRAs from database, organized by media
    db_nevras = set()
    cursor = db.conn.execute("""
        SELECT p.nevra, m.name, m.url
        FROM packages p
        JOIN media m ON p.media_id = m.id
    """)
    for row in cursor:
        db_nevras.add(row[0])

    # Scan cache for RPM files
    orphans = []
    total_size = 0

    # Both payload directories.  Everything in the standalone one is an
    # orphan by construction: a package named by a URL belongs to no
    # medium, so no row will ever claim it.  That is the right verdict
    # rather than an accident of the rule — once installed, the file is
    # only good for a reinstall, and nothing refers to it.
    for payload_dir in payload_dirs:
        for rpm_file in payload_dir.rglob("*.rpm"):
            # Extract NEVRA from filename (e.g.
            # firefox-120.0-1.mga9.x86_64.rpm)
            filename = rpm_file.stem  # Remove .rpm
            if filename not in db_nevras:
                orphans.append(rpm_file)
                total_size += rpm_file.stat().st_size

    if not orphans:
        print(_("No orphan RPMs found in cache"))
        return 0

    # Format size
    if total_size > 1024 * 1024 * 1024:
        size_str = f"{total_size / 1024 / 1024 / 1024:.1f} GB"
    elif total_size > 1024 * 1024:
        size_str = f"{total_size / 1024 / 1024:.1f} MB"
    else:
        size_str = f"{total_size / 1024:.1f} KB"

    print("\n" + _("Found {count} orphan RPMs ({size}):").format(count=len(orphans), size=size_str))

    rpm_names = [rpm_file.name for rpm_file in orphans]
    display.print_package_list(rpm_names, max_lines=10)

    if args.dry_run:
        print("\n" + _("Dry run: would remove {count} files ({size})").format(count=len(orphans), size=size_str))
        return 0

    if not args.auto:
        try:
            answer = input("\n" + _("Remove {count} files ({size})? [y/N] ").format(count=len(orphans), size=size_str))
            if not confirm_yes(answer):
                print(_("Aborted"))
                return 1
        except EOFError:
            print(_("\nAborted"))
            return 1

    # Remove the files
    removed = 0
    freed = 0
    for rpm_file in orphans:
        try:
            size = rpm_file.stat().st_size
            rpm_file.unlink()
            removed += 1
            freed += size
        except OSError as e:
            print("  " + _("Warning: could not remove {file}: {error}").format(file=rpm_file.name, error=e))

    if freed > 1024 * 1024 * 1024:
        freed_str = f"{freed / 1024 / 1024 / 1024:.1f} GB"
    elif freed > 1024 * 1024:
        freed_str = f"{freed / 1024 / 1024:.1f} MB"
    else:
        freed_str = f"{freed / 1024:.1f} KB"

    print(_("Removed {count} files, freed {size}").format(count=removed, size=freed_str))
    return 0


def cmd_cache_rebuild(args, db: 'PackageDatabase') -> int:
    """Handle cache rebuild command - rebuild database from synthesis files."""
    from ...auth.privileges import require_privileges
    from ...core.sync import sync_media

    require_privileges(action_id="org.mageia.urpm.media-manage")

    print(_("Rebuilding cache database..."))

    # Get list of media
    media_list = db.list_media()

    if not media_list:
        print(_("No media configured"))
        return 1

    # Clear all packages first
    print(_("Clearing {count} packages...").format(count=f"{db.get_stats()['packages']:,}"))
    db.conn.execute("DELETE FROM packages")
    db.conn.execute("DELETE FROM provides")
    db.conn.execute("DELETE FROM requires")
    db.conn.execute("DELETE FROM conflicts")
    db.conn.execute("DELETE FROM obsoletes")
    db.conn.commit()

    # Re-sync each enabled media
    enabled_media = [m for m in media_list if m['enabled']]
    print(_("Re-importing {count} enabled media...").format(count=len(enabled_media)))

    urpm_root = getattr(args, 'urpm_root', None)
    for media in enabled_media:
        print(f"\n  {media['name']}...", end='', flush=True)
        try:
            result = sync_media(db, media['name'], force=True, urpm_root=urpm_root)
            if result.success:
                print(" " + _("{count} packages").format(count=f"{result.packages_count:,}"))
            else:
                print(f" {_('ERROR:')} {result.error}")
        except Exception as e:
            print(f" {_('ERROR:')} {e}")

    stats = db.get_stats()
    print("\n" + _("Done: {packages} packages, {provides} provides").format(
        packages=f"{stats['packages']:,}", provides=f"{stats['provides']:,}"))
    return 0


def cmd_cache_stats(args, db: 'PackageDatabase') -> int:
    """Handle cache stats command - detailed cache statistics.

    Payloads live under the base directory, which ``--urpm-root``
    moves.  This command looked in ``~/.cache/urpm`` instead, where
    only the mkimage chroots live: it answered « no RPM cache found »
    on a machine holding 1.5 GB of them.  ``cache clean`` was fixed
    long ago and kept the explanation; ``stats`` was left behind.
    """
    from ...core.config import get_base_dir

    cache_dir = get_base_dir(urpm_root=getattr(args, 'urpm_root', None))

    # Database stats
    stats = db.get_stats()
    print(f"\n{'='*60}")
    print(_("DATABASE"))
    print(f"{'='*60}")
    print(f"  {_('Path:')}      {stats['db_path']}")
    print(f"  {_('Size:')}      {stats['db_size_mb']:.1f} MB")
    print(f"  {_('Packages:')}  {stats['packages']:,}")
    print(f"  {_('Provides:')}  {stats['provides']:,}")
    print(f"  {_('Requires:')}  {stats['requires']:,}")

    # Media stats
    media_list = db.list_media()
    print(f"\n{'='*60}")
    print(_("MEDIA"))
    print(f"{'='*60}")

    for media in media_list:
        cursor = db.conn.execute(
            "SELECT COUNT(*) FROM packages WHERE media_id = ?",
            (media['id'],)
        )
        pkg_count = cursor.fetchone()[0]
        status = _("enabled") if media['enabled'] else _("disabled")
        print(f"  {media['name']}: " + _("{count} packages ({status})").format(count=f"{pkg_count:,}", status=status))

    # RPM cache stats
    medias_dir = cache_dir / "medias"
    print(f"\n{'='*60}")
    print(_("RPM CACHE"))
    print(f"{'='*60}")

    if not medias_dir.exists():
        print(_("  No RPM cache found"))
    else:
        total_rpms = 0
        total_size = 0

        # Find all RPMs recursively, group by parent directory
        dir_stats = defaultdict(lambda: {'count': 0, 'size': 0})

        for rpm_path in medias_dir.rglob("*.rpm"):
            if rpm_path.is_file():
                try:
                    size = rpm_path.stat().st_size
                    # Get relative path from medias_dir
                    rel_path = rpm_path.relative_to(medias_dir)
                    # Use parent dir as key (e.g., official/10/x86_64/media/core/release)
                    parent_key = str(rel_path.parent)
                    dir_stats[parent_key]['count'] += 1
                    dir_stats[parent_key]['size'] += size
                    total_rpms += 1
                    total_size += size
                except OSError:
                    continue

        # Display sorted by path
        for path_key in sorted(dir_stats.keys()):
            dir_stat = dir_stats[path_key]
            rpm_size = dir_stat['size']
            rpm_count = dir_stat['count']

            if rpm_size > 1024 * 1024 * 1024:
                size_str = f"{rpm_size / 1024 / 1024 / 1024:.1f} GB"
            elif rpm_size > 1024 * 1024:
                size_str = f"{rpm_size / 1024 / 1024:.1f} MB"
            else:
                size_str = f"{rpm_size / 1024:.1f} KB"

            print(f"  {path_key}: " + _("{count} RPMs ({size})").format(count=rpm_count, size=size_str))

        if total_size > 1024 * 1024 * 1024:
            total_str = f"{total_size / 1024 / 1024 / 1024:.1f} GB"
        elif total_size > 1024 * 1024:
            total_str = f"{total_size / 1024 / 1024:.1f} MB"
        else:
            total_str = f"{total_size / 1024:.1f} KB"

        print("\n  " + _("Total: {count} RPMs ({size})").format(count=total_rpms, size=total_str))

    # History stats
    cursor = db.conn.execute("SELECT COUNT(*) FROM history")
    history_count = cursor.fetchone()[0]
    cursor = db.conn.execute("SELECT COUNT(*) FROM history_packages")
    history_pkgs = cursor.fetchone()[0]

    print(f"\n{'='*60}")
    print(_("HISTORY"))
    print(f"{'='*60}")
    print(f"  {_('Transactions:')} {history_count}")
    print(f"  {_('Package records:')} {history_pkgs}")

    print()
    return 0


def cmd_cache_flush(args, db: 'PackageDatabase') -> int:
    """Handle ``urpm cache flush`` — drop every cached RPM payload.

    Distinct from ``clean``, which removes only what the database no
    longer references.  ``flush`` removes the lot: after an install a
    payload is only good for reinstalling without re-downloading, and
    that is a trade an operator short of disk should be able to make.

    Metadata stays — synthesis, media_info and AppStream are small and
    read on every operation, and losing them would force a full
    ``urpm media update`` for no space worth having.
    """
    from ...core.cache import flush_payloads
    from .. import colors
    from ..display import format_size

    from ...core.config import get_base_dir

    base_dir = get_base_dir(urpm_root=getattr(args, 'urpm_root', None))
    files, total = flush_payloads(db, base_dir, dry_run=True)
    if not files:
        print(_("No cached RPM to flush"))
        return 0

    print(_("{count} cached RPM to remove ({size})").format(
        count=files, size=format_size(total)))
    print(colors.dim(_(
        "  Metadata is kept ; only the package payloads go.")))

    if getattr(args, 'dry_run', False):
        print(colors.dim(_("  --dry-run : nothing removed.")))
        return 0

    if not getattr(args, 'auto', False):
        try:
            answer = input(_("\nProceed? [y/N] "))
        except (EOFError, KeyboardInterrupt):
            print()
            return 1
        if not confirm_yes(answer):
            print(_("Aborted"))
            return 1

    files, total = flush_payloads(db, base_dir)
    print(colors.success(_("Freed {size} ({count} file(s))").format(
        size=format_size(total), count=files)))
    return 0
