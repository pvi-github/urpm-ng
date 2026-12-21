"""
Transaction Queue for RPM operations.

Provides a queue system for executing RPM operations (install, erase)
sequentially in a forked child process, with two execution modes:

**Sync mode** (default for ``urpm install``):
    Parent waits for full ts.run() completion via pipe.  Progress is
    displayed in real-time.  README shown in pager after completion.

**Async mode** (default for ``urpm upgrade``, ``urpm remove``):
    Parent returns immediately after fork.  Child writes progress to
    ``/run/urpm/transaction.json``.  User queries with ``urpm progress``.
    README stored in DB, read later with ``urpm readme``.

Architecture (sync)::

    urpm (parent)                    child process
        |-- fork() -------------------->|
        | reads progress via pipe        | acquire lock
        |   progress / op_done           | for op in queue:
        |   queue_done                   |   ts.run() with callbacks
        |<-------------------------------|   send progress/results
        | waitpid()                      | store README in DB
                                         | exit(0)

Architecture (async)::

    urpm (parent)                    child process
        |-- fork() -------------------->|
        | close pipe, return             | acquire lock
        | (prompt returns)               | redirect stdout/stderr
                                         | for op in queue:
                                         |   ts.run()
                                         |   write transaction.json
                                         | notify-send
                                         | exit(0)
"""

import json
import logging
import os
import threading
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple, Union

#: Children the parent deliberately did not wait for.
#:
#: Smart sync releases the parent at the script-phase boundary and the
#: child keeps running the triggers : waiting for it there would give
#: back the two minutes the release was meant to save.  Nobody reaps it
#: afterwards, which costs nothing in the CLI, where the parent exits
#: and init adopts the orphan, and leaks one process-table entry per
#: transaction in a daemon that lives for days.
#:
#: Module level on purpose : a ``TransactionQueue`` is built afresh for
#: every operation, so a per-instance registry would die with the child
#: still unreaped.
_UNREAPED_CHILDREN = set()
_UNREAPED_LOCK = threading.Lock()


def reap_finished_children() -> int:
    """Collect the children nobody waited for, without blocking.

    Called before every fork, so one transaction clears the previous
    one's child, and from the idle loop of the long-running processes,
    so a machine that installs nothing for a while does not keep a
    zombie on display.

    Only our own recorded pids are waited for, never ``-1`` : the same
    process runs rpm and podman through ``subprocess``, and stealing
    their exit status would break their own ``wait``.

    Returns:
        How many were collected, for the tests and the logs.
    """
    with _UNREAPED_LOCK:
        pending = list(_UNREAPED_CHILDREN)
    collected = 0
    for pid in pending:
        try:
            done, _status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            # Already reaped, or never ours : either way, drop it.
            done = pid
        except OSError:
            continue
        if done:
            with _UNREAPED_LOCK:
                _UNREAPED_CHILDREN.discard(pid)
            collected += 1
    return collected


from .background_install import (
    InstallLock,
    check_background_error,
    clear_background_error,
    _log_background,
    _set_background_error,
)

DEBUG_EXECINSTALL = False
DEBUG_TSRUN = False
DEBUG_USERNS = False

# Per-process debug file handle (opened once, shared across callbacks)
_debug_file = None


def set_tsrun_debug(enabled: bool = False):
    """Enable/disable ts.run() callback debug logging.

    Activated via ``--debug tsrun`` or ``--debug all``.
    Logs every RPM callback (except INST_PROGRESS flood) with full
    state to ``/tmp/debug-urpm-<pid>.txt``.
    """
    global DEBUG_TSRUN, DEBUG_EXECINSTALL
    DEBUG_TSRUN = enabled
    if enabled:
        DEBUG_EXECINSTALL = True


def _debug_write(message: str):
    """Write a timestamped line to the per-process debug file.

    The file is created lazily on first call at
    ``/tmp/debug-urpm-<pid>.txt``.  Writes are flushed immediately
    so the file is readable even if the process crashes.
    """
    global _debug_file
    if _debug_file is None:
        _debug_file = open(f"/tmp/debug-urpm-{os.getpid()}.txt", 'a')
    import time
    _debug_file.write(f"{time.strftime('%H:%M:%S')} {message}\n")
    _debug_file.flush()

logger = logging.getLogger(__name__)

# Async progress file path
TRANSACTION_PROGRESS_DIR = Path("/run/urpm")
TRANSACTION_PROGRESS_FILE = TRANSACTION_PROGRESS_DIR / "transaction.json"


def _clean_script_key(key) -> str:
    """Extract a clean package name from an RPM callback key.

    RPM passes the package name for repo packages (e.g. ``shared-mime-info``)
    but the full file path for local RPMs (e.g.
    ``/tmp/urpm-ng-core-0.6.19-1.mga10.x86_64.rpm``).  Strip the directory
    and ``.rpm`` suffix to get a usable display name.
    """
    name = key if isinstance(key, str) else str(key or '')
    if '/' in name:
        name = name.rsplit('/', 1)[-1]
    if name.endswith('.rpm'):
        name = name[:-4]
    return name


def _init_async_progress(meta: dict = None) -> dict:
    """Create the initial async progress file.

    Returns a mutable state dict used by _update_async_progress().
    """
    import time as _time
    meta = meta or {}
    state = {
        'transaction_id': meta.get('transaction_id'),
        'type': meta.get('type', 'unknown'),
        'total': meta.get('total', 0),
        'current': 0,
        'current_package': '',
        'phase': 'verify',
        'script': '',
        'bytes_done': 0,
        'bytes_total': 0,
        'started_at': int(_time.time()),
        'pid': os.getpid(),
        'has_readmes': meta.get('has_readmes', False),
        'error': None,
    }
    _write_progress_file(state)
    return state


def _update_async_progress(state: dict, **kwargs):
    """Update the async progress file atomically."""
    state.update(kwargs)
    _write_progress_file(state)


def _write_progress_file(state: dict):
    """Write progress state to /run/urpm/transaction.json atomically."""
    try:
        TRANSACTION_PROGRESS_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = TRANSACTION_PROGRESS_FILE.with_suffix('.tmp')
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.write(fd, json.dumps(state).encode())
        os.close(fd)
        tmp.rename(TRANSACTION_PROGRESS_FILE)
    except OSError:
        pass  # Non-critical — progress display is best-effort


def _cleanup_async_progress():
    """Remove the async progress file after transaction completes."""
    try:
        TRANSACTION_PROGRESS_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def _send_desktop_notification(total: int, meta: dict = None):
    """Send a desktop notification via D-Bus (best-effort, no dependency).

    Uses the freedesktop.org Notifications spec via subprocess to avoid
    any hard dependency on dbus-python or gi.
    """
    import shutil
    if not shutil.which('notify-send'):
        return
    try:
        import subprocess
        op_type = (meta or {}).get('type', 'transaction')
        summary = f"urpm: {op_type} terminé"
        body = f"{total} paquet(s) traité(s)."
        subprocess.Popen(
            ['notify-send', '-a', 'urpm', '-i', 'system-software-install',
             summary, body],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


# Empirical mapping of the ``amount`` value carried by
# ``RPMCALLBACK_SCRIPT_START/STOP/ERROR`` callbacks to a readable
# scriptlet type.  Values verified in mga10-64 podman container
# against rpm-4.20.1 (SPEC_DISTUPGRADE §3.C spike).  Enum is
# ABI-stable in ``rpmtag.h`` (append-only), so the mapping holds
# across rpm minor bumps.
SCRIPT_TYPE_LABELS = {
    1023: "pre",           # RPMTAG_PREIN
    1024: "post",          # RPMTAG_POSTIN
    1025: "preun",         # RPMTAG_PREUN
    1026: "postun",        # RPMTAG_POSTUN
    1151: "pretrans",      # RPMTAG_PRETRANS
    1152: "posttrans",     # RPMTAG_POSTTRANS
    5103: "preuntrans",    # RPMTAG_PREUNTRANS
    5104: "postuntrans",   # RPMTAG_POSTUNTRANS
    1065: "trigger",       # RPMTAG_TRIGGERSCRIPTS
}


def script_type_label(script_type: int) -> str:
    """Map the raw RPMTAG_* int to a readable scriptlet name.

    Returns ``''`` for 0 (no scriptlet) or an unknown tag — callers
    should treat that as « unknown » and log the raw int for
    forensics.
    """
    return SCRIPT_TYPE_LABELS.get(script_type, "")


def _apply_transaction_niceness() -> None:
    """Lower the running transaction's CPU + I/O priority.

    Called by the child process right after fork so the RPM commit +
    scriptlets don't monopolize the machine while an user is typing
    in their desktop.  Scriptlets inherit the cgroup of the process
    that spawns them, so placing this child covers the whole commit.

    Delegates to :func:`urpm.core.txresources.lower_priority`, which
    prefers a cgroup v2 weight and falls back to exactly what this
    function used to do on its own, ``ionice -c3`` plus ``nice(5)``.
    The fallback is kept because it is all a machine without cgroup
    v2 can get; it is also why the original net did not prevent a
    desktop from freezing during a 2509-package transaction — an I/O
    priority does not govern writeback, and that is where the volume
    is.  See the module docstring there.
    """
    from .txresources import lower_priority

    lower_priority()


def _list_rpmnew_files(root: str = "/") -> set:
    """List all .rpmnew files in /etc under the given root.

    Used to detect which .rpmnew files were created during a transaction
    by comparing before/after sets.
    """
    etc_path = Path(root) / "etc"
    if not etc_path.exists():
        return set()
    return {str(p) for p in etc_path.glob("**/*.rpmnew")}


def _install_prob_filter(op) -> int:
    """Compute the ``RPMPROB_FILTER_*`` bitmask for an install transaction.

    Split out of :meth:`TransactionQueue._execute_install` so the policy is
    testable in isolation (the executor itself is a 300-line method that
    needs a real rpmdb to exercise).

    Baseline flags — always on :

    * ``DISKSPACE`` — RPM's disk-space check reports false positives with
      plenty of space available.
    * ``REPLACEPKG`` — tolerates PackageKit double-calls, where a second
      call arrives before the first transaction has completed.

    Recovery flags — added when the caller passed ``--force`` OR
    ``--reinstall`` :

    * ``OLDPACKAGE`` — accept a same-or-older NEVRA.
    * ``REPLACENEWFILES`` and ``REPLACEOLDFILES`` — let cpio overwrite
      files that are already on disk (typically leftovers from a prior
      aborted transaction).

    Rationale for the shared branch : both ``--force`` and ``--reinstall``
    share the same contract at the RPM layer — « ship this package now,
    trample obstacles left by a prior half-installed state ».  Without
    the recovery flags, ``--reinstall`` on a chroot where a package
    extracted partially then died hits « chown failed - Directory not
    empty » on the leftover tree, which is precisely the class of
    failure ``--reinstall`` exists to unstick.
    """
    import rpm
    prob_filter = rpm.RPMPROB_FILTER_DISKSPACE | rpm.RPMPROB_FILTER_REPLACEPKG
    if op.force or op.reinstall:
        prob_filter |= (
            rpm.RPMPROB_FILTER_OLDPACKAGE |
            rpm.RPMPROB_FILTER_REPLACENEWFILES |
            rpm.RPMPROB_FILTER_REPLACEOLDFILES
        )
    return prob_filter


class TransactionPhase(str, Enum):
    """Phase of an RPM transaction lifecycle.

    The lifecycle follows this order::

        VERIFY → PREPARE → INSTALL → SCRIPT → (done)
                            ERASE  → SCRIPT → (done)

    VERIFY:  Header signature verification (OPEN/CLOSE fire but are NOT real installs).
    PREPARE: Transaction element ordering (TRANS_START/PROGRESS/STOP).
    INSTALL: Package extraction — cpio payload written to disk.
    SCRIPT:  Pre/post-install scriptlets and file triggers (often the slowest phase).
    ERASE:   Package removal.
    """
    VERIFY = 'verify'
    PREPARE = 'prepare'
    INSTALL = 'install'
    SCRIPT = 'script'
    ERASE = 'erase'


@dataclass(frozen=True)
class TransactionProgress:
    """Structured progress update from an RPM transaction.

    Replaces the old ``(op_id, name, current, total)`` callback signature
    with a single object that carries all relevant information.

    Consumers should check ``phase`` to decide which fields are meaningful:

    - **VERIFY/PREPARE**: ``packages_done`` / ``packages_total`` show
      verification or preparation progress.
    - **INSTALL**: ``packages_done`` / ``packages_total`` for package-level,
      ``bytes_done`` / ``bytes_total`` for cpio extraction within a package.
    - **SCRIPT**: ``script_name`` identifies which package's scriptlet is
      running.  ``packages_done`` stays at the last package count.
    - **ERASE**: ``packages_done`` / ``packages_total`` for removal progress.
    """
    phase: TransactionPhase

    # Package being processed (current extraction target or script owner)
    package_name: str = ""

    # Package-level counters
    packages_done: int = 0      # How many packages completed so far
    packages_total: int = 0     # Total packages in this transaction

    # Byte-level progress (INSTALL phase: cpio extraction within one package)
    bytes_done: int = 0
    bytes_total: int = 0

    # Script info (SCRIPT phase only)
    script_name: str = ""       # Package whose scriptlet is running
    script_type: int = 0        # RPM script tag (1023=%pre, 1024=%post, etc.)

    # Operation context (set by the parent, not the RPM callback)
    operation_id: str = ""


class OperationType(Enum):
    """Type of RPM operation."""
    INSTALL = "install"
    ERASE = "erase"


@dataclass
class QueuedOperation:
    """A single operation in the queue."""
    op_type: OperationType
    # For INSTALL: List[Path] of RPM files
    # For ERASE: List[str] of package names
    targets: Union[List[Path], List[str]]
    operation_id: str
    verify_signatures: bool = True
    force: bool = False
    test: bool = False
    background: bool = False  # If True, parent doesn't wait for this operation
    reinstall: bool = False  # If True, allow reinstalling same version
    noscripts: bool = False  # If True, skip pre/post install scripts
    nodeps: bool = False  # If True, skip rpm-level dep verification (rpm -i --nodeps semantic)
    actions: list = field(default_factory=list)  # PackageAction list from resolver (for README collection)


@dataclass
class OperationResult:
    """Result of a single operation."""
    operation_id: str
    op_type: OperationType
    success: bool
    count: int = 0
    errors: List[str] = field(default_factory=list)
    rpmnew_files: List[str] = field(default_factory=list)  # Config files saved as .rpmnew
    readme_messages: list = field(default_factory=list)  # README.urpmi [{package, content}]
    # What rpm was actually asked to do, so the caller can judge each
    # package against the rpmdb afterwards and write the verdict to the
    # history.  Empty on a dry run, which is what keeps a ``--test``
    # from marking every planned row failed.
    attempted: List[str] = field(default_factory=list)
    attempted_erases: List[str] = field(default_factory=list)
    callback_reasons: dict = field(default_factory=dict)


@dataclass
class QueueResult:
    """Result of the entire queue execution.

    Note there is deliberately **no** ``errors`` field : failures live
    either on the individual :class:`OperationResult` (the detailed rpm
    problems) or in ``overall_error`` (a queue-level failure that never
    reached an operation, typically an exception raised while building
    the transaction).  Callers must go through :meth:`collect_errors`
    rather than reach for an attribute that does not exist — a
    ``getattr(result, "errors", None)`` silently yields ``None`` and
    discards a perfectly good diagnostic.
    """
    success: bool
    operations: List[OperationResult] = field(default_factory=list)
    overall_error: str = ""
    scriptlet_output: str = ""  # Captured stdout from RPM scriptlets
    script_error_packages: List[str] = field(default_factory=list)  # Packages with scriptlet errors

    def collect_errors(self) -> List[str]:
        """Every actionable error, most specific first.

        Per-operation errors carry the real rpm problems — file
        conflicts, failed extractions, a missing cached ``.rpm``.  They
        are what the operator needs.  ``overall_error`` is the
        queue-level fallback, used only when no operation reported
        anything : it holds exceptions caught while building or running
        the transaction, and its message is often the whole diagnostic
        (``[Errno 2] No such file or directory: /…/foo.rpm``).

        Returns an empty list on success, or when a failure left no
        message anywhere — callers decide what to print in that case
        rather than being handed a placeholder.
        """
        op_errors: List[str] = []
        for op in self.operations:
            if not op.success:
                op_errors.extend(op.errors)
        if op_errors:
            return op_errors
        if self.overall_error:
            return [self.overall_error]
        return []


@dataclass
class QueueProgressMessage:
    """Message sent from child to parent via pipe.

    Message types (lifecycle):
        op_start     — new operation beginning
        progress     — per-package progress update
        op_done      — operation completed (count, rpmnew, readmes)
        op_error     — operation failed
        queue_done   — all operations complete
        queue_error  — fatal queue-level error
    """
    msg_type: str
    operation_id: str = ""
    op_type: str = ""  # 'install' or 'erase'
    name: str = ""
    current: int = 0
    total: int = 0
    count: int = 0
    error: str = ""
    errors: List[str] = field(default_factory=list)
    rpmnew_files: List[str] = field(default_factory=list)
    readme_messages: list = field(default_factory=list)
    # Enriched progress fields
    phase: str = ""          # 'prepare', 'install', 'erase', 'script'
    bytes_done: int = 0      # Bytes processed for current package
    bytes_total: int = 0     # Total bytes for current package
    script: str = ""         # Scriptlet phase (e.g. 'post-install')
    script_type: int = 0     # RPMTAG_* of the current scriptlet (0 = none)
    scriptlet_output: str = ""  # Captured stdout from RPM scriptlets
    script_errors: List[str] = field(default_factory=list)  # Packages with scriptlet errors
    # Per-package outcome, for the history.  ``attempted`` lists the
    # NEVRAs actually handed to rpm and ``attempted_erases`` the names,
    # so the parent knows what to judge; a dry run hands over nothing
    # and therefore leaves every history row untouched.  The verdict
    # itself is not here: rpm fires INST_STOP even when extraction
    # failed, so only the rpmdb can say what landed, and only the
    # parent reads it.  ``callback_reasons`` maps a NEVRA to why rpm
    # looks unhappy about it, which turns a bare « absent » into
    # something an operator can act on.
    attempted: List[str] = field(default_factory=list)
    attempted_erases: List[str] = field(default_factory=list)
    callback_reasons: dict = field(default_factory=dict)

    def to_json(self) -> str:
        d = {
            'type': self.msg_type,
            'operation_id': self.operation_id,
            'op_type': self.op_type,
            'name': self.name,
            'current': self.current,
            'total': self.total,
            'count': self.count,
            'error': self.error,
            'errors': self.errors,
            'rpmnew_files': self.rpmnew_files,
            'readme_messages': self.readme_messages,
            'phase': self.phase,
            'bytes_done': self.bytes_done,
            'bytes_total': self.bytes_total,
            'script': self.script,
            'script_type': self.script_type,
        }
        if self.scriptlet_output:
            d['scriptlet_output'] = self.scriptlet_output
        if self.script_errors:
            d['script_errors'] = self.script_errors
        # Only when there is something to say: these travel on the two
        # end-of-operation messages and would otherwise weigh on every
        # progress line, of which there are thousands.
        if self.attempted:
            d['attempted'] = self.attempted
        if self.attempted_erases:
            d['attempted_erases'] = self.attempted_erases
        if self.callback_reasons:
            d['callback_reasons'] = self.callback_reasons
        return json.dumps(d)

    @classmethod
    def from_json(cls, data: str) -> 'QueueProgressMessage':
        d = json.loads(data)
        return cls(
            msg_type=d['type'],
            operation_id=d.get('operation_id', ''),
            op_type=d.get('op_type', ''),
            name=d.get('name', ''),
            current=d.get('current', 0),
            total=d.get('total', 0),
            count=d.get('count', 0),
            error=d.get('error', ''),
            errors=d.get('errors', []),
            rpmnew_files=d.get('rpmnew_files', []),
            readme_messages=d.get('readme_messages', []),
            phase=d.get('phase', ''),
            bytes_done=d.get('bytes_done', 0),
            bytes_total=d.get('bytes_total', 0),
            script=d.get('script', ''),
            script_type=d.get('script_type', 0),
            scriptlet_output=d.get('scriptlet_output', ''),
            script_errors=d.get('script_errors', []),
            attempted=d.get('attempted', []),
            attempted_erases=d.get('attempted_erases', []),
            callback_reasons=d.get('callback_reasons', {}),
        )


_PHASE_MAP = {
    'verify': TransactionPhase.VERIFY,
    'prepare': TransactionPhase.PREPARE,
    'install': TransactionPhase.INSTALL,
    'install_done': TransactionPhase.INSTALL,
    'script': TransactionPhase.SCRIPT,
    'script_done': TransactionPhase.SCRIPT,
    'erase': TransactionPhase.ERASE,
}


def _header_name(hdr) -> str:
    """The package name from an rpm header, as text.

    RPM hands back bytes or str depending on the binding's build, and
    the value ends up as a dictionary key compared against what the
    planner recorded, so it is normalised once here.
    """
    raw = hdr['name']
    if isinstance(raw, bytes):
        return raw.decode('utf-8', 'replace')
    return str(raw) if raw is not None else ""


def released_children() -> Tuple[int, ...]:
    """The children urpm handed an operation to and stopped waiting for.

    Under smart sync the parent returns to its caller as soon as the
    extractions are over, while the child goes on with the scriptlets
    and the triggers, and keeps the package database open as it does.
    Anything that has to happen once the machine is really free has to
    outlive those, not merely the process that answered the operator —
    see :mod:`urpm.core.after_exit`.

    A snapshot, taken under the lock: the set itself keeps changing as
    children are reaped.
    """
    with _UNREAPED_LOCK:
        return tuple(_UNREAPED_CHILDREN)


def _carry_attempts(result: 'OperationResult',
                    msg: QueueProgressMessage) -> None:
    """Move the per-package outcome fields from a message onto a result.

    Called from more than one message type on purpose.  Under smart
    sync the parent releases as soon as extraction is over and never
    reads ``op_done``, so what rpm was asked to do has to reach it on
    the progress message that marks that release, exactly like the
    README messages next to it.  The callback reasons only exist once
    the run is over, so they arrive later or not at all; a missing
    reason costs the operator a ``skipped`` refined into ``failed``,
    never a wrong verdict, since the verdict comes from the rpmdb.

    Assignments are guarded so a later message carrying nothing cannot
    erase what an earlier one already delivered.
    """
    if msg.attempted:
        result.attempted = list(msg.attempted)
    if msg.attempted_erases:
        result.attempted_erases = list(msg.attempted_erases)
    if msg.callback_reasons:
        result.callback_reasons = dict(msg.callback_reasons)


def _msg_to_progress(msg: QueueProgressMessage) -> TransactionProgress:
    """Convert an internal pipe message to a public TransactionProgress."""
    phase = _PHASE_MAP.get(msg.phase, TransactionPhase.INSTALL)
    return TransactionProgress(
        phase=phase,
        package_name=msg.name,
        packages_done=msg.current,
        packages_total=msg.total,
        bytes_done=msg.bytes_done,
        bytes_total=msg.bytes_total,
        script_name=msg.script,
        script_type=msg.script_type,
        operation_id=msg.operation_id,
    )


class TransactionQueue:
    """Queue multiple RPM operations for sequential execution in one process.

    Usage:
        queue = TransactionQueue()
        queue.add_install(rpm_paths, "upgrade")
        queue.add_erase(orphan_names, "cleanup")

        result = queue.execute(progress_callback=my_callback)
        if result.success:
            for op in result.operations:
                print(f"{op.operation_id}: {op.count} packages")
    """

    def __init__(self, root: str = "/", use_userns: bool = False,
                 forward_proxy: bool = False):
        self.root = root
        self.use_userns = use_userns
        # Whether the userns bootstrap wrapper should preserve the
        # operator's proxy env vars.  Off by default (hermetic env
        # per :mod:`urpm.core.userns_env`) ; ``cmd_mkimage`` sets it
        # to ``True`` when the user opted in via
        # ``--forward-proxy`` or ``[image] forward_proxy = true``.
        self.forward_proxy = forward_proxy
        self.operations: List[QueuedOperation] = []
        # Sentinel for the scriptlet-marker capture fd. Set to a real fd in
        # _child_process() (root branch). _child_process_standalone() leaves
        # it at -1; the callbacks' os.write will then raise OSError(EBADF),
        # which is already swallowed by the surrounding try/except.
        self._capture_fd = -1
        # Populated by the rpm callback when a scriptlet fails.  Init here
        # (not only in _child_process) so callbacks that fire on a path
        # where the child hasn't overwritten it still find the attribute.
        self._script_error_packages: set[str] = set()
        # What rpm was actually asked to do, reported to the parent so
        # it can judge each package against the rpmdb and write the
        # history.  Reset at the start of every operation, so a path
        # that runs no transaction leaves them empty and the parent
        # touches nothing.
        self._name_by_path: Dict[str, str] = {}
        self._erased_names: List[str] = []
        self._callback_reasons: Dict[str, str] = {}

    @staticmethod
    def _userns_available() -> tuple[bool, str]:
        """Whether the current user can safely enter a podman rootless
        userns.

        Two things have to hold : ``podman`` must be installed, and
        the current user must own a real ``subuid`` / ``subgid``
        delegated range in ``/etc/subuid`` / ``/etc/subgid``.

        Historically this method only ran ``podman unshare true`` —
        that call returns 0 even when podman falls back to the
        « single-uid mapping » degraded mode (no delegated range),
        which was a false positive : the child ``rpm-cpio`` then
        dies with « chown failed – Directory not empty » on
        ``/var/spool/lpd`` because system users (``lp``, ``mail``,
        …) aren't mappable.  We now short-circuit on
        :func:`urpm.core.userns.probe_current_user` first so the
        parent gets an actionable diagnostic instead of a mid-tx
        failure.

        Returns:
            ``(available, reason)`` — ``reason`` is empty on success,
            a human-readable message otherwise.  The tuple form lets
            the caller surface *why* to the operator instead of the
            old opaque « not available ».
        """
        import subprocess
        import shutil
        from .userns import probe_current_user

        if not shutil.which('podman'):
            return False, "podman not installed"

        cap = probe_current_user()
        if not cap.usable:
            from .userns import _format_error_message
            return False, _format_error_message(cap)

        try:
            result = subprocess.run(
                ['podman', 'unshare', 'true'],
                capture_output=True, timeout=10
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            return False, f"'podman unshare true' failed to launch : {exc}"
        if result.returncode != 0:
            return False, (
                f"'podman unshare true' exited {result.returncode} — "
                f"stderr : {result.stderr.decode(errors='replace').strip()}"
            )
        return True, ""

    def add_install(
        self,
        rpm_paths: List[Path],
        operation_id: str = "",
        verify_signatures: bool = True,
        force: bool = False,
        test: bool = False,
        erase_names: List[str] = None,
        reinstall: bool = False,
        noscripts: bool = False,
        nodeps: bool = False,
        actions: list = None
    ) -> 'TransactionQueue':
        """Add an install operation to the queue.

        Args:
            rpm_paths: List of RPM file paths to install
            operation_id: Identifier for progress tracking
            verify_signatures: Whether to verify GPG signatures
            force: Force install despite problems
            test: Test mode - don't actually install
            erase_names: List of package names to erase in the SAME transaction
                        (for obsoleted packages that must be removed atomically)
            reinstall: Allow reinstalling same version without --force
            noscripts: Skip pre/post install scripts
            nodeps: Skip rpm-level dependency verification (rpm -i --nodeps)
            actions: PackageAction list from resolver (used for README.urpmi
                     collection in the child process after transaction completes)

        Returns:
            self for method chaining
        """
        if rpm_paths or erase_names:
            op = QueuedOperation(
                op_type=OperationType.INSTALL,
                targets=rpm_paths or [],
                operation_id=operation_id or f"install_{len(self.operations)}",
                verify_signatures=verify_signatures,
                force=force,
                test=test,
                reinstall=reinstall,
                noscripts=noscripts,
                nodeps=nodeps,
                actions=actions or [],
            )
            # Store erase_names as extra attribute
            op.erase_names = erase_names or []
            self.operations.append(op)
        return self

    def add_erase(
        self,
        package_names: List[str],
        operation_id: str = "",
        force: bool = False,
        test: bool = False,
        background: bool = False
    ) -> 'TransactionQueue':
        """Add an erase operation to the queue.

        Args:
            package_names: List of package names to erase
            operation_id: Identifier for progress tracking
            force: Force erase despite problems
            test: Test mode - don't actually erase
            background: If True, parent won't wait for this operation

        Returns:
            self for method chaining
        """
        if package_names:
            self.operations.append(QueuedOperation(
                op_type=OperationType.ERASE,
                targets=package_names,
                operation_id=operation_id or f"erase_{len(self.operations)}",
                verify_signatures=True,  # Not used for erase
                force=force,
                test=test,
                background=background,
            ))
        return self

    def is_empty(self) -> bool:
        """Check if the queue has no operations."""
        return len(self.operations) == 0

    def execute(
        self,
        progress_callback: Callable[['TransactionProgress'], None] = None,
        full_sync: bool = False,
        transaction_meta: dict = None,
    ) -> QueueResult:
        """Execute all queued operations sequentially.

        Forks a child process that executes all operations with a single lock.
        Parent receives progress for all operations via pipe.

        **Smart sync** (default, ``full_sync=False``):
            Parent waits for package extraction to complete, then returns.
            Post-install triggers (file triggers, ``%posttrans``) run in
            the background — they only rebuild caches (MIME, icons, etc.)
            and are not critical.  The child writes trigger progress to
            ``/run/urpm/transaction.json`` for ``urpm progress``.

        **Full sync** (``full_sync=True``, via ``--sync``):
            Parent waits for everything including post-install triggers.
            Required when packages need a reboot (``should-restart:system``).

        Args:
            progress_callback: Called with a single :class:`TransactionProgress`
                object for each progress update.  Check ``progress.phase`` to
                determine the current transaction phase (verify, prepare,
                install, script, erase).
            full_sync: If True, wait for all operations to complete including
                  post-install triggers.  Default is smart sync.
            transaction_meta: Dict with metadata for async progress file
                  (type, total, has_readmes).

        Returns:
            QueueResult with results for each operation
        """
        if not self.operations:
            return QueueResult(success=True)

        # Check for previous background errors
        prev_error = check_background_error()
        if prev_error:
            logger.warning(f"Previous background operation had error: {prev_error}")
            clear_background_error()

        # Create pipe for IPC
        read_fd, write_fd = os.pipe()

        # For non-root chroot installs, use user namespaces
        if self.use_userns and os.geteuid() != 0:
            available, reason = self._userns_available()
            if available:
                return self._execute_with_userns(read_fd, write_fd, progress_callback, full_sync)
            os.close(read_fd)
            os.close(write_fd)
            return QueueResult(
                success=False,
                overall_error=reason,
            )

        # The previous transaction's child, if it is done, goes here :
        # one fork cleans up after the last one.
        reap_finished_children()

        # Fork
        pid = os.fork()

        if pid > 0:
            # Parent process — smart sync or full sync
            return self._parent_process(read_fd, write_fd, progress_callback,
                                        full_sync, pid)
        else:
            # Child process - never returns
            self._child_process(read_fd, write_fd, transaction_meta)

    def _execute_with_userns(
        self,
        read_fd: int,
        write_fd: int,
        progress_callback: Callable[['TransactionProgress'], None],
        full_sync: bool
    ) -> QueueResult:
        """Execute operations in a user namespace (for non-root chroot installs)."""
        import pickle
        import subprocess
        import tempfile

        # Serialize queue state to temp file (mode 0o600 to prevent TOCTOU)
        with tempfile.NamedTemporaryFile(mode='wb', delete=False, suffix='.pkl',
                                         prefix='urpm-') as f:
            os.fchmod(f.fileno(), 0o600)
            state_file = f.name
            pickle.dump({
                'root': self.root,
                'operations': self.operations,
                'write_fd': write_fd,
            }, f)

        try:
            # Close pipe FDs - we use subprocess stdout instead
            os.close(write_fd)
            os.close(read_fd)

            # Bootstrap the child under ``podman unshare``.  We keep this
            # ``-c`` snippet tiny -- 3 lines -- because the ``sys.path``
            # scrub MUST happen before the first ``urpm`` import (``python3
            # -c`` implicitly puts ``""`` at sys.path[0], which would let a
            # dev checkout in CWD shadow the RPM-installed package).  All
            # the real logic lives in ``urpm.core._userns_child`` -- a
            # normal module we can lint, type-check, and unit-test.
            child_bootstrap = (
                'import sys\n'
                'if sys.path and sys.path[0] == "": sys.path.pop(0)\n'
                'from urpm.core._userns_child import run_child\n'
                f'run_child({state_file!r})\n'
            )

            # podman unshare uses /etc/subuid and /etc/subgid to map a
            # range of UIDs/GIDs, allowing chown operations to work
            # inside the child.
            # Hermetic env for the child : the ``podman unshare``
            # wrapper is UID-only, so without explicit scrubbing the
            # child inherits ``os.environ`` verbatim and the
            # operator's ``~/.rpmmacros`` / XDG dirs / etc. reach the
            # rpm scriptlets.  See :mod:`urpm.core.userns_env`.
            # ``URPM_MKIMAGE_SILENCE`` is signalled from the parent
            # (see line 831 : this file reads it back inside the
            # child) so pass it through when set.
            #
            # Applied through ``env -i`` inside the namespace, never to
            # podman itself: podman needs the operator's own HOME and
            # XDG variables to find its rootless storage and runtime
            # directories.  See :func:`urpm.core.userns_env.env_prefix`.
            from .userns_env import bootstrap_env, env_prefix
            child_env = bootstrap_env(
                self.root,
                forward_proxy=self.forward_proxy,
                passthrough=('URPM_MKIMAGE_SILENCE',
                             'URPM_HOST_LANG',
                             'URPM_HOST_LANGUAGE'),
            )
            proc = subprocess.Popen(
                ['podman', 'unshare', *env_prefix(child_env),
                 'python3', '-c', child_bootstrap],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                pass_fds=()
            )

            # Read from subprocess stdout
            read_file = proc.stdout

            results: List[OperationResult] = []
            current_op_result: Optional[OperationResult] = None
            overall_error = ""

            for line in read_file:
                line = line.decode('utf-8').strip()
                if not line:
                    continue

                try:
                    msg = QueueProgressMessage.from_json(line)
                except Exception:
                    continue

                if msg.msg_type == 'op_start':
                    current_op_result = OperationResult(
                        operation_id=msg.operation_id,
                        op_type=OperationType(msg.op_type),
                        success=True
                    )
                elif msg.msg_type == 'progress':
                    if progress_callback:
                        progress_callback(
                            _msg_to_progress(msg)
                        )
                elif msg.msg_type == 'op_done':
                    if current_op_result:
                        current_op_result.count = msg.count or 0
                        current_op_result.rpmnew_files = msg.rpmnew_files or []
                        current_op_result.readme_messages = msg.readme_messages or []
                        _carry_attempts(current_op_result, msg)
                        results.append(current_op_result)
                        current_op_result = None
                elif msg.msg_type == 'op_error':
                    if current_op_result:
                        current_op_result.success = False
                        # Prefer the full `errors` list (e.g. every file
                        # conflict in an rpm transaction); fall back to
                        # the single `error` field for older messages.
                        if msg.errors:
                            current_op_result.errors = list(msg.errors)
                        elif msg.error:
                            current_op_result.errors = [msg.error]
                        else:
                            current_op_result.errors = []
                        # Carried on the failure path too: a transaction
                        # that went wrong is the one whose per-package
                        # verdict the operator most needs.
                        _carry_attempts(current_op_result, msg)
                        results.append(current_op_result)
                        current_op_result = None
                elif msg.msg_type == 'queue_error':
                    overall_error = msg.error
                elif msg.msg_type == 'parent_can_exit':
                    pass  # Ignore in userns mode

            # Wait for subprocess to finish
            # In sync mode, show a message since scriptlets may take time.
            # Always wait — proc.returncode is None until wait() is called.
            if progress_callback and hasattr(progress_callback, 'cleanup'):
                progress_callback.cleanup()
            if full_sync and not progress_callback:
                # Wait-message is redundant when a callback (widget) is
                # driving the display : the SCRIPT-phase callbacks
                # already surface the running scriptlet in the sub-line,
                # and this raw print would poke a stray line above the
                # widget's 3-line region every time full_sync waits.
                # Kept for headless / non-widget contexts where the user
                # would otherwise see nothing.
                from ..i18n import _
                print("\n\033[33m  " + _("Waiting for scriptlets to complete...")
                      + "\033[0m", flush=True)
            proc.wait()

            # Collect stderr (RPM warnings, systemd inhibition messages, etc.)
            # Filter out benign chroot/userns warnings that clutter the output.
            stderr_output = proc.stderr.read().decode('utf-8').strip() if proc.stderr else ""
            if stderr_output:
                _benign = [
                    'Unable to get systemd shutdown inhibition lock',
                    'Failed to connect to bus',
                ]
                # Extra filters activated by mkimage's phase 1 bootstrap:
                # ``rpm`` legitimately emits these when extracting ``setup``
                # in a nearly-empty chroot -- ``/etc/gshadow`` carries
                # ``%attr(root:shadow)`` and ``shadow`` is only declared
                # inside the same ``/etc/group`` being written.  The
                # messages appear identically on ``dnf install setup`` in
                # a plain ``--installroot`` but are drowned in the noise
                # of a full-distro install.  In mkimage they stand out,
                # so build.py sets ``URPM_MKIMAGE_SILENCE=1`` around its
                # bootstrap stages to suppress the two known-benign lines
                # (either English or French rpm locale).
                if os.environ.get('URPM_MKIMAGE_SILENCE') == '1':
                    _benign.extend([
                        # setup extraction in a nearly-empty chroot
                        'failed to open /etc/group for id/name lookup',
                        'group shadow does not exist',
                        "le groupe shadow n'existe pas",
                        # systemd-sysusers running under podman unshare
                        # without a real /proc mount -- expected in a
                        # userns bootstrap, not actionable in mkimage
                        '/proc/ is not mounted',
                        'This is not a supported mode of operation',
                        'invocation environment to mount',
                        'Your mileage may vary',
                        'Proceeding anyway',
                        # Successful sysusers/useradd output.  Positive
                        # info but noise in a scripted context; the
                        # rpmdb records who was created anyway.
                        "Creating group '",
                        "Creating user '",
                        # journalctl --update-catalog scriptlet with no
                        # catalog source files to index yet
                        '/usr/lib/systemd/catalog/systemd.catalog',
                    ])
                filtered = '\n'.join(
                    line for line in stderr_output.splitlines()
                    if not any(pat in line for pat in _benign)
                ).strip()
                if filtered:
                    import sys
                    print(f"\033[33m  [userns stderr]:\n{filtered}\033[0m",
                          file=sys.stderr, flush=True)

            # Only treat as error if the child process actually failed
            if proc.returncode != 0:
                if stderr_output:
                    overall_error = stderr_output
                else:
                    overall_error = f"unshare process exited with code {proc.returncode}"

            all_success = all(r.success for r in results) and not overall_error
            return QueueResult(success=all_success, operations=results, overall_error=overall_error)

        finally:
            # Cleanup temp file
            try:
                os.unlink(state_file)
            except OSError:
                pass

    # ── Shared helpers used by both child branches ────────────────────
    #
    # ``_child_process`` (root) and ``_child_process_standalone``
    # (userns) both need to write JSON messages to the parent and to
    # walk the operation list.  The helpers below own the shared
    # semantics; each ``_child_process_*`` keeps the pieces that are
    # legitimately different (stdout capture, SIGTERM, async progress
    # file for smart-sync, README storage in the DB).

    @staticmethod
    def _send_msg(pipe_state: dict, msg: 'QueueProgressMessage') -> None:
        """Write a QueueProgressMessage over pipe_state, safely.

        Marks the pipe as closed on BrokenPipeError/OSError so the
        caller can switch to an async progress file (smart-sync mode)
        without every send-site having to catch the exception itself.
        """
        if pipe_state.get('closed'):
            return
        try:
            pipe_state['file'].write(msg.to_json() + "\n")
            pipe_state['file'].flush()
        except (BrokenPipeError, OSError):
            pipe_state['closed'] = True

    def _run_op_loop(
        self,
        pipe_state: dict,
        *,
        async_progress: Optional[dict] = None,
        store_readmes: bool = False,
    ) -> Tuple[bool, str]:
        """Execute every operation in ``self.operations``.

        Sends ``op_start`` / ``op_done`` / ``op_error`` via ``pipe_state``,
        stops at the first failing op.  Returns ``(all_success,
        error_message)`` so the caller can decide what to log or persist
        after the loop.  Never sends ``queue_done`` / ``queue_error`` --
        those are the caller's job because they gate on caller-specific
        finalisation (script-output collection, async-progress cleanup).

        Args:
            pipe_state: Progress channel; must have ``'closed'`` bool
                and ``'file'`` writable object.
            async_progress: Async progress file state, forwarded to the
                execute helpers so they can persist progress when the
                parent releases the pipe (smart sync).  ``None`` in
                userns mode.
            store_readmes: When True, call
                ``_store_readmes_in_db(op)`` after each successful
                INSTALL.  Root branch only; userns child skips this
                because it does not talk to the local DB.
        """
        for op in self.operations:
            self._send_msg(pipe_state, QueueProgressMessage(
                msg_type='op_start',
                operation_id=op.operation_id,
                op_type=op.op_type.value,
            ))

            # What rpm was asked to do is per-operation, so it is wiped
            # here rather than inside the helpers: an operation that
            # bails out before building its transaction must not report
            # the previous one's packages.
            self._name_by_path = {}
            self._erased_names = []
            self._callback_reasons = {}

            if op.op_type == OperationType.INSTALL:
                success, count, errors, rpmnew_files = self._execute_install(
                    op, pipe_state,
                    async_progress=async_progress,
                )
            else:
                success, count, errors = self._execute_erase(
                    op, pipe_state,
                    async_progress=async_progress,
                )
                rpmnew_files = []

            if success:
                # For an install this is the *second* ``op_done``: the
                # helper already sent one and the parent keeps the
                # first.  For an erase it is the only one, which is why
                # the per-package outcome has to be on it too.
                self._send_msg(pipe_state, QueueProgressMessage(
                    msg_type='op_done',
                    operation_id=op.operation_id,
                    count=count,
                    rpmnew_files=rpmnew_files,
                    attempted=sorted(self._name_by_path.values()),
                    attempted_erases=sorted(self._erased_names),
                    callback_reasons=dict(self._callback_reasons),
                ))
                if store_readmes and op.op_type == OperationType.INSTALL:
                    self._store_readmes_in_db(op)
            else:
                error_msg = errors[0] if errors else "Unknown error"
                # A failed operation is the one whose per-package
                # verdict matters most, and no helper sent anything on
                # this path.
                self._send_msg(pipe_state, QueueProgressMessage(
                    msg_type='op_error',
                    operation_id=op.operation_id,
                    error=error_msg,
                    errors=errors,
                    attempted=sorted(self._name_by_path.values()),
                    attempted_erases=sorted(self._erased_names),
                    callback_reasons=dict(self._callback_reasons),
                ))
                return False, error_msg

        return True, ""

    def _child_process_standalone(self):
        """Child process logic for userns mode - writes to stdout.

        Runs unprivileged inside ``podman unshare``.  Stdout is a pipe
        to the parent (``_execute_with_userns``); we don't do stdout
        capture, SIGTERM handling, or async progress files here --
        those belong to the root-mode ``_child_process`` where the
        subprocess long-runs post-install triggers.
        """
        import sys

        write_file = sys.stdout
        pipe_state = {'closed': False, 'file': write_file}

        if DEBUG_USERNS:
            print(f"[userns child] root={self.root}, ops={len(self.operations)}",
                  file=sys.stderr)
            for op in self.operations:
                print(f"[userns child]   op: {op.op_type.value} "
                      f"targets={len(op.targets)}", file=sys.stderr)
                if op.targets:
                    print(f"[userns child]     first: {op.targets[0]}",
                          file=sys.stderr)
            sys.stderr.flush()

        lock = InstallLock(root=self.root if self.root != "/" else None)
        try:
            lock.acquire(blocking=True)
        except Exception as e:
            self._send_msg(pipe_state, QueueProgressMessage(
                msg_type='queue_error',
                error=f"Failed to acquire lock: {e}",
            ))
            sys.exit(1)

        try:
            self._run_op_loop(pipe_state)
            self._send_msg(pipe_state, QueueProgressMessage(msg_type='queue_done'))
        except Exception as e:
            self._send_msg(pipe_state, QueueProgressMessage(
                msg_type='queue_error',
                error=str(e),
            ))
            lock.release()
            sys.exit(1)

        lock.release()

    def _parent_process(
        self,
        read_fd: int,
        write_fd: int,
        progress_callback: Callable[['TransactionProgress'], None],
        full_sync: bool,
        child_pid: int
    ) -> QueueResult:
        """Parent: read progress messages from child and build result.

        Two modes:

        **Smart sync** (``full_sync=False``, the default):
            Parent reads progress until all packages are extracted
            (``phase=script`` with ``packages_done == packages_total``).
            At that point, closes the pipe and returns — the child
            continues running post-install triggers in the background.
            The child switches to writing ``/run/urpm/transaction.json``
            when the pipe breaks.

        **Full sync** (``full_sync=True``, via ``--sync``):
            Parent reads the full pipe until ``queue_done``, including
            all script phases.  Waits for child to exit.
        """
        os.close(write_fd)
        read_file = os.fdopen(read_fd, 'r')

        results: List[OperationResult] = []
        current_op_result: Optional[OperationResult] = None
        overall_error = ""
        scriptlet_output = ""
        script_error_packages: List[str] = []
        smart_released = False

        try:
            for line in read_file:
                line = line.strip()
                if not line:
                    continue

                try:
                    msg = QueueProgressMessage.from_json(line)
                except Exception:
                    continue

                if msg.msg_type == 'op_start':
                    current_op_result = OperationResult(
                        operation_id=msg.operation_id,
                        op_type=OperationType(msg.op_type),
                        success=True
                    )

                elif msg.msg_type == 'progress':
                    if progress_callback:
                        progress_callback(
                            _msg_to_progress(msg)
                        )

                    # Capture README messages sent after all packages are
                    # extracted (phase='install_done').  This arrives before
                    # the first SCRIPT_START, so smart sync gets them.
                    if msg.readme_messages and current_op_result:
                        current_op_result.readme_messages = msg.readme_messages

                    # Same message, same reason: what rpm was asked to
                    # do must reach the parent before the smart-sync
                    # release point below, which breaks out of this loop
                    # without ever reading ``op_done``.
                    if current_op_result:
                        _carry_attempts(current_op_result, msg)

                    # ── Smart sync release point ──
                    # When all packages are extracted and we enter script
                    # phase, the parent can release.  The child continues
                    # running triggers in the background.
                    if (not full_sync
                            and not smart_released
                            and msg.phase in ('script', 'script_done')
                            and msg.total > 0
                            and msg.current >= msg.total):
                        smart_released = True
                        # Build result from what we know
                        if current_op_result:
                            current_op_result.count = msg.total
                            results.append(current_op_result)
                        break

                elif msg.msg_type == 'op_done':
                    if current_op_result:
                        current_op_result.count = msg.count
                        current_op_result.rpmnew_files = msg.rpmnew_files or []
                        current_op_result.readme_messages = msg.readme_messages or []
                        _carry_attempts(current_op_result, msg)
                        results.append(current_op_result)
                    current_op_result = None

                elif msg.msg_type == 'op_error':
                    if current_op_result:
                        current_op_result.success = False
                        current_op_result.errors = msg.errors or [msg.error]
                        _carry_attempts(current_op_result, msg)
                        results.append(current_op_result)
                    current_op_result = None
                    break

                elif msg.msg_type == 'scriptlet_output':
                    scriptlet_output = msg.scriptlet_output
                    script_error_packages = msg.script_errors or []

                elif msg.msg_type == 'queue_done':
                    break

                elif msg.msg_type == 'queue_error':
                    overall_error = msg.error
                    break

        finally:
            read_file.close()

        if full_sync or not smart_released:
            # Wait for child process to fully exit
            try:
                _, status = os.waitpid(child_pid, 0)
                if os.WIFSIGNALED(status) or (
                        os.WIFEXITED(status) and os.WEXITSTATUS(status) != 0):
                    if not overall_error:
                        overall_error = "Child process failed"
            except ChildProcessError:
                pass
        else:
            # In smart sync, don't waitpid : the child is still running
            # the triggers.  Record it so the next fork, or an idle
            # daemon, collects it rather than leaving a zombie behind.
            with _UNREAPED_LOCK:
                _UNREAPED_CHILDREN.add(child_pid)

        # Detect incomplete transaction (child crashed before sending results)
        if current_op_result is not None and current_op_result not in results:
            current_op_result.success = False
            if not current_op_result.errors:
                current_op_result.errors = ["Transaction interrupted"]
            results.append(current_op_result)

        all_success = all(r.success for r in results) and not overall_error
        return QueueResult(
            success=all_success,
            operations=results,
            overall_error=overall_error,
            scriptlet_output=scriptlet_output,
            script_error_packages=script_error_packages,
        )

    def _child_process(self, read_fd: int, write_fd: int,
                       transaction_meta: dict = None):
        """Child: execute operations sequentially.

        Starts by sending progress via pipe to the parent.  In smart
        sync mode the parent closes the pipe once extraction is done —
        the child catches BrokenPipeError in ``_send_progress`` and
        gracefully switches to ``/run/urpm/transaction.json`` for the
        remaining post-install triggers.
        """
        import rpm
        import signal as _signal

        os.close(read_fd)
        write_file = os.fdopen(write_fd, 'w', buffering=1)

        # Detach from parent's process group so we survive parent exit
        os.setsid()

        # Keep the UI responsive during long transactions
        # (SPEC_DISTUPGRADE §3.E0 minimal — apt/dpkg-style, pas de
        # cgroup ni monitor session en v1, voir SPEC_TX_RESOURCE_CONTROL
        # pour la version complète post-v1).
        _apply_transaction_niceness()

        # Any PackageDatabase instance the parent had open is now
        # unusable in this child — SQLite forbids sharing a
        # connection across fork (WAL -shm mmap coordination).  The
        # child re-opens on demand via `PackageDatabase()` (see the
        # site at line ~1370 for `transaction_readmes` INSERT).  The
        # reset here defense-in-depths any inherited references
        # (SPEC_DISTUPGRADE §3.B TB.3).
        try:
            from .database import _all_forkable_dbs
            for db_inst in list(_all_forkable_dbs):
                db_inst.reset_after_fork()
        except ImportError:
            pass

        # Redirect stdout to a temp file so RPM scriptlet output (ldconfig,
        # update-mime-database, etc.) doesn't leak to the terminal and
        # corrupt the parent's progress bar.  The captured output is sent
        # back to the parent via the pipe for post-progress display.
        # stderr is kept for debug prints.
        import tempfile as _tempfile
        _stdout_capture = _tempfile.NamedTemporaryFile(
            mode='w+', prefix='urpm-scripts-', suffix='.log', delete=False,
        )
        _stdout_capture_path = _stdout_capture.name
        _capture_fd = _stdout_capture.fileno()
        self._capture_fd = _capture_fd  # accessible from install/erase callbacks
        self._script_error_packages = set()  # track packages with scriptlet errors
        os.dup2(_capture_fd, 1)  # stdout → temp file
        os.dup2(_capture_fd, 2)  # stderr → temp file
        # Update Python-level objects so print(..., file=sys.stderr) also
        # goes to the capture file instead of the terminal.
        import sys as _sys
        _sys.stdout = os.fdopen(1, 'w', buffering=1)
        _sys.stderr = os.fdopen(2, 'w', buffering=1)

        # Ignore SIGPIPE — we handle broken pipe in _send_progress
        _signal.signal(_signal.SIGPIPE, _signal.SIG_IGN)

        pipe_state = {'closed': False, 'file': write_file}

        # Acquire install lock ONCE for all operations
        lock = InstallLock(root=self.root if self.root != "/" else None)
        try:
            lock.acquire(blocking=True)
        except Exception as e:
            self._send_msg(pipe_state, QueueProgressMessage(
                msg_type='queue_error',
                error=f"Failed to acquire lock: {e}",
            ))
            try:
                write_file.close()
            except (BrokenPipeError, OSError):
                pass
            os._exit(1)

        # Async progress file state — initialized lazily when pipe breaks
        # (smart sync) or eagerly if transaction_meta is provided.
        progress_file_state = None

        # SIGTERM handler for clean shutdown (e.g. during system reboot)
        import signal
        def _sigterm_handler(signum, frame):
            if progress_file_state:
                _update_async_progress(progress_file_state,
                                       error="Transaction interrupted (SIGTERM)")
            _set_background_error("Transaction interrupted by signal")
            lock.release()
            os._exit(1)
        signal.signal(signal.SIGTERM, _sigterm_handler)

        try:
            all_success, error_msg = self._run_op_loop(
                pipe_state,
                async_progress=progress_file_state,
                store_readmes=True,
            )
            # Smart sync corner case: parent released the pipe (pipe now
            # closed) and later an op failed.  The op_error we tried to
            # send was silently dropped in ``_send_msg``; persist the
            # error to the async progress file and the background log so
            # the next ``urpm progress`` run surfaces it.
            if not all_success and pipe_state['closed']:
                if progress_file_state:
                    _update_async_progress(progress_file_state,
                                           error=error_msg)
                _set_background_error(error_msg)

            # Send captured scriptlet output to parent, grouped by package.
            # Markers injected during SCRIPT_START delimit each section.
            _MARKER_PREFIX = '__URPM_SCRIPT:'
            try:
                _sys.stdout.flush()
                _sys.stderr.flush()
                with open(_stdout_capture_path, 'r',
                          errors='replace') as _cap:
                    _captured = _cap.read()
                if _captured.strip():
                    import json as _json
                    import re as _re
                    _script_outputs = {}
                    # Split on markers, keeping the marker content as keys
                    _parts = _re.split(
                        r'^' + _re.escape(_MARKER_PREFIX)
                        + r'(.+?)__$',
                        _captured, flags=_re.MULTILINE)
                    # _parts = [pre, name1, body1, name2, body2, ...]
                    # Pre-marker output (index 0)
                    _pre = _parts[0].strip()
                    if _pre:
                        _script_outputs[''] = _pre
                    # Paired (name, body) from index 1 onward
                    for _i in range(1, len(_parts) - 1, 2):
                        _pkg = _parts[_i]
                        _body = _parts[_i + 1].strip()
                        if _body:
                            if _pkg in _script_outputs:
                                _script_outputs[_pkg] += '\n' + _body
                            else:
                                _script_outputs[_pkg] = _body
                    _script_errs = list(self._script_error_packages)
                    if _script_outputs or _script_errs:
                        self._send_msg(pipe_state, QueueProgressMessage(
                            msg_type='scriptlet_output',
                            scriptlet_output=_json.dumps(_script_outputs) if _script_outputs else '',
                            script_errors=_script_errs,
                        ))
                    else:
                        # Markers only, no actual output — skip
                        pass
            except OSError:
                pass
            finally:
                try:
                    os.unlink(_stdout_capture_path)
                except OSError:
                    pass

            # Signal queue complete
            self._send_msg(pipe_state, QueueProgressMessage(msg_type='queue_done'))
            if not pipe_state['closed']:
                try:
                    write_file.flush()
                    write_file.close()
                except (BrokenPipeError, OSError):
                    pass

            # Clean up async progress file
            if progress_file_state:
                _cleanup_async_progress()

            # Redirect stderr now that triggers are done
            # (stdout was already redirected at child start)
            if pipe_state['closed']:
                try:
                    devnull = os.open(os.devnull, os.O_WRONLY)
                    os.dup2(devnull, 2)
                    os.close(devnull)
                except OSError:
                    pass

            _log_background(f"Queue complete: {len(self.operations)} operations")
            lock.release()
            os._exit(0)

        except Exception as e:
            _set_background_error(f"Queue error: {e}")
            if progress_file_state:
                _update_async_progress(progress_file_state,
                                       error=str(e))
            self._send_msg(pipe_state, QueueProgressMessage(
                msg_type='queue_error',
                error=str(e),
            ))
            try:
                if not pipe_state['closed']:
                    write_file.close()
            except Exception:
                pass
            lock.release()
            os._exit(1)

    def _store_readmes_in_db(self, op: QueuedOperation):
        """Store README messages in the database for later retrieval.

        Called from the child process after a successful install operation.
        This enables ``urpm readme`` to display README messages from past
        transactions, regardless of sync/async mode.
        """
        readme_data = self._collect_readme_messages(op)
        if not readme_data:
            return
        try:
            import time as _time
            from .database import PackageDatabase
            db = PackageDatabase()
            conn = db._get_connection()
            # Get the most recent transaction ID
            cursor = conn.execute(
                "SELECT id FROM history ORDER BY id DESC LIMIT 1"
            )
            row = cursor.fetchone()
            if not row:
                return
            txn_id = row[0]
            for msg in readme_data:
                conn.execute(
                    """INSERT INTO transaction_readmes
                       (transaction_id, package_name, readme_type, content,
                        created_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    (txn_id, msg['package'], 'generic', msg['content'],
                     int(_time.time()))
                )
            conn.commit()
            _log_background(f"Stored {len(readme_data)} README(s) in DB")
        except Exception as e:
            _log_background(f"README DB storage error: {e}")

    def _collect_readme_messages(self, op: QueuedOperation) -> list:
        """Collect README.urpmi messages after a successful transaction.

        Called from the child process where installed files are guaranteed
        to be on disk.

        Args:
            op: The completed operation (uses ``op.actions`` for README filtering).

        Returns:
            List of dicts with 'package' and 'content' keys.
        """
        if not op.actions:
            _log_background("README: no actions on op")
            return []
        try:
            from .readme import collect_readme_messages
            msgs = collect_readme_messages(op.actions, root=self.root)
            _log_background(f"README: collected {len(msgs)} messages from {len(op.actions)} actions")
            return [
                {'package': m.package, 'content': m.content}
                for m in msgs
            ]
        except Exception as e:
            _log_background(f"README collection error: {e}")
            return []

    # ── Install helpers (used by _execute_install) ────────────────────
    #
    # The four helpers below split the ~470-line ``_execute_install`` into
    # its natural phases: build the rpm ts, check deps, filter benign
    # problems, and send the pipe op_done.  The callback closure stays
    # inline in ``_execute_install`` because it needs closure over per-op
    # counters (packages_done, extraction_errors, current_pkg_name, ...)
    # that would be awkward to pass around explicitly.

    def _build_rpm_ts(
        self,
        op: 'QueuedOperation',
        rpm_paths: list,
        erase_names: list,
        open_fds: dict,
    ) -> Tuple[Optional['rpm.TransactionSet'], List[str]]:
        """Build the RPM ``TransactionSet`` for an install op.

        Adds each RPM path as an install, adds each ``erase_names``
        entry as an erase in the SAME transaction (needed to handle
        obsoletes atomically).  Populates ``open_fds`` so the caller
        can close any leftover FD after ``ts.run()``.

        Returns ``(ts, [])`` on success or ``(None, errors)`` if a
        header could not be read from one of the RPMs.

        Fills ``self._name_by_path`` on the way.  The rpm callback
        identifies packages by the path handed to ``addInstall``, and
        the header read here is the only place where that path and the
        package's name are both in hand.  The name, not the NEVRA, is
        what travels: it needs no agreement on how to spell an epoch
        between the planner and rpm, and it is enough to attach a
        reason to a history row.
        """
        import rpm
        import sys

        self._name_by_path = {}
        ts = rpm.TransactionSet(self.root or '/')
        if op.verify_signatures:
            ts.setVSFlags(0)
        else:
            ts.setVSFlags(rpm._RPMVSF_NOSIGNATURES)

        errors: List[str] = []
        for path in rpm_paths:
            try:
                fd = os.open(str(path), os.O_RDONLY)
                try:
                    hdr = ts.hdrFromFdno(fd)
                    ts.addInstall(hdr, str(path), 'u')
                    self._name_by_path[str(path)] = _header_name(hdr)
                    if DEBUG_EXECINSTALL:
                        _debug_write(f"[install] added: {Path(path).name}")
                finally:
                    os.close(fd)
            except (rpm.error, OSError) as e:
                # ``OSError`` matters as much as ``rpm.error`` here :
                # ``os.open`` on a cached .rpm that no longer exists
                # raises ``FileNotFoundError``, not ``rpm.error``.  That
                # is the normal state on ``--resume``, where the payload
                # of already-installed packages has been purged batch by
                # batch — so the one path that most needs a clean error
                # was the one escaping this handler entirely.
                print(f"[_execute_install] ERROR adding {path}: {e}",
                      file=sys.stderr)
                sys.stderr.flush()
                errors.append(f"{Path(path).name}: {e}")
                return None, errors

        # Erase entries for obsoleted packages (single-transaction guarantee).
        for name in erase_names:
            mi = ts.dbMatch('name', name)
            for hdr in mi:
                ts.addErase(hdr)
                _log_background(f"Adding erase to transaction: {name}")
                break  # Only the first match — same behaviour as before.

        return ts, []

    def _check_deps(
        self,
        ts: 'rpm.TransactionSet',
        rpm_paths: list,
    ) -> Tuple[List[str], Set[str]]:
        """Run ``ts.check()``: fatal dependency errors, and who else asked.

        Distinguishes between missing deps of the NEW packages we are
        installing (fatal, aborts the install) and missing deps of OLD
        packages being replaced.  Empty error list = all clear.

        The second half of the answer is the set of *installed* package
        names rpm named here, taken from the structured tuple rather
        than from any sentence.  It is what lets
        :meth:`_filter_problems` tell a genuine refusal from a split
        transaction: rpm repeats those packages when it refuses, and
        names them only in prose at that point.  Collected here because
        this is where the bindings still answer in fields.
        """
        import sys

        if DEBUG_EXECINSTALL:
            _debug_write("[install] checking dependencies...")

        unresolved = ts.check()
        if not unresolved:
            if DEBUG_EXECINSTALL:
                _debug_write("[install] dependencies OK")
            return [], set()

        # ts.check() returns tuples of ((N, V, R), (depN, depV), flags, ...).
        new_names = {Path(p).name.rsplit('-', 2)[0] for p in rpm_paths}
        fatal, warned = [], []
        for prob in unresolved:
            pkg_name = prob[0][0] if isinstance(prob[0], tuple) else str(prob[0])
            if pkg_name in new_names:
                fatal.append(prob)
            else:
                warned.append(prob)

        installed_askers = {
            prob[0][0] if isinstance(prob[0], tuple) else str(prob[0])
            for prob in warned
        }

        if warned:
            print(f"[_execute_install] scriptlet deps (ignored): {warned}",
                  file=sys.stderr)
            sys.stderr.flush()

        if not fatal:
            if DEBUG_EXECINSTALL:
                _debug_write("[install] dependencies OK")
            return [], installed_askers

        from urpm.core.resolution.diagnose import (
            format_dependency_issue,
            from_rpmlib_tuple,
        )
        print(f"[_execute_install] unresolved deps: {fatal}", file=sys.stderr)
        sys.stderr.flush()
        return [
            format_dependency_issue(from_rpmlib_tuple(prob))
            for prob in fatal
        ], installed_askers

    @staticmethod
    def _problem_type(problem):
        """The rpm problem type, read rather than matched in prose.

        ``ts.run`` answers either an object carrying ``type`` or, with
        the bindings shipped here, a ``(message, (type, dep, flags))``
        tuple.  Both spellings are read for the number; neither is
        guessed from the sentence, which is written for a human and
        translated.
        """
        if isinstance(problem, tuple) and len(problem) > 1:
            detail = problem[1]
            if isinstance(detail, tuple) and detail:
                return detail[0]
        return getattr(problem, 'type', None)

    def _erased_later_in_queue(self, op: 'QueuedOperation') -> Set[str]:
        """Which packages a later operation of this queue will erase.

        Operations are searched by identity, not equality: two
        operations of a split transaction can hold equal fields.
        """
        position = next((i for i, queued in enumerate(self.operations)
                         if queued is op), None)
        if position is None:
            return set()
        return {
            str(target)
            for later in self.operations[position + 1:]
            if later.op_type == OperationType.ERASE
            for target in later.targets
        }

    def _filter_problems(
        self,
        problems: list,
        op: 'QueuedOperation',
        installed_askers: Set[str] = frozenset(),
    ) -> list:
        """Filter benign RPM problems into an empty list.

        Two rules:

        - For **upgrade** ops, ``"is already installed"`` problems are
          benign -- rpm reports it when a package we asked to upgrade
          was already at the target version.
        - ``"is needed by (installed)"`` is benign when we split a
          transaction, and only when the packages still asking are the
          very ones a later operation is going to erase.  rpm does not
          merely report such a problem, it refuses the transaction: an
          upgrade that broke an installed package's scriptlet
          requirement installed nothing and was announced a success,
          with the count of packages asked for.  Measured on the
          ordering-scriptlets fixtures, where ``a-1`` provides
          ``/bin/a``, ``a-2`` does not, and the installed
          ``requires_preun-1`` needs it: ``ts.run`` answers
          « /bin/a is needed by (installed) requires_preun-1-1 » and
          leaves the database untouched.

          Counting the later erases instead of naming them is not
          enough, and that is the second half of the fix.  An upgrade
          that also sweeps orphans queues exactly that shape -- install
          first, ``orphan_cleanup`` after (see
          :func:`urpm.core.operations`) -- and an orphan is by
          definition a package nothing needs any more, so it is never
          the one standing in the way.  Any upgrade with a sweep would
          have swallowed a genuine refusal again.

          *installed_askers* is what :meth:`_check_deps` read out of
          ``ts.check()``'s structured answer before the transaction
          ran.  Left empty -- ``--force``, ``--nodeps``, or no check at
          all -- nothing is exempted, which is the safe way round.

        What the operator should get instead of a refusal, when the
        package that stands in the way is itself upgradable, is a
        question for the resolver rather than for this filter: the plan
        handed down here named one package, and rpm cannot carry it out
        alone.

        Returns the residual problem list (empty if everything was
        filtered out).
        """
        import rpm
        # Upgrade-specific benign filter.
        if op.operation_id == "upgrade":
            filtered = []
            for p in problems:
                msg = str(p) if isinstance(p, str) else (
                    p[0] if isinstance(p, tuple) else str(p))
                if "is already installed" not in msg:
                    filtered.append(p)
                else:
                    _log_background(f"NOTE: {msg} (ignored for upgrade)")
            problems = filtered
            if not problems:
                return []

        # Shared filter: "is needed by (installed)" is a split-transaction
        # artefact when, and only when, the split is real -- that is, when
        # every package still asking is one a later operation erases.
        erased_later = self._erased_later_in_queue(op)
        the_split_explains_it = bool(installed_askers) and (
            installed_askers <= erased_later)
        remaining = []
        for p in problems:
            msg = str(p) if isinstance(p, str) else (
                p[0] if isinstance(p, tuple) else str(p))
            # The type says « an unmet requirement », the sentence says
            # whose: rpm marks an *installed* requester that way and
            # exposes it nowhere else, so the number and the words each
            # answer the half they can.
            unmet = self._problem_type(p) == rpm.RPMPROB_REQUIRES
            if unmet and "is needed by (installed)" in msg:
                if the_split_explains_it:
                    _log_background(
                        f"NOTE: {msg} (ignored, erase of "
                        f"{', '.join(sorted(installed_askers))} queued)")
                    continue
                _log_background(
                    f"Transaction refused by rpm, nothing was installed: {msg}")
            remaining.append(p)
        return remaining

    def _install_done_message(self, op: QueuedOperation,
                              elements_done: int,
                              elements_total: int) -> QueueProgressMessage:
        """The message that marks the end of the extractions.

        It carries two things the parent cannot obtain later, and for
        the same reason: under smart sync the parent releases at the
        next phase and never reads ``op_done``.

        The READMEs, which is why this message was introduced.  And
        what rpm was asked to do, which is what lets the parent judge
        each package against the rpmdb and write the history.  Without
        it ``record_action_outcomes`` has nothing to judge, every
        planned row stays ``planned``, and since the post-operation
        rules match on ``done`` none of them can fire at all.

        Sent even when there is no README to carry: that condition used
        to gate the whole message, so a transaction without one told
        the parent nothing.  A path that ran no transaction leaves the
        attempt lists empty, which is what tells the parent to leave
        the history alone -- a ``--test`` looks exactly like that.
        """
        return QueueProgressMessage(
            msg_type='progress',
            operation_id=op.operation_id,
            name='',
            # Extractions are done, erases may not be : report where we
            # actually are, not a 100% the transaction has not reached.
            current=elements_done,
            total=elements_total,
            phase='install_done',
            readme_messages=self._collect_readme_messages(op),
            attempted=sorted(self._name_by_path.values()),
            attempted_erases=sorted(self._erased_names),
            callback_reasons=dict(self._callback_reasons),
        )

    def _finalize_success_pipe(
        self,
        op: 'QueuedOperation',
        pipe_state: dict,
        total: int,
        new_rpmnew_files: list,
    ) -> None:
        """Send ``op_done`` for a successful install over the pipe.

        Collects README messages, wraps the ``QueueProgressMessage``
        write in the same BrokenPipeError guard the pipe-safe sends
        already do elsewhere.  Called from every install success path
        (upgrade-only-already-installed, needed-by-installed only,
        clean success) so those three branches no longer duplicate
        the ``pipe_state['file'].write(...); flush()`` dance.

        ``attempted`` and the callback reasons ride along: this message
        is the first ``op_done`` the parent sees for an install, and on
        the paths that never ran a transaction both are empty, which is
        what tells the parent to leave the history alone.
        """
        readme_data = self._collect_readme_messages(op)
        if pipe_state['closed']:
            return
        try:
            pipe_state['file'].write(QueueProgressMessage(
                msg_type='op_done',
                operation_id=op.operation_id,
                count=total,
                rpmnew_files=new_rpmnew_files,
                readme_messages=readme_data,
                attempted=sorted(self._name_by_path.values()),
                callback_reasons=dict(self._callback_reasons),
            ).to_json() + "\n")
            pipe_state['file'].flush()
        except (BrokenPipeError, OSError):
            pipe_state['closed'] = True

    def _execute_install(
        self,
        op: QueuedOperation,
        pipe_state: dict,
        async_progress: dict = None,
    ) -> Tuple[bool, int, List[str], List[str]]:
        """Execute an install operation.

        Sends enriched progress messages via pipe (sync mode) or writes
        to the async progress file (async mode).  Handles all RPM callbacks
        including INST_PROGRESS and SCRIPT_START.

        Args:
            op: The operation to execute.
            pipe_state: Dict with 'closed' bool and 'file' write handle.
            async_progress: Async progress file state (None in sync mode).

        Returns:
            Tuple of (success, count, errors, rpmnew_files).
        """
        import rpm
        import sys

        rpm_paths = op.targets
        erase_names = getattr(op, 'erase_names', [])

        if DEBUG_EXECINSTALL:
            _debug_write(f"[install] root={self.root} paths={len(rpm_paths)} noscripts={op.noscripts}")

        # Build the rpm ts (adds installs + erases in one shot).
        open_fds: dict = {}
        ts, build_errors = self._build_rpm_ts(op, rpm_paths, erase_names, open_fds)
        if ts is None:
            return False, 0, build_errors, []

        if DEBUG_EXECINSTALL:
            _debug_write(f"[install] built ts with {len(rpm_paths)} packages")

        # Dep check (skipped in --force or --nodeps modes).  ``--nodeps``
        # is the ``rpm -i --nodeps`` semantic: the caller has stated
        # explicitly that dependency satisfaction is their problem, so
        # bailing out here would be surprising after a successful
        # extraction.
        # Who else was still asking for something, read while the
        # bindings still answer in fields.  Needed much further down, by
        # ``_filter_problems``, to tell a split transaction from a
        # refusal.  Empty when the check did not run, and that is what
        # makes the unchecked modes exempt nothing.
        installed_askers: Set[str] = set()
        if not op.force and not op.nodeps:
            dep_errors, installed_askers = self._check_deps(ts, rpm_paths)
            if dep_errors:
                return False, 0, dep_errors, []

        ts.order()
        if DEBUG_EXECINSTALL:
            _debug_write("[install] transaction ordered")

        # Deep diagnostic (opt-in via ``URPM_DUP_DIAG=1``) : dump the
        # ordered transaction so post-mortem tooling can tell whether
        # rpm.ts marked implicit erase-old for each addInstall('u').
        try:
            from . import _dup_diag as _dupd
            _dupd.dump_transaction_set(
                "tx", "pre_run", ts)
        except Exception:  # noqa: BLE001
            pass

        if op.test:
            # Nothing was committed, so nothing may be judged.  The
            # map was filled while building the transaction; clearing
            # it is what stops the parent from reading the rpmdb,
            # finding none of these packages, and marking every
            # planned row failed after a dry run.
            self._name_by_path = {}
            return True, len(rpm_paths), [], []

        # RPM callback state machine
        #
        # ts.run() fires callbacks in four phases (from trace analysis):
        #
        #   1. VERIFY:  VERIFY_START → per-pkg [VERIFY_PROGRESS, OPEN, CLOSE] → VERIFY_STOP
        #               OPEN/CLOSE here are for header verification — NOT real installs.
        #               amount=0, total=0 on OPEN/CLOSE during this phase.
        #
        #   2. PREPARE: TRANS_START → TRANS_PROGRESS 0..N → TRANS_STOP
        #               Transaction element ordering.
        #
        #   3. INSTALL: per-pkg [OPEN → ELEM_PROGRESS(index, total)
        #                        → INST_START → INST_PROGRESS flood → INST_STOP → CLOSE
        #                        → SCRIPT_START %post → SCRIPT_STOP]
        #               ELEM_PROGRESS is the reliable package counter (0-based index).
        #               %post scripts run INTERLEAVED with extractions (after each pkg).
        #
        #   4. POSTTRANS + FILE TRIGGERS: SCRIPT_START/STOP pairs.
        #               Fires AFTER all packages are extracted and their %post ran.
        #               key = triggering package name (e.g. "shared-mime-info").
        #               This is often the slowest phase (e.g. 39s for shared-mime-info).
        #
        # Two counters, because two questions are being asked and they
        # had been collapsed into one.
        #
        # ``packages_done`` / ``total`` : *extractions*.  Drives the
        # README collection, which must fire once every payload is on
        # disk and before the triggers start — it has nothing to do with
        # how many elements the transaction holds.
        #
        # ``elements_done`` / ``elements_total`` : *everything rpm will
        # do*, installs and erases alike.  This is what the progress bar
        # reports against.  Measured against real rpm : ELEM_PROGRESS
        # carries exactly this total (2 installs + 1 erase → total=3),
        # so the two agree by construction.
        #
        # Collapsing them froze the bar for the whole erase phase — a
        # single stall at the very end while erases were batched there,
        # but one stall per batch as soon as they are interleaved.
        total = len(rpm_paths)
        packages_done = [0]       # Unique packages with extraction complete
        elements_total = len(rpm_paths) + len(erase_names or [])
        # What the total accounts for, so the callback can tell an erase
        # we planned from one rpm performs on its own while upgrading.
        planned_erases = set(erase_names or [])
        elements_done = [0]       # Installs *and* erases completed
        seen_paths = set()        # Paths already counted (dedup multi-installed)
        seen_erases = set()       # Erase names already counted
        # Diagnostic : capture t0 per active scriptlet so SCRIPT_STOP can
        # emit its duration.  Key = ``(script_name, script_type)`` so two
        # scriptlets on the same package (e.g. %post + %posttrans) don't
        # collide.
        script_timings: dict = {}
        # Diagnostic : track per-package callback events so post-run we
        # can tell which packages rpm silently skipped (INST_START never
        # fired, or fired without matching INST_STOP).  Keys are the
        # ``key`` argument the callback receives (the rpm path from
        # ``addInstall``).
        pkg_callback_seen: dict = {
            "inst_start": set(),
            "inst_stop": set(),
            "verify_start": set(),
            "verify_stop": set(),
            "cpio_error": set(),
            "unpack_error": set(),
            "inst_open": set(),
            "inst_close": set(),
        }
        # Payload extraction failures do NOT show up in the ``problems``
        # list returned by ts.run() — that list stays EMPTY for them.  They
        # only surface through the callback, via ``UNPACK_ERROR`` (what
        # rpm 4.20 fires for « unpacking of archive failed on file X ») or
        # ``CPIO_ERROR``.  The list tracks *which* packages failed so the
        # returned error is actionable.  Checked right after ts.run(); an
        # empty list still means "no extraction problems".
        extraction_errors: list = []
        current_pkg_name = ['']
        in_verify = [True]        # True until VERIFY_STOP fires

        def _send_progress(**kwargs):
            """Send progress via pipe or async progress file.

            In smart sync mode the parent may close its pipe read-end
            once extraction is done.  When that happens the next write
            raises BrokenPipeError — we catch it, mark the pipe closed,
            and fall through to the async progress file so the child
            continues reporting via ``/run/urpm/transaction.json``.
            """
            nonlocal async_progress
            if not pipe_state['closed']:
                try:
                    pipe_state['file'].write(QueueProgressMessage(
                        msg_type='progress',
                        operation_id=op.operation_id,
                        **kwargs
                    ).to_json() + "\n")
                except (BrokenPipeError, OSError):
                    # Parent released (smart sync) — switch to async file
                    pipe_state['closed'] = True
                    if not async_progress:
                        async_progress = _init_async_progress({
                            'type': op.op_type.value,
                            'total': total,
                        })
            if async_progress:
                _update_async_progress(async_progress,
                                       current=kwargs.get('current', 0),
                                       current_package=kwargs.get('name', ''),
                                       phase=kwargs.get('phase', ''),
                                       script=kwargs.get('script', ''),
                                       bytes_done=kwargs.get('bytes_done', 0),
                                       bytes_total=kwargs.get('bytes_total', 0))

        # ── Debug: reverse map RPM callback reason int → name ──
        if DEBUG_TSRUN:
            _CB_NAMES = {}
            for _attr in dir(rpm):
                if _attr.startswith('RPMCALLBACK_'):
                    _CB_NAMES[getattr(rpm, _attr)] = _attr[12:]

        # Diagnostic : map callback constant -> the pkg_callback_seen key
        # to bump when that constant fires.  Kept flat so the lookup in
        # the callback stays a single ``dict.get`` — no per-call cost
        # beyond ``dict.get`` + ``set.add``.
        _diag_cb_map = {
            rpm.RPMCALLBACK_INST_START: "inst_start",
            rpm.RPMCALLBACK_INST_STOP: "inst_stop",
            rpm.RPMCALLBACK_VERIFY_START: "verify_start",
            rpm.RPMCALLBACK_VERIFY_STOP: "verify_stop",
            rpm.RPMCALLBACK_CPIO_ERROR: "cpio_error",
            rpm.RPMCALLBACK_UNPACK_ERROR: "unpack_error",
            rpm.RPMCALLBACK_INST_OPEN_FILE: "inst_open",
            rpm.RPMCALLBACK_INST_CLOSE_FILE: "inst_close",
        }

        def callback(reason, amount, total_pkg, key, client_data):
            # ── Debug logging (--debug tsrun) ──
            if DEBUG_TSRUN and reason != rpm.RPMCALLBACK_INST_PROGRESS:
                cb_name = _CB_NAMES.get(reason, f'UNKNOWN({reason})')
                pname = Path(key).name if key and '/' in str(key) else (str(key) if key else '')
                _debug_write(
                    f"CB {cb_name}: amount={amount} total_pkg={total_pkg} "
                    f"key={pname} in_verify={in_verify[0]} "
                    f"done={packages_done[0]} total={total}"
                )
            # ── Diag : record per-package callback fingerprint ──
            _diag_key_slot = _diag_cb_map.get(reason)
            if _diag_key_slot is not None and key:
                pkg_callback_seen[_diag_key_slot].add(str(key))

            # ── VERIFY phase: header signature checks ──
            if reason == rpm.RPMCALLBACK_VERIFY_START:
                in_verify[0] = True
                _send_progress(name='', current=0, total=elements_total,
                               phase='verify')
                return

            if reason == rpm.RPMCALLBACK_VERIFY_STOP:
                in_verify[0] = False
                return

            if reason == rpm.RPMCALLBACK_VERIFY_PROGRESS:
                _send_progress(name='', current=amount, total=total_pkg,
                               phase='verify')
                return

            # ── OPEN/CLOSE FILE: verify phase vs real install ──
            if reason == rpm.RPMCALLBACK_INST_OPEN_FILE:
                path = key
                fd = os.open(path, os.O_RDONLY)
                open_fds[path] = fd
                if not in_verify[0]:
                    name = Path(path).stem.rsplit('-', 2)[0] if path else ''
                    current_pkg_name[0] = name
                return fd

            if reason == rpm.RPMCALLBACK_INST_CLOSE_FILE:
                path = key
                if path in open_fds:
                    try:
                        os.close(open_fds[path])
                    except Exception:
                        pass
                    del open_fds[path]
                if not in_verify[0] and path not in seen_paths:
                    # Count each unique path once — multi-installed packages
                    # trigger OPEN/CLOSE multiple times for the same file.
                    seen_paths.add(path)
                    packages_done[0] += 1
                    elements_done[0] += 1
                    _send_progress(name=current_pkg_name[0],
                                   current=elements_done[0], total=elements_total,
                                   phase='install')
                    # All packages extracted — collect READMEs now, before
                    # triggers start.  In smart sync the parent releases at
                    # the first SCRIPT_START; sending readmes here ensures
                    # the parent has them before breaking out of the loop.
                    if packages_done[0] == total and not pipe_state['closed']:
                        try:
                            pipe_state['file'].write(
                                self._install_done_message(
                                    op, elements_done[0], elements_total,
                                ).to_json() + "\n")
                        except (BrokenPipeError, OSError):
                            pipe_state['closed'] = True
                return

            # ── ELEM_PROGRESS: fires at start of each pkg (install + erase) ──
            # RPM's amount/total_pkg here count ALL elements (installs + erases),
            # which conflicts with our install-only packages_done/total counters.
            # Only use this to track the current package name.
            if reason == rpm.RPMCALLBACK_ELEM_PROGRESS:
                if not in_verify[0]:
                    name = Path(key).stem.rsplit('-', 2)[0] if key else ''
                    current_pkg_name[0] = name
                    _send_progress(name=name, current=elements_done[0],
                                   total=elements_total, phase='install')
                return

            # ── INST_PROGRESS: byte-level extraction progress ──
            if reason == rpm.RPMCALLBACK_INST_PROGRESS:
                if not in_verify[0]:
                    _send_progress(name=current_pkg_name[0],
                                   current=elements_done[0], total=elements_total,
                                   phase='install',
                                   bytes_done=amount,
                                   bytes_total=total_pkg)
                return

            # ── Payload extraction error ──
            # Both constants must be handled.  Modern rpm (4.20) reports a
            # failed payload extraction through ``UNPACK_ERROR`` — the
            # « unpacking of archive failed on file X » message — and only
            # falls back to ``CPIO_ERROR`` for older/other failure classes.
            # Listening to ``CPIO_ERROR`` alone left the common case
            # (a directory/symlink type conflict, e.g. ``filesystem``'s
            # UsrMove links landing on real directories left by an earlier
            # ``--noscripts`` pass) completely undetected : rpm returns an
            # EMPTY ``problems`` list for it, so the transaction was
            # reported as a full success while the package was absent from
            # the rpmdb.
            if reason in (rpm.RPMCALLBACK_UNPACK_ERROR,
                          rpm.RPMCALLBACK_CPIO_ERROR):
                extraction_errors.append(str(key))
                _log_background(f"Payload extraction error: {key}")
                return

            # ── TRANS_START/PROGRESS/STOP: transaction preparation ──
            if reason == rpm.RPMCALLBACK_TRANS_START:
                _send_progress(name='', current=0, total=elements_total,
                               phase='prepare')
                return

            if reason == rpm.RPMCALLBACK_TRANS_PROGRESS:
                _send_progress(name='', current=amount, total=total_pkg,
                               phase='prepare')
                return

            if reason == rpm.RPMCALLBACK_TRANS_STOP:
                _log_background(f"Transaction preparation complete: {total} packages")
                return

            # ── UNINST_START/STOP/PROGRESS: obsolete packages removed
            # inline during an install transaction (upgrade → old
            # version erased after the new one lands).  Mirror the
            # pattern from ``_execute_erase`` so the display + async
            # progress track the removal in real time
            # (SPEC_DISTUPGRADE §3.A TA.1).
            if reason == rpm.RPMCALLBACK_UNINST_START:
                erase_name = key if isinstance(key, str) else str(key)
                current_pkg_name[0] = erase_name
                _send_progress(name=erase_name,
                               current=elements_done[0], total=elements_total,
                               phase='erase')
                return

            if reason == rpm.RPMCALLBACK_UNINST_STOP:
                # An erase completing advances the bar exactly like an
                # extraction : both are elements rpm has finished with.
                #
                # Only the erases we *asked* for, though.  rpm also
                # fires UNINST_STOP for the old version it drops when
                # upgrading a package in 'u' mode, and those are not in
                # ``elements_total`` — they are the other half of an
                # install already counted.  Counting them made Tx A
                # reach 22/11 on a plan of eleven upgrades, and the
                # widget rendered a bar twice its own width that pushed
                # the counter off the screen.
                #
                # Deduped on name too: a package matched by several
                # dbMatch rows would otherwise be counted twice.
                erased = current_pkg_name[0]
                if erased and erased in planned_erases \
                        and erased not in seen_erases:
                    seen_erases.add(erased)
                    elements_done[0] += 1
                _send_progress(name=current_pkg_name[0],
                               current=elements_done[0], total=elements_total,
                               phase='erase')
                return

            if reason == rpm.RPMCALLBACK_UNINST_PROGRESS:
                _send_progress(name=current_pkg_name[0],
                               current=elements_done[0], total=elements_total,
                               phase='erase',
                               bytes_done=amount,
                               bytes_total=total_pkg)
                return

            # ── SCRIPT_START/STOP: scriptlets and file triggers ──
            # ``amount`` carries the RPMTAG_* of the current scriptlet
            # (empirically verified in mga10-64 : 1023=%pre, 1024=%post,
            # 1025=%preun, 1026=%postun, 1151=%pretrans, 1152=%posttrans,
            # 5103=%preuntrans, 5104=%postuntrans, 1065=%trigger*).
            # Propagated to the parent via ``script_type`` so §3.C
            # sanitizer + Phase C DB writes can label the row correctly.
            if reason == rpm.RPMCALLBACK_SCRIPT_START:
                script_name = _clean_script_key(key)
                # Inject marker for per-package output grouping (direct fd write,
                # no sys.stdout interaction, no interference with RPM).
                try:
                    os.write(self._capture_fd,
                             f"__URPM_SCRIPT:{script_name}__\n".encode())
                except OSError:
                    pass
                _send_progress(name=script_name,
                               current=elements_done[0], total=elements_total,
                               phase='script', script=script_name,
                               script_type=int(amount or 0))
                # Diag : timestamp when this scriptlet starts.
                try:
                    import time as _t
                    script_timings[(script_name, int(amount or 0))] = _t.monotonic()
                except Exception:  # noqa: BLE001
                    pass
                return

            if reason == rpm.RPMCALLBACK_SCRIPT_STOP:
                script_name = _clean_script_key(key)
                _send_progress(name=script_name,
                               current=elements_done[0], total=elements_total,
                               phase='script_done', script=script_name,
                               script_type=int(amount or 0))
                # Diag : emit duration.
                try:
                    import time as _t
                    from . import _dup_diag as _dupd
                    key_t = (script_name, int(amount or 0))
                    t0 = script_timings.pop(key_t, None)
                    if t0 is not None and _dupd.is_enabled():
                        _dupd.emit("tx-scripts", "script_done", {
                            "pkg": script_name,
                            "script_type": int(amount or 0),
                            "duration_s": round(_t.monotonic() - t0, 3),
                            "current": packages_done[0],
                            "total": total,
                        })
                except Exception:  # noqa: BLE001
                    pass
                return

            if reason == rpm.RPMCALLBACK_SCRIPT_ERROR:
                script_name = _clean_script_key(key)
                _log_background(f"Scriptlet error: {script_name}")
                self._script_error_packages.add(script_name)
                try:
                    from . import _dup_diag as _dupd
                    _dupd.emit("tx-scripts", "script_error", {
                        "pkg": script_name,
                        "script_type": int(amount or 0),
                        "current": packages_done[0],
                        "total": total,
                    })
                except Exception:  # noqa: BLE001
                    pass
                return

        ts.setProbFilter(_install_prob_filter(op))

        # Set transaction flags (noscripts for chroot/container builds)
        if op.noscripts:
            ts.setFlags(rpm.RPMTRANS_FLAG_NOSCRIPTS)
            _log_background("Skipping pre/post scripts (--noscripts)")

        # Run transaction
        if DEBUG_EXECINSTALL:
            _debug_write(f"[install] calling ts.run() with {total} packages")
        _log_background(f"Starting install: {total} packages")

        # Track .rpmnew files created during this transaction
        rpmnew_before = _list_rpmnew_files(self.root or "/")
        _sampler = None
        try:
            from . import _dup_diag as _dupd
            _dupd.snapshot_rpmdb("tx-pre-run")
            _dupd.emit("tx", "ts_run_start",
                       {"n_packages": total, "op_type": op.op_type.value})
            _sampler = _dupd.MetricsSampler("tx", interval_s=10.0).start()
        except Exception:  # noqa: BLE001
            pass
        problems = ts.run(callback, '')
        rpmnew_after = _list_rpmnew_files(self.root or "/")
        new_rpmnew_files = list(rpmnew_after - rpmnew_before)

        # Why rpm looks unhappy about a package, by name, for the
        # parent to attach to a history row.  This is not the verdict:
        # rpm fires INST_STOP even when the payload failed to extract,
        # so only the rpmdb can say what landed.  It is the reason that
        # turns a bare « absent » into something actionable, and the
        # order below is from most to least specific.
        self._callback_reasons = {}
        for phase, reason in (("inst_start", "never-started"),
                              ("inst_stop", "started-without-finishing")):
            missing = {str(p) for p in rpm_paths} - pkg_callback_seen[phase]
            for path in missing:
                self._callback_reasons.setdefault(
                    self._name_by_path.get(path, path), reason)
        for phase in ("cpio_error", "unpack_error"):
            for path in pkg_callback_seen[phase]:
                self._callback_reasons[
                    self._name_by_path.get(str(path), str(path))] = \
                    phase.replace("_", "-")

        try:
            if _sampler is not None:
                _sampler.stop()
            from . import _dup_diag as _dupd
            _dupd.snapshot_rpmdb("tx-post-run")
            _dupd.dump_ts_problems("tx", "post_run_problems", problems)
            planned_set = {str(p) for p in rpm_paths}
            inst_started = pkg_callback_seen["inst_start"]
            inst_stopped = pkg_callback_seen["inst_stop"]
            skipped_never_started = sorted(planned_set - inst_started)
            skipped_no_stop = sorted(inst_started - inst_stopped)
            _dupd.emit("tx", "ts_run_end", {
                "extraction_errors": list(extraction_errors),
                "script_error_packages":
                    sorted(self._script_error_packages),
                "new_rpmnew_files": new_rpmnew_files,
                "problems_count": len(problems) if problems else 0,
                "pending_scripts_at_end": [
                    {"pkg": k[0], "script_type": k[1]}
                    for k in script_timings
                ],
                "planned_count": len(planned_set),
                "inst_start_count": len(inst_started),
                "inst_stop_count": len(inst_stopped),
                "verify_start_count": len(pkg_callback_seen["verify_start"]),
                "verify_stop_count": len(pkg_callback_seen["verify_stop"]),
                "cpio_error_count": len(pkg_callback_seen["cpio_error"]),
                "skipped_never_started_count": len(skipped_never_started),
                "skipped_never_started_sample": skipped_never_started[:100],
                "skipped_no_stop_count": len(skipped_no_stop),
                "skipped_no_stop_sample": skipped_no_stop[:100],
                "cpio_error_sample": sorted(
                    pkg_callback_seen["cpio_error"])[:50],
            })
        except Exception:  # noqa: BLE001
            pass

        if DEBUG_EXECINSTALL:
            _debug_write(f"[install] ts.run() returned: problems={problems}")
            if new_rpmnew_files:
                _debug_write(f"[install] new .rpmnew files: {new_rpmnew_files}")

        # Clean up any remaining FDs
        for fd in open_fds.values():
            try:
                os.close(fd)
            except Exception:
                pass

        # CPIO extraction failures don't surface in ``problems`` -- they
        # only fire through the callback.  If we recorded any, the chroot
        # is corrupt (files missing, rpmdb out of sync) even when rpm
        # itself thinks the transaction succeeded.  Fail loudly rather
        # than let a broken image ship declaring success -- that was the
        # exact silent-lie bug this branch was written to prevent.
        if extraction_errors:
            _log_background(
                f"Transaction failed: CPIO extraction error on "
                f"{len(extraction_errors)} package(s): "
                f"{', '.join(extraction_errors)}"
            )
            errors = [
                f"CPIO extraction failed for {pkg} "
                f"(chroot files missing, install did not complete)"
                for pkg in extraction_errors
            ]
            return False, packages_done[0], errors, new_rpmnew_files

        if problems:
            residual = self._filter_problems(problems, op, installed_askers)
            if not residual:
                _log_background(
                    f"Install completed: {total} packages "
                    f"(all ts.run() problems were benign)"
                )
                self._finalize_success_pipe(
                    op, pipe_state, total, new_rpmnew_files,
                )
                return True, total, [], new_rpmnew_files
            _log_background(f"Transaction failed: {residual}")
            return False, packages_done[0], [str(p) for p in residual], new_rpmnew_files

        _log_background(f"Transaction completed: {total} packages")
        self._finalize_success_pipe(op, pipe_state, total, new_rpmnew_files)
        return True, total, [], new_rpmnew_files

    def _execute_erase(
        self,
        op: QueuedOperation,
        pipe_state: dict,
        async_progress: dict = None,
    ) -> Tuple[bool, int, List[str]]:
        """Execute an erase operation.

        Args:
            op: The operation to execute.
            pipe_state: Dict with 'closed' bool and 'file' write handle.
            async_progress: Async progress file state (None in sync mode).
        """
        import rpm

        package_names = op.targets
        errors = []

        ts = rpm.TransactionSet(self.root or '/')
        ts.setVSFlags(rpm._RPMVSF_NOSIGNATURES)

        found = []
        for name in package_names:
            mi = ts.dbMatch('name', name)
            for hdr in mi:
                found.append((name, hdr))
                ts.addErase(hdr)
                break

        if not found:
            errors.append("No packages found to erase")
            return False, 0, errors

        if not op.force:
            unresolved = ts.check()
            if unresolved:
                # Render through the shared formatter the install path
                # already uses, instead of letting the raw rpmlib tuple
                # reach the screen:
                #   (('dhcp-client', '3:4.4.3P1', '7.mga10'),
                #    ('dhcp-common', '3:4.4.3P1-7.mga10'), 8, None, 0)
                # Falls back to the tuple if a future rpm changes its
                # shape: an ugly message beats losing the diagnosis.
                from .resolution.diagnose import (
                    format_dependency_issue,
                    from_rpmlib_erase_tuple,
                )
                errors = []
                for prob in unresolved:
                    try:
                        errors.append(format_dependency_issue(
                            from_rpmlib_erase_tuple(prob)))
                    except Exception:
                        errors.append(f"Dependency: {prob}")
                return False, 0, errors

        ts.order()

        if op.test:
            return True, len(found), []

        # Past the dry-run gate: rpm is about to be asked to remove
        # these, so the parent may judge the matching history rows.
        # Announced here rather than above for exactly that reason.
        self._erased_names = [name for name, _hdr in found]

        total = len(found)
        completed = [0]
        current_erase_name = ['']

        def _erase_pipe_write(msg_json: str):
            """Write to pipe, catching BrokenPipeError (parent released)."""
            if pipe_state['closed']:
                return
            try:
                pipe_state['file'].write(msg_json + "\n")
            except (BrokenPipeError, OSError):
                pipe_state['closed'] = True

        def callback(reason, amount, total_pkg, key, client_data):
            if reason == rpm.RPMCALLBACK_UNINST_START:
                name = key if isinstance(key, str) else str(key)
                current_erase_name[0] = name
                _erase_pipe_write(QueueProgressMessage(
                    msg_type='progress',
                    operation_id=op.operation_id,
                    name=name,
                    current=completed[0],
                    total=total,
                    phase='erase',
                ).to_json())
                if async_progress:
                    _update_async_progress(async_progress,
                                           current=completed[0],
                                           current_package=name,
                                           phase='erase')

            elif reason == rpm.RPMCALLBACK_UNINST_STOP:
                completed[0] += 1
                _erase_pipe_write(QueueProgressMessage(
                    msg_type='progress',
                    operation_id=op.operation_id,
                    name=current_erase_name[0],
                    current=completed[0],
                    total=total,
                    phase='erase',
                ).to_json())
                if async_progress:
                    _update_async_progress(async_progress,
                                           current=completed[0],
                                           current_package=current_erase_name[0],
                                           phase='erase')

            elif reason == rpm.RPMCALLBACK_UNINST_PROGRESS:
                if async_progress:
                    _update_async_progress(async_progress,
                                           current=completed[0],
                                           bytes_done=amount,
                                           bytes_total=total_pkg,
                                           phase='erase')

            elif reason == rpm.RPMCALLBACK_SCRIPT_START:
                # ``amount`` = RPMTAG_* of the scriptlet, cf. install
                # branch for the full mapping (SPEC_DISTUPGRADE §3.C).
                script_name = _clean_script_key(key)
                try:
                    os.write(self._capture_fd,
                             f"__URPM_SCRIPT:{script_name}__\n".encode())
                except OSError:
                    pass
                _erase_pipe_write(QueueProgressMessage(
                    msg_type='progress',
                    operation_id=op.operation_id,
                    name=script_name,
                    current=completed[0],
                    total=total,
                    phase='script',
                    script=script_name,
                    script_type=int(amount or 0),
                ).to_json())
                if async_progress:
                    _update_async_progress(async_progress,
                                           current=completed[0],
                                           current_package=script_name,
                                           phase='script',
                                           script=script_name)

            elif reason == rpm.RPMCALLBACK_SCRIPT_STOP:
                script_name = _clean_script_key(key)
                _erase_pipe_write(QueueProgressMessage(
                    msg_type='progress',
                    operation_id=op.operation_id,
                    name=script_name,
                    current=completed[0],
                    total=total,
                    phase='script_done',
                    script=script_name,
                    script_type=int(amount or 0),
                ).to_json())
                if async_progress:
                    _update_async_progress(async_progress,
                                           current=completed[0],
                                           phase='script_done',
                                           script=script_name)

            elif reason == rpm.RPMCALLBACK_SCRIPT_ERROR:
                script_name = _clean_script_key(key)
                _log_background(f"Scriptlet error: {script_name}")
                self._script_error_packages.add(script_name)

            elif reason == rpm.RPMCALLBACK_TRANS_STOP:
                _log_background(f"Erase complete: {total} packages")

        if op.force:
            ts.setProbFilter(rpm.RPMPROB_FILTER_REPLACEPKG)

        _log_background(f"Starting erase: {total} packages")
        problems = ts.run(callback, '')

        if problems:
            errors = [str(p) for p in problems]
            return False, completed[0], errors

        return True, total, []
