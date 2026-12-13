"""Package query commands (search, show, list, find, provides)."""

from typing import TYPE_CHECKING

from ...i18n import _, ngettext, confirm_yes
from ..helpers.package import extract_pkg_name as _extract_pkg_name
if TYPE_CHECKING:
    from ...core.database import PackageDatabase


def _cmd_search_unavailable(args, db: 'PackageDatabase') -> int:
    """List installed packages not available in any media (urpmq --unavailable).

    rpmdb access via urpm.core.rpmdb — never open a librpm handle in the
    parent (module contract, see :mod:`urpm.core.rpmdb`).
    """
    from .. import colors
    from ...core import rpmdb

    # Build set of available package names from all medias
    available_names = set()
    for media in db.list_media():
        if not media['enabled']:
            continue
        # Get all packages from this media
        cursor = db.conn.execute(
            "SELECT DISTINCT name_lower FROM packages WHERE media_id = ?",
            (media['id'],)
        )
        for row in cursor:
            available_names.add(row[0])

    # Get all installed packages.  Full NEVRA needed for display, so
    # open a scoped TS via ``rpmdb.open_ts`` instead of using the
    # name-only helper.
    unavailable = []
    with rpmdb.open_ts() as ts:
        import rpm as _rpm
        for hdr in ts.dbMatch():
            name = hdr[_rpm.RPMTAG_NAME]
            # Skip gpg-pubkey pseudo-packages
            if name == 'gpg-pubkey':
                continue

            if name.lower() not in available_names:
                version = hdr[_rpm.RPMTAG_VERSION]
                release = hdr[_rpm.RPMTAG_RELEASE]
                arch = hdr[_rpm.RPMTAG_ARCH]
                unavailable.append({
                    'name': name,
                    'version': version,
                    'release': release,
                    'arch': arch,
                    'nevra': f"{name}-{version}-{release}.{arch}"
                })

    if not unavailable:
        print(colors.success(_("All installed packages are available in configured media")))
        return 0

    # Sort by name
    unavailable.sort(key=lambda p: p['name'].lower())

    # Filter by pattern if provided
    if args.pattern:
        import re
        try:
            regex = re.compile(args.pattern, re.IGNORECASE)
            unavailable = [p for p in unavailable if regex.search(p['name'])]
        except re.error:
            unavailable = [p for p in unavailable if args.pattern.lower() in p['name'].lower()]

        if not unavailable:
            print(colors.warning(_("No unavailable packages match '{pattern}'").format(pattern=args.pattern)))
            return 1

    # Display results
    for pkg in unavailable:
        name = colors.bold(pkg['name'])
        version = pkg['version']
        release_arch = colors.dim(f"{pkg['release']}.{pkg['arch']}")
        print(f"{name}-{version}-{release_arch}")

    print(colors.dim("\n" + ngettext(
        "{count} unavailable package",
        "{count} unavailable packages",
        len(unavailable)).format(count=len(unavailable))))
    return 0


#: What ``--json`` publishes about a package, and all it publishes.
#:
#: A deliberate list rather than the row as the database holds it: that
#: row carries a primary key, a hash and timestamps, which are ours and
#: would become a contract the day a script read them.  The keys are
#: the names a reader expects, so ``group_name`` and ``media_name``
#: come out as ``group`` and ``media``.
JSON_PACKAGE_FIELDS = (
    "name", "epoch", "version", "release", "arch", "nevra",
    "summary", "description", "license", "url", "size", "installed",
    ("group", "group_name"),
    ("media", "media_name"),
)

#: The dependency arrays, published as they are stored: one string per
#: capability, constraint included, which is the form every other
#: urpm-ng interface uses.
JSON_PACKAGE_DEPS = (
    "requires", "recommends", "suggests", "provides", "conflicts",
    "obsoletes",
)


def _json_package(pkg: dict, with_deps: bool = False) -> dict:
    """One package as ``--json`` publishes it.

    Absent fields are omitted rather than nulled: a search row does not
    carry a description, and inventing an empty one would say the
    package has none.
    """
    out = {}
    for field in JSON_PACKAGE_FIELDS:
        key, source = field if isinstance(field, tuple) else (field, field)
        if pkg.get(source) is not None:
            out[key] = pkg[source]
    if with_deps:
        for key in JSON_PACKAGE_DEPS:
            if pkg.get(key):
                out[key] = list(pkg[key])
    return out


def cmd_search(args, db: 'PackageDatabase') -> int:
    """Handle search command."""
    import re
    from .. import colors
    from ...core.operations import PackageOperations

    # Handle --unavailable: list installed packages not in any media
    if getattr(args, 'unavailable', False):
        return _cmd_search_unavailable(args, db)

    # Regular search requires a pattern
    if not args.pattern:
        print(colors.error(_("Error: search pattern required")))
        print(colors.dim(_("  Use --unavailable to list packages not in any media")))
        return 1

    ops = PackageOperations(db)
    # A pattern pasted out of ``rpm -q`` names one package rather than
    # describing a search, and the full-text index has nothing to match
    # a version against.  When the catalogue recognises the spelling,
    # the search runs on the name it resolved to; a real pattern, a
    # glob or a capability resolves to nothing and is searched as
    # typed.
    pattern = db.resolve_spelling(args.pattern) or args.pattern
    results = ops.search_packages(pattern, search_provides=True)

    # ``--json`` answers before anything is phrased for a human: one
    # document on standard output and nothing else, so a caller can
    # read it without filtering.  An empty search is an empty list and
    # the same exit code as before, which is how a script tells « none »
    # from « it went wrong ».
    from .. import display
    if display.get_mode() is display.DisplayMode.JSON:
        display.print_json([_json_package(p) for p in results])
        return 0 if results else 1

    if not results:
        print(colors.warning(_("No packages found for '{pattern}'").format(pattern=pattern)))
        return 1

    # ANSI codes without reset for proper nesting
    GREEN = '\033[92m'
    BOLD = '\033[1m'
    DIM = '\033[90m'
    RESET = '\033[0m'

    import shutil
    term_width = shutil.get_terminal_size().columns

    def highlight_with_base(text, pattern, base_code):
        """Highlight pattern in green, rest in base color (using raw ANSI codes)."""
        if not colors.enabled():
            return text
        try:
            regex = re.compile(f'({re.escape(pattern)})', re.IGNORECASE)
            parts = regex.split(text)
            result = [base_code]  # Start with base color
            for i, part in enumerate(parts):
                if not part:
                    continue
                if i % 2 == 1:  # Match - switch to green then back to base
                    result.append(f"{GREEN}{part}{RESET}{base_code}")
                else:  # Non-match - already in base color
                    result.append(part)
            result.append(RESET)  # End with reset
            return ''.join(result)
        except re.error:
            return f"{base_code}{text}{RESET}"

    def split_kernel_name(name: str) -> tuple:
        """Split Mageia kernel package name into base name and kernel version.

        Mageia kernel packages have names like:
        - kernel-desktop-6.12.63-1.mga10 (name=kernel-desktop, kver=6.12.63-1.mga10)
        - kernel-stable-testing-server-6.18.3-2.stabletesting.mga10

        Returns:
            (base_name, kernel_version) or (name, None) if not a kernel package
        """
        if not name.startswith('kernel-'):
            return name, None

        # Find the first segment that starts with a digit (kernel version)
        parts = name.split('-')
        for i, part in enumerate(parts):
            if i > 0 and part and part[0].isdigit():
                base_name = '-'.join(parts[:i])
                kernel_version = '-'.join(parts[i:])
                return base_name, kernel_version

        return name, None

    # ``pattern`` is what the search actually ran on, resolved above,
    # so the highlighting marks what matched.

    for pkg in results:
        pkg_name = pkg['name']
        pkg_version = pkg['version']

        # For kernel packages, extract the kernel version from the name for display
        base_name, kernel_ver = split_kernel_name(pkg_name)
        if kernel_ver:
            # Kernel package: show base name in bold, kernel version as version
            display_name = base_name
            display_version = kernel_ver
        else:
            # Normal package
            display_name = pkg_name
            display_version = pkg_version

        # Name in bold, matches in green, then back to bold
        name = highlight_with_base(display_name, pattern, BOLD)
        # Version: normal (no base code), matches in green
        version = highlight_with_base(display_version, pattern, '')
        # Release.arch: all dim
        release_arch = f"{DIM}{pkg['release']}.{pkg['arch']}{RESET}"
        nevra_display = f"{name}-{version}-{release_arch}"

        summary = pkg.get('summary', '')
        summary_display = highlight_with_base(summary, pattern, '')

        # Show which provide matched if found via provides
        if pkg.get('matched_provide'):
            # Strip version info like [== 0.29.0] from provides
            provide_name = re.sub(r'\[.*?\]', '', pkg['matched_provide']).strip()
            provide_text = f"(provides: {provide_name})"
            provide_display = f"{DIM}{highlight_with_base(provide_text, pattern, DIM)}{RESET}"
            # Right-align provides on terminal width
            nevra_plain = f"{display_name}-{display_version}-{pkg['release']}.{pkg['arch']}"
            provide_plain = f"(provides: {provide_name})"
            padding = max(2, term_width - len(nevra_plain) - len(provide_plain))
            print(f"{nevra_display}{' ' * padding}{provide_display}")
        else:
            print(nevra_display)

        # Summary below, indented
        if summary:
            print(f"  {summary_display}")
        print()

    print(colors.dim("\n" + ngettext(
        "{count} package found",
        "{count} packages found",
        len(results)).format(count=len(results))))
    return 0


def cmd_show(args, db: 'PackageDatabase') -> int:
    """Handle show/info command."""
    from .. import colors
    from ...core.operations import PackageOperations

    from .. import display

    ops = PackageOperations(db)
    pkg = ops.get_package_info(args.package)

    # See :func:`cmd_search` for why this answers first.  A package
    # that is not there comes out as ``null``, which is valid JSON and
    # says exactly that, where printing nothing would make the reader
    # fail on an empty document.
    if display.get_mode() is display.DisplayMode.JSON:
        display.print_json(_json_package(pkg, with_deps=True) if pkg else None)
        return 0 if pkg else 1

    if not pkg:
        print(colors.error(_("Package '{package}' not found").format(package=args.package)))
        return 1

    print(f"\n{colors.bold(_('Name:'))}         {colors.info(pkg['name'])}")
    print(f"{colors.bold(_('Version:'))}      {pkg['version']}-{pkg['release']}")
    print(f"{colors.bold(_('Architecture:'))} {pkg['arch']}")
    print(f"{colors.bold(_('Size:'))}         {pkg['size'] / 1024 / 1024:.1f} MB")

    # Media that carries this package.  Kept optional so packages that
    # somehow have no ``media_id`` (rare, e.g. legacy imports) still
    # print without a blank line.
    if pkg.get('media_id'):
        media = db.get_media_by_id(pkg['media_id'])
        if media and media.get('name'):
            print(f"{colors.bold(_('Media:'))}        {media['name']}")

    if pkg.get('group_name'):
        print(f"{colors.bold(_('Group:'))}        {pkg['group_name']}")
    if pkg.get('summary'):
        print(f"{colors.bold(_('Summary:'))}      {pkg['summary']}")

    if pkg.get('requires'):
        req_count = len(pkg['requires'])
        print("\n" + colors.bold(_("Requires ({count}):").format(count=req_count)) + " ")
        from .. import display
        display.print_package_list(pkg['requires'], max_lines=10, color_func=colors.dim)

    if pkg.get('recommends'):
        rec_count = len(pkg['recommends'])
        print("\n" + colors.bold(_("Recommends ({count}):").format(count=rec_count)) + " ")
        from .. import display
        display.print_package_list(pkg['recommends'], max_lines=10, color_func=colors.dim)

    if pkg.get('suggests'):
        sug_count = len(pkg['suggests'])
        print("\n" + colors.bold(_("Suggests ({count}):").format(count=sug_count)) + " ")
        from .. import display
        display.print_package_list(pkg['suggests'], max_lines=10, color_func=colors.dim)

    if pkg.get('provides'):
        prov_count = len(pkg['provides'])
        print("\n" + colors.bold(_("Provides ({count}):").format(count=prov_count)) + " ")
        from .. import display
        display.print_package_list(pkg['provides'], max_lines=5, color_func=colors.dim)

    if pkg.get('conflicts'):
        conf_count = len(pkg['conflicts'])
        print("\n" + colors.bold(_("Conflicts ({count}):").format(count=conf_count)) + " ")
        from .. import display
        display.print_package_list(pkg['conflicts'], max_lines=5, color_func=colors.dim)

    if pkg.get('obsoletes'):
        obs_count = len(pkg['obsoletes'])
        print("\n" + colors.bold(_("Obsoletes ({count}):").format(count=obs_count)) + " ")
        from .. import display
        display.print_package_list(pkg['obsoletes'], max_lines=5, color_func=colors.dim)

    if getattr(args, 'files', False):
        _show_package_files(pkg, db, colors,
                            getattr(args, 'urpm_root', None))

    if getattr(args, 'changelog', False):
        _show_package_changelog(pkg, colors)

    print()
    return 0


def _show_package_files(pkg: dict, db: 'PackageDatabase', colors,
                        urpm_root: str = None) -> None:
    """Emit the file list of a package under a ``Files (N):`` header.

    Two sources depending on the package's installation state:

    * Installed — ``rpm -ql <name>`` reads the local rpmdb.  Fastest,
      always accurate, no network.
    * Available — parses the media's ``files.xml.lzma`` and picks the
      entry whose ``fn`` attribute matches the package's NEVRA.  Falls
      through with a note when the file isn't on disk (media not
      synced) or the NEVRA doesn't turn up (metadata drift).

    :param urpm_root: the ``--urpm-root`` the command was given, so the
        index is looked for in that root's cache.  Omitting it sent the
        lookup to this system's cache, where a medium of another root
        has no directory at all and every package looked unsynced.
    """
    import subprocess

    name = pkg['name']

    # Installed path — the rpmdb is the source of truth for filenames.
    if pkg.get('installed'):
        result = subprocess.run(
            ['rpm', '-ql', name],
            capture_output=True, text=True,
        )
        if result.returncode == 0:
            files = [line for line in result.stdout.splitlines() if line]
            _emit_file_section(files, colors)
            return
        # Fall through to media lookup on rpm error (shouldn't happen
        # for a package flagged installed, but be defensive).

    # Available path — read files.xml.lzma from the media's cache dir.
    media_id = pkg.get('media_id')
    if not media_id:
        print("\n" + colors.dim(_("Files: not available (no media context)")))
        return
    media = db.get_media_by_id(media_id)
    if not media:
        print("\n" + colors.dim(_("Files: not available (media missing)")))
        return

    from ...core.config import get_base_dir, get_media_local_path
    base_dir = get_base_dir(urpm_root=urpm_root)
    cache_dir = get_media_local_path(media, base_dir)
    files_xml = cache_dir / 'media_info' / 'files.xml.lzma'
    if not files_xml.exists():
        print("\n" + colors.dim(_(
            "Files: not available (media '{name}' not synced — run "
            "'urpm media update {name}')").format(name=media['name'])))
        return

    # Build the target NEVRA the same way media.cfg / synthesis do:
    # ``name-[epoch:]version-release.arch``.  Epoch is omitted when 0
    # (Mageia convention), matching the ``fn`` attribute the scanner
    # emits.
    epoch = pkg.get('epoch') or 0
    evr = (f"{epoch}:{pkg['version']}-{pkg['release']}" if epoch
           else f"{pkg['version']}-{pkg['release']}")
    target_nevra = f"{name}-{evr}.{pkg['arch']}"

    from ...core.files_xml import parse_files_xml
    for nevra, files in parse_files_xml(files_xml):
        if nevra == target_nevra:
            _emit_file_section(files, colors)
            return
    print("\n" + colors.dim(_(
        "Files: NEVRA '{nevra}' not found in '{name}'.files.xml.lzma "
        "(metadata drift; try 'urpm media update {name}')").format(
        nevra=target_nevra, name=media['name'])))


def _emit_file_section(files: list, colors) -> None:
    """Common ``Files (N):`` header + line-per-file body."""
    n = len(files)
    print("\n" + colors.bold(_("Files ({count}):").format(count=n)))
    for f in files:
        print(f"  {f}")


def _show_package_changelog(pkg: dict, colors) -> None:
    """Emit the changelog for an installed package.

    ``rpm -q --changelog <name>`` is the only cheap source; available
    packages would require downloading and unpacking the RPM header.
    We stop at the installed case for now and print a hint for the
    available case.
    """
    import subprocess

    if not pkg.get('installed'):
        print("\n" + colors.dim(_(
            "Changelog: available only for installed packages (would "
            "need to fetch the RPM header otherwise).")))
        return

    result = subprocess.run(
        ['rpm', '-q', '--changelog', pkg['name']],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        print("\n" + colors.dim(_("Changelog: rpm query failed")))
        return

    print("\n" + colors.bold(_("Changelog:")))
    for line in result.stdout.splitlines():
        print(f"  {line}")


# Media commands moved to urpm/cli/commands/media.py
# Server commands moved to urpm/cli/commands/server.py
# Mirror commands moved to urpm/cli/commands/mirror.py
# Cache commands moved to urpm/cli/commands/cache.py



def cmd_list(args, db: 'PackageDatabase') -> int:
    """Handle list command."""
    import platform

    filter_type = getattr(args, 'filter', 'installed')

    if filter_type == 'installed':
        # List installed packages from rpmdb.  rpmdb access via
        # urpm.core.rpmdb — never open a librpm handle in the parent
        # (module contract, see :mod:`urpm.core.rpmdb`).
        try:
            from ...core import rpmdb
            import rpm as _rpm
            packages = []
            with rpmdb.open_ts() as ts:
                for hdr in ts.dbMatch():
                    name = hdr[_rpm.RPMTAG_NAME]
                    if name == 'gpg-pubkey':
                        continue
                    version = hdr[_rpm.RPMTAG_VERSION]
                    release = hdr[_rpm.RPMTAG_RELEASE]
                    arch = hdr[_rpm.RPMTAG_ARCH] or 'noarch'
                    packages.append((name, version, release, arch))

            packages.sort(key=lambda x: x[0].lower())
            for name, version, release, arch in packages:
                print(f"{name}-{version}-{release}.{arch}")

            print("\n" + ngettext(
                "{count} package installed",
                "{count} packages installed",
                len(packages)).format(count=len(packages)))
        except ImportError:
            print(_("Error: rpm module not available"))
            return 1

    elif filter_type == 'available':
        # List available packages from our database
        cursor = db.conn.execute("""
            SELECT DISTINCT name, version, release, arch
            FROM packages
            ORDER BY name
        """)
        count = 0
        for row in cursor:
            print(f"{row[0]}-{row[1]}-{row[2]}.{row[3]}")
            count += 1
        print("\n" + ngettext(
            "{count} package available",
            "{count} packages available",
            count).format(count=count))

    elif filter_type in ('updates', 'upgradable'):
        # List packages with available updates
        from ...core.operations import PackageOperations

        ops = PackageOperations(db)
        print(_("Checking for updates..."))
        success, upgrades, problems = ops.get_updates()

        if not success:
            print(_("Error checking updates:"))
            for p in problems:
                print(f"  {p}")
            return 1

        if not upgrades:
            print(_("All packages are up to date."))
            return 0

        for u in sorted(upgrades, key=lambda x: x.name.lower()):
            print(f"{u.nevra}")

        print("\n" + ngettext(
            "{count} package can be upgraded",
            "{count} packages can be upgraded",
            len(upgrades)).format(count=len(upgrades)))

    elif filter_type == 'all':
        # List all packages (installed + available).  rpmdb access via
        # urpm.core.rpmdb — never open a librpm handle in the parent
        # (module contract, see :mod:`urpm.core.rpmdb`).
        try:
            from ...core import rpmdb
            installed = {n for n in rpmdb.list_installed_names()
                         if n != 'gpg-pubkey'}
        except ImportError:
            installed = set()

        cursor = db.conn.execute("""
            SELECT DISTINCT name, version, release, arch
            FROM packages
            ORDER BY name
        """)

        count = 0
        for row in cursor:
            marker = "[i]" if row[0] in installed else "   "
            print(f"{marker} {row[0]}-{row[1]}-{row[2]}.{row[3]}")
            count += 1

        print("\n" + _("{count} packages ({installed} installed)").format(count=count, installed=len(installed)))

    return 0



def cmd_provides(args, db: 'PackageDatabase') -> int:
    """Handle provides command - show what a package provides."""
    package = args.package
    pkg_name = _extract_pkg_name(package)

    provides = []
    found_name = package

    # Check installed packages first.  rpmdb access via urpm.core.rpmdb
    # — never open a librpm handle in the parent (module contract, see
    # :mod:`urpm.core.rpmdb`).  Raw header access is needed here for the
    # PROVIDEVERSION array (typed helpers surface names only).
    try:
        from ...core import rpmdb
        import rpm as _rpm

        with rpmdb.open_ts() as ts:
            # rpm's own label index takes any spelling rpm prints: a
            # plain Name, the name-version-release of ``rpm -q``, or a
            # full NEVRA.  Asking it is what lets a pasted spec reach
            # its package, and it narrows to the exact build when one
            # was named, which is what the equality check it replaces
            # was doing by hand for the NEVRA case only.
            for hdr in ts.dbMatch(_rpm.RPMDBI_LABEL, package):
                version = hdr[_rpm.RPMTAG_VERSION]
                release = hdr[_rpm.RPMTAG_RELEASE]
                arch = hdr[_rpm.RPMTAG_ARCH] or 'noarch'
                found_name = (f"{hdr[_rpm.RPMTAG_NAME]}-{version}-"
                              f"{release}.{arch}")
                prov_names = hdr[_rpm.RPMTAG_PROVIDENAME] or []
                prov_versions = hdr[_rpm.RPMTAG_PROVIDEVERSION] or []

                for i, prov in enumerate(prov_names):
                    ver = prov_versions[i] if i < len(prov_versions) else ''
                    if ver:
                        provides.append(f"{prov} = {ver}")
                    else:
                        provides.append(prov)
                break

    except ImportError:
        pass

    # If not installed, check database
    if not provides:
        pkg = db.get_package_smart(package)
        if pkg and pkg.get('provides'):
            provides = pkg['provides']
            found_name = pkg.get('nevra', pkg_name)

    if not provides:
        print(_("Package '{package}' not found").format(package=package))
        return 1

    print(_("Package {name} provides ({count}):").format(name=found_name, count=len(provides)) + "\n")
    for prov in sorted(provides):
        print(f"  {prov}")

    return 0


def cmd_whatprovides(args, db: 'PackageDatabase') -> int:
    """Handle whatprovides command - find packages providing a capability."""
    capability = args.capability

    # Check if user wants glob matching (contains * or ?)
    use_glob = '*' in capability or '?' in capability

    # Search in database (available packages)
    results = []

    if use_glob:
        # Convert glob to SQL LIKE pattern
        pattern = capability.replace('*', '%').replace('?', '_')
        cursor = db.conn.execute("""
            SELECT DISTINCT p.name, p.version, p.release, p.arch, p.nevra,
                   m.name as media_name
            FROM packages p
            JOIN provides pr ON pr.pkg_id = p.id
            LEFT JOIN media m ON p.media_id = m.id
            WHERE pr.capability LIKE ?
            ORDER BY p.name
            LIMIT 100
        """, (pattern,))
        results = [dict(row) for row in cursor]
    else:
        # Exact match first
        results = db.whatprovides(capability)

        # Also try matching the base name (without version brackets)
        if not results:
            cursor = db.conn.execute("""
                SELECT DISTINCT p.name, p.version, p.release, p.arch, p.nevra,
                       m.name as media_name
                FROM packages p
                JOIN provides pr ON pr.pkg_id = p.id
                LEFT JOIN media m ON p.media_id = m.id
                WHERE pr.capability = ? OR pr.capability LIKE ?
                ORDER BY p.name
                LIMIT 100
            """, (capability, f'{capability}[%'))
            results = [dict(row) for row in cursor]

    # Also check installed packages via rpm.  rpmdb access via
    # urpm.core.rpmdb — never open a librpm handle in the parent
    # (module contract, see :mod:`urpm.core.rpmdb`).  The three
    # dbMatch shapes (full walk / providename index / basenames
    # index) share a single scoped TS.
    installed_matches = []
    try:
        from ...core import rpmdb
        import rpm as _rpm

        with rpmdb.open_ts() as ts:
            if use_glob:
                # For glob, iterate all packages (slower but necessary)
                import fnmatch
                for hdr in ts.dbMatch():
                    name = hdr[_rpm.RPMTAG_NAME]
                    if name == 'gpg-pubkey':
                        continue
                    provides = hdr[_rpm.RPMTAG_PROVIDENAME] or []
                    for prov in provides:
                        if fnmatch.fnmatch(prov, capability):
                            version = hdr[_rpm.RPMTAG_VERSION]
                            release = hdr[_rpm.RPMTAG_RELEASE]
                            arch = hdr[_rpm.RPMTAG_ARCH] or 'noarch'
                            nevra = f"{name}-{version}-{release}.{arch}"
                            if not any(m['nevra'] == nevra for m in installed_matches):
                                installed_matches.append({
                                    'name': name,
                                    'nevra': nevra,
                                    'installed': True
                                })
                            break
            else:
                # Exact match - use rpm index
                for hdr in ts.dbMatch('providename', capability):
                    name = hdr[_rpm.RPMTAG_NAME]
                    version = hdr[_rpm.RPMTAG_VERSION]
                    release = hdr[_rpm.RPMTAG_RELEASE]
                    arch = hdr[_rpm.RPMTAG_ARCH] or 'noarch'
                    installed_matches.append({
                        'name': name,
                        'nevra': f"{name}-{version}-{release}.{arch}",
                        'installed': True
                    })

            # If capability looks like a file path, also search files
            if capability.startswith('/'):
                for hdr in ts.dbMatch('basenames', capability):
                    name = hdr[_rpm.RPMTAG_NAME]
                    version = hdr[_rpm.RPMTAG_VERSION]
                    release = hdr[_rpm.RPMTAG_RELEASE]
                    arch = hdr[_rpm.RPMTAG_ARCH] or 'noarch'
                    nevra = f"{name}-{version}-{release}.{arch}"
                    if not any(m['nevra'] == nevra for m in installed_matches):
                        installed_matches.append({
                            'name': name,
                            'nevra': nevra,
                            'installed': True
                        })
    except ImportError:
        pass

    if not results and not installed_matches:
        print(_("No package provides '{capability}'").format(capability=capability))
        return 1

    from .. import colors

    # Show installed matches first.  rpmdb doesn't know which media
    # the package came from, so we cross-look-up the ``media_name`` in
    # the urpm DB by name -- best effort, falls back silently to no
    # ``[media]`` suffix when the package isn't (or is no longer) in
    # any enabled media.
    if installed_matches:
        print(colors.bold(_("Installed:")))
        _avail_by_name = {r['name']: r.get('media_name', '') for r in results}
        for pkg in installed_matches:
            media = _avail_by_name.get(pkg['name'], '')
            media_str = f" {colors.dim('[' + media + ']')}" if media else ""
            print(f"  {colors.success(pkg['nevra'])}{media_str}")

    # Show available (not installed)
    installed_nevras = {m['nevra'] for m in installed_matches}
    available = [r for r in results if r['nevra'] not in installed_nevras]

    if available:
        if installed_matches:
            print("\n" + colors.bold(_("Available:")))
        for pkg in available:
            media = pkg.get('media_name', '')
            media_str = f" {colors.dim('[' + media + ']')}" if media else ""
            print(f"  {colors.info(pkg['nevra'])}{media_str}")

    return 0


def _report_media_gaps(unsearched: list, empty: list, enabled_count: int,
                       found_something: bool,
                       nothing_to_fetch: frozenset = frozenset()) -> None:
    """Say which enabled media did not contribute to the answer, and why.

    ``urpm f`` answers from the ``files.xml.lzma`` files already on
    disk, and never downloads: a medium whose index is missing is
    simply not looked at.  Left silent, that turns into "no package
    contains X" when the accurate answer is "not in the media I was
    able to open", and the two lead the operator to opposite
    conclusions.

    So *unsearched* is reported unconditionally and never truncated.
    It is not reserved for the empty-result case: a partial result is
    precisely where a silent gap misleads, since the matches on screen
    make the search look complete.

    *empty* is a different story and must not be told as the same one.
    A medium whose tree holds no package still publishes a well-formed
    index with nothing in it, which is the ordinary state of an updates
    tree on cauldron and of a release not yet opened.  Such a medium
    *was* opened and read: nothing was missed, and nothing can be
    fetched.  Counting it among the gaps inflated the doubt, then sent
    the operator to a ``urpm media update`` that had nothing to do.
    It is named only when the search found nothing at all, where it
    answers the question being asked, and stays quiet otherwise.

    :param unsearched: ``(media_name, reason)`` pairs, in media order.
        Empty when every enabled medium could be read, in which case
        nothing is printed about them.
    :param empty: names of the media whose index carries no file.
    :param enabled_count: how many enabled media were considered, so
        the report can distinguish *some* of them from *all* of them.
    :param found_something: whether the search produced any match.
    :param nothing_to_fetch: names, among *unsearched*, that an update
        cannot help: a medium that publishes no file index at all has
        nothing waiting on a mirror.  Naming it still matters, since
        the search did not cover it, but sending the operator to
        ``urpm media update`` for it does not.
    """
    from .. import colors

    if not enabled_count:
        print(colors.warning(_("No media are enabled.")))
        return

    if unsearched:
        if len(unsearched) == enabled_count:
            print("\n" + colors.warning(_(
                "None of the {total} enabled media has a file index on disk."
            ).format(total=enabled_count)))
        else:
            print("\n" + colors.warning(ngettext(
                "{count} medium of {total} could not be searched:",
                "{count} media of {total} could not be searched:",
                len(unsearched),
            ).format(count=len(unsearched), total=enabled_count)))
            width = max(len(name) for name, _reason in unsearched)
            for name, reason in unsearched:
                print(f"  {colors.cyan(name.ljust(width))}  "
                      f"{colors.dim(reason)}")

        if any(name not in nothing_to_fetch for name, _reason in unsearched):
            print(colors.dim(_(
                "Run 'urpm media update' to fetch the missing file indexes."
            )))

    if empty and not found_something:
        print("\n" + colors.dim(ngettext(
            "{count} medium of {total} carries no file: {names}",
            "{count} media of {total} carry no file: {names}",
            len(empty),
        ).format(count=len(empty), total=enabled_count,
                 names=", ".join(empty))))
        print(colors.dim(ngettext(
            "Its tree holds no package, so there is nothing to fetch.",
            "Their trees hold no package, so there is nothing to fetch.",
            len(empty))))


def cmd_find(args, db: 'PackageDatabase') -> int:
    """Handle find command - find packages containing a file (like urpmf)."""
    from .. import colors
    from .. import display
    from collections import OrderedDict

    pattern = args.pattern
    search_available = getattr(args, 'available', False)
    search_installed = getattr(args, 'installed', False)
    show_all = display.get_show_all()

    # Limit files per package (--show-all shows all)
    FILES_PER_PKG = 5 if not show_all else 0  # 0 = unlimited

    # Default: search both if neither flag is specified
    if not search_available and not search_installed:
        search_both = True
    else:
        search_both = False

    installed_found = []
    available_found = []

    # Filled by the available-media scan below: how many enabled media
    # were considered, which ones could not be read, and which ones
    # were read and hold nothing.  The two lists are kept apart because
    # they call for opposite reactions, and both are reported to the
    # operator at every exit of this command.
    enabled_count = 0
    unsearched = []
    empty_media = []
    # Of the unsearched ones, those an update cannot help: the advice
    # is worth printing only when something is really waiting to be
    # fetched.
    nothing_to_fetch = set()

    # Search in installed packages via rpm.  Three regimes, each with
    # the cheapest available path:
    #
    #   * pattern is a bare basename (no ``/``, no wildcard) → use
    #     rpm's basenames index via ``mi.pattern(..., RPMMIRE_STRCMP,
    #     basename)``: ~50 ms instead of the second-long full-rpmdb
    #     scan.  Note that ``dbMatch('basenames', X)`` is a different
    #     API that wants a *full path*, not a basename.
    #   * pattern starts with ``/`` and has no wildcard → exact path
    #     lookup via ``dbMatch('basenames', pattern)``.
    #   * anything with wildcards → no usable index, fall back to
    #     iterating every installed header.
    if search_installed or search_both:
        # rpmdb access via urpm.core.rpmdb — never open a librpm handle
        # in the parent (module contract, see :mod:`urpm.core.rpmdb`).
        # The three regimes (RPMMIRE_STRCMP MI, exact basenames dbMatch,
        # full-walk wildcard) all need raw header shape, so we take a
        # scoped TS via ``rpmdb.open_ts``.
        try:
            from ...core import rpmdb
            import rpm as _rpm
            import os.path

            has_wildcards = '*' in pattern or '?' in pattern

            def _hdr_to_nevra(hdr):
                name = hdr[_rpm.RPMTAG_NAME]
                if name == 'gpg-pubkey':
                    return None
                version = hdr[_rpm.RPMTAG_VERSION]
                release = hdr[_rpm.RPMTAG_RELEASE]
                arch = hdr[_rpm.RPMTAG_ARCH] or 'noarch'
                return name, f"{name}-{version}-{release}.{arch}"

            with rpmdb.open_ts() as ts:
                if not has_wildcards and pattern.startswith('/'):
                    # Exact full-path lookup — rpm's ``basenames`` index is
                    # keyed by full file path despite its misleading name.
                    for hdr in ts.dbMatch('basenames', pattern):
                        info = _hdr_to_nevra(hdr)
                        if info is None:
                            continue
                        installed_found.append({'nevra': info[1], 'file': pattern})

                elif not has_wildcards:
                    # Bare basename — query the basenames index by
                    # exact-string compare, then report which path(s) of
                    # each matching package carry that basename.
                    basename_lower = pattern.lower()
                    mi = ts.dbMatch()
                    mi.pattern('basenames', _rpm.RPMMIRE_STRCMP, pattern)
                    for hdr in mi:
                        info = _hdr_to_nevra(hdr)
                        if info is None:
                            continue
                        nevra = info[1]
                        for f in (hdr[_rpm.RPMTAG_FILENAMES] or []):
                            if os.path.basename(f).lower() == basename_lower:
                                installed_found.append({'nevra': nevra, 'file': f})

                else:
                    # Wildcard pattern — no usable index, iterate
                    # everything.  Mirrors the historical semantics of the
                    # SQLite fallback in ``search_files``.
                    import fnmatch, re as _re
                    fnmatch_pattern = pattern.replace('%', '*').replace('_', '?')
                    _pat_re = _re.compile(
                        fnmatch.translate(fnmatch_pattern), _re.IGNORECASE
                    )
                    for hdr in ts.dbMatch():
                        info = _hdr_to_nevra(hdr)
                        if info is None:
                            continue
                        nevra = info[1]
                        for f in (hdr[_rpm.RPMTAG_FILENAMES] or []):
                            if _pat_re.match(f):
                                installed_found.append({'nevra': nevra, 'file': f})
        except ImportError:
            pass

    # Search in available packages by streaming each media's
    # files.xml.lzma — no DB cache, no FTS, no opt-in.  The files are
    # already on disk after a regular ``urpm media update``.
    if search_available or search_both:
        from ...core.config import get_base_dir, get_media_local_path
        from ...core.files_xml import FILES_XML_STUB_SIZE, iter_file_matches
        from ...core.sync import FILES_XML_PATH, publishes_file_index

        import os

        # The root the command was given, not this system's: a medium
        # of another root has no directory here at all, and the scan
        # used to report every one of them as never downloaded.
        base_dir = get_base_dir(urpm_root=getattr(args, 'urpm_root', None))
        media_files = []
        for media in db.list_media():
            if not media.get('enabled', True):
                continue
            enabled_count += 1
            files_xml = get_media_local_path(media, base_dir) / FILES_XML_PATH
            # Open rather than stat: that is exactly what the search is
            # about to do, so a medium classified as searchable here is
            # one ``iter_file_matches`` can really read.  A stat alone
            # would call a root-only 0600 index present and usable.
            try:
                with open(files_xml, 'rb') as fh:
                    size = os.fstat(fh.fileno()).st_size
            except FileNotFoundError:
                # Two opposite meanings for one absent file, told apart
                # by what the medium's own ``MD5SUM`` advertises: an
                # index we have not fetched, which an update brings,
                # or no index at all, where an update is a wild goose
                # chase.  A medium built by hand often has none.
                if publishes_file_index(
                        get_media_local_path(media, base_dir)) is False:
                    unsearched.append((media['name'],
                                       _("publishes no file index")))
                    nothing_to_fetch.add(media['name'])
                else:
                    unsearched.append((media['name'],
                                       _("file index not downloaded")))
                continue
            except OSError as exc:
                unsearched.append((media['name'], _(
                    "file index unreadable ({reason})"
                ).format(reason=exc.strerror)))
                continue

            if size <= FILES_XML_STUB_SIZE:
                # Read, well-formed, and carrying nothing: the medium's
                # tree holds no package.  Not a gap in the search.
                empty_media.append(media['name'])
            else:
                media_files.append((files_xml, media['name']))

        if media_files:
            for m in iter_file_matches(
                media_files,
                pattern,
                all_versions=getattr(args, 'all_versions', False),
                limit=args.limit if getattr(args, 'limit', 0) > 0 else 0,
            ):
                available_found.append({
                    'nevra': m.nevra,
                    'file': m.path,
                    'media': m.media_name,
                })

    # Display results
    if not installed_found and not available_found:
        print(_("No package contains '{pattern}'").format(pattern=pattern))
        if search_available or search_both:
            _report_media_gaps(unsearched, empty_media, enabled_count,
                               found_something=False,
                               nothing_to_fetch=frozenset(nothing_to_fetch))
        return 1

    # Helper to highlight pattern in file path (green)
    def highlight_pattern(filepath: str, pat: str) -> str:
        """Highlight pattern matches in filepath with green color."""
        import re
        try:
            # Strip leading/trailing wildcards (they match everything, no point highlighting)
            regex_pat = pat.strip('%*')
            if not regex_pat:
                return filepath  # Pattern is only wildcards, nothing to highlight

            # Escape regex special chars
            regex_pat = re.sub(r'([.^$+{}\\|\[\]()])', r'\\\1', regex_pat)
            # Convert remaining internal wildcards to regex
            regex_pat = regex_pat.replace('%', '.*').replace('*', '.*')
            regex_pat = regex_pat.replace('?', '.').replace('_', '.')
            return re.sub(f'({regex_pat})', lambda m: colors.success(m.group(1)), filepath, flags=re.IGNORECASE)
        except re.error:
            return filepath

    # Helper to group results by package
    def group_by_package(results: list) -> OrderedDict:
        """Group results by nevra, preserving order of first occurrence."""
        grouped = OrderedDict()
        for r in results:
            nevra = r['nevra']
            if nevra not in grouped:
                grouped[nevra] = {'media': r.get('media'), 'files': []}
            grouped[nevra]['files'].append(r['file'])
        return grouped

    # Helper to display a group of packages
    def display_grouped(grouped: OrderedDict, max_files: int, show_media: bool = False) -> tuple:
        """Display grouped packages, return (shown_files, hidden_files)."""
        total_shown = 0
        total_hidden = 0
        for nevra, data in grouped.items():
            files = data['files']
            media_str = f" {colors.dim('[' + data['media'] + ']')}" if show_media and data.get('media') else ""
            pkg_display = colors.cyan(nevra)
            print(f"  {pkg_display}:{media_str}")

            # Show files with optional limit
            files_to_show = files if max_files == 0 else files[:max_files]
            for f in files_to_show:
                print(f"    {highlight_pattern(f, pattern)}")
                total_shown += 1

            # Show "... N more" if truncated
            hidden = len(files) - len(files_to_show)
            if hidden > 0:
                print(colors.dim("    ... " + _("({count} more)").format(count=hidden)))
                total_hidden += hidden

        return total_shown, total_hidden

    total_shown = 0
    total_hidden = 0

    if installed_found:
        print(colors.info(_("Installed:")))
        grouped = group_by_package(installed_found)
        shown, hidden = display_grouped(grouped, FILES_PER_PKG, show_media=False)
        total_shown += shown
        total_hidden += hidden

    if available_found:
        # Filter out already-installed packages (by NEVRA)
        installed_nevras = {m['nevra'] for m in installed_found}
        available_not_installed = [a for a in available_found if a['nevra'] not in installed_nevras]

        if available_not_installed:
            if installed_found:
                print()
            print(colors.info(_("Available (not installed):")))
            grouped = group_by_package(available_not_installed)
            shown, hidden = display_grouped(grouped, FILES_PER_PKG, show_media=True)
            total_shown += shown
            total_hidden += hidden

    # Summary if some files were hidden
    if total_hidden > 0:
        print("\n" + colors.dim(_("{count} files hidden (use --show-all to see all)").format(count=total_hidden)))

    if search_available or search_both:
        _report_media_gaps(unsearched, empty_media, enabled_count,
                           found_something=True,
                           nothing_to_fetch=frozenset(nothing_to_fetch))

    return 0



