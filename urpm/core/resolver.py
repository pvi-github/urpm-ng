"""
Dependency resolver using libsolv

Uses the SAT-based libsolv library for fast, correct dependency resolution.
"""

import logging
import re
import solv
from pathlib import Path
from urpm.core.resolution.pool import lookup_all_requires
from typing import List, Dict, Optional, Tuple
from dataclasses import dataclass
from enum import Enum

try:
    import rpm
    HAS_RPM = True
except ImportError:
    HAS_RPM = False

from .capability import split_capability
from .database import PackageDatabase
from .pseudo_media import INSTALLED, LOCAL_RPMS
from .config import get_media_local_path, get_base_dir, get_system_version
from .compression import decompress_stream
from .resolution import PoolMixin, QueriesMixin, AlternativesMixin, OrphansMixin
from .synthesis import parse_nevra

LOGGER = logging.getLogger(__name__)

# Known RPM architectures for NEVRA detection
_KNOWN_ARCHES = {"x86_64", "i586", "i686", "noarch", "aarch64", "armv7hl"}


def _is_nevra(input_str: str) -> bool:
    """Detect if the input string is a full NEVRA (name-version-release.arch).

    A NEVRA always ends with an explicit ".arch" suffix (e.g. ".x86_64", ".noarch").
    Without this explicit suffix, the string is treated as a simple package name,
    even if it contains enough hyphens to look like a NEVRA to parse_nevra()
    (which defaults to arch="noarch" when there's no dot).

    Examples:
        "firefox-130.0-1.mga10.x86_64" → True (explicit .x86_64)
        "urpm-ng-all" → False (no .arch suffix, just a package name)
        "perl-File-Temp" → False (no .arch suffix)
        "firefox >= 130" → False (version constraint)
        "firefox*" → False (glob)

    Args:
        input_str: Package specification string

    Returns:
        True if input_str is a valid NEVRA, False otherwise
    """
    # Globs are not NEVRAs
    if any(c in input_str for c in ('*', '?', '[')):
        return False
    # Version constraints (space-separated) are not NEVRAs
    if ' ' in input_str:
        return False
    # A real NEVRA must end with ".arch" — check for explicit arch suffix
    dot_pos = input_str.rfind('.')
    if dot_pos < 0 or input_str[dot_pos + 1:] not in _KNOWN_ARCHES:
        return False
    # Now parse and verify we have all components (name, version, release)
    name, version, release, arch = parse_nevra(input_str)
    return bool(version) and bool(release)


def _name_from_nevra(input_str: str) -> str:
    """Extract the package name from a NEVRA string.

    Must only be called when _is_nevra(input_str) is True.

    Args:
        input_str: A valid NEVRA string (e.g. "firefox-130.0-1.mga10.x86_64")

    Returns:
        The package name component (e.g. "firefox")
    """
    return parse_nevra(input_str)[0]


class VersionConflictError(Exception):
    """Raised when media configuration has ambiguous version mix (e.g., both mga10 and cauldron)."""

    def __init__(self, message: str, conflict_info: dict = None):
        super().__init__(message)
        self.conflict_info = conflict_info or {}


def _extract_name(spec: str) -> str:
    """The package name inside what the operator typed.

    ``firefox`` and ``firefox-153.3.0-1.mga10.x86_64`` both name
    firefox.  Used to exempt an explicit request from the skip list,
    where the match is on the name alone.
    """
    if spec and _is_nevra(spec):
        return _name_from_nevra(spec)
    return spec


# Debug flag for resolver - set to True to enable debug output
DEBUG_RESOLVER = False


class SolverDebug:
    """Debug helper for solver resolution.

    Provides structured debug output for remote troubleshooting.
    Usage:
        debug = SolverDebug(enabled=True, watched=['pkg1', 'pkg2'])
        debug.log("Pool created")
        debug.watch("pkg1", "Found installed", "1.0-1.mga10")
    """

    def __init__(self, enabled: bool = False, watched: List[str] = None,
                 timing: bool = False):
        self.enabled = enabled
        self.timing = timing
        self.watched = set(w.lower() for w in (watched or []))

    def log(self, msg: str, indent: int = 0):
        """Print a debug message."""
        if self.enabled:
            prefix = "  " * indent
            print(f"[SOLVER] {prefix}{msg}")

    def watch(self, pkg_name: str, action: str, detail: str = ""):
        """Print a watched package message."""
        if self.enabled and pkg_name.lower() in self.watched:
            detail_str = f": {detail}" if detail else ""
            print(f"[WATCH:{pkg_name}] {action}{detail_str}")

    def is_watched(self, pkg_name: str) -> bool:
        """Check if a package is being watched."""
        return pkg_name.lower() in self.watched

    def log_timing(self, msg: str):
        """Print a timing measurement."""
        if self.timing:
            print(f"[TIMING] {msg}")

    def log_pool_stats(self, pool):
        """Log pool statistics."""
        if not self.enabled:
            return
        total_solvables = sum(1 for _ in pool.solvables)
        installed_count = sum(1 for _ in pool.installed.solvables) if pool.installed else 0
        repo_count = len(pool.repos)
        self.log(f"Pool: {total_solvables} solvables, {installed_count} installed, {repo_count} repos")
        for repo in pool.repos:
            count = sum(1 for _ in repo.solvables)
            self.log(f"Repo '{repo.name}': {count} packages", indent=1)

    def log_selection(self, name: str, selection, context: str = ""):
        """Log a selection result."""
        if not self.enabled:
            return
        solvables = list(selection.solvables())
        ctx = f" ({context})" if context else ""
        if not solvables:
            self.log(f"Select '{name}'{ctx}: no match")
        else:
            self.log(f"Select '{name}'{ctx}: {len(solvables)} match(es)")
            # Show first few matches
            for s in solvables[:5]:
                repo_name = s.repo.name if s.repo else "?"
                self.log(f"{s} [{repo_name}]", indent=1)
            if len(solvables) > 5:
                self.log(f"... and {len(solvables) - 5} more", indent=1)

    def log_jobs(self, jobs):
        """Log solver jobs."""
        if not self.enabled:
            return
        self.log(f"Jobs: {len(jobs)}")
        for job in jobs:
            self.log(f"{job}", indent=1)

    def log_problems(self, problems):
        """Log solver problems."""
        if not self.enabled:
            return
        self.log(f"Problems: {len(problems)}")
        for p in problems:
            self.log(f"{p}", indent=1)

    def log_transaction(self, trans):
        """Log transaction details."""
        if not self.enabled:
            return
        if trans.isempty():
            self.log("Transaction: empty (nothing to do)")
            return

        # Count by type
        installs = []
        erases = []
        upgrades = []

        for cl in trans.classify():
            for p in cl.solvables():
                if cl.type == solv.Transaction.SOLVER_TRANSACTION_INSTALL:
                    installs.append(p)
                elif cl.type == solv.Transaction.SOLVER_TRANSACTION_ERASE:
                    erases.append(p)
                elif cl.type in (solv.Transaction.SOLVER_TRANSACTION_UPGRADE,
                                 solv.Transaction.SOLVER_TRANSACTION_DOWNGRADE):
                    upgrades.append(p)

        self.log(f"Transaction: {len(installs)} install, {len(erases)} erase, {len(upgrades)} upgrade")

        # Log watched packages in transaction
        for p in installs + upgrades:
            if self.is_watched(p.name):
                self.watch(p.name, "In transaction", str(p))


# Global debug instance (set by CLI)
_solver_debug = SolverDebug()


def set_solver_debug(enabled: bool = False, watched: List[str] = None,
                     timing: bool = False):
    """Set global solver debug options."""
    global _solver_debug, DEBUG_RESOLVER
    _solver_debug = SolverDebug(enabled=enabled, watched=watched, timing=timing)
    if enabled:
        DEBUG_RESOLVER = True


def get_solver_debug() -> SolverDebug:
    """Get global solver debug instance."""
    return _solver_debug


# Map string operators to libsolv flags
OP_FLAGS = {
    '>=': solv.REL_GT | solv.REL_EQ,
    '<=': solv.REL_LT | solv.REL_EQ,
    '==': solv.REL_EQ,
    '=': solv.REL_EQ,
    '>': solv.REL_GT,
    '<': solv.REL_LT,
}


def is_rich_dep(cap_str: str) -> bool:
    """Whether *cap_str* is one of RPM's boolean dependencies.

    RPM 4.13+ writes them parenthesised : ``(A with B)``,
    ``(A or B)``, ``(A if B)``.  They have a grammar of their own, and
    taking a regex to them is how a build came to fail on a dependency
    that was perfectly satisfiable : ``(python3dist(gitdb) < 5~~ with
    python3dist(gitdb) >= 4.0.1)`` was cut at its first operator by a
    non-greedy ``(.+?)``, leaving ``(python3dist(gitdb)`` to look up,
    and a version-stripping ``\\S+`` ate the closing parenthesis along
    with the version it was meant to remove.  libsolv ships the
    parser; every site that turns a dependency string into a job or a
    query asks this first.
    """
    return cap_str.lstrip().startswith('(')


def parse_rich_dep(pool: solv.Pool, cap_str: str) -> Optional[solv.Dep]:
    """A boolean dependency as a libsolv Dep, or ``None`` if unparseable.

    Separate from :func:`parse_capability`, which is lenient on
    purpose : when a media's metadata is being loaded, one malformed
    dependency must not abort the import, so it degrades to an opaque
    capability nothing provides.  A *caller's* request is the opposite
    case — an unparseable one has to be reported, not silently turned
    into something unsatisfiable.
    """
    try:
        dep = pool.parserpmrichdep(cap_str)
    except Exception:
        return None
    return dep or None


def relational_flag(has_constraint: bool) -> int:
    """``SELECTION_REL`` when a request carries a constraint, else 0.

    The flag tells libsolv to look for a relation *inside* the string
    it is given, and a capability name is free to contain one:
    ``font(:lang=aa)`` is provided by 153 packages on a plain mga10,
    ``gstreamer1(decoder-audio/mpeg)(mpegversion=1)(layer=1)()(64bit)``
    by several more.  Passed for good measure on a request that carries
    no constraint, it cut those names at their ``=`` and the request
    came back as « Package not found » with the providers sitting in
    the medium.

    So the flag follows the constraint: asked for when there is one to
    evaluate, left out when there is nothing to compare.
    """
    return solv.Selection.SELECTION_REL if has_constraint else 0


def parse_capability(pool: solv.Pool, cap_str: str) -> solv.Dep:
    """Turn a capability string into a libsolv Dep.

    The splitting belongs to :func:`urpm.core.capability.split_capability`,
    which owns the grammar; this is its libsolv-speaking face, and the
    one every medium's metadata goes through on the database path.

    Boolean dependencies are handed to libsolv's own parser first: they
    are a tree, and nothing here could read one.  A malformed one
    degrades to an opaque capability rather than aborting the load of a
    whole medium, see :func:`parse_rich_dep`.
    """
    if is_rich_dep(cap_str):
        dep = parse_rich_dep(pool, cap_str)
        if dep is not None:
            return dep
        # Lenient here, see :func:`parse_rich_dep`: a solvable with one
        # malformed dependency is better than a media that will not load.
        return pool.Dep(cap_str)

    name, op, version = split_capability(cap_str)
    if not op:
        return pool.Dep(name)

    flags = OP_FLAGS.get(op)
    if flags is None:
        # An operator libsolv has no relation for.  Keep the name
        # alone rather than invent a comparison: an unconstrained
        # dependency is satisfiable by too much, a wrong one by the
        # wrong thing.
        return pool.Dep(name)

    return pool.Dep(name).Rel(flags, pool.Dep(version))


class TransactionType(Enum):
    """Type of package transaction."""
    INSTALL = "install"
    REMOVE = "remove"
    UPGRADE = "upgrade"
    DOWNGRADE = "downgrade"
    REINSTALL = "reinstall"


class InstallReason(Enum):
    """Why a package is being installed."""
    EXPLICIT = "explicit"      # User requested it
    DEPENDENCY = "dependency"  # Required by another package
    RECOMMENDED = "recommended"  # Recommended by another package
    SUGGESTED = "suggested"    # Suggested by another package


@dataclass
class PackageAction:
    """A single package action in a transaction.

    ``solvable_id`` is the libsolv id of the solvable this action came
    from, when available.  It is the canonical key for retrieving the
    original metadata via ``resolver._solvable_to_pkg[action.solvable_id]``
    in O(1) — critical for the ``@LocalRPMs`` path lookup during download
    building (see ``operations.build_download_items``), but also useful
    anywhere else that would otherwise scan the whole ``_solvable_to_pkg``.

    ``None`` for actions synthesised outside the solver (rpmdb-only orphan
    detection, ``--nodeps`` direct-DB fast-path, and REINSTALL derived from
    a local RPM header when the caller could not resolve the id — those
    fall back to the ``local_rpm_infos`` safety net).
    """
    action: TransactionType
    name: str
    evr: str
    arch: str
    nevra: str
    size: int = 0
    filesize: int = 0
    media_name: str = ""
    reason: InstallReason = InstallReason.DEPENDENCY
    from_evr: str = ""  # Previous version for upgrades
    #: Installed size of the version this action replaces, in bytes.
    #: Zero for a plain install and for a removal.  An upgrade is a
    #: single libsolv step carrying only the new solvable, so without
    #: this the space the old version gives back is invisible : a
    #: cross-release plan looked like 11 GB of pure growth when the
    #: net was under 4.
    from_size: int = 0
    solvable_id: Optional[int] = None


@dataclass
class Alternative:
    """An alternative choice for a dependency."""
    capability: str  # The capability being satisfied (e.g., "task-sound")
    required_by: str  # Package that requires this capability
    providers: List[str]  # Package names that can satisfy it


@dataclass
class JobOrigin:
    """Bookkeeping attached to each libsolv job built by the resolver.

    ``jobs`` and ``job_origins`` are maintained as **parallel lists**:
    same length, same indices.  When the partial-transaction helper
    (:meth:`Resolver._solve`) drops a job, it consults the origin to
    know which siblings must fall together (hints with their request,
    SRPM siblings) and which jobs are user-driven (and therefore
    candidates for skipping) versus auto-derived.

    Attributes:
        kind: Why the job was added.

            * ``"user_explicit"`` — the user named it on the command
              line (``urpm install foo``, ``urpm upgrade foo``).
            * ``"hint"`` — solver hint (FAVOR / DISFAVOR / WEAK)
              attached to a user request; never skipped on its own,
              only as part of its request group.
            * ``"implicit_upgrade"`` — full-system upgrade derived a
              job for an installed package.
            * ``"obsolete"`` — an Obsoletes transition replaces an
              installed package by another.
            * ``"lock"`` — a hold the user placed with ``urpm hold``,
              posted as ``SOLVER_LOCK``.  Never dropped: libsolv
              offers to relax it on every problem it causes, and that
              offer is always declined (see :data:`DROPPABLE_KINDS`).

        request_id: Stable group identifier.  Jobs sharing the same
            ``request_id`` fall together: this is how a ``--prefer X``
            cluster (FAVOR + INSTALL WEAK) drops as one unit when its
            companion request is unsolvable.
        package_name: Lowercase package name for display and for
            cross-referencing with :attr:`Resolution.skipped`.
        srpm_id: ``"<sourcename>-<sourceevr>"`` used to cascade SRPM
            siblings (``kwin`` skipped → ``kwin-common`` and
            ``lib64kwin5`` skipped too).  ``None`` when unknown (hint
            jobs, local RPMs).
    """

    kind: str
    request_id: str
    package_name: str
    srpm_id: Optional[str] = None


#: The :attr:`JobOrigin.kind` values a partial transaction is allowed
#: to drop.  Membership is the whole policy: ``"hint"`` is absent
#: because a hint only ever falls with its request group, and
#: ``"lock"`` is absent because a hold is a decision the user took
#: deliberately.  libsolv proposes ``"do not ask to lock X"`` as a
#: solution to every problem a hold causes; declining it and dropping
#: the blocked upgrade instead is what makes a hold a hold.
DROPPABLE_KINDS = ("user_explicit", "implicit_upgrade", "obsolete")


@dataclass
class SkippedJob:
    """A job dropped from a partial transaction with its reason.

    Surfaced through :attr:`Resolution.skipped` so the CLI can list
    every package that did not make it into the transaction, with a
    human explanation.

    Attributes:
        name: Package name.
        evr: EVR string (may be empty when the job did not point at a
            specific solvable).
        reason: Free-form i18n explanation (typically the same string
            that :func:`format_dependency_issue` would produce).
        kind: One of the :class:`JobOrigin` kinds, ``"srpm_sibling"``
            (cascaded with another skipped package), or
            ``"held_silently_by_libsolv"`` (surfaced by the
            post-solve diff in :meth:`Resolver.resolve_upgrade`).
        request_id: Group identifier copied from the originating
            :class:`JobOrigin`; empty for post-solve diff entries.
        blocked_by: Names of the held packages whose lock made this job
            unsolvable, empty when no hold is involved.  Filled from
            libsolv's own verdict: among the solutions it offers for a
            problem, one is ``"do not ask to lock X"``, which names the
            responsible lock job by index.  Only locks libsolv named
            for *this* problem are recorded, so an entry here is never
            a guess.
    """

    name: str
    evr: str = ""
    reason: str = ""
    kind: str = ""
    request_id: str = ""
    blocked_by: Tuple[str, ...] = ()


@dataclass
class Resolution:
    """Result of dependency resolution."""
    success: bool
    actions: List[PackageAction]
    problems: List[str]
    install_size: int = 0
    remove_size: int = 0
    alternatives: List[Alternative] = None  # Choices that need user input
    obsoleted_names: set = None  # Package names replaced via Obsoletes
    skipped: List[SkippedJob] = None  # Jobs dropped by a partial transaction

    def __post_init__(self):
        if self.alternatives is None:
            self.alternatives = []
        if self.obsoleted_names is None:
            self.obsoleted_names = set()
        if self.skipped is None:
            self.skipped = []


class Resolver(PoolMixin, QueriesMixin, AlternativesMixin, OrphansMixin):
    """Dependency resolver using libsolv.

    Functionality is provided by mixins:
    - PoolMixin: Pool creation and loading
    - QueriesMixin: Capability and dependency queries
    - AlternativesMixin: Alternative selection logic
    - OrphansMixin: Orphan package detection
    """

    def __init__(self, db: PackageDatabase, arch: str = "x86_64", root: str = None,
                 urpm_root: str = None, install_recommends: bool = True,
                 ignore_installed: bool = False,
                 allowed_arches: list = None,
                 media: str = None, excludemedia: str = None,
                 sortmedia: str = None, enablemedia=None):
        """Initialize resolver.

        Args:
            db: Package database
            arch: System architecture
            root: RPM database root for chroot install (--root)
            urpm_root: Root for both urpm config and RPM (--urpm-root)
            install_recommends: Install recommended packages (default: True)
            ignore_installed: If True, resolve as if nothing is installed (for download-only)
            allowed_arches: List of allowed package architectures.
                           Default: [arch, 'noarch'] (system arch + noarch)
                           Use --allow-arch to add more (e.g., i686 for wine/steam)
            media: Comma-separated list of media names to restrict to (--media)
            excludemedia: Comma-separated list of media names to exclude (--excludemedia)
            sortmedia: Comma-separated list of media names for priority ordering (--sortmedia)
        """
        self.db = db
        self.arch = arch
        # --urpm-root implies --root to same location
        self.root = urpm_root or root
        self.urpm_root = urpm_root
        self.install_recommends = install_recommends
        self.ignore_installed = ignore_installed
        self._preserve_pool = False  # When True, reuse pool across resolve calls
        # urpmi's skip.list, read once and applied when the media are
        # loaded into the pool : a masked package is not declared, so
        # it is neither offered nor used to satisfy a dependency, which
        # is what urpmi's own resolver does with its skip flag.
        #
        # ``skip_exempt`` holds the names the operator asked for
        # explicitly.  urpmi clears the flag for those (select.pm) and
        # so do we : masking means no longer offering, not forbidding.
        #
        # A query verb sets ``skip_mask`` to None : the mask belongs to
        # resolution, and ``urpm search`` must keep showing what exists.
        from .skip_list import SkipList
        self.skip_mask = SkipList.from_file(self.root)
        self.skip_exempt = set()
        # Default allowed architectures: system arch + compatible arches + noarch
        if allowed_arches is not None:
            self.allowed_arches = allowed_arches
        else:
            from .config import get_compatible_arches
            self.allowed_arches = get_compatible_arches(arch)
        # Media filtering.  All three take canonical *display* names —
        # the CLI resolves whatever the operator typed (short name,
        # display name, any case) through ``db.resolve_media`` and fails
        # there, where it can suggest alternatives.
        self.media_filter = set(media.split(',')) if media else None
        self.excludemedia = set(excludemedia.split(',')) if excludemedia else None
        self.sortmedia = sortmedia.split(',') if sortmedia else None
        # Media lifted into this transaction only : ``_create_pool``
        # loads them even though their DB row says disabled, and the
        # row is never written.  Empty frozenset rather than None so the
        # pool's membership test needs no guard.
        self.enablemedia = frozenset(enablemedia or ())
        self.pool = None
        self._solvable_to_pkg = {}  # Map solvable id -> pkg dict
        self._localrpm_nevra_to_id = {}  # Map NEVRA -> solvable id for @LocalRPMs
        self._installed_count = 0  # Number of installed packages loaded
        self._held_obsolete_warnings = []  # List of (held_pkg, obsoleting_pkg) tuples
        self._held_upgrade_warnings = []  # List of held package names skipped from upgrade

    def _add_hold_locks(self, jobs: list, exempt=()) -> List[str]:
        """Post one ``SOLVER_LOCK`` job per installed package under hold.

        Until this existed, a hold only meant "do not *ask* to upgrade
        this package": :meth:`resolve_upgrade` simply left the job out.
        Nothing stopped libsolv from upgrading it anyway as a
        dependency of something else, so a held package could move
        under the user without a word.  A lock closes that door: the
        solvable's installed state becomes a constraint, and any
        request that needs the newer version turns into a problem the
        partial-transaction loop drops rather than satisfies.

        The lock is posted on the **name** (``SOLVER_SOLVABLE_NAME``),
        not on the installed solvable: one job per hold instead of one
        per architecture, and libsolv then phrases the resulting
        problem around the package whose upgrade was requested rather
        than around the intermediate dependency that happened to be
        the innermost hop, which is the sentence the user needs.

        Only held names that are **currently installed** get a lock.
        A hold on an absent package is left inert here rather than
        quietly turned into an install ban, which would be a different
        feature (``urpm skip`` is the one that forbids installing).

        Args:
            jobs: The job list being built, appended to in place.
            exempt: Names the user asked for explicitly on this command
                line.  Naming a held package is a deliberate override,
                the same way urpmi's ``select.pm`` clears the skip flag
                on an explicit selection, so no lock is posted for it.
                Case-insensitive.

        Returns:
            The held package names actually locked, sorted.  Empty when
            nothing is held, which costs one database query.
        """
        if self.db is None or self.pool is None:
            return []
        try:
            held = self.db.get_held_packages_set()
        except Exception as exc:  # noqa: BLE001 - a hold must not break a solve
            LOGGER.warning("cannot read the hold list, no lock posted: %s", exc)
            return []
        if not held:
            return []

        exempt_lower = {str(n).lower() for n in exempt}
        installed_only = (solv.Selection.SELECTION_NAME |
                          solv.Selection.SELECTION_INSTALLED_ONLY)
        locked: List[str] = []
        for name in sorted(held):
            if name.lower() in exempt_lower:
                continue
            if self.pool.select(name, installed_only).isempty():
                continue
            jobs.append(self.pool.Job(
                solv.Job.SOLVER_LOCK | solv.Job.SOLVER_SOLVABLE_NAME,
                self.pool.str2id(name),
            ))
            locked.append(name)
        return locked

    def _solvable_srpm_id(self, solvable) -> Optional[str]:
        """Return ``"<sourcename>-<sourceevr>"`` for a solvable or ``None``.

        Used to cascade SRPM siblings during a partial transaction.
        Falls back to the binary ``name-evr`` when the SOURCENAME /
        SOURCEEVR tags are missing — the cascade then degenerates to
        same-binary-name only, which matches the historical behaviour.
        """
        try:
            sn = solvable.lookup_str(solv.SOLVABLE_SOURCENAME) or solvable.name
            se = solvable.lookup_str(solv.SOLVABLE_SOURCEEVR) or solvable.evr
        except Exception:
            return None
        if not sn or not se:
            return None
        return f"{sn}-{se}"

    def _classify_jobs(
        self, jobs, *, default_kind: str, obsolete_jobs=None,
        head_solvables: list = None,
    ) -> List[JobOrigin]:
        """Build a parallel ``List[JobOrigin]`` for ``jobs``.

        Each origin is derived from the job's solvable (name + SRPM
        id) and its libsolv flags: ``SOLVER_LOCK`` flags a hold,
        ``SOLVER_FAVOR`` / ``DISFAVOR`` / ``SOLVER_WEAK`` flag a hint;
        everything else takes ``default_kind``. Jobs whose ``id()`` is
        in ``obsolete_jobs`` are tagged as ``"obsolete"`` regardless.

        Classification is driven by the job's flags alone, so a job
        list that is re-classified for a second solver pass (the
        file-provides rescue) keeps the same kinds without the caller
        having to remember anything.

        Args:
            jobs: List of ``solv.Job`` objects, in construction order.
            default_kind: ``JobOrigin.kind`` for non-hint, non-obsolete
                jobs (``"user_explicit"`` for ``resolve_install``,
                ``"implicit_upgrade"`` for ``resolve_upgrade``).
            obsolete_jobs: Iterable of jobs that originate from an
                Obsoletes scan (used to retag from
                ``"implicit_upgrade"`` to ``"obsolete"``).

        Returns:
            A list of :class:`JobOrigin`, exactly as long as ``jobs``.
        """
        obsolete_ids = {id(j) for j in (obsolete_jobs or [])}
        # FAVOR / DISFAVOR / LOCK are *action* codes within
        # ``SOLVER_JOBMASK`` (INSTALL=0x100, LOCK=0x600, FAVOR=0xc00),
        # not bitflags — they must be matched on equality after
        # masking.  WEAK is a true bitflag (0x10000) and can be tested
        # directly.
        hint_actions = {solv.Job.SOLVER_FAVOR, solv.Job.SOLVER_DISFAVOR}
        origins: List[JobOrigin] = []
        for idx, job in enumerate(jobs):
            flags = getattr(job, "how", 0) or 0
            action = flags & solv.Job.SOLVER_JOBMASK
            is_hint = action in hint_actions or bool(flags & solv.Job.SOLVER_WEAK)
            if action == solv.Job.SOLVER_LOCK:
                kind = "lock"
                group = "lock"
            elif id(job) in obsolete_ids:
                kind = "obsolete"
                group = "obs"
            elif is_hint:
                kind = "hint"
                group = "req"
            else:
                kind = default_kind
                group = "upg" if default_kind == "implicit_upgrade" else "req"

            # ``job.solvables()`` materialises every pool solvable that
            # matches the job (potentially the whole pool for a name
            # selector).  We only need the first one — ask libsolv for
            # the head element via __getitem__ when supported, falling
            # back to a one-shot list materialisation only if needed.
            name = ""
            srpm_id: Optional[str] = None
            head = None
            try:
                sols = job.solvables()
                head = sols[0] if sols else None
            except Exception:
                head = None
            if head is not None:
                name = head.name or ""
                srpm_id = self._solvable_srpm_id(head)

            request_id = f"{group}:{name}" if name else f"{group}:job{idx}"
            origins.append(JobOrigin(
                kind=kind,
                request_id=request_id,
                package_name=name,
                srpm_id=srpm_id,
            ))
            # Optionally stash head solvables in a caller-provided list
            # so ``resolve_upgrade`` does not re-walk ``job.solvables()``
            # to take its silent-holdback snapshot.  Filled in lock-step
            # with ``origins`` (same length, same ordering).
            if head_solvables is not None:
                head_solvables.append(head)
        return origins

    def _format_problems(self, problems) -> List[str]:
        """Render libsolv ``Problem`` objects as human-readable strings.

        Falls back to ``str(problem)`` when the diagnose adapter cannot
        extract a structured payload — never raises.
        """
        from .resolution.diagnose import format_dependency_issue, from_libsolv_problem

        rendered: List[str] = []
        for p in problems:
            try:
                issue = from_libsolv_problem(p, self.pool, db=self.db)
                rendered.append(format_dependency_issue(issue))
            except Exception:
                rendered.append(str(p))
        return rendered

    def _disambiguate_dup_rename(self) -> list:
        """Pre-solve pass for :meth:`resolve_distupgrade` : pin a target
        candidate when the rename target would otherwise be ambiguous.

        Real-world trigger : Mageia flipped the kernel packaging
        convention between mga9 and mga10.  mga9 kernels had
        ``Name=kernel-desktop`` with the kernel version in ``Version``
        (installonly coexistence via distinct EVR).  mga10 kernels have
        ``Name=kernel-desktop-<version>-1.mga10`` (version-in-name,
        coexistence via distinct Name), each still providing the
        unversioned capability ``kernel-desktop``.

        DUP on such an installed pkg :

        * finds no candidate with the exact ``Name`` (mga10 has no bare
          ``kernel-desktop``) ;
        * falls back to ``DUP_ALLOW_NAMECHANGE`` — matches N+ candidates
          via the shared capability ;
        * silently holds every one, because libsolv can't pick.

        The result is an empty transaction with zero diagnostic — the
        exact failure mode reported by the first mga9→mga10 beta tester
        on urpm-ng 0.9.0.

        This pass makes the decision explicit : for each installed
        solvable that (a) has no same-Name target candidate and (b) has
        at least one Provides capability satisfied by two or more target
        candidates, we emit an explicit ``SOLVER_INSTALL`` job on the
        highest-EVR candidate.  libsolv then treats the rename as
        deterministic and moves on.

        Returns the list of extra jobs — appended by the caller to the
        base ``SOLVER_DISTUPGRADE | SOLVER_SOLVABLE_ALL`` job list.
        """
        jobs: list = []
        if self.pool.installed is None:
            return jobs

        seen_names: set[str] = set()

        for inst in self.pool.installed.solvables:
            if not inst.name or inst.name in seen_names:
                continue
            seen_names.add(inst.name)

            # (a) Same-Name candidate in a target repo ?
            try:
                same_name_sel = self.pool.select(
                    inst.name, solv.Selection.SELECTION_NAME)
                has_same_name_target = any(
                    s.repo != self.pool.installed
                    for s in same_name_sel.solvables())
            except Exception:  # noqa: BLE001
                continue
            if has_same_name_target:
                # Regular DUP path handles this — nothing to disambiguate.
                continue

            # (b) A Provides capability with multiple target candidates ?
            try:
                provides = inst.lookup_deparray(
                    solv.SOLVABLE_PROVIDES) or []
            except Exception:  # noqa: BLE001
                continue

            for cap in provides:
                # Strip the ``= version`` and ``(arch)`` suffixes to get
                # the bare capability name — that's what we probe.  A
                # versioned Provides on the installed side never matches
                # a differently-versioned target side, so probing the
                # bare form is what surfaces rename opportunities.
                cap_str = str(cap)
                bare = cap_str.split(" ", 1)[0].split("(", 1)[0]
                if not bare:
                    continue
                # NB: we do NOT skip bare == inst.name.  For the kernel
                # rename case, the installed pkg's own Name IS the shared
                # capability that target renamers provide (mga9 gdm's
                # ``kernel-desktop`` matches N mga10 ``Provides:
                # kernel-desktop``).  The same-Name check above already
                # ensured no target has this Name, so probing that
                # capability here surfaces the rename targets, not self.

                try:
                    providers = list(self.pool.whatprovides(
                        self.pool.Dep(bare)))
                except Exception:  # noqa: BLE001
                    continue

                candidates = [
                    p for p in providers
                    if p.repo != self.pool.installed
                    and p.arch in (inst.arch, "noarch")
                ]
                if len(candidates) < 2:
                    # Zero → nothing to disambiguate (uninstall via
                    # ALLOW_UNINSTALL or DUP handles it).  One → no
                    # ambiguity, DUP picks it directly.
                    continue

                # Pick the highest-EVR candidate.  ``evrcmp`` gives the
                # RPM-semantic ordering libsolv itself would apply, so
                # we stay consistent with any later solver decision on
                # this cap.
                best = candidates[0]
                for c in candidates[1:]:
                    if c.evrcmp(best) > 0:
                        best = c

                jobs.append(self.pool.Job(
                    solv.Job.SOLVER_INSTALL | solv.Job.SOLVER_SOLVABLE,
                    best.id))
                LOGGER.info(
                    "distupgrade: rename disambiguation — pinned %s → "
                    "%s-%s (via capability '%s', %d candidates)",
                    inst.name, best.name, best.evr, bare,
                    len(candidates))
                break  # One pin per installed pkg is enough

        # ``inst.name`` filter — same bare capability match should not
        # need to be probed twice for the fall-through case.
        return jobs

    def _diagnose_distupgrade_holdback(self) -> List["SkippedJob"]:
        """Explain why every candidate was silently held in a distupgrade.

        Called when :meth:`resolve_distupgrade` produced an empty
        transaction with no reported problems (rare but real, cf. the
        beta-test report on kernel-desktop).  For each installed
        package that has a strictly newer target-repo candidate not
        chosen by the distupgrade solve, we run a fresh **targeted**
        ``SOLVER_INSTALL`` solve on that candidate and surface the
        resulting :samp:`Problem` list — that's the concrete reason
        the DUP solve wouldn't take it (Conflicts against an installed
        package, unsat require, etc.).

        The cost is one solver run per held name.  In the vast majority
        of empty-plan cases only a handful of holds trigger the whole
        chain, so total overhead is bounded.  Skipped entirely on the
        happy path (called only when trans.isempty()).
        """
        from ..i18n import _

        result: List[SkippedJob] = []
        seen_names = set()

        try:
            installed_repo = self.pool.installed
        except Exception:
            return result
        if installed_repo is None:
            return result

        for inst in installed_repo.solvables:
            name = (inst.name or "").strip()
            if not name or name in seen_names:
                continue
            seen_names.add(name)

            # Look up every candidate for this name in the pool.  The
            # installed one is in @System ; DUP candidates live in the
            # target synth repos.  ``pool.select`` collapses the search
            # to the exact name.
            try:
                sel = self.pool.select(
                    name, solv.Selection.SELECTION_NAME
                    | solv.Selection.SELECTION_CANON,
                )
                candidates = list(sel.solvables())
            except Exception:
                continue

            # Retain non-installed candidates strictly newer than the
            # installed EVR (libsolv is right to refuse older ones).
            newer = []
            for c in candidates:
                try:
                    if c.repo == installed_repo:
                        continue
                    if self.pool.evrcmp(c.evr, inst.evr,
                                        solv.Pool.EVRCMP_COMPARE) > 0:
                        newer.append(c)
                except Exception:
                    continue
            if not newer:
                continue

            # Pick the highest EVR to explain — typically the one the
            # DUP would have taken.  Run a targeted install solve on
            # it and capture the problems.
            def _evr_key(c):
                try:
                    return c.evr
                except Exception:
                    return ""
            best = max(newer, key=_evr_key)

            reason_lines: List[str] = []
            try:
                probe_solver = self.pool.Solver()
                probe_solver.set_flag(
                    solv.Solver.SOLVER_FLAG_ALLOW_UNINSTALL, 0)
                job = self.pool.Job(
                    solv.Job.SOLVER_INSTALL
                    | solv.Job.SOLVER_SOLVABLE
                    | solv.Job.SOLVER_TARGETED,
                    best.id,
                )
                probs = probe_solver.solve([job])
                for p in probs or []:
                    try:
                        reason_lines.append(str(p))
                    except Exception:
                        pass
            except Exception as exc:  # noqa: BLE001
                reason_lines.append(
                    _("probe solve failed: {err}").format(err=exc))

            if not reason_lines:
                # The candidate solves fine in isolation but DUP still
                # refused it — this points at a broader interaction we
                # can't isolate cheaply.  Report what we know.
                reason_lines.append(_(
                    "candidate {name}-{evr} from {repo} installs fine "
                    "in isolation but the distupgrade solve refused it "
                    "(likely a package priority / obsoletes chain — "
                    "please attach `urpm distupgrade --to N --dry-run "
                    "--verbose` output to the bug report)."
                ).format(name=best.name,
                         evr=best.evr,
                         repo=(best.repo.name if best.repo else "?")))

            result.append(SkippedJob(
                name=name,
                evr=inst.evr or "",
                reason="\n".join(reason_lines),
                kind="held_silently_by_libsolv",
                request_id="",
            ))

        return result

    def _diagnose_silent_holdback(
        self,
        requested_solvables: Dict[str, object],
        actions: List["PackageAction"],
        already_skipped: List["SkippedJob"],
    ) -> List["SkippedJob"]:
        """Detect upgrades silently held back by libsolv.

        ``solver.solve()`` may decide to keep an installed package at its
        old version without raising any :class:`Problem` — typically when
        the new version's :samp:`Requires` cannot be satisfied because a
        sibling package was skipped earlier in a partial transaction.
        These holdbacks are invisible to the user otherwise: the package
        is neither in ``Resolution.problems`` nor in
        ``Resolution.actions``.

        For each requested upgrade that did not land in the transaction
        and is not already in ``already_skipped``, walk the new
        solvable's :samp:`Requires` and classify each unsatisfied
        capability through :func:`classify_unsatisfied_dep`.  Providers
        already in ``already_skipped`` produce a ``"rdep de X"`` reason.
        If no broken require can be found at all, log a loud BUG entry
        and surface the package with a generic ``"anomalie résolveur"``
        reason — silent holdbacks must always be explained.

        Returns:
            New :class:`SkippedJob` entries to append to
            :attr:`Resolution.skipped`.
        """
        # Fast path: no actions and nothing actively skipped means
        # libsolv decided the system is fully up-to-date.  There is no
        # holdback to diagnose — every requested name simply did not
        # need to move.  Without this short-circuit the method walks
        # every requested solvable's Requires and pays a DB lookup per
        # capability, which dominates the resolve time on a clean
        # system.
        if not actions and not already_skipped:
            return []
        from .resolution.diagnose import (
            classify_unsatisfied_dep,
            format_dependency_issue,
        )
        from ..i18n import _

        # Names actually in the transaction (lowercased).
        transacted = set()
        for a in actions:
            if a.action in (
                TransactionType.UPGRADE,
                TransactionType.INSTALL,
                TransactionType.DOWNGRADE,
                TransactionType.REINSTALL,
            ):
                if a.name:
                    transacted.add(a.name.lower())

        skipped_names = {s.name.lower() for s in already_skipped if s.name}
        result: List[SkippedJob] = []

        for name, solvable in requested_solvables.items():
            if name in transacted or name in skipped_names:
                continue

            reasons: List[str] = []
            try:
                requires = solvable.lookup_deparray(solv.SOLVABLE_REQUIRES)
            except Exception:
                requires = []

            for dep in requires or []:
                dep_str = str(dep)
                # Skip rpmlib() and file requires — neither maps to a
                # synthesis provider, neither is informative here.
                if dep_str.startswith("rpmlib(") or dep_str.startswith("/"):
                    continue

                dep_name, dep_op, dep_version = dep_str, "", ""
                for op in (">=", "<=", "==", "=", ">", "<"):
                    if f" {op} " in dep_str:
                        head, ver = dep_str.split(f" {op} ", 1)
                        dep_name = head.strip()
                        dep_op = "=" if op == "==" else op
                        dep_version = ver.strip()
                        break

                # First check whether a skipped sibling provides this
                # capability — that's the high-signal case ("rdep de X").
                provider_in_skipped = None
                try:
                    providers = self.pool.whatprovides(self.pool.Dep(dep_str))
                except Exception:
                    providers = []
                for prov in providers or []:
                    pname = (prov.name or "").lower()
                    if pname and pname in skipped_names:
                        provider_in_skipped = prov.name
                        break

                if provider_in_skipped:
                    reasons.append(
                        _("rdep of {pkg} (silently held)").format(
                            pkg=provider_in_skipped
                        )
                    )
                    continue

                # Otherwise classify against active synthesis: missing,
                # version_mismatch or excluded.  ``unknown`` is dropped
                # so we don't pollute the report with non-actionable
                # noise.
                issue = classify_unsatisfied_dep(
                    self.db, dep_name, dep_op, dep_version, pool=self.pool
                )
                if issue.kind == "unknown":
                    continue
                reasons.append(format_dependency_issue(issue))

            evr = ""
            try:
                evr = solvable.evr or ""
            except Exception:
                pass

            if not reasons:
                LOGGER.error(
                    "BUG: package %s silently held by libsolv with no "
                    "diagnosable broken require (evr=%s). Please report.",
                    name, evr,
                )
                reason_text = _("resolver anomaly; see log for details")
            else:
                reason_text = "\n".join(reasons)

            result.append(SkippedJob(
                name=solvable.name or name,
                evr=evr,
                reason=reason_text,
                kind="held_silently_by_libsolv",
                request_id="",
            ))

        return result

    def _solve(
        self,
        solver,
        jobs: list,
        job_origins: Optional[List[JobOrigin]] = None,
        *,
        atomic: bool = True,
        debug=None,
        preserve_user_jobs: bool = False,
    ):
        """Solve, optionally dropping unsolvable user requests.

        Two modes share this entry point:

        * ``atomic=True`` (default) — historical behaviour.  When the
          first solve reports problems, iterates over each problem's
          first solution and applies its elements (job replacements or
          supplementary jobs), then re-solves.  A *seen-state guard*
          terminates the loop if the same problem fingerprint reappears
          (would otherwise flap forever); replaces the previous
          ``max_retries=5`` magic.  The skipped-jobs list returned in
          this mode is always empty: nothing is dropped, problems
          either go away or are surfaced to the caller.

        * ``atomic=False`` — best-effort partial transaction.  Per
          problem, walks **all** solutions and **all** their elements
          to collect every job index libsolv would skip; cascades by
          ``request_id`` (hints fall with their request, never alone)
          and by ``srpm_id`` (sibling subpackages); drops the dropped
          jobs (sets to ``None``, filters with origins kept in sync);
          re-solves.  Loops to a fixed point (skip set empty this
          turn); the seen-state guard breaks any flap.  Returns the
          remaining problems plus the structured list of dropped
          requests so the caller can surface them.

          Only the kinds in :data:`DROPPABLE_KINDS` are candidates, so
          a ``SOLVER_LOCK`` job is never dropped: when a hold is what
          makes a request unsolvable, libsolv names both the lock and
          the request among the problem's solutions, the request goes
          and the hold stays.  The lock's name is carried out on
          :attr:`SkippedJob.blocked_by`.

        Args:
            solver: An already-configured ``solv.Solver``.
            jobs: Mutable list of ``solv.Job``.  ``atomic=True`` may
                replace entries in place; ``atomic=False`` may set
                entries to ``None`` and filter them out.
            job_origins: Parallel list of :class:`JobOrigin`.
                Required for ``atomic=False`` (used for cascade);
                optional for ``atomic=True``.  Caller is responsible
                for handing in lists of equal length.
            atomic: Mode selector.
            debug: Optional solver-debug helper.

        Returns:
            ``(remaining_problems, skipped)`` where ``remaining_problems``
            is the list of libsolv ``Problem`` objects still present
            after the loop, and ``skipped`` is a ``List[SkippedJob]``
            (always empty in atomic mode).
        """
        if job_origins is None:
            job_origins = []
        if job_origins and len(job_origins) != len(jobs):
            raise AssertionError(
                f"jobs / job_origins desync at entry: "
                f"len(jobs)={len(jobs)} len(origins)={len(job_origins)}"
            )

        skipped: List[SkippedJob] = []
        problems = solver.solve(jobs)
        seen_fingerprints: set = set()

        while problems:
            fingerprint = tuple(sorted(str(p) for p in problems))
            if fingerprint in seen_fingerprints:
                if debug:
                    debug.log(
                        f"_solve: seen-state guard tripped after "
                        f"{len(seen_fingerprints)} iterations; "
                        f"breaking on {len(problems)} problem(s)"
                    )
                break
            seen_fingerprints.add(fingerprint)

            if atomic:
                # A SOLVER_SOLUTION_JOB element replaces (or nulls out)
                # an existing job.  Historically ``_solve`` applied
                # whatever libsolv proposed as ``solutions[0]``, which
                # for "nothing provides X needed by Y" is invariably
                # "drop the user's install of Y".  The retry then loops
                # to problems=0, transaction empty — the caller sees no
                # problems and prints "Nothing to do" while the user's
                # request has silently vanished.  Fix : refuse to apply
                # any solution that would touch a ``user_explicit`` job
                # (or one whose origin is unknown).  The problems propagate
                # up to :func:`_format_problems` and land in
                # ``result.problems`` where cmd_install renders them
                # urpmi-style.
                applied = False
                touched_user_job = False
                for problem in problems:
                    solutions = problem.solutions()
                    if not solutions:
                        continue
                    if preserve_user_jobs:
                        solution_touches_user = False
                        for element in solutions[0].elements():
                            if element.type == solv.Solver.SOLVER_SOLUTION_JOB:
                                idx = element.jobidx
                                origin_kind = (
                                    job_origins[idx].kind
                                    if job_origins and 0 <= idx < len(job_origins)
                                    else None
                                )
                                if origin_kind in (None, "user_explicit"):
                                    solution_touches_user = True
                                    break
                        if solution_touches_user:
                            touched_user_job = True
                            continue
                    for element in solutions[0].elements():
                        newjob = element.Job()
                        if element.type == solv.Solver.SOLVER_SOLUTION_JOB:
                            jobs[element.jobidx] = newjob
                            applied = True
                        else:
                            if newjob and newjob not in jobs:
                                jobs.append(newjob)
                                if job_origins:
                                    job_origins.append(JobOrigin(
                                        kind="implicit_upgrade",
                                        request_id=f"sol:{len(jobs)}",
                                        package_name="",
                                        srpm_id=None,
                                    ))
                                applied = True
                if not applied:
                    # Either we ran out of applicable solutions or every
                    # remaining solution touched a user job.  Break with
                    # ``problems`` intact so the caller surfaces the real
                    # reason to the user.
                    if touched_user_job and debug:
                        debug.log(
                            "_solve: preserving user_explicit job(s) ; "
                            "returning problems to caller",
                        )
                    break
            else:
                if not job_origins:
                    raise AssertionError(
                        "_solve(atomic=False) requires job_origins"
                    )
                drop_set: set = set()
                #: dropped job index -> names of the locks libsolv held
                #: responsible, and -> the text of the problem that got
                #: it dropped.  Both are per problem: attributing every
                #: dropped job to ``problems[0]`` would pin one
                #: problem's sentence onto jobs a different problem
                #: killed, which is exactly the kind of plausible lie a
                #: user cannot check.
                blocking_locks: Dict[int, set] = {}
                problem_reason: Dict[int, str] = {}
                for problem in problems:
                    candidate_indices: set = set()
                    for solution in problem.solutions():
                        for element in solution.elements():
                            if element.type == solv.Solver.SOLVER_SOLUTION_JOB:
                                candidate_indices.add(element.jobidx)
                    named = {idx for idx in candidate_indices
                             if 0 <= idx < len(job_origins)}
                    skippable = {
                        idx for idx in named
                        if job_origins[idx].kind in DROPPABLE_KINDS
                    }
                    if not skippable:
                        continue
                    drop_set |= skippable
                    # libsolv offers "do not ask to lock X" among the
                    # solutions of any problem a hold caused, naming the
                    # lock job by index.  That offer *is* the
                    # attribution: the locks named by a problem are the
                    # locks that block the jobs named by the same
                    # problem.  No rule introspection, no reading of the
                    # sentence.
                    locks = {job_origins[idx].package_name
                             for idx in named
                             if job_origins[idx].kind == "lock"}
                    text = str(problem)
                    for idx in skippable:
                        problem_reason.setdefault(idx, text)
                        if locks:
                            blocking_locks.setdefault(idx, set()).update(locks)

                if not drop_set:
                    break

                # Cascade by request_id
                request_ids = {
                    job_origins[i].request_id
                    for i in drop_set if job_origins[i].request_id
                }
                # Cascade by srpm_id
                srpm_ids = {
                    job_origins[i].srpm_id
                    for i in drop_set if job_origins[i].srpm_id
                }
                for i, origin in enumerate(job_origins):
                    if origin.kind == "lock":
                        # A hold falls with nothing.  Without this a
                        # lock would be eligible for the SRPM cascade
                        # (it carries a srpm_id like any other job) and
                        # a dropped sibling could silently unlock it.
                        continue
                    if origin.request_id in request_ids:
                        drop_set.add(i)
                    elif origin.srpm_id and origin.srpm_id in srpm_ids:
                        drop_set.add(i)

                # Surface dropped jobs, then rebuild jobs / origins in
                # parallel so the invariant holds before the next solve.
                # Use the raw libsolv string for the per-iteration
                # reason — pretty-formatting (which calls into the
                # synthesis DB) is reserved for the final remaining
                # problems handled by the caller.  Jobs that came in
                # through the cascade were named by no problem, so they
                # fall back to the first one.
                reason_default = str(problems[0]) if problems else ""
                for i in sorted(drop_set):
                    origin = job_origins[i]
                    locks = tuple(sorted(blocking_locks.get(i, ())))
                    skipped.append(SkippedJob(
                        name=origin.package_name,
                        evr="",
                        reason=problem_reason.get(i, reason_default),
                        kind=origin.kind,
                        request_id=origin.request_id,
                        blocked_by=locks,
                    ))
                    if debug:
                        held = f", held by {', '.join(locks)}" if locks else ""
                        debug.log(
                            f"_solve(partial): drop {origin.package_name} "
                            f"({origin.kind}, {origin.request_id}{held})"
                        )
                kept = [
                    (j, o) for i, (j, o) in enumerate(zip(jobs, job_origins))
                    if i not in drop_set
                ]
                jobs[:] = [j for j, _ in kept]
                job_origins[:] = [o for _, o in kept]

                if len(jobs) != len(job_origins):
                    raise AssertionError(
                        f"jobs / job_origins desync after drop: "
                        f"len(jobs)={len(jobs)} len(origins)={len(job_origins)}"
                    )

            problems = solver.solve(jobs)

        return problems, skipped

    def resolve_install(self, package_names: List[str],
                        choices: Dict[str, str] = None,
                        favored_packages: set = None,
                        explicit_disfavor: set = None,
                        preference_patterns: list = None,
                        local_packages: set = None,
                        atomic: bool = True,
                        preserve_user_jobs: bool = False) -> Resolution:
        """Resolve packages to install.

        Args:
            package_names: List of package names to install
            choices: Optional dict mapping capability -> chosen package name
                     for resolving alternatives (e.g., {"task-sound": "task-pulseaudio"})
            favored_packages: Optional set of package names to favor (from preferences)
            explicit_disfavor: Optional set of package names to explicitly disfavor
                     (from negative preferences like -apache-mod_php)
            preference_patterns: Optional list of name patterns from user preferences
                     (packages matching ALL patterns get INSTALL jobs when competing)
            local_packages: Optional set of package names from local RPM files
                     (uses SOLVER_UPDATE to allow upgrading installed packages)

        Returns:
            Resolution with success status and package actions.
            If alternatives need user input, success=False and alternatives is populated.
        """
        if choices is None:
            choices = {}
        if favored_packages is None:
            favored_packages = set()
        if explicit_disfavor is None:
            explicit_disfavor = set()
        if preference_patterns is None:
            preference_patterns = []
        if local_packages is None:
            local_packages = set()

        # What the operator named is never masked : urpmi clears the
        # skip flag for an explicit selection, and so do we.  Masking
        # means no longer offering, not forbidding.
        self.skip_exempt = {_extract_name(n) for n in package_names}

        # Preserve pool if it has @LocalRPMs repo or if _preserve_pool is set
        # (used by depends command to avoid costly pool recreation in alternatives loop)
        has_local_rpms = self.pool is not None and any(
            r.name == LOCAL_RPMS for r in self.pool.repos
        )
        if not has_local_rpms and not (self._preserve_pool and self.pool is not None):
            self._solvable_to_pkg = {}
            self._localrpm_nevra_to_id = {}
            self.pool = self._create_pool()

        jobs = []
        not_found = []

        # Process choices FIRST to identify alternatives that shouldn't be favored
        favored = set()
        disfavored = set()
        chosen_packages = set(choices.values())

        # Add explicit disfavor packages (from negative preferences like -apache-mod_php)
        for pkg_name in explicit_disfavor:
            disfavored.add(pkg_name)
        if DEBUG_RESOLVER and explicit_disfavor:
            print(f"DEBUG RESOLVER: explicit_disfavor = {explicit_disfavor}")

        # Convert favored_packages to lowercase for comparison
        favored_packages_lower = {p.lower() for p in favored_packages}

        # For each choice, DISFAVOR alternatives (packages providing same capability)
        # BUT don't disfavor packages that are explicitly in favored_packages
        for cap, pkg_name in choices.items():
            chosen_packages.add(pkg_name)
            cap_dep = self.pool.Dep(cap)
            if cap_dep:
                for provider in self.pool.whatprovides(cap_dep):
                    if provider.repo and provider.repo.name != INSTALLED:
                        if provider.name != pkg_name:
                            # Don't disfavor if it's in favored_packages
                            if provider.name.lower() not in favored_packages_lower:
                                disfavored.add(provider.name)

        # Collect capabilities provided by explicitly disfavored packages
        # We'll use this to know which favored packages should get INSTALL jobs
        disfavored_caps = set()
        for pkg_name in explicit_disfavor:
            sel = self.pool.select(pkg_name, solv.Selection.SELECTION_NAME)
            for s in sel.solvables():
                if s.repo and s.repo.name != INSTALLED:
                    for dep in s.lookup_deparray(solv.SOLVABLE_PROVIDES):
                        cap = str(dep).split()[0]
                        if not cap.startswith(('rpmlib(', '/', 'lib', 'pkgconfig(')):
                            disfavored_caps.add(cap)

        def pkg_matches_preferences(solvable, patterns: list) -> bool:
            """Check if package REQUIRES or PROVIDES all preference capabilities.

            A package matches if for each pattern, it either:
            - REQUIRES a capability matching the pattern, OR
            - PROVIDES a capability matching the pattern
            """
            if not patterns:
                return False

            # Get package's requires and provides
            pkg_requires = set()
            pkg_provides = set()
            for dep in lookup_all_requires(solvable):
                pkg_requires.add(str(dep).split()[0].lower())
            for dep in solvable.lookup_deparray(solv.SOLVABLE_PROVIDES):
                pkg_provides.add(str(dep).split()[0].lower())

            # Check each pattern - package must require OR provide it
            for pattern in patterns:
                pattern_lower = pattern.lower()
                if pattern_lower not in pkg_requires and pattern_lower not in pkg_provides:
                    return False
            return True

        # Add favored packages
        for pkg_name in favored_packages:
            if pkg_name in favored:
                continue
            favored.add(pkg_name)
            sel = self.pool.select(pkg_name, solv.Selection.SELECTION_NAME)
            if not sel.isempty():
                jobs += sel.jobs(solv.Job.SOLVER_FAVOR)

                # Only add INSTALL job for packages that:
                # 1. REQUIRE or PROVIDE all preference capabilities
                # 2. Share capabilities with disfavored packages
                for s in sel.solvables():
                    if s.repo and s.repo.name != INSTALLED:
                        if preference_patterns and pkg_matches_preferences(s, preference_patterns):
                            pkg_caps = set()
                            for dep in s.lookup_deparray(solv.SOLVABLE_PROVIDES):
                                cap = str(dep).split()[0]
                                if not cap.startswith(('rpmlib(', '/', 'lib', 'pkgconfig(')):
                                    pkg_caps.add(cap)
                            if pkg_caps & disfavored_caps:
                                jobs += sel.jobs(solv.Job.SOLVER_INSTALL | solv.Job.SOLVER_WEAK)
                                if DEBUG_RESOLVER:
                                    print(f"DEBUG RESOLVER: FAVOR+INSTALL for {pkg_name} (requires/provides all patterns)")
                        break

        if DEBUG_RESOLVER:
            apache_mod_in_disfavored = [p for p in disfavored if 'apache-mod_php' in p]
            if apache_mod_in_disfavored:
                print(f"DEBUG RESOLVER: apache-mod packages in disfavored: {apache_mod_in_disfavored}")

        # Apply DISFAVOR jobs for all disfavored packages
        for pkg_name in disfavored:
            dis_sel = self.pool.select(pkg_name, solv.Selection.SELECTION_NAME)
            if not dis_sel.isempty():
                jobs += dis_sel.jobs(solv.Job.SOLVER_DISFAVOR)

        # Add explicit choices with INSTALL job
        for cap, pkg_name in choices.items():
            sel = self.pool.select(pkg_name, solv.Selection.SELECTION_NAME)
            if not sel.isempty():
                jobs += sel.jobs(solv.Job.SOLVER_INSTALL | solv.Job.SOLVER_WEAK)
                if pkg_name not in favored:
                    jobs += sel.jobs(solv.Job.SOLVER_FAVOR)
                    favored.add(pkg_name)

        for name in package_names:
            # A boolean dependency goes to libsolv's own parser, before
            # anything below takes a regex to it.  ``pool.select`` has
            # no flag that evaluates one — not even SELECTION_REL — so
            # the job is built from the parsed Dep instead of from a
            # selection.
            if is_rich_dep(name):
                dep = parse_rich_dep(self.pool, name)
                if dep is None:
                    not_found.append(name)
                    continue
                jobs.append(self.pool.Job(
                    solv.Job.SOLVER_INSTALL
                    | solv.Job.SOLVER_SOLVABLE_PROVIDES, dep.id))
                continue

            # NEVRA mode: select the exact target version with SELECTION_CANON.
            # Unlike SOLVER_UPDATE (which needs to target an installed package),
            # SOLVER_INSTALL works correctly with a specific repo solvable.
            if _is_nevra(name):
                sel = self.pool.select(name,
                    solv.Selection.SELECTION_CANON |
                    solv.Selection.SELECTION_DOTARCH)
                if sel.isempty():
                    not_found.append(name)
                else:
                    jobs += sel.jobs(solv.Job.SOLVER_INSTALL)
                continue

            # A request carries its constraint in either notation, and
            # the grammar that tells them apart is the same one the
            # media's metadata goes through: one parser, so a request
            # and a provide can never disagree on where a name ends.
            # They did, and an extras capability was the proof —
            # ``python3dist(setuptools-scm[toml]) >= 3.4`` was looked up
            # under a name truncated at its own bracket.
            base_name, operator, constraint_version = split_capability(name)
            version_constraint = (
                (operator, constraint_version) if operator else None)

            # Use multiple selection flags for flexibility.  When the
            # request carries a version constraint (``foo >= 1.0``)
            # pass the full string so the ``SELECTION_REL`` flag
            # actually evaluates the relational dep; using
            # ``base_name`` alone would silently drop the constraint
            # and let an older installed version be reported as
            # "already satisfied".
            #
            # And when it carries none the flag is left out, see
            # :func:`relational_flag`: libsolv would otherwise look for
            # a relation inside the name itself, which is how a request
            # for ``font(:lang=aa)`` found nothing.
            rel_flag = relational_flag(bool(version_constraint))
            flags = (solv.Selection.SELECTION_NAME |
                    solv.Selection.SELECTION_CANON |
                    solv.Selection.SELECTION_DOTARCH |
                    rel_flag)
            sel = self.pool.select(
                name if version_constraint else base_name, flags,
            )

            if sel.isempty():
                # Glob fallback — wildcards have no business inside a
                # version range, so we always drop the constraint here.
                sel = self.pool.select(base_name, solv.Selection.SELECTION_GLOB |
                                       solv.Selection.SELECTION_CANON)
            if sel.isempty():
                # Provides fallback — keep the relational dep so we
                # don't end up matching an older provider when the
                # caller explicitly asked for a newer one, and leave it
                # out when there is nothing to compare, for the reason
                # given above.
                sel = self.pool.select(
                    name if version_constraint else base_name,
                    solv.Selection.SELECTION_PROVIDES | rel_flag,
                )

                if not sel.isempty() and name not in choices:
                    # Check if multiple different packages provide this capability
                    provider_names = set()
                    for s in sel.solvables():
                        if s.repo and s.repo != self.pool.installed:
                            provider_names.add(s.name)

                    if len(provider_names) > 1:
                        # Multiple providers - need user choice before resolving
                        # Sort by version (descending) to show newest first
                        sorted_providers = self._prioritize_providers(
                            list(provider_names), max_count=10,
                            capability=name,
                        )
                        return Resolution(
                            success=False,
                            actions=[],
                            problems=[],
                            alternatives=[Alternative(
                                capability=name,
                                required_by="",  # User's request, not a dependency
                                providers=sorted_providers
                            )]
                        )

            if sel.isempty() and base_name not in local_packages:
                not_found.append(name)
            elif base_name in local_packages:
                # For local packages, find directly in @LocalRPMs repo (pool.select doesn't work)
                local_solvable = None
                for repo in self.pool.repos:
                    if repo.name == LOCAL_RPMS:
                        for s in repo.solvables:
                            if s.name == base_name:
                                local_solvable = s
                                break
                        break
                if local_solvable:
                    jobs.append(self.pool.Job(solv.Job.SOLVER_INSTALL | solv.Job.SOLVER_SOLVABLE, local_solvable.id))
                else:
                    not_found.append(name)
            else:
                jobs += sel.jobs(solv.Job.SOLVER_INSTALL)
                # Also add SOLVER_UPDATE so that already-installed packages
                # get upgraded to the newest available version — matching
                # urpmi behavior where "urpmi b" upgrades if newer exists.
                if self.pool.installed:
                    for s in sel.solvables():
                        if s.repo == self.pool.installed:
                            jobs += sel.jobs(solv.Job.SOLVER_UPDATE)
                            break

        if not_found:
            return Resolution(
                success=False,
                actions=[],
                problems=[f"Package not found: {n}" for n in not_found]
            )

        # Debug : dump pool state + jobs right before the solve so
        # ``Rien à faire`` returns become traceable.  The pool_stats
        # call at ``_create_pool`` fires before ``add_local_rpms``, so
        # any @LocalRPMs contribution is invisible in that first
        # listing — repeating here surfaces sibling scan content.
        # Freeze whatever the user put on hold, so a held package is not
        # dragged to a newer version as a dependency of what is being
        # installed.  Names given on the command line are exempt: asking
        # for a held package by name is an override.
        locked = self._add_hold_locks(jobs, exempt=self.skip_exempt)

        debug = get_solver_debug()
        debug.log("=== resolve_install() : pre-solve ===")
        if locked:
            debug.log(f"locked by hold: {', '.join(locked)}")
        debug.log_pool_stats(self.pool)
        debug.log_jobs(jobs)

        # Solve
        solver = self.pool.Solver()
        # Prefer packages compatible with already installed packages
        # This helps select php8.5-opcache when php8.5-* is already installed
        solver.set_flag(solv.Solver.SOLVER_FLAG_FOCUS_INSTALLED, 1)
        # Allow removing packages that are obsoleted by installed packages
        solver.set_flag(solv.Solver.SOLVER_FLAG_ALLOW_UNINSTALL, 1)
        # Handle obsoletes (e.g., dhcpcd obsoletes dhcp-client)
        solver.set_flag(solv.Solver.SOLVER_FLAG_YUM_OBSOLETES, 1)
        # Handle weak dependencies (Recommends/Suggests)
        if not self.install_recommends:
            solver.set_flag(solv.Solver.SOLVER_FLAG_IGNORE_RECOMMENDED, 1)

        job_origins = self._classify_jobs(jobs, default_kind="user_explicit")
        problems, _skipped = self._solve(
            solver, jobs, job_origins, atomic=atomic,
            preserve_user_jobs=preserve_user_jobs,
        )

        debug.log_problems(problems)

        if problems:
            return Resolution(
                success=False,
                actions=[],
                problems=self._format_problems(problems)
            )

        # Get transaction and order it for correct install sequence
        trans = solver.transaction()
        trans.order()

        debug.log_transaction(trans)
        if trans.isempty() and jobs:
            # ``Rien à faire`` with actual jobs submitted is the
            # nasty case — libsolv thought every requested target
            # was already satisfied.  Dump each job's target so the
            # operator can see WHICH solvable the solver matched
            # (typically an @System row it should not have picked).
            debug.log(
                "Empty transaction despite non-empty job list :"
                " libsolv considered every target already satisfied.",
            )
            for job in jobs:
                for s in job.solvables():
                    repo = s.repo.name if s.repo else "?"
                    debug.log(f"job matched : {s} [{repo}]", indent=1)

        # Build set of explicitly requested package names (lowercase)
        # Extract the base name from NEVRAs and version constraints
        explicit_names = set()
        for n in package_names:
            if _is_nevra(n):
                explicit_names.add(_name_from_nevra(n).lower())
            else:
                # Extract base name from version constraints ("firefox >= 130" or "firefox[>= 130]")
                base = re.match(r'^(.+?)\s*[\[>=<]', n)
                if base:
                    explicit_names.add(base.group(1).lower())
                else:
                    explicit_names.add(n.lower())
                    # Also extract base name from NVR without .arch suffix
                    # (e.g. "kernel-desktop-latest-5.15.41-1" → "kernel-desktop-latest")
                    # Use the same heuristic as extract_pkg_name: name ends
                    # where the first digit-starting segment begins.
                    nvr_match = re.match(r'^(.+?)-\d', n)
                    if nvr_match and nvr_match.group(1).lower() != n.lower():
                        explicit_names.add(nvr_match.group(1).lower())

        # Resolve provides/aliases to real package names so that packages
        # installed via a virtual provide (e.g. "nvim" → "neovim") are
        # correctly marked as explicitly requested, not as dependencies.
        for n in list(explicit_names):
            sel = self.pool.select(n, solv.Selection.SELECTION_PROVIDES)
            if not sel.isempty():
                for s in sel.solvables():
                    if s.repo and s.repo != self.pool.installed:
                        explicit_names.add(s.name.lower())

        actions = []
        install_size = 0
        remove_size = 0

        for s in trans.steps():
            pkg_info = self._solvable_to_pkg.get(s.id, {})
            step_type = trans.steptype(s, solv.Transaction.SOLVER_TRANSACTION_SHOW_ACTIVE)

            if step_type == solv.Transaction.SOLVER_TRANSACTION_IGNORE:
                continue
            elif step_type == solv.Transaction.SOLVER_TRANSACTION_INSTALL:
                action = TransactionType.INSTALL
            elif step_type == solv.Transaction.SOLVER_TRANSACTION_ERASE:
                action = TransactionType.REMOVE
            elif step_type == solv.Transaction.SOLVER_TRANSACTION_UPGRADE:
                action = TransactionType.UPGRADE
            elif step_type == solv.Transaction.SOLVER_TRANSACTION_DOWNGRADE:
                action = TransactionType.DOWNGRADE
            elif step_type == solv.Transaction.SOLVER_TRANSACTION_REINSTALL:
                action = TransactionType.REINSTALL
            else:
                continue

            # Determine install reason
            reason = InstallReason.DEPENDENCY
            if s.name.lower() in explicit_names:
                reason = InstallReason.EXPLICIT
            elif action == TransactionType.INSTALL:
                # Check solver's decision reason
                decision_reason, rule = solver.describe_decision(s)
                if decision_reason == solv.Solver.SOLVER_REASON_RECOMMENDED:
                    reason = InstallReason.RECOMMENDED
                elif decision_reason == solv.Solver.SOLVER_REASON_WEAKDEP:
                    reason = InstallReason.RECOMMENDED
                elif decision_reason == solv.Solver.SOLVER_REASON_RESOLVE_JOB:
                    reason = InstallReason.EXPLICIT

            # An outgoing package is an *installed* solvable, and
            # ``_solvable_to_pkg`` only describes media ones : the
            # production pool fills ``@System`` with libsolv's own
            # ``add_rpmdb()``, which populates SOLVABLE_INSTALLSIZE and
            # nothing else.  Reading the map here reported every erase
            # as weighing zero — « urpm erase libreoffice » announced a
            # few kB for 323 MB.
            if action == TransactionType.REMOVE:
                size = installed_size_of(s, self._solvable_to_pkg)
                remove_size += size
            else:
                # ``size`` is the installed footprint and ``filesize`` the
                # compressed payload : two different numbers, and this
                # site used to put the second one in the first.  Every
                # summary built on ``PackageAction.size`` then announced
                # the download as the space the root filesystem would
                # have to hold — figlet's 344 kB read as 231 kB — and a
                # local RPM, whose header carries no download size at
                # all, read as zero on both counts.
                size = pkg_info.get('size', 0)
                if action in (TransactionType.INSTALL,
                              TransactionType.UPGRADE):
                    install_size += size

            # Get previous version for upgrades/downgrades
            from_evr = ""
            from_size = 0
            if action in (TransactionType.UPGRADE, TransactionType.DOWNGRADE,
                          TransactionType.REINSTALL):
                old = trans.othersolvable(s)
                if old:
                    from_evr = old.evr
                    from_size = installed_size_of(
                        old, self._solvable_to_pkg)

            actions.append(PackageAction(
                action=action,
                name=s.name,
                evr=s.evr,
                arch=s.arch,
                nevra=f"{s.name}-{s.evr}.{s.arch}",
                size=size,
                filesize=pkg_info.get('filesize', 0),
                media_name=pkg_info.get('media_name', ''),
                reason=reason,
                from_evr=from_evr,
                from_size=from_size,
                solvable_id=s.id,
            ))

        # Detect alternatives: packages that could satisfy the same dependency
        # Filter out alternatives where user already made a choice
        all_alternatives = self._find_alternatives(solver, trans, actions)
        alternatives = [alt for alt in all_alternatives if alt.capability not in choices]

        # Filter out alternatives where a provider is explicitly requested by user
        # e.g., if user requests vim-minimal, don't ask them to choose between vim providers
        requested_names = {n.split()[0].split('<')[0].split('>')[0].split('=')[0].strip()
                          for n in package_names}
        alternatives = [alt for alt in alternatives
                       if not any(p in requested_names for p in alt.providers)]

        # If there are unresolved alternatives, return them for user choice
        if alternatives:
            return Resolution(
                success=False,
                actions=actions,
                problems=[],
                install_size=install_size,
                remove_size=remove_size,
                alternatives=alternatives
            )

        return Resolution(
            success=True,
            actions=actions,
            problems=[],
            install_size=install_size,
            remove_size=remove_size,
            skipped=list(_skipped or []),
        )

    def explain_held_back(self, name: str,
                          arch: Optional[str] = None) -> List[str]:
        """Why the solver dropped a request without reporting anything.

        An ``install`` job built as a name selection, or carrying
        ``SOLVER_UPDATE``, is one the solver may answer by doing
        nothing: abandoning such a request is a legal answer, not a
        problem, so it hands back an empty plan and says nothing.  The
        caller is then holding a newer build that the medium carries and
        no reason why it stayed out.  Measured on the
        ordering-scriptlets fixtures, where ``a-1`` provides ``/bin/a``,
        ``a-2`` does not, and the installed ``requires_preun-1`` needs it
        for its own removal scriptlet.

        Asking again, this time pointing at the package and forbidding
        the solver to uninstall its way out, turns the same pool into a
        named refusal: « requires_preun-1-1.x86_64 requires /bin/a,
        which this operation would remove ».

        Three things this deliberately does **not** do.  It does not
        reuse :meth:`_solve`, whose retry loop exists precisely to drop
        the offending job, which is what hid the reason in the first
        place.  It leaves ``SOLVER_FLAG_ALLOW_UNINSTALL`` off, because
        with it on the solver settles the question by removing the
        installed package that asked, and reports nothing again.  And it
        touches no resolver state: a fresh :class:`solv.Solver` on the
        same pool, never consulted for what to carry out.

        Pure diagnosis, on a path already known to have failed, so the
        extra solve is paid once and only when something went wrong.

        Args:
            name: Package name the operator asked for.
            arch: Restrict to this architecture when given.

        Returns:
            One human, translated sentence per reason, most specific
            first.  Empty when the solver finds nothing to object to,
            which means the request was dropped for another reason.
        """
        if self.pool is None:
            self.pool = self._create_pool()

        selection = self.pool.select(name, solv.Selection.SELECTION_NAME)
        candidates = [
            s for s in selection.solvables()
            if s.repo and s.repo != self.pool.installed
            and (arch is None or s.arch == arch)
        ]
        if not candidates:
            return []
        best = candidates[0]
        for other in candidates[1:]:
            if other.evrcmp(best) > 0:
                best = other

        solver = self.pool.Solver()
        solver.set_flag(solv.Solver.SOLVER_FLAG_FOCUS_INSTALLED, 1)
        solver.set_flag(solv.Solver.SOLVER_FLAG_YUM_OBSOLETES, 1)
        if not self.install_recommends:
            solver.set_flag(solv.Solver.SOLVER_FLAG_IGNORE_RECOMMENDED, 1)

        jobs = [self.pool.Job(
            solv.Job.SOLVER_SOLVABLE | solv.Job.SOLVER_INSTALL, best.id)]
        problems = solver.solve(jobs)

        from .resolution.diagnose import (
            format_dependency_issue,
            from_libsolv_problem,
        )
        reasons = []
        for problem in problems:
            issue = from_libsolv_problem(problem, self.pool, self.db)
            sentence = format_dependency_issue(issue)
            if sentence not in reasons:
                reasons.append(sentence)
        return reasons

    def build_dependency_graph(self, resolution: Resolution,
                               requested_names: List[str]) -> Dict[str, List[str]]:
        """Build dependency graph from a resolution.

        Only shows relationships between packages that are actually in the resolution.
        This ensures we don't show fake dependencies.

        Args:
            resolution: The Resolution from resolve_install()
            requested_names: List of package names explicitly requested

        Returns:
            Dict mapping package name to list of package names it depends on
            (only packages that are in the resolution)
        """
        if self.pool is None:
            self.pool = self._create_pool()

        # Get set of resolved package names
        resolved_names = {a.name for a in resolution.actions
                        if a.action in (TransactionType.INSTALL, TransactionType.UPGRADE)}

        # Build map of capability -> resolved provider
        cap_to_provider = {}
        for name in resolved_names:
            sel = self.pool.select(name, solv.Selection.SELECTION_NAME)
            for s in sel.solvables():
                if s.repo and s.repo.name != INSTALLED:
                    # Get all provides of this package
                    for dep in s.lookup_deparray(solv.SOLVABLE_PROVIDES):
                        cap_str = str(dep).split()[0]  # Remove version constraints
                        # First provider wins (matches solver behavior)
                        if cap_str not in cap_to_provider:
                            cap_to_provider[cap_str] = name
                    break

        # Build dependency graph
        graph = {name: [] for name in resolved_names}
        requested_lower = {n.lower() for n in requested_names}

        for name in resolved_names:
            sel = self.pool.select(name, solv.Selection.SELECTION_NAME)
            for s in sel.solvables():
                if s.repo and s.repo.name != INSTALLED:
                    # Get requires
                    for dep in lookup_all_requires(s):
                        dep_str = str(dep)
                        cap = dep_str.split()[0]  # Remove version constraints

                        # Skip rpmlib and file deps
                        if cap.startswith('rpmlib(') or cap.startswith('/'):
                            continue

                        # Find which resolved package provides this
                        provider = cap_to_provider.get(cap)
                        if provider and provider != name and provider in resolved_names:
                            if provider not in graph[name]:
                                graph[name].append(provider)
                    break

        return graph

    def _find_best_upgrade(self, pkg_name: str, installed_arch: str = None):
        """Find the best available version of a package in enabled repos.

        Prefers the same architecture as the installed package, then the
        highest version.  This is the single source of truth for "which
        version should we upgrade to?" — used by both selective and full
        system upgrade paths so that behaviour is identical.

        Args:
            pkg_name: Package name to look up.
            installed_arch: Architecture of the installed version.  When set,
                same-arch candidates are preferred over cross-arch ones.

        Returns:
            The best available solvable, or None if nothing is available
            in the repos.
        """
        sel = self.pool.select(pkg_name, solv.Selection.SELECTION_NAME)
        best = None
        for s in sel.solvables():
            if s.repo == self.pool.installed:
                continue
            if best is None:
                best = s
                continue
            if installed_arch:
                s_same = (s.arch == installed_arch)
                best_same = (best.arch == installed_arch)
                if s_same and not best_same:
                    best = s
                    continue
                if not s_same and best_same:
                    continue
            # Same arch status (or no arch preference): compare version
            if s.evrcmp(best) > 0:
                best = s
        return best

    def _scan_obsoletes(
        self,
        held_packages: set[str],
        skip_names: set[str] | None = None,
        only_names: set[str] | None = None,
    ) -> tuple[list, set[str], list[tuple[str, str]]]:
        """Scan repo solvables for Obsoletes that affect installed packages.

        This handles package renames and replacements (e.g., dhcpcd obsoleting
        dhcp-client, lib64netcdf-plugins replaced by lib64netcdf-plugins-hdf5).

        Args:
            held_packages: Names of held packages (obsoletes skipped for these).
            skip_names: Installed names to ignore (already handled by upgrade jobs).
            only_names: If set, only consider obsoletes targeting these installed
                names (lowercase).  Used by selective upgrades to avoid a full scan.

        Returns:
            Tuple of (jobs, will_be_obsoleted, held_warnings):
            - jobs: SOLVER_INSTALL jobs for the replacement packages
            - will_be_obsoleted: set of installed package names being replaced
            - held_warnings: list of (old_name, new_name) for held packages
        """
        debug = get_solver_debug()
        installed_names = {pkg.name for pkg in self.pool.installed.solvables}
        will_be_obsoleted: set[str] = set()
        held_warnings: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        jobs = []

        for repo in self.pool.repos:
            if repo == self.pool.installed:
                continue
            for s in repo.solvables:
                # Skip if the obsoleting package is already installed
                if s.name in installed_names:
                    continue
                obs_ids = s.lookup_idarray(solv.SOLVABLE_OBSOLETES)
                if not obs_ids:
                    continue

                for obs_id in obs_ids:
                    # Extract the package name from the obsolete dependency.
                    # pool.dep2str gives e.g. "tex4ht <= 1:1.0.2008_02_28_2058"
                    obs_dep_name = self.pool.dep2str(obs_id).split()[0]
                    for provider in self.pool.whatprovides(obs_id):
                        if provider.repo != self.pool.installed:
                            continue
                        # Self-obsoletes are normal upgrades, not replacements
                        if s.name == provider.name:
                            continue
                        # Only match if the provider's NAME matches the obsolete
                        # target.  A package providing "tex4ht" as a virtual
                        # provide (e.g. texlive provides tex4ht) should not be
                        # treated as the actual tex4ht package being obsoleted.
                        if provider.name != obs_dep_name:
                            continue
                        # Scope filter for selective upgrades
                        if only_names is not None and provider.name.lower() not in only_names:
                            continue
                        # Skip names already handled by upgrade jobs
                        if skip_names and provider.name in skip_names:
                            continue
                        # Deduplicate
                        obs_key = (provider.name, s.name)
                        if obs_key in seen:
                            continue
                        seen.add(obs_key)

                        will_be_obsoleted.add(provider.name)

                        if provider.name in held_packages:
                            held_warnings.append((provider.name, s.name))
                            debug.log(
                                f"HELD: {provider.name} would be obsoleted "
                                f"by {s.name} (skipped)"
                            )
                        else:
                            jobs.append(self.pool.Job(
                                solv.Job.SOLVER_INSTALL | solv.Job.SOLVER_SOLVABLE,
                                s.id
                            ))
                            debug.log(
                                f"OBSOLETES: {s.name} obsoletes "
                                f"installed {provider.name}"
                            )
                        break  # Found a match, next obsolete

        debug.log(
            f"Obsoletes scan: {len(jobs)} job(s), "
            f"{len(will_be_obsoleted)} package(s) replaced, "
            f"{len(held_warnings)} held"
        )
        return jobs, will_be_obsoleted, held_warnings

    def resolve_upgrade(self, package_names: List[str] = None,
                        local_packages: set = None,
                        atomic: bool = False) -> Resolution:
        """Resolve packages to upgrade.

        Args:
            package_names: List of package names to upgrade (None = all)
            local_packages: Set of package names from local RPM files

        Returns:
            Resolution with success status and package actions
        """
        debug = get_solver_debug()
        debug.log("=== resolve_upgrade() ===")
        debug.log(f"package_names: {package_names}")
        debug.log(f"local_packages: {local_packages}")

        if local_packages is None:
            local_packages = set()

        # Preserve pool only if it has @LocalRPMs repo (for local RPM upgrade)
        has_local_rpms = self.pool is not None and any(
            r.name == LOCAL_RPMS for r in self.pool.repos
        )
        if not has_local_rpms:
            self._solvable_to_pkg = {}
            self._localrpm_nevra_to_id = {}
            self.pool = self._create_pool()
            debug.log_pool_stats(self.pool)

        jobs = []
        obs_job_ids: set = set()  # ids of jobs that came from _scan_obsoletes
        will_be_obsoleted = set()

        if package_names:
            # Upgrade specific packages
            not_found = []
            not_installed = []
            for name in package_names:
                debug.log(f"Processing package: {name}")
                debug.watch(name, "Processing for upgrade")
                # Local packages: find in @LocalRPMs repo and use SOLVER_INSTALL
                if name in local_packages:
                    local_solvable = None
                    for repo in self.pool.repos:
                        if repo.name == LOCAL_RPMS:
                            for s in repo.solvables:
                                if s.name == name:
                                    local_solvable = s
                                    break
                            break
                    if local_solvable:
                        jobs.append(self.pool.Job(solv.Job.SOLVER_INSTALL | solv.Job.SOLVER_SOLVABLE, local_solvable.id))
                    else:
                        not_found.append(name)
                    continue

                # Extract package name (from NEVRA or plain name)
                if _is_nevra(name):
                    pkg_name = _name_from_nevra(name)
                    debug.log(f"NEVRA detected: {name} → name={pkg_name}")
                else:
                    pkg_name = name

                # 1. Check that the package is installed
                inst_flags = (solv.Selection.SELECTION_NAME |
                             solv.Selection.SELECTION_DOTARCH |
                             solv.Selection.SELECTION_INSTALLED_ONLY)
                inst_sel = self.pool.select(pkg_name, inst_flags)
                debug.log_selection(pkg_name, inst_sel, "installed")

                if inst_sel.isempty() and not _is_nevra(name):
                    # Try glob for plain names only
                    inst_sel = self.pool.select(name, solv.Selection.SELECTION_GLOB |
                                                solv.Selection.SELECTION_INSTALLED_ONLY)
                    debug.log_selection(name, inst_sel, "installed, glob")

                if inst_sel.isempty():
                    debug.log(f"NOT INSTALLED: {pkg_name}")
                    not_installed.append(pkg_name)
                    continue

                # Get the installed solvable for arch comparison
                installed_pkg = next(iter(inst_sel.solvables()))
                debug.watch(pkg_name, f"Found installed: {installed_pkg}")

                # 2. Find the best available version — same logic as full
                # system upgrade.  Uses SOLVER_INSTALL (mandatory) instead of
                # SOLVER_UPDATE (passive) so the solver resolves the full
                # dependency chain including cross-package transitions.
                best = self._find_best_upgrade(pkg_name, installed_pkg.arch)

                if best is None:
                    debug.log(f"NOT FOUND in any repo: {pkg_name}")
                    not_found.append(name)
                elif best.evrcmp(installed_pkg) > 0:
                    jobs.append(self.pool.Job(
                        solv.Job.SOLVER_INSTALL | solv.Job.SOLVER_SOLVABLE,
                        best.id
                    ))
                    debug.log(
                        f"UPGRADE: {pkg_name} {installed_pkg.evr} → "
                        f"{best.evr} (SOLVER_INSTALL)"
                    )
                else:
                    debug.log(f"UP TO DATE: {pkg_name} {installed_pkg.evr}")

            if not_installed:
                debug.log(f"FAILED: packages not installed: {not_installed}")
                return Resolution(
                    success=False,
                    actions=[],
                    problems=[f"Package not installed: {n}" for n in not_installed]
                )

            if not_found:
                debug.log(f"FAILED: packages not found: {not_found}")
                return Resolution(
                    success=False,
                    actions=[],
                    problems=[f"Package not found: {n}" for n in not_found]
                )

            # Scan for obsoletes targeting the requested packages.
            # A package may have no newer version under its own name but be
            # replaced by a different package via Obsoletes (e.g.,
            # lib64netcdf-plugins → lib64netcdf-plugins-hdf5).
            requested_names = set()
            for n in package_names:
                if n in local_packages:
                    continue
                if _is_nevra(n):
                    requested_names.add(_name_from_nevra(n).lower())
                else:
                    requested_names.add(n.lower())

            if requested_names:
                held_packages = self.db.get_held_packages_set()
                obs_jobs, will_be_obsoleted, held_obs = self._scan_obsoletes(
                    held_packages, only_names=requested_names,
                )
                jobs += obs_jobs
                obs_job_ids.update(id(j) for j in obs_jobs)
                self._held_obsolete_warnings = held_obs

        else:
            # Find installed packages that have updates available
            # and create SOLVER_INSTALL jobs for the newer versions
            debug.log("Full system upgrade: scanning for available updates...")
            held_packages = self.db.get_held_packages_set()
            held_upgrade_warnings = []
            updates_found = 0

            # Pre-compute obsoletes: which installed packages will be replaced,
            # and the SOLVER_INSTALL jobs for their replacements.
            # We must know will_be_obsoleted BEFORE the upgrade loop to avoid
            # queuing conflicting INSTALL requests for packages that share files.
            obs_jobs, will_be_obsoleted, held_obs = self._scan_obsoletes(
                held_packages,
            )
            if will_be_obsoleted:
                debug.log(
                    f"Packages replaced via Obsoletes (upgrade job skipped): "
                    f"{sorted(will_be_obsoleted)}"
                )

            for installed_pkg in self.pool.installed.solvables:
                is_watched = debug.is_watched(installed_pkg.name)
                is_held = installed_pkg.name in held_packages

                # Skip packages that will be replaced by an Obsoletes transition.
                # _scan_obsoletes() already created the SOLVER_INSTALL job for
                # the replacement; adding an upgrade job here too would give the
                # solver two conflicting INSTALL requests for packages that
                # share files, causing a file-conflict error.
                if installed_pkg.name in will_be_obsoleted:
                    debug.log(
                        f"SKIP UPGRADE: {installed_pkg.name} will be replaced via Obsoletes",
                        indent=1,
                    )
                    continue

                best_available = self._find_best_upgrade(
                    installed_pkg.name, installed_pkg.arch,
                )

                if best_available and best_available.evrcmp(installed_pkg) > 0:
                    if is_held:
                        # Only warn if there's actually an upgrade to skip
                        held_upgrade_warnings.append(installed_pkg.name)
                        debug.log(f"HELD: {installed_pkg.name} upgrade skipped ({installed_pkg.evr} -> {best_available.evr})")
                    else:
                        jobs.append(self.pool.Job(
                            solv.Job.SOLVER_INSTALL | solv.Job.SOLVER_SOLVABLE,
                            best_available.id
                        ))
                        updates_found += 1

            debug.log(f"Found {updates_found} packages with updates available")
            if held_upgrade_warnings:
                debug.log(f"Skipped {len(held_upgrade_warnings)} held packages from upgrade")

            # Add the obsoletes jobs computed earlier (before the upgrade loop)
            jobs += obs_jobs
            obs_job_ids.update(id(j) for j in obs_jobs)
            self._held_obsolete_warnings = held_obs
            self._held_upgrade_warnings = held_upgrade_warnings

            if updates_found == 0 and len(obs_jobs) == 0:
                debug.log("No updates or obsoletes found, returning empty resolution")
                return Resolution(
                    success=True,
                    actions=[],
                    problems=[],
                )

        # Freeze whatever the user put on hold.  Leaving the upgrade job
        # out (above) stops us from *asking*; the lock stops libsolv from
        # doing it anyway to satisfy somebody else's dependency.  A name
        # the user put on this command line is an override and keeps no
        # lock, which is what the confirmation prompt is for.
        exempt = {(_name_from_nevra(n) if _is_nevra(n) else n)
                  for n in (package_names or [])}
        locked = self._add_hold_locks(jobs, exempt=exempt)
        if locked:
            debug.log(f"locked by hold: {', '.join(locked)}")

        # Solve
        debug.log_jobs(jobs)
        debug.log("Running solver...")
        solver = self.pool.Solver()
        # Allow vendor changes and arch changes for upgrades
        solver.set_flag(solv.Solver.SOLVER_FLAG_ALLOW_VENDORCHANGE, 1)
        # Prefer packages compatible with already installed packages
        solver.set_flag(solv.Solver.SOLVER_FLAG_FOCUS_INSTALLED, 1)
        # Allow removing packages with broken dependencies
        solver.set_flag(solv.Solver.SOLVER_FLAG_ALLOW_UNINSTALL, 1)
        # Handle obsoletes during updates (package name changes like lib64gdal37 → lib64gdal38)
        solver.set_flag(solv.Solver.SOLVER_FLAG_YUM_OBSOLETES, 1)
        # Handle weak dependencies (Recommends/Suggests)
        if not self.install_recommends:
            solver.set_flag(solv.Solver.SOLVER_FLAG_IGNORE_RECOMMENDED, 1)

        obsolete_jobs = [j for j in jobs if id(j) in obs_job_ids]
        head_solvables: list = []
        job_origins = self._classify_jobs(
            jobs, default_kind="implicit_upgrade",
            obsolete_jobs=obsolete_jobs,
            head_solvables=head_solvables,
        )

        # Snapshot the solvables we asked the solver to install, *before*
        # the partial-skip loop mutates ``jobs``.  Used post-solve by
        # :meth:`_diagnose_silent_holdback` to detect upgrades that
        # libsolv silently turned into no-ops (no problem reported, but
        # the new version did not land in the transaction).  We reuse
        # the head-solvable list filled by ``_classify_jobs`` to avoid
        # walking ``job.solvables()`` a second time — that call
        # materialises every pool solvable matching the job and is the
        # dominant cost on a system upgrade with many name-selector
        # jobs.
        requested_solvables: Dict[str, object] = {}
        for o, head in zip(job_origins, head_solvables):
            if head is None:
                continue
            if o.kind not in ("implicit_upgrade", "user_explicit"):
                continue
            key = (head.name or "").lower()
            if key and key not in requested_solvables:
                requested_solvables[key] = head

        problems, _skipped = self._solve(
            solver, jobs, job_origins, atomic=atomic, debug=debug
        )

        if problems:
            debug.log_problems(problems)
            return Resolution(
                success=False,
                actions=[],
                problems=self._format_problems(problems)
            )

        # Get transaction
        trans = solver.transaction()
        debug.log_transaction(trans)
        if trans.isempty():
            debug.log("Transaction is empty, nothing to do")
            return Resolution(
                success=True,
                actions=[],
                problems=[],
            )

        trans.order()

        # Build set of explicitly requested package names for reason tracking
        if package_names:
            upgrade_explicit = set()
            for n in package_names:
                if _is_nevra(n):
                    upgrade_explicit.add(_name_from_nevra(n).lower())
                else:
                    upgrade_explicit.add(n.lower())
        else:
            upgrade_explicit = set()

        actions = []
        install_size = 0
        remove_size = 0

        for s in trans.steps():
            pkg_info = self._solvable_to_pkg.get(s.id, {})
            # Use SHOW_ACTIVE to get the "active" side of the transaction
            # (new packages for upgrades, not the old ones being removed)
            step_type = trans.steptype(s, solv.Transaction.SOLVER_TRANSACTION_SHOW_ACTIVE)

            if step_type == solv.Transaction.SOLVER_TRANSACTION_IGNORE:
                continue
            elif step_type == solv.Transaction.SOLVER_TRANSACTION_INSTALL:
                action = TransactionType.INSTALL
            elif step_type == solv.Transaction.SOLVER_TRANSACTION_ERASE:
                action = TransactionType.REMOVE
            elif step_type == solv.Transaction.SOLVER_TRANSACTION_UPGRADE:
                action = TransactionType.UPGRADE
            elif step_type == solv.Transaction.SOLVER_TRANSACTION_DOWNGRADE:
                action = TransactionType.DOWNGRADE
            elif step_type == solv.Transaction.SOLVER_TRANSACTION_REINSTALL:
                action = TransactionType.REINSTALL
            else:
                continue

            # Determine install reason: explicit if user requested it, dependency otherwise
            reason = (InstallReason.EXPLICIT
                      if s.name.lower() in upgrade_explicit
                      else InstallReason.DEPENDENCY)

            # An outgoing package is an *installed* solvable, and
            # ``_solvable_to_pkg`` only describes media ones : the
            # production pool fills ``@System`` with libsolv's own
            # ``add_rpmdb()``, which populates SOLVABLE_INSTALLSIZE and
            # nothing else.  Reading the map here reported every erase
            # as weighing zero — « urpm erase libreoffice » announced a
            # few kB for 323 MB.
            if action == TransactionType.REMOVE:
                size = installed_size_of(s, self._solvable_to_pkg)
                remove_size += size
            else:
                size = pkg_info.get('size', 0)
                if action in (TransactionType.INSTALL,
                              TransactionType.UPGRADE):
                    install_size += size

            # Get previous version for upgrades/downgrades
            from_evr = ""
            from_size = 0
            if action in (TransactionType.UPGRADE, TransactionType.DOWNGRADE,
                          TransactionType.REINSTALL):
                old = trans.othersolvable(s)
                if old:
                    from_evr = old.evr
                    from_size = installed_size_of(
                        old, self._solvable_to_pkg)

            actions.append(PackageAction(
                action=action,
                name=s.name,
                evr=s.evr,
                arch=s.arch,
                nevra=f"{s.name}-{s.evr}.{s.arch}",
                size=size,
                filesize=pkg_info.get('filesize', 0),
                media_name=pkg_info.get('media_name', ''),
                reason=reason,
                from_evr=from_evr,
                from_size=from_size,
                solvable_id=s.id,
            ))

        skipped = list(_skipped or [])
        skipped.extend(self._diagnose_silent_holdback(
            requested_solvables, actions, skipped,
        ))

        return Resolution(
            success=True,
            actions=actions,
            problems=[],
            install_size=install_size,
            remove_size=remove_size,
            obsoleted_names=will_be_obsoleted,
            skipped=skipped,
        )

    def _rescue_file_provides_dropouts(
        self, trans, jobs, *, atomic, debug,
    ):
        """Second-chance solve when silent-drop victims are detected.

        Chest-pack for a Mageia synthesis limitation — see
        :mod:`urpm.core.resolution.file_provides_rescue` for the full
        rationale.  Returns a fresh, re-solved transaction when a
        rescue was performed, otherwise ``None`` (caller keeps the
        original transaction).
        """
        from .resolution.file_provides_rescue import (
            find_silent_drops,
            collect_unmet_file_requires,
            gather_paths_from_media,
            inject_provides,
        )
        from .config import get_base_dir, get_media_local_path

        drops = find_silent_drops(self.pool, trans)
        if not drops:
            return None
        debug.log(
            f"file-provides rescue : {len(drops)} silent drop(s) detected"
        )

        targets = [target for (_installed, target) in drops]
        paths_of_interest = collect_unmet_file_requires(self.pool, targets)
        if not paths_of_interest:
            debug.log(
                "file-provides rescue : drops present but no unmet file "
                "Requires — cause is elsewhere, no rescue attempted"
            )
            return None
        debug.log(
            f"file-provides rescue : searching {len(paths_of_interest)} "
            f"path(s) in target-media files.xml.lzma"
        )

        # Walk every 'available' repo currently in the pool ; each
        # carries its media dict in appdata (set at pool creation
        # time in resolution/pool.py).
        base_dir = get_base_dir(urpm_root=self.urpm_root)
        media_paths = []
        for repo in self.pool.repos:
            info = getattr(repo, "appdata", None)
            if not info or info.get("type") != "available":
                continue
            media = info.get("media")
            if not media:
                continue
            media_paths.append(get_media_local_path(media, base_dir))

        nevra_to_paths = gather_paths_from_media(
            media_paths, paths_of_interest,
        )
        injected = inject_provides(self.pool, nevra_to_paths)
        debug.log(
            f"file-provides rescue : injected {injected} provides "
            f"across {len(nevra_to_paths)} solvable(s)"
        )
        if injected == 0:
            return None

        # Re-index whatprovides before the second solve so the newly
        # added file-provides are visible.
        self.pool.createwhatprovides()

        # Fresh Solver — a libsolv Solver caches its transaction, and
        # mutating the pool underneath it would leave stale state.
        solver2 = self.pool.Solver()
        solver2.set_flag(solv.Solver.SOLVER_FLAG_DUP_ALLOW_NAMECHANGE, 1)
        solver2.set_flag(solv.Solver.SOLVER_FLAG_ALLOW_UNINSTALL, 1)
        if not self.install_recommends:
            solver2.set_flag(solv.Solver.SOLVER_FLAG_IGNORE_RECOMMENDED, 1)

        job_origins = self._classify_jobs(
            jobs, default_kind="implicit_upgrade",
        )
        problems, _skipped = self._solve(
            solver2, jobs, job_origins, atomic=atomic, debug=debug,
        )
        if problems:
            debug.log(
                "file-provides rescue : re-solve produced problems, "
                "falling back to original transaction"
            )
            return None
        trans2 = solver2.transaction()
        if trans2.isempty():
            debug.log(
                "file-provides rescue : re-solve produced empty tx, "
                "falling back to original transaction"
            )
            return None
        return trans2

    def resolve_distupgrade(self, target_version: str,
                            *, atomic: bool = False) -> Resolution:
        """Resolve a full-system distupgrade (SPEC_DISTUPGRADE §4.2).

        Args:
            target_version: The ``mageia_version`` string of the media
                pool the solver should draw upgrades from — typically
                ``'10'``, ``'11'``, or ``'cauldron'``.  Threaded into
                :meth:`_create_pool` via
                ``_accepted_versions_override`` so target-release
                media get loaded even while the system is still on
                the source release (``get_system_version`` returns
                the older value).
            atomic: If True, atomic-solve semantics per libsolv.

        Uses ``SOLVER_DISTUPGRADE | SOLVER_SOLVABLE_ALL`` for the whole
        installed set with ``SOLVER_FLAG_DUP_ALLOW_NAMECHANGE`` so
        obsoletes-driven replacements land.  ``DUP_ALLOW_ARCHCHANGE``
        and ``DUP_ALLOW_VENDORCHANGE`` are deliberately left OFF — a
        Mageia N → N+1 migration should not silently change arch or
        vendor.

        Returns a standard :class:`Resolution` (identical shape as
        :meth:`resolve_upgrade`) so downstream primitives —
        :meth:`PackageOperations.build_download_items`,
        :meth:`download_packages`, :meth:`begin_transaction`,
        :meth:`execute_install` — accept the actions unchanged.
        """
        debug = get_solver_debug()
        debug.log("=== resolve_distupgrade() ===")

        # Rebuild the pool from current media state.  The override on
        # accepted_versions makes ``_create_pool`` load target-release
        # synthesis even while the machine is still on the source
        # release (``get_system_version`` returns the older value).
        # Distupgrade does not accept @LocalRPMs — the target side
        # must come from an audited catalogue, not a local file the
        # user dropped in.
        self._solvable_to_pkg = {}
        self._localrpm_nevra_to_id = {}
        self._accepted_versions_override = frozenset({target_version})
        try:
            self.pool = self._create_pool()
        finally:
            self._accepted_versions_override = None
        debug.log_pool_stats(self.pool)

        jobs = [self.pool.Job(
            solv.Job.SOLVER_DISTUPGRADE | solv.Job.SOLVER_SOLVABLE_ALL, 0
        )]

        # Pre-solve pass: pin a target candidate whenever a rename would
        # otherwise be ambiguous (kernel-desktop mga9→mga10 case).  See
        # :meth:`_disambiguate_dup_rename` for the full rationale.
        # Extra jobs are additive : they narrow libsolv's search rather
        # than override SOLVER_DISTUPGRADE for the rest of the pool.
        jobs.extend(self._disambiguate_dup_rename())

        solver = self.pool.Solver()
        solver.set_flag(solv.Solver.SOLVER_FLAG_DUP_ALLOW_NAMECHANGE, 1)
        solver.set_flag(solv.Solver.SOLVER_FLAG_ALLOW_UNINSTALL, 1)
        if not self.install_recommends:
            solver.set_flag(solv.Solver.SOLVER_FLAG_IGNORE_RECOMMENDED, 1)

        job_origins = self._classify_jobs(
            jobs, default_kind="implicit_upgrade",
        )
        problems, _skipped = self._solve(
            solver, jobs, job_origins, atomic=atomic, debug=debug,
        )
        if problems:
            debug.log_problems(problems)
            return Resolution(
                success=False,
                actions=[],
                problems=self._format_problems(problems),
            )

        trans = solver.transaction()
        debug.log_transaction(trans)
        if trans.isempty():
            # SPEC_DISTUPGRADE §4.2 : an empty distupgrade transaction
            # is never a legitimate outcome — the CLI treats it as a
            # hard fail and rolls back Stage 1.  Attach the silent-hold
            # diagnosis so the caller can surface *why* every candidate
            # was held (kernel-desktop hold, Conflicts chain, etc.).
            held = self._diagnose_distupgrade_holdback()
            return Resolution(
                success=True, actions=[], problems=[], skipped=held,
            )

        # Chest-pack : Mageia's synthesis.hdlist.cz omits file-provides
        # such as /usr/bin/date, so a mga10 package that Requires such
        # a path is silently ejected by libsolv the moment the DUP
        # drops the mga9 rpmdb providers.  See
        # urpm/core/resolution/file_provides_rescue.py header for the
        # full rationale.  This runs a targeted second solve only when
        # the first one already produced silent-drop victims — nominal
        # distupgrades pay zero cost.
        rescued = self._rescue_file_provides_dropouts(
            trans, jobs, atomic=atomic, debug=debug,
        )
        if rescued is not None:
            trans = rescued
        trans.order()

        actions: List[PackageAction] = []
        install_size = 0
        remove_size = 0
        for s in trans.steps():
            pkg_info = self._solvable_to_pkg.get(s.id, {})
            step_type = trans.steptype(
                s, solv.Transaction.SOLVER_TRANSACTION_SHOW_ACTIVE,
            )
            if step_type == solv.Transaction.SOLVER_TRANSACTION_IGNORE:
                continue
            elif step_type == solv.Transaction.SOLVER_TRANSACTION_INSTALL:
                action = TransactionType.INSTALL
            elif step_type == solv.Transaction.SOLVER_TRANSACTION_ERASE:
                action = TransactionType.REMOVE
            elif step_type == solv.Transaction.SOLVER_TRANSACTION_UPGRADE:
                action = TransactionType.UPGRADE
            elif step_type == solv.Transaction.SOLVER_TRANSACTION_DOWNGRADE:
                action = TransactionType.DOWNGRADE
            elif step_type == solv.Transaction.SOLVER_TRANSACTION_REINSTALL:
                action = TransactionType.REINSTALL
            else:
                continue

            # An outgoing package is an *installed* solvable, and
            # ``_solvable_to_pkg`` only describes media ones : the
            # production pool fills ``@System`` with libsolv's own
            # ``add_rpmdb()``, which populates SOLVABLE_INSTALLSIZE and
            # nothing else.  Reading the map here reported every erase
            # as weighing zero — « urpm erase libreoffice » announced a
            # few kB for 323 MB.
            if action == TransactionType.REMOVE:
                size = installed_size_of(s, self._solvable_to_pkg)
                remove_size += size
            else:
                size = pkg_info.get('size', 0)
                if action in (TransactionType.INSTALL,
                              TransactionType.UPGRADE):
                    install_size += size

            from_evr = ""
            from_size = 0
            if action in (
                TransactionType.UPGRADE,
                TransactionType.DOWNGRADE,
                TransactionType.REINSTALL,
            ):
                old = trans.othersolvable(s)
                if old:
                    from_evr = old.evr
                    from_size = installed_size_of(
                        old, self._solvable_to_pkg)

            actions.append(PackageAction(
                action=action,
                name=s.name,
                evr=s.evr,
                arch=s.arch,
                nevra=f"{s.name}-{s.evr}.{s.arch}",
                size=size,
                filesize=pkg_info.get('filesize', 0),
                media_name=pkg_info.get('media_name', ''),
                reason=InstallReason.DEPENDENCY,
                from_evr=from_evr,
                from_size=from_size,
                solvable_id=s.id,
            ))

        return Resolution(
            success=True,
            actions=actions,
            problems=[],
            install_size=install_size,
            remove_size=remove_size,
        )

    def resolve_remove(self, package_names: List[str], clean_deps: bool = True) -> Resolution:
        """Resolve packages to remove.

        Args:
            package_names: List of package names/NEVRAs to remove
            clean_deps: Also remove orphaned dependencies (iteratively)

        Returns:
            Resolution with success status and package actions
        """
        self._solvable_to_pkg = {}
        self._localrpm_nevra_to_id = {}
        self.pool = self._create_system_pool()

        jobs = []
        not_found = []

        for name in package_names:
            # Try multiple selection methods to handle name, NEVRA, etc.
            flags = (solv.Selection.SELECTION_NAME |
                    solv.Selection.SELECTION_CANON |
                    solv.Selection.SELECTION_DOTARCH |
                    solv.Selection.SELECTION_INSTALLED_ONLY)
            sel = self.pool.select(name, flags)

            if sel.isempty():
                # Try glob match
                sel = self.pool.select(name, solv.Selection.SELECTION_GLOB |
                                       solv.Selection.SELECTION_INSTALLED_ONLY)

            if sel.isempty():
                # Try provides match (e.g., "nvim" -> neovim)
                sel = self.pool.select(name, solv.Selection.SELECTION_PROVIDES |
                                       solv.Selection.SELECTION_INSTALLED_ONLY)

            if sel.isempty():
                not_found.append(name)
            else:
                # Just erase the requested package(s)
                # Orphan detection is handled separately by find_erase_orphans()
                jobs += sel.jobs(solv.Job.SOLVER_ERASE)

        if not_found:
            # If ALL packages are not installed, return success with "nothing to do"
            # (handles PackageKit calling remove twice, second time package is gone)
            if len(not_found) == len(package_names):
                return Resolution(
                    success=True,
                    actions=[],
                    problems=[]
                )
            # If only some packages not found, that's an error
            return Resolution(
                success=False,
                actions=[],
                problems=[f"Package not installed: {n}" for n in not_found]
            )

        solver = self.pool.Solver()

        # Allow removing packages that depend on what we're removing (reverse deps)
        solver.set_flag(solv.Solver.SOLVER_FLAG_ALLOW_UNINSTALL, 1)

        problems = solver.solve(jobs)

        if problems:
            return Resolution(
                success=False,
                actions=[],
                problems=self._format_problems(problems)
            )

        trans = solver.transaction()
        actions = []
        remove_size = 0

        for cl in trans.classify():
            # Only process ERASE actions (type 0x10), skip any INSTALL (0x20)
            if cl.type != solv.Transaction.SOLVER_TRANSACTION_ERASE:
                continue
            for s in cl.solvables():
                pkg_info = self._solvable_to_pkg.get(s.id, {})
                # Installed solvable : see :func:`installed_size_of`.
                size = installed_size_of(s, self._solvable_to_pkg)
                remove_size += size

                actions.append(PackageAction(
                    action=TransactionType.REMOVE,
                    name=s.name,
                    evr=s.evr,
                    arch=s.arch,
                    nevra=f"{s.name}-{s.evr}.{s.arch}",
                    size=size,
                    filesize=pkg_info.get('filesize', 0),
                    solvable_id=s.id,
                ))

        # Find orphaned dependencies if requested
        if clean_deps and actions:
            initial_removes = {a.name for a in actions}
            orphan_actions = self._find_orphans_iterative(initial_removes)
            if orphan_actions:
                actions.extend(orphan_actions)
                remove_size += sum(a.size or 0 for a in orphan_actions)

        return Resolution(
            success=True,
            actions=actions,
            problems=[],
            remove_size=remove_size
        )


def installed_size_of(solvable, solvable_to_pkg: dict) -> int:
    """Installed size in bytes of an already-installed *solvable*.

    ``@System`` is filled by libsolv's own reader (see
    :meth:`urpm.core.resolution.pool.PoolMixin._load_installed`), which
    populates ``SOLVABLE_INSTALLSIZE`` and leaves ``_solvable_to_pkg``
    empty.  Measured against ``rpm -q --qf %{SIZE}``: identical, in
    bytes.  The map is still read first, and still has to be: it is
    where the *media* side of a plan keeps its sizes, and a caller
    passes whichever solvable it holds.

    Reading only one of the two yields a silent zero on the other half
    of the plan — which is how an upgrade's replaced version came to
    weigh nothing and a cross-release plan looked like pure growth.
    A chroot used to be the half that had the map and not the number;
    it now behaves like every other install.
    """
    size = solvable_to_pkg.get(solvable.id, {}).get('size', 0)
    if size:
        return size
    return solvable.lookup_num(solv.SOLVABLE_INSTALLSIZE) or 0


def format_size(size_bytes: int) -> str:
    """Format size in human readable form."""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    elif size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / 1024 / 1024:.1f} MB"
    else:
        return f"{size_bytes / 1024 / 1024 / 1024:.1f} GB"
