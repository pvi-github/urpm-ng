"""Pool creation and loading operations."""

import logging
import tempfile
from pathlib import Path
from typing import Dict, List

import solv

from ..pseudo_media import INSTALLED, LOCAL_RPMS

try:
    # Probed, not called: the rpm database is read by libsolv's own
    # reader (see :meth:`PoolMixin._load_installed`).  The import stays
    # as the availability gate because a machine without the bindings
    # has no rpm stack to read in the first place.
    import rpm  # noqa: F401
    HAS_RPM = True
except ImportError:
    HAS_RPM = False

logger = logging.getLogger(__name__)


def lookup_all_requires(solvable) -> list:
    """Return all SOLVABLE_REQUIRES including prereq-marked deps.

    ``add_mdk`` (libsolv's synthesis parser) places ``[*]``-marked deps
    after a ``SOLVABLE_PREREQMARKER`` in the deparray.  A plain
    ``lookup_deparray(SOLVABLE_REQUIRES)`` only returns deps *before*
    the marker — missing all prereqs and any normal deps that follow
    them in the synthesis line.  This helper queries both sections.

    Safe to call on rpmdb solvables too: ``add_rpmdb`` never inserts
    the marker, so the prereq query returns an empty list.
    """
    normal = solvable.lookup_deparray(solv.SOLVABLE_REQUIRES)
    prereq = solvable.lookup_deparray(
        solv.SOLVABLE_REQUIRES, solv.SOLVABLE_PREREQMARKER,
    )
    return list(normal) + list(prereq)


def solvable_is_masked(mask, solvable) -> bool:
    """Does urpmi's skip.list mask this candidate?

    The epoch is stripped: urpmi compares its expressions against
    ``name-version-release.arch``, and its ``fullname`` carries no
    epoch.
    """
    evr = solvable.evr or ""
    if ":" in evr:
        evr = evr.split(":", 1)[1]
    return mask.masks(solvable.name, evr, solvable.arch or "")


class PoolMixin:
    """Mixin providing pool creation and loading operations.

    Requires:
        - self.db: PackageDatabase instance
        - self.arch: str architecture
        - self.root: Optional[str] chroot path
        - self.urpm_root: Optional[str] urpm root path
        - self.ignore_installed: bool
        - self.allowed_arches: set of allowed architectures
        - self._solvable_to_pkg: dict mapping solvable IDs to package info
        - self._installed_count: int
    """

    def _create_pool(self) -> solv.Pool:
        """Create and populate libsolv Pool from database.

        Uses native libsolv methods for optimal performance:
        - add_rpmdb() for installed packages
        - add_mdk() for loading synthesis files directly
        """
        from ..config import get_media_local_path, get_base_dir, get_system_version
        from ..compression import decompress_stream
        from ..resolver import get_solver_debug, parse_capability, VersionConflictError
        import time as _time

        debug = get_solver_debug()
        _pool_t0 = _time.monotonic()

        pool = solv.Pool()
        pool.setdisttype(solv.Pool.DISTTYPE_RPM)
        pool.setarch(self.arch)
        debug.log(f"Creating pool for arch={self.arch}, root={self.root}, urpm_root={self.urpm_root}")

        # Set root directory for chroot installations
        if self.root:
            pool.set_rootdir(self.root)

        # Load installed packages from rpmdb (skip if ignore_installed for download-only)
        if self.ignore_installed:
            debug.log("ignore_installed=True: skipping rpmdb loading")
            self._installed_count = 0
        else:
            installed = pool.add_repo(INSTALLED)
            installed.appdata = {"type": "installed"}
            pool.installed = installed

            if HAS_RPM:
                self._installed_count = self._load_installed(installed)
            else:
                self._installed_count = 0

        # Load available packages from synthesis files (much faster than SQLite)
        # Use urpm_root for config paths if specified
        base_dir = get_base_dir(urpm_root=self.urpm_root)
        debug.log(f"Base dir for synthesis: {base_dir}")

        # Get system version for media filtering (partition by distro version)
        system_version = get_system_version(self.root)
        debug.log(f"System version: {system_version}")

        # Distupgrade override : when the caller sets
        # ``_accepted_versions_override`` on the Resolver instance, we
        # bypass the config-driven detection and accept exactly that
        # set.  Needed by :meth:`Resolver.resolve_distupgrade` — the
        # mga N+1 media are tagged ``mageia_version=N+1`` and would
        # otherwise be filtered out when the machine's own version is
        # still N.
        override = getattr(self, "_accepted_versions_override", None)
        if override is not None:
            accepted_versions = frozenset(override)
            debug.log(
                f"Accepted versions (override): {accepted_versions}")
        else:
            # Determine which versions to accept (handles cauldron vs numeric)
            from ..config import get_accepted_versions
            accepted_versions, needs_choice, conflict_info = \
                get_accepted_versions(self.db, system_version)

            if needs_choice:
                # User needs to choose between system version and cauldron
                raise VersionConflictError(
                    f"Ambiguous media configuration: both {system_version} and cauldron media are enabled. "
                    f"Use 'urpm config version-mode <system|cauldron>' to choose.",
                    conflict_info
                )
            debug.log(f"Accepted versions: {accepted_versions}")

        media_list = self.db.list_media()

        # ``get_accepted_versions`` only looks at *enabled* media, so a
        # media force-enabled for this transaction would clear the
        # enabled gate below and then be dropped by the version gate for
        # a version nobody declared.  Fold its version in here — the
        # operator asked for that media by name, which is a stronger
        # signal of intent than the enabled flag they are overriding.
        if self.enablemedia and accepted_versions:
            forced_versions = {
                m['mageia_version'] for m in media_list
                if m['name'] in self.enablemedia and m.get('mageia_version')
            }
            if forced_versions - set(accepted_versions):
                accepted_versions = frozenset(accepted_versions) | forced_versions
                debug.log(
                    f"Accepted versions widened by --enablemedia: "
                    f"{accepted_versions}")
        debug.log(f"Found {len(media_list)} media in database")

        # urpmi's skip.list.  ``add_mdk`` creates every solvable the
        # synthesis declares, so a masked one cannot be left out of the
        # repo: its id is collected here and dropped from the pool's
        # considered set below, which is what makes it invisible to the
        # solver.  Empty list, the shipped file's case, costs nothing.
        _skip_mask = getattr(self, "skip_mask", None)
        _skip_exempt = getattr(self, "skip_exempt", ())
        masked_ids = []

        # Sort media by priority if --sortmedia is specified
        if self.sortmedia:
            priority_map = {name: i for i, name in enumerate(self.sortmedia)}
            media_list = sorted(media_list, key=lambda m: priority_map.get(m['name'], len(self.sortmedia)))

        for media in media_list:
            # ``--enablemedia`` lifts a media into this transaction only.
            # The DB row stays disabled : the point is to pull one
            # package out of, say, backports without leaving backports
            # on for every later operation.  Names here are canonical
            # display names, already resolved from whatever the operator
            # typed (see ``PackageDatabase.resolve_media``).
            force_enabled = media['name'] in self.enablemedia
            if not media['enabled'] and not force_enabled:
                debug.log(f"Skipping disabled media: {media['name']}")
                continue
            if force_enabled and not media['enabled']:
                debug.log(
                    f"Media {media['name']}: enabled for this "
                    f"transaction by --enablemedia")

            # --media filter: only load specified media
            if self.media_filter and media['name'] not in self.media_filter:
                debug.log(f"Skipping media {media['name']}: not in --media filter")
                continue

            # --excludemedia filter: skip excluded media
            if self.excludemedia and media['name'] in self.excludemedia:
                debug.log(f"Skipping media {media['name']}: excluded by --excludemedia")
                continue

            # Filter by Mageia version using smart version detection
            media_version = media.get('mageia_version')
            if accepted_versions and media_version and media_version not in accepted_versions:
                debug.log(f"Skipping media {media['name']}: version {media_version} not in {accepted_versions}")
                continue

            # Filter by architecture - only load media matching allowed architectures
            media_arch = media.get('architecture')
            if media_arch and media_arch not in self.allowed_arches:
                debug.log(f"Skipping media {media['name']}: architecture {media_arch} not in {self.allowed_arches}")
                continue

            repo = pool.add_repo(media['name'])
            repo.appdata = {"type": "available", "media": media}

            # Try to load from synthesis file first
            media_path = get_media_local_path(media, base_dir)
            synthesis_path = media_path / "media_info" / "synthesis.hdlist.cz"
            debug.log(f"Media {media['name']}: looking for {synthesis_path} (exists: {synthesis_path.exists()})")

            if synthesis_path.exists():
                try:
                    # Decompress and load with add_mdk
                    stream = decompress_stream(synthesis_path)
                    data = stream.read()

                    with tempfile.NamedTemporaryFile(suffix='.hdlist', delete=False) as tmp:
                        tmp.write(data)
                        tmp_path = tmp.name

                    f = solv.xfopen(tmp_path)
                    repo.add_mdk(f)
                    f.close()
                    Path(tmp_path).unlink()

                    # genhdlist2 maps RPM Recommends to @suggests@ in
                    # synthesis.  add_mdk() loads them as SOLVABLE_SUGGESTS.
                    # When suggests_as_recommends is set, promote them to
                    # SOLVABLE_RECOMMENDS so libsolv auto-installs them.
                    from ..settings import get_settings
                    _promote_suggests = get_settings().resolver.suggests_as_recommends

                    # Single pass: populate _solvable_to_pkg + optional
                    # suggests→recommends promotion (avoids double iteration)
                    for s in repo.solvables:
                        if (_skip_mask and s.name not in _skip_exempt
                                and solvable_is_masked(_skip_mask, s)):
                            masked_ids.append(s.id)

                        if _promote_suggests:
                            suggests = s.lookup_deparray(solv.SOLVABLE_SUGGESTS)
                            if suggests:
                                for dep in suggests:
                                    s.add_deparray(solv.SOLVABLE_RECOMMENDS, dep)
                                s.unset(solv.SOLVABLE_SUGGESTS)

                        self._solvable_to_pkg[s.id] = {
                            'name': s.name,
                            'evr': s.evr,
                            'arch': s.arch,
                            'nevra': f"{s.name}-{s.evr}.{s.arch}",
                            'summary': s.lookup_str(solv.SOLVABLE_SUMMARY) or "",
                            'size': s.lookup_num(solv.SOLVABLE_INSTALLSIZE) or 0,
                            'filesize': s.lookup_num(solv.SOLVABLE_DOWNLOADSIZE) or 0,
                            'media_name': repo.name,
                        }
                    debug.log(f"Loaded {repo.nsolvables} packages from synthesis")
                except Exception as e:
                    debug.log(f"Failed to load synthesis for {media['name']}: {e}")
                    # Fallback to SQLite loading
                    self._load_repo_packages(pool, repo, media['id'])
            else:
                # No synthesis file, fallback to SQLite
                debug.log(f"No synthesis, falling back to SQLite for {media['name']}")
                self._load_repo_packages(pool, repo, media['id'])

        # The considered set is a whitelist: start from what the pool
        # already considers, so any exclusion posted elsewhere survives.
        # The rpmdb's solvables are in it and stay there, a masked
        # package being one we stop offering, not one we declare gone.
        if masked_ids:
            kept = set(pool.get_considered_list()) - set(masked_ids)
            pool.set_considered_list(sorted(kept))
            debug.log(f"skip.list: {len(masked_ids)} solvables masked")

        pool.createwhatprovides()
        _pool_elapsed = _time.monotonic() - _pool_t0
        debug.log_timing(f"pool creation total: {_pool_elapsed:.3f}s")
        debug.log_pool_stats(pool)
        return pool

    def _create_system_pool(self) -> solv.Pool:
        """Create a pool with only installed packages (@System).

        Used by resolve_remove() to ensure the solver cascades reverse
        dependencies instead of proposing replacements from available media.
        """
        from ..resolver import get_solver_debug

        debug = get_solver_debug()

        pool = solv.Pool()
        pool.setdisttype(solv.Pool.DISTTYPE_RPM)
        pool.setarch(self.arch)
        debug.log(f"Creating system-only pool for arch={self.arch}, root={self.root}")

        if self.root:
            pool.set_rootdir(self.root)

        installed = pool.add_repo(INSTALLED)
        installed.appdata = {"type": "installed"}
        pool.installed = installed

        if HAS_RPM:
            self._installed_count = self._load_installed(installed)
        else:
            self._installed_count = 0

        pool.createwhatprovides()
        debug.log_pool_stats(pool)
        return pool

    def _load_repo_packages(self, pool: solv.Pool, repo: solv.Repo, media_id: int):
        """Load packages from database into libsolv repo.

        Uses bulk loading for performance.
        """
        from ..resolver import parse_capability

        # Load all packages first
        cursor = self.db.conn.execute("""
            SELECT id, name, epoch, version, release, arch, nevra, summary, size, filesize
            FROM packages WHERE media_id = ?
        """, (media_id,))

        pkg_id_to_solvable = {}

        for row in cursor:
            pkg_id, name, epoch, version, release, arch, nevra, summary, size, filesize = row

            # Skip src packages
            if arch in ('src', 'nosrc'):
                continue

            # urpmi's skip.list : the package is not declared at all,
            # so it is neither offered as an upgrade nor used to
            # satisfy somebody else's dependency.  The epoch is left
            # out, as in urpmi's ``fullname``.
            mask = getattr(self, "skip_mask", None)
            if mask and name not in getattr(self, "skip_exempt", ()):
                if mask.masks(name, f"{version}-{release}", arch):
                    continue

            s = repo.add_solvable()
            s.name = name
            if epoch and epoch > 0:
                s.evr = f"{epoch}:{version}-{release}"
            else:
                s.evr = f"{version}-{release}"
            s.arch = arch

            # Versioned self-provide (essential for version comparison in conflicts)
            s.add_deparray(solv.SOLVABLE_PROVIDES,
                pool.Dep(name).Rel(solv.REL_EQ, pool.Dep(s.evr)))

            pkg_id_to_solvable[pkg_id] = s

            self._solvable_to_pkg[s.id] = {
                'id': pkg_id,
                'name': name,
                'evr': s.evr,
                'arch': arch,
                'nevra': nevra,
                'summary': summary or "",
                'size': size or 0,
                'filesize': filesize or 0,
                'media_name': repo.name,
            }

        # Bulk load provides
        cursor = self.db.conn.execute("""
            SELECT p.pkg_id, p.capability
            FROM provides p
            JOIN packages pkg ON p.pkg_id = pkg.id
            WHERE pkg.media_id = ?
        """, (media_id,))
        for pkg_id, cap in cursor:
            s = pkg_id_to_solvable.get(pkg_id)
            if s:
                s.add_deparray(solv.SOLVABLE_PROVIDES, parse_capability(pool, cap))

        # Bulk load requires
        cursor = self.db.conn.execute("""
            SELECT r.pkg_id, r.capability
            FROM requires r
            JOIN packages pkg ON r.pkg_id = pkg.id
            WHERE pkg.media_id = ?
        """, (media_id,))
        for pkg_id, cap in cursor:
            # Skip rpmlib() deps - handled by rpm itself
            # Skip file deps - not in synthesis, assume installed system provides them
            if cap.startswith("rpmlib(") or cap.startswith("/"):
                continue
            s = pkg_id_to_solvable.get(pkg_id)
            if s:
                s.add_deparray(solv.SOLVABLE_REQUIRES, parse_capability(pool, cap))

        # Bulk load conflicts
        cursor = self.db.conn.execute("""
            SELECT c.pkg_id, c.capability
            FROM conflicts c
            JOIN packages pkg ON c.pkg_id = pkg.id
            WHERE pkg.media_id = ?
        """, (media_id,))
        for pkg_id, cap in cursor:
            s = pkg_id_to_solvable.get(pkg_id)
            if s:
                s.add_deparray(solv.SOLVABLE_CONFLICTS, parse_capability(pool, cap))

        # Bulk load obsoletes
        cursor = self.db.conn.execute("""
            SELECT o.pkg_id, o.capability
            FROM obsoletes o
            JOIN packages pkg ON o.pkg_id = pkg.id
            WHERE pkg.media_id = ?
        """, (media_id,))
        for pkg_id, cap in cursor:
            s = pkg_id_to_solvable.get(pkg_id)
            if s:
                s.add_deparray(solv.SOLVABLE_OBSOLETES, parse_capability(pool, cap))

        # Bulk load weak dependencies (RPM 4.12+)
        #
        # suggests_as_recommends: genhdlist2 maps RPM Recommends to
        # @suggests@ in synthesis files.  When the compat flag is set,
        # load them as SOLVABLE_RECOMMENDS so they are auto-installed
        # (matching urpmi behaviour).  When media are generated by
        # urpm genmedia the distinction is correct and the flag should
        # be off.
        from ..settings import get_settings
        _suggests_solv_type = (
            solv.SOLVABLE_RECOMMENDS
            if get_settings().resolver.suggests_as_recommends
            else solv.SOLVABLE_SUGGESTS
        )

        for table, solv_type in [
            ('recommends', solv.SOLVABLE_RECOMMENDS),
            ('suggests', _suggests_solv_type),
            ('supplements', solv.SOLVABLE_SUPPLEMENTS),
            ('enhances', solv.SOLVABLE_ENHANCES),
        ]:
            cursor = self.db.conn.execute(f"""
                SELECT d.pkg_id, d.capability
                FROM {table} d
                JOIN packages pkg ON d.pkg_id = pkg.id
                WHERE pkg.media_id = ?
            """, (media_id,))
            for pkg_id, cap in cursor:
                s = pkg_id_to_solvable.get(pkg_id)
                if s:
                    s.add_deparray(solv_type, parse_capability(pool, cap))

    def _load_installed(self, repo: solv.Repo) -> int:
        """Fill ``@System`` from the rpm database, through libsolv's reader.

        ``REPO_USE_ROOTDIR`` is what makes ``add_rpmdb`` honour
        :meth:`solv.Pool.set_rootdir`.  Without it the reader opens the
        host's database whatever root the pool was given, which is how
        a plan meant for a chroot came to be computed against this
        machine.  Measured on a two-package chroot: 3058 solvables
        without the flag, 2 with it.  On a pool with no root the flag
        changes nothing at all -- same solvables, same install sizes,
        same file providers -- so the ordinary install path keeps the
        pool it already had.

        This replaces a loader written here that read the rpm headers
        by hand.  Two things that loader could not do, and that rpm
        enforces when it runs the transaction:

        * It dropped every requirement naming a path, so a chroot plan
          never saw a file dependency at all.
        * It took provides from ``RPMTAG_PROVIDENAME`` alone, which
          carries a path only where a packager declared one, so the
          other end of a file dependency was missing too.

        libsolv reads the file lists instead and answers a path from
        what a package actually contains.  Measured in a chroot:
        ``/usr/bin/opera`` resolves to the package owning it although
        that package declares no path whatsoever, and ``/usr/bin/date``
        resolves to nothing there, coreutils not being in that chroot.

        It also keeps the scriptlet flavours apart.  A requirement
        needed only to *remove* a package (``Requires(preun)``) stays a
        hard constraint, which is what lets the solver upgrade an
        installed package whose neighbour stopped providing what its
        removal scriptlet needs, instead of handing rpm a plan rpm
        refuses.  Only install-time prerequisites are relaxed, and
        libsolv relaxes them where it should (``PREREQ_IGNOREINST``).

        One consequence worth knowing: ``_solvable_to_pkg`` stays empty
        for installed packages, as it always has on the ordinary path.
        Consumers read :func:`urpm.core.resolver.installed_size_of`,
        which falls back to ``SOLVABLE_INSTALLSIZE``.
        """
        repo.add_rpmdb(solv.Repo.REPO_USE_ROOTDIR)
        return repo.nsolvables

    def add_local_rpms(self, rpm_infos: List[Dict]) -> None:
        """Add local RPM files to the resolver pool.

        This creates or reuses a special @LocalRPMs repository containing the local
        packages so they can be resolved alongside repository packages.

        Args:
            rpm_infos: List of dicts from read_rpm_header() with package metadata
        """
        from ..resolver import parse_capability

        if self.pool is None:
            self.pool = self._create_pool()

        # Find existing @LocalRPMs repo or create new one
        local_repo = None
        for repo in self.pool.repos:
            if repo.name == LOCAL_RPMS:
                local_repo = repo
                break
        if local_repo is None:
            local_repo = self.pool.add_repo(LOCAL_RPMS)
            local_repo.appdata = {"type": "local"}

        for info in rpm_infos:
            s = local_repo.add_solvable()
            s.name = info['name']
            epoch = info.get('epoch', 0) or 0
            if epoch:
                s.evr = f"{epoch}:{info['version']}-{info['release']}"
            else:
                s.evr = f"{info['version']}-{info['release']}"
            s.arch = info['arch']

            # Versioned self-provide - use Dep with relation ID
            name_id = self.pool.str2id(info['name'], True)
            evr_id = self.pool.str2id(s.evr, True)
            rel_id = self.pool.rel2id(name_id, evr_id, solv.REL_EQ, True)
            s.add_deparray(solv.SOLVABLE_PROVIDES, solv.Dep(self.pool, rel_id))

            # Add provides
            for cap in info.get('provides', []):
                if cap and not cap.startswith('rpmlib('):
                    s.add_deparray(solv.SOLVABLE_PROVIDES, parse_capability(self.pool, cap))

            # Add requires
            for cap in info.get('requires', []):
                if cap and not cap.startswith('rpmlib(') and not cap.startswith('/'):
                    s.add_deparray(solv.SOLVABLE_REQUIRES, parse_capability(self.pool, cap))

            # Add conflicts
            for cap in info.get('conflicts', []):
                if cap:
                    s.add_deparray(solv.SOLVABLE_CONFLICTS, parse_capability(self.pool, cap))

            # Add obsoletes
            for cap in info.get('obsoletes', []):
                if cap:
                    s.add_deparray(solv.SOLVABLE_OBSOLETES, parse_capability(self.pool, cap))

            # Add weak dependencies
            for cap in info.get('recommends', []):
                if cap:
                    s.add_deparray(solv.SOLVABLE_RECOMMENDS, parse_capability(self.pool, cap))
            for cap in info.get('suggests', []):
                if cap:
                    s.add_deparray(solv.SOLVABLE_SUGGESTS, parse_capability(self.pool, cap))
            for cap in info.get('supplements', []):
                if cap:
                    s.add_deparray(solv.SOLVABLE_SUPPLEMENTS, parse_capability(self.pool, cap))
            for cap in info.get('enhances', []):
                if cap:
                    s.add_deparray(solv.SOLVABLE_ENHANCES, parse_capability(self.pool, cap))

            # Store metadata including the local path
            self._solvable_to_pkg[s.id] = {
                'name': info['name'],
                'evr': s.evr,
                'arch': info['arch'],
                'nevra': info['nevra'],
                'size': info.get('size', 0),
                'filesize': info.get('filesize', 0),
                'media_name': LOCAL_RPMS,
                'local_path': info['path'],  # Critical: path to the RPM file
            }
            # Secondary index by NEVRA — used by REINSTALL actions in the
            # CLI (which reconstruct a PackageAction from the read_rpm_header
            # info, without a direct reference to the solvable) to recover
            # the solvable_id and go through the canonical O(1) lookup.
            self._localrpm_nevra_to_id[info['nevra']] = s.id

        # Rebuild whatprovides index
        self.pool.createwhatprovides()
