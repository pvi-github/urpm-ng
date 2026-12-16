"""
SQLite database for urpm package cache

Provides fast queries on package metadata, replacing repeated parsing
of synthesis/hdlist files.
"""

import json
import sqlite3
import hashlib
import threading
import time
import weakref
from contextlib import contextmanager
from pathlib import Path
from typing import (
    Callable, Dict, List, NamedTuple, Optional, Any, Iterator, Set, Tuple,
)

# Weak registry of every ``PackageDatabase`` instance in the current
# process.  Populated by ``PackageDatabase.__init__``.  Consumed by
# fork-aware code paths (see ``transaction_queue._child_process``)
# that must invalidate parent-inherited connections in the child
# — SQLite forbids sharing an open connection across ``os.fork``.
_all_forkable_dbs: "weakref.WeakSet[PackageDatabase]" = weakref.WeakSet()

from .db import (
    MediaMixin, ServerMixin, ConstraintsMixin,
    HistoryMixin, PeerMixin, CacheMixin, AppStreamMixin,
)
# Safe at import time: rpmdb.py pulls in librpm lazily, so database.py
# stays importable on a machine without python3-rpm.
from .rpmdb import rpmdb_signature
from ..i18n import _


# ---------------------------------------------------------------------------
# RPM-semantic version collation
# ---------------------------------------------------------------------------
#
# SQLite's default TEXT collation orders strings lexicographically by code
# point. That is wrong for RPM ``version``/``release`` columns: ``"7.6.7.2"``
# sorts AFTER ``"24.2.7.2"`` lexicographically (because ``'7' > '2'``), yet
# RPM semantics put ``7.6.7.2`` strictly BEFORE ``24.2.7.2`` (numeric
# segment compare). When this discrepancy hits ``get_package()``'s
# ``ORDER BY version DESC LIMIT 1`` it silently returns the older NEVRA,
# which then breaks the orphan detector and the libsolv transaction.
#
# We fix the ordering at the storage layer by installing a custom SQLite
# collation that defers to ``rpm.labelCompare``, the same routine librpm
# itself uses to compare EVRs.

def _rpm_version_collation(a: str, b: str) -> int:
    """SQLite collation that compares EVR component strings semantically.

    Registered as ``rpm_version_compare`` on every SQLite connection
    opened by :class:`PackageDatabase`. Used to ``ORDER BY`` the
    ``epoch``, ``version`` and ``release`` columns of the ``packages``
    table using RPM's own ordering rather than ASCII lexicographic
    order. Concretely, ensures ``"24.2.7.2"`` sorts above ``"7.6.7.2"``
    (semantic numeric compare) instead of below (lex, because
    ``'7' > '2'``).

    Each call receives a single component (one of epoch/version/release)
    and wraps it as ``('', value, '')`` so ``rpm.labelCompare`` compares
    only that component. ``rpm.labelCompare`` raises
    ``ValueError("invalid version")`` on an empty version string, so we
    short-circuit empty/``None`` inputs to a simple total ordering that
    matches RPM semantics ("missing < present"). This also lets the
    collation be applied harmlessly to the (numeric) ``epoch`` column:
    SQLite skips collations on non-TEXT values, but if a NULL ever leaks
    through as a string we still behave sensibly.

    Args:
        a: Left component string (may be ``""`` or ``None``).
        b: Right component string (may be ``""`` or ``None``).

    Returns:
        Negative if ``a < b``, zero if equal, positive if ``a > b``
        (the contract SQLite expects from ``create_collation`` callbacks).
    """
    # Defensive: SQLite normally passes ``str``, but tolerate ``None``.
    a = a or ''
    b = b or ''
    if not a and not b:
        return 0
    if not a:
        return -1
    if not b:
        return 1

    import rpm  # local import: keep database.py importable without librpm
    return rpm.labelCompare(('', a, ''), ('', b, ''))


def _register_rpm_collation(conn: sqlite3.Connection) -> None:
    """Install the ``rpm_version_compare`` collation on ``conn``.

    Centralised helper so every code path that opens a fresh SQLite
    connection (main thread, thread-local pool, catastrophic migration
    fallback) gets the collation registered uniformly.
    """
    conn.create_collation('rpm_version_compare', _rpm_version_collation)


# ---------------------------------------------------------------------------
# Installed-package index
# ---------------------------------------------------------------------------

class InstalledRpm(NamedTuple):
    """One installed instance of a package, as recorded by the rpmdb.

    A package *name* is not a unique key in the rpmdb: the same name can
    be installed for several architectures at once. Hence
    :meth:`PackageDatabase._get_installed_index` maps a name to a *list*
    of these.

    Epoch is deliberately absent: every ``package_id`` the PackageKit
    backend builds uses a bare ``version-release`` string, so carrying an
    epoch here would only invite an inconsistency.
    """

    version: str
    release: str
    arch: str
    summary: str = ''


# Schema version - increment when schema changes
SCHEMA_VERSION = 41

# Extended schema with media, config, history tables
SCHEMA = """
-- Schema version tracking
CREATE TABLE IF NOT EXISTS schema_info (
    version INTEGER PRIMARY KEY
);

-- Packages table
CREATE TABLE IF NOT EXISTS packages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    media_id INTEGER,

    -- NEVRA
    name TEXT NOT NULL,
    epoch INTEGER DEFAULT 0,
    version TEXT NOT NULL,
    release TEXT NOT NULL,
    arch TEXT NOT NULL,

    -- Computed fields for fast search
    name_lower TEXT NOT NULL,
    nevra TEXT NOT NULL,

    -- Metadata
    summary TEXT,
    description TEXT,
    size INTEGER DEFAULT 0,
    group_name TEXT,
    url TEXT,
    license TEXT,
    filesize INTEGER DEFAULT 0,

    -- Source tracking
    source TEXT,  -- 'synthesis' or 'hdlist'
    pkg_hash TEXT,
    added_timestamp INTEGER,
    server_last_modified INTEGER,  -- Last-Modified from server (for replication priority)

    FOREIGN KEY (media_id) REFERENCES media(id) ON DELETE CASCADE,
    UNIQUE(nevra, media_id)
);

-- Dependencies
CREATE TABLE IF NOT EXISTS requires (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pkg_id INTEGER NOT NULL,
    capability TEXT NOT NULL,
    operator TEXT,
    version TEXT,
    FOREIGN KEY (pkg_id) REFERENCES packages(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS provides (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pkg_id INTEGER NOT NULL,
    capability TEXT NOT NULL,
    operator TEXT,
    version TEXT,
    FOREIGN KEY (pkg_id) REFERENCES packages(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS conflicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pkg_id INTEGER NOT NULL,
    capability TEXT NOT NULL,
    operator TEXT,
    version TEXT,
    FOREIGN KEY (pkg_id) REFERENCES packages(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS obsoletes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pkg_id INTEGER NOT NULL,
    capability TEXT NOT NULL,
    operator TEXT,
    version TEXT,
    FOREIGN KEY (pkg_id) REFERENCES packages(id) ON DELETE CASCADE
);

-- Weak dependencies (RPM 4.12+)
CREATE TABLE IF NOT EXISTS recommends (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pkg_id INTEGER NOT NULL,
    capability TEXT NOT NULL,
    FOREIGN KEY (pkg_id) REFERENCES packages(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS suggests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pkg_id INTEGER NOT NULL,
    capability TEXT NOT NULL,
    FOREIGN KEY (pkg_id) REFERENCES packages(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS supplements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pkg_id INTEGER NOT NULL,
    capability TEXT NOT NULL,
    FOREIGN KEY (pkg_id) REFERENCES packages(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS enhances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pkg_id INTEGER NOT NULL,
    capability TEXT NOT NULL,
    FOREIGN KEY (pkg_id) REFERENCES packages(id) ON DELETE CASCADE
);

-- Media (repositories)
CREATE TABLE IF NOT EXISTS media (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,            -- Display name: 'Core Release', 'Nonfree Updates'
    short_name TEXT NOT NULL,             -- Filesystem-safe: 'core_release', 'nonfree_updates'
    mageia_version TEXT NOT NULL,         -- '9', '10', 'cauldron'
    architecture TEXT NOT NULL,           -- 'x86_64', 'aarch64'
    relative_path TEXT NOT NULL,          -- '9/x86_64/media/core/release'
    is_official INTEGER DEFAULT 1,        -- 0 = custom media
    allow_unsigned INTEGER DEFAULT 0,     -- 1 = skip signature check (custom only)
    enabled INTEGER DEFAULT 1,
    update_media INTEGER DEFAULT 0,
    priority INTEGER DEFAULT 50,

    -- Proxy/replication settings (v11+)
    shared INTEGER DEFAULT 1,             -- 1 = serve to peers, 0 = don't share
    replication_policy TEXT DEFAULT 'on_demand',  -- 'none', 'on_demand', 'seed'
    replication_seeds TEXT,               -- JSON list of rpmsrate sections, e.g. ["INSTALL","CAT_PLASMA5"]
    quota_mb INTEGER,                     -- Per-media quota in MB (NULL = no limit)
    retention_days INTEGER DEFAULT 30,    -- Days to keep cached packages

    -- Sync state
    last_sync INTEGER,
    synthesis_md5 TEXT,
    synthesis_last_modified TEXT,
    files_xml_md5 TEXT,                   -- MD5 of last-fetched files.xml.lzma
    hdlist_md5 TEXT,

    added_timestamp INTEGER,

    -- Adaptive media update scheduling (v21+)
    adaptive_period INTEGER,
    adaptive_mu REAL,
    adaptive_sigma REAL,
    adaptive_last_changed INTEGER,

    -- Legacy (kept for migration, will be removed later)
    url TEXT,
    mirrorlist TEXT,

    -- distupgrade Stage 1 media swap (SPEC_DISTUPGRADE §4.1)
    -- NULL when the media is enabled normally.  Non-NULL values:
    --   'user'                — admin disabled via `urpm media set`
    --   'distupgrade'         — bascule Stage 1 nominale, media
    --                            équivalent en version cible existe
    --   'distupgrade_orphan'  — media tier sans équivalent version
    --                            cible, désactivé Stage 1, rapport
    --                            §4.4 le liste séparément
    disabled_by TEXT,

    UNIQUE(mageia_version, architecture, short_name)
);

-- Servers (upstream mirrors or local)
CREATE TABLE IF NOT EXISTS server (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,              -- Display name: 'mageia-official', 'distrib-coffee'
    protocol TEXT NOT NULL DEFAULT 'https', -- 'http', 'https', 'file'
    host TEXT NOT NULL,                     -- FQDN: 'mirrors.mageia.org', 'localhost' for file
    base_path TEXT NOT NULL DEFAULT '',     -- '/mageia', '/pub/linux/Mageia', '/mirrors/mageia'
    url_version TEXT,                       -- URL segment used by this mirror for the target release
                                            -- (e.g. 'cauldron' when identity is '11' during freeze,
                                            -- '10' when identity is '10').  NULL = legacy / custom;
                                            -- reconstruction falls back to the release identity.
    is_official INTEGER DEFAULT 1,          -- 0 = custom server
    enabled INTEGER DEFAULT 1,
    priority INTEGER DEFAULT 50,            -- Manual preference (V1: only sort criteria)
    ip_mode TEXT DEFAULT 'auto',            -- 'auto', 'ipv4', 'ipv6', 'dual' (dual = prefer ipv4)
    country TEXT,                           -- ISO 3166 two-letter code (FR, DE, UA, ...), NULL for unknown
    -- Qualimetry (post-V1, NULL for now)
    latency_ms INTEGER,
    bandwidth_kbps INTEGER,
    failure_count INTEGER DEFAULT 0,
    success_count INTEGER DEFAULT 0,
    last_check INTEGER,
    added_timestamp INTEGER,
    -- Security blacklist (bug #3 iteration B).  When NOT NULL the
    -- server is considered actively compromised (e.g. served an
    -- RPM whose signature did not match the media key); it stays
    -- out of every mirror pool until a human runs
    -- ``urpm server unblacklist <name>`` after manual verification.
    blacklisted_at INTEGER,
    blacklist_reason TEXT,
    -- Acknowledgement of the security alert.  When the user runs
    -- ``urpm server ack-blacklist <name>``, this column is set to
    -- ``now`` so the persistent banner reminder stops nagging at
    -- every CLI invocation.  The server itself stays blacklisted
    -- until the user explicitly reactivates it.  Cleared together
    -- with ``blacklisted_at`` on ``unblacklist``.
    blacklist_acknowledged_at INTEGER,
    UNIQUE(host, base_path)
);

-- Per-server failure events (bug #3 iteration B, reputation track).
-- Append-only log used to compute a sliding-window reputation score
-- consulted by the mirror selector for ordering — *not* for binary
-- exclusion (that role belongs to ``server.blacklisted_at``).
CREATE TABLE IF NOT EXISTS server_failure_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id INTEGER NOT NULL,
    ts INTEGER NOT NULL,                    -- Unix timestamp of the event
    category TEXT NOT NULL,                 -- 'corrupt' | 'http_4xx' | 'http_5xx' | 'network' | 'slow'
    weight INTEGER NOT NULL,                -- Penalty applied; positive number subtracted from baseline 100
    detail TEXT,                            -- Optional debug context (filename, error message)
    FOREIGN KEY (server_id) REFERENCES server(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_sfe_server_ts ON server_failure_events(server_id, ts);

-- N:M link between servers and media
CREATE TABLE IF NOT EXISTS server_media (
    server_id INTEGER NOT NULL,
    media_id INTEGER NOT NULL,
    added_timestamp INTEGER,
    -- Layout of this media *on this server*, overriding
    -- media.relative_path when set (v38+).  NULL for every mirror:
    -- Mageia's convention is that all mirrors serve the whole set at
    -- identical relative paths, which is why the layout normally
    -- belongs to the media row.  A pressed disc is the exception —
    -- a Mageia 10 DVD serves core at 'x86_64/media/core' where a
    -- mirror serves the same packages at
    -- '10/x86_64/media/core/release' — and a server base_path cannot
    -- bridge that, being a prefix rather than a layout.
    relative_path TEXT,
    PRIMARY KEY (server_id, media_id),
    FOREIGN KEY (server_id) REFERENCES server(id) ON DELETE CASCADE,
    FOREIGN KEY (media_id) REFERENCES media(id) ON DELETE CASCADE
);

-- A release a server is known *not* to serve any more (v41+).
--
-- The mesh above rests on Mageia's convention that any official mirror
-- carries the whole tree, and that convention stops being true the day
-- a release is archived: mirrors purge it one by one, each on its own
-- schedule, and some purge one architecture and keep the other.  With
-- only `enabled` and the link table to work with, such a server was
-- indistinguishable from a working one until a download failed on it,
-- and `link_official_mesh` re-linked it at the next `media update`
-- anyway.  So the absence is recorded as a fact, with the refusal that
-- established it and the date, rather than being inferred from a
-- missing link.
--
-- Written by urpm.core.archive.survey_release only, which probes the
-- release's own media.cfg: one HTTP code per server, never a package's.
-- Reversible by construction, a server listed here is re-probed by the
-- next survey and the row dropped when it answers again, so a mirror
-- caught mid-rsync is set aside and not lost.
CREATE TABLE IF NOT EXISTS server_release_absent (
    server_id INTEGER NOT NULL,
    release TEXT NOT NULL,       -- as served in the URL: '9', 'cauldron'
    arch TEXT NOT NULL,          -- 'x86_64', 'i586'
    http_code INTEGER,           -- the refusal: 403, 404 or 410
    checked_at INTEGER NOT NULL,
    PRIMARY KEY (server_id, release, arch),
    FOREIGN KEY (server_id) REFERENCES server(id) ON DELETE CASCADE
);

-- Transaction history
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp INTEGER NOT NULL,
    action TEXT NOT NULL,      -- 'install', 'remove', 'upgrade', 'undo', 'rollback'
    status TEXT DEFAULT 'running',  -- 'running', 'complete', 'interrupted'
    command TEXT,              -- full command line
    user TEXT,
    return_code INTEGER,
    undone_by INTEGER,         -- transaction ID that undid this one (NULL if not undone)
    pid_running INTEGER,       -- PID of the running transaction; NULL when status != 'running'
    FOREIGN KEY (undone_by) REFERENCES history(id)
);

CREATE TABLE IF NOT EXISTS history_packages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    history_id INTEGER NOT NULL,
    pkg_nevra TEXT NOT NULL,
    pkg_name TEXT NOT NULL,    -- for easier queries
    action TEXT NOT NULL,      -- 'install', 'remove', 'upgrade', 'downgrade'
    reason TEXT NOT NULL,      -- 'explicit', 'dependency'
    previous_nevra TEXT,       -- for upgrade/downgrade: what was there before
    status TEXT NOT NULL DEFAULT 'planned',  -- 'planned', 'done', 'failed', 'skipped'
    started_at INTEGER,        -- epoch seconds, filled at rpm callback START
    finished_at INTEGER,       -- epoch seconds, filled at rpm callback STOP/ERROR
    error_message TEXT,        -- populated on 'failed' rows, NULL otherwise
    FOREIGN KEY (history_id) REFERENCES history(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_history_timestamp ON history(timestamp);
CREATE INDEX IF NOT EXISTS idx_history_status ON history(status);
CREATE INDEX IF NOT EXISTS idx_history_pkg_name ON history_packages(pkg_name);

-- Scriptlet output captured during transactions (legacy pre-v34).
-- Kept read-only for existing rows; new writes go to history_scriptlets.
-- Migrated on demand via `urpm cleanup --legacy-scriptlets`.
CREATE TABLE IF NOT EXISTS history_scriptlet_output (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    history_id INTEGER NOT NULL,
    pkg_name TEXT NOT NULL,
    is_error INTEGER DEFAULT 0,
    output TEXT NOT NULL,
    FOREIGN KEY (history_id) REFERENCES history(id) ON DELETE CASCADE
);

-- Scriptlet events with type + timing + exit code (v34+).
-- Populated by rpm callbacks SCRIPT_START/STOP/ERROR (§3.C
-- SPEC_DISTUPGRADE).  script_type follows the RPMTAG mapping
-- verified empirically in mga10-64 (§3.C spike): 'pre' (1023),
-- 'post' (1024), 'preun' (1025), 'postun' (1026), 'pretrans' (1151),
-- 'posttrans' (1152), 'preuntrans' (5103), 'postuntrans' (5104),
-- 'trigger' (1065).
CREATE TABLE IF NOT EXISTS history_scriptlets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    history_id INTEGER NOT NULL,
    pkg_name TEXT NOT NULL,
    script_type TEXT NOT NULL,   -- 'pre' | 'post' | 'pretrans' | 'posttrans' | 'preun' | 'postun' | 'preuntrans' | 'postuntrans' | 'trigger'
    status TEXT NOT NULL,        -- 'started' | 'ok' | 'failed'
    started_at INTEGER NOT NULL,
    finished_at INTEGER,
    exit_code INTEGER,
    output TEXT,                 -- sanitized via sanitize_scriptlet_output() before insert
    FOREIGN KEY (history_id) REFERENCES history(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_hs_history ON history_scriptlets(history_id);

-- Post-operation actions nobody watched happen (v40+).  A rule at the
-- `after-exit` moment acts once the urpm process is gone, so there is
-- no screen left to write to: the parent records the waiting line
-- before it goes and whoever carries the action out completes it.
-- See SPEC_POST_TRANSACTION_HOOKS §5.1.
CREATE TABLE IF NOT EXISTS history_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    history_id INTEGER NOT NULL,
    rule TEXT NOT NULL,          -- the rule's identifier, for the operator
    action TEXT NOT NULL,        -- the verb, from urpm.core.hooks.Action
    subject TEXT,                -- what it applies to; NULL when the rule
                                 -- named none and the capability carried none
    status TEXT NOT NULL,        -- 'deferred' | 'done' | 'failed'
    recorded_at INTEGER NOT NULL,
    finished_at INTEGER,
    detail TEXT,                 -- what came of it: the only account the
                                 -- operator will ever get of this action
    FOREIGN KEY (history_id) REFERENCES history(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_ha_history ON history_actions(history_id);
CREATE INDEX IF NOT EXISTS idx_ha_status ON history_actions(status);

-- Configuration
CREATE TABLE IF NOT EXISTS config (
    key TEXT PRIMARY KEY,
    value TEXT
);

-- Package pinning (per-package priority overrides)
-- Similar to APT pinning: allows devs/testers to prefer specific media for specific packages
CREATE TABLE IF NOT EXISTS pins (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    package_pattern TEXT NOT NULL,  -- glob pattern: 'firefox', 'lib64*', '*'
    media_pattern TEXT,             -- media name pattern (NULL = any media)
    priority INTEGER DEFAULT 100,   -- higher = preferred (overrides media.priority)
    version_pattern TEXT,           -- optional version constraint: '>=120.0', '<2.0'
    comment TEXT,                   -- user note
    added_timestamp INTEGER
);

CREATE INDEX IF NOT EXISTS idx_pins_pattern ON pins(package_pattern);

-- Package holds (prevent upgrades and obsoletes replacement)
CREATE TABLE IF NOT EXISTS held_packages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    package_name TEXT NOT NULL UNIQUE,  -- exact package name (not pattern)
    reason TEXT,                        -- user note for why it's held
    held_evr TEXT,                      -- build frozen when the hold was set,
                                        -- NULL when several were installed
                                        -- under that name (the lock is on the
                                        -- name, so naming one would lie)
    added_timestamp INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_held_packages_name ON held_packages(package_name);

-- Peer tracking for P2P downloads (provenance)
CREATE TABLE IF NOT EXISTS peer_downloads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filename TEXT NOT NULL,
    file_path TEXT NOT NULL,          -- Full path to the downloaded file
    peer_host TEXT NOT NULL,
    peer_port INTEGER NOT NULL,
    download_time INTEGER NOT NULL,
    file_size INTEGER,
    checksum_sha256 TEXT,
    verified INTEGER DEFAULT 0,       -- 1 if GPG/checksum verified
    UNIQUE(file_path)
);

CREATE INDEX IF NOT EXISTS idx_peer_downloads_host ON peer_downloads(peer_host);
CREATE INDEX IF NOT EXISTS idx_peer_downloads_filename ON peer_downloads(filename);

-- Peer blacklist
CREATE TABLE IF NOT EXISTS peer_blacklist (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    peer_host TEXT NOT NULL,
    peer_port INTEGER,                -- NULL = all ports for this host
    reason TEXT,
    blacklist_time INTEGER NOT NULL,
    UNIQUE(peer_host, peer_port)
);

-- Cache file tracking for quota management (v11+)
CREATE TABLE IF NOT EXISTS cache_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filename TEXT NOT NULL,
    media_id INTEGER,
    file_path TEXT NOT NULL,          -- Relative path from medias/
    file_size INTEGER NOT NULL,
    added_time INTEGER NOT NULL,      -- Download timestamp
    last_accessed INTEGER,            -- Last access time (for LRU)
    is_referenced INTEGER DEFAULT 1,  -- Still in current synthesis?
    -- Provenance (bug #3 iteration B): the server that served this
    -- file.  Set by the downloader at write time; NULL when the file
    -- came in through a non-server path (peer transfer, manual copy)
    -- or pre-dates the v30 schema.  Read by ``retry_failed_downloads``
    -- to exclude the source server on the first retry of a corrupt
    -- predownloaded file.
    served_by_server_id INTEGER,
    FOREIGN KEY (media_id) REFERENCES media(id) ON DELETE CASCADE,
    FOREIGN KEY (served_by_server_id) REFERENCES server(id) ON DELETE SET NULL,
    UNIQUE(filename, media_id)
);

CREATE INDEX IF NOT EXISTS idx_cache_files_media ON cache_files(media_id);
CREATE INDEX IF NOT EXISTS idx_cache_files_referenced ON cache_files(is_referenced);
CREATE INDEX IF NOT EXISTS idx_cache_files_accessed ON cache_files(last_accessed);

-- Proxy configuration (v11+)
CREATE TABLE IF NOT EXISTS mirror_config (
    key TEXT PRIMARY KEY,
    value TEXT
);

-- Indexes
CREATE INDEX IF NOT EXISTS idx_pkg_name_lower ON packages(name_lower);
CREATE INDEX IF NOT EXISTS idx_pkg_nevra ON packages(nevra);
CREATE INDEX IF NOT EXISTS idx_pkg_media ON packages(media_id);
CREATE INDEX IF NOT EXISTS idx_provides_cap ON provides(capability);
CREATE INDEX IF NOT EXISTS idx_provides_pkg ON provides(pkg_id);
CREATE INDEX IF NOT EXISTS idx_requires_cap ON requires(capability);
CREATE INDEX IF NOT EXISTS idx_requires_pkg ON requires(pkg_id);
CREATE INDEX IF NOT EXISTS idx_conflicts_cap ON conflicts(capability);
CREATE INDEX IF NOT EXISTS idx_conflicts_pkg ON conflicts(pkg_id);
CREATE INDEX IF NOT EXISTS idx_obsoletes_cap ON obsoletes(capability);
CREATE INDEX IF NOT EXISTS idx_obsoletes_pkg ON obsoletes(pkg_id);
-- Weak-dependency tables : without an index on pkg_id, every
-- ``DELETE FROM packages`` triggers a full-table scan on each of
-- these tables for FK integrity checking.  On a 40k-package DB
-- this turned a 50-media distupgrade cleanup into a 30s freeze
-- (measured : 31.84s on DELETE packages alone).  See v36 migration.
CREATE INDEX IF NOT EXISTS idx_recommends_pkg ON recommends(pkg_id);
CREATE INDEX IF NOT EXISTS idx_suggests_pkg ON suggests(pkg_id);
CREATE INDEX IF NOT EXISTS idx_supplements_pkg ON supplements(pkg_id);
CREATE INDEX IF NOT EXISTS idx_enhances_pkg ON enhances(pkg_id);

-- (package_files / files_xml_state were removed in schema v28: ``urpm
-- f`` now streams the on-disk ``files.xml.lzma`` of each enabled
-- medium directly.  See doc/TODO_SHRINK_FILES_DB.md.)

CREATE TABLE IF NOT EXISTS media_update_deltas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    media_id INTEGER NOT NULL,
    changed_at INTEGER NOT NULL,
    delta_seconds INTEGER,
    FOREIGN KEY (media_id) REFERENCES media(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_mud_media ON media_update_deltas(media_id);

CREATE TABLE IF NOT EXISTS transaction_readmes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    transaction_id INTEGER NOT NULL,
    package_name TEXT NOT NULL,
    readme_type TEXT NOT NULL DEFAULT 'generic',
    content TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    FOREIGN KEY (transaction_id) REFERENCES history(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_tr_transaction ON transaction_readmes(transaction_id);

-- Per-media cache of the AppStream candidate scan.  The scan itself
-- (grep+awk over files.xml.lzma) costs ~1 s per media; caching it
-- keyed on the .lzma's (mtime, size) lets ``urpm media update`` skip
-- the work whenever the archive is byte-identical to the last run.
CREATE TABLE IF NOT EXISTS appstream_scan_cache (
    media_id INTEGER PRIMARY KEY,
    files_xml_mtime INTEGER NOT NULL,
    files_xml_size INTEGER NOT NULL,
    candidates_json TEXT NOT NULL,
    scanned_at INTEGER NOT NULL,
    FOREIGN KEY (media_id) REFERENCES media(id) ON DELETE CASCADE
);

-- FTS5 index for fast package search (name, summary, description)
CREATE VIRTUAL TABLE IF NOT EXISTS packages_fts USING fts5(
    name,
    summary,
    description,
    content = 'packages',
    content_rowid = 'id'
);
"""

# Migrations: dict of from_version -> (to_version, sql_script)
# Each migration upgrades from one version to the next
MIGRATIONS = {
    6: (7, """
        -- Migration v6 -> v7: Add peer tracking tables
        CREATE TABLE IF NOT EXISTS peer_downloads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            filename TEXT NOT NULL,
            file_path TEXT NOT NULL,
            peer_host TEXT NOT NULL,
            peer_port INTEGER NOT NULL,
            download_time INTEGER NOT NULL,
            file_size INTEGER,
            checksum_sha256 TEXT,
            verified INTEGER DEFAULT 0,
            UNIQUE(file_path)
        );
        CREATE INDEX IF NOT EXISTS idx_peer_downloads_host ON peer_downloads(peer_host);
        CREATE INDEX IF NOT EXISTS idx_peer_downloads_filename ON peer_downloads(filename);

        CREATE TABLE IF NOT EXISTS peer_blacklist (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            peer_host TEXT NOT NULL,
            peer_port INTEGER,
            reason TEXT,
            blacklist_time INTEGER NOT NULL,
            UNIQUE(peer_host, peer_port)
        );
    """),
    7: (8, """
        -- Migration v7 -> v8: Add server/server_media tables and extend media table

        -- Add new columns to media table
        ALTER TABLE media ADD COLUMN short_name TEXT;
        ALTER TABLE media ADD COLUMN mageia_version TEXT;
        ALTER TABLE media ADD COLUMN architecture TEXT;
        ALTER TABLE media ADD COLUMN relative_path TEXT;
        ALTER TABLE media ADD COLUMN is_official INTEGER DEFAULT 1;
        ALTER TABLE media ADD COLUMN allow_unsigned INTEGER DEFAULT 0;

        -- Create server table
        CREATE TABLE IF NOT EXISTS server (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            protocol TEXT NOT NULL DEFAULT 'https',
            host TEXT NOT NULL,
            base_path TEXT NOT NULL DEFAULT '',
            is_official INTEGER DEFAULT 1,
            enabled INTEGER DEFAULT 1,
            priority INTEGER DEFAULT 50,
            latency_ms INTEGER,
            bandwidth_kbps INTEGER,
            failure_count INTEGER DEFAULT 0,
            success_count INTEGER DEFAULT 0,
            last_check INTEGER,
            added_timestamp INTEGER,
            UNIQUE(protocol, host, base_path)
        );

        -- Create server_media link table
        CREATE TABLE IF NOT EXISTS server_media (
            server_id INTEGER NOT NULL,
            media_id INTEGER NOT NULL,
            added_timestamp INTEGER,
            PRIMARY KEY (server_id, media_id),
            FOREIGN KEY (server_id) REFERENCES server(id) ON DELETE CASCADE,
            FOREIGN KEY (media_id) REFERENCES media(id) ON DELETE CASCADE
        );

        -- Create indexes for server lookups
        CREATE INDEX IF NOT EXISTS idx_server_host ON server(host);
        CREATE INDEX IF NOT EXISTS idx_server_enabled ON server(enabled);
    """),
    8: (9, """
        -- Migration v8 -> v9: Directory structure migration (handled in Python code)
        -- allow_unsigned column is now added in v7->v8 migration
        SELECT 1;
    """),
    9: (10, """
        -- Migration v9 -> v10: Add ip_mode column to server table
        ALTER TABLE server ADD COLUMN ip_mode TEXT DEFAULT 'auto';
    """),
    10: (11, """
        -- Migration v10 -> v11: Add proxy/replication support

        -- New columns on media table for proxy/replication
        ALTER TABLE media ADD COLUMN proxy_enabled INTEGER DEFAULT 1;
        ALTER TABLE media ADD COLUMN replication_policy TEXT DEFAULT 'on_demand';
        ALTER TABLE media ADD COLUMN replication_since INTEGER;
        ALTER TABLE media ADD COLUMN quota_mb INTEGER;
        ALTER TABLE media ADD COLUMN retention_days INTEGER DEFAULT 30;

        -- Cache file tracking for quota management
        CREATE TABLE IF NOT EXISTS cache_files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            filename TEXT NOT NULL,
            media_id INTEGER,
            file_path TEXT NOT NULL,
            file_size INTEGER NOT NULL,
            added_time INTEGER NOT NULL,
            last_accessed INTEGER,
            is_referenced INTEGER DEFAULT 1,
            FOREIGN KEY (media_id) REFERENCES media(id) ON DELETE CASCADE,
            UNIQUE(filename, media_id)
        );

        CREATE INDEX IF NOT EXISTS idx_cache_files_media ON cache_files(media_id);
        CREATE INDEX IF NOT EXISTS idx_cache_files_referenced ON cache_files(is_referenced);
        CREATE INDEX IF NOT EXISTS idx_cache_files_accessed ON cache_files(last_accessed);

        -- Proxy configuration
        CREATE TABLE IF NOT EXISTS proxy_config (
            key TEXT PRIMARY KEY,
            value TEXT
        );
    """),
    11: (12, """
        -- Migration v11 -> v12: Add server_last_modified for replication priority
        ALTER TABLE packages ADD COLUMN server_last_modified INTEGER;
    """),
    12: (13, """
        -- Migration v12 -> v13: Add replication_seeds for seed-based replication
        ALTER TABLE media ADD COLUMN replication_seeds TEXT;
    """),
    13: (14, """
        -- Migration v13 -> v14: Rename proxy -> mirror (clearer naming)
        ALTER TABLE media RENAME COLUMN proxy_enabled TO shared;
        ALTER TABLE proxy_config RENAME TO mirror_config;
    """),
    14: (15, """
        -- Migration v14 -> v15: Reserved (no-op)
        SELECT 1;
    """),
    15: (16, """
        -- Migration v15 -> v16: Add held_packages table
        CREATE TABLE IF NOT EXISTS held_packages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            package_name TEXT NOT NULL UNIQUE,
            reason TEXT,
            added_timestamp INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_held_packages_name ON held_packages(package_name);
    """),
    16: (17, """
        -- Migration v16 -> v17: Add package_files table for urpmf functionality
        -- Split into dir_path + filename for efficient indexing
        CREATE TABLE IF NOT EXISTS package_files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            media_id INTEGER NOT NULL,
            pkg_nevra TEXT NOT NULL,
            dir_path TEXT NOT NULL,
            filename TEXT NOT NULL,
            FOREIGN KEY (media_id) REFERENCES media(id) ON DELETE CASCADE,
            UNIQUE(media_id, pkg_nevra, dir_path, filename)
        );
        CREATE INDEX IF NOT EXISTS idx_pf_filename ON package_files(filename);
        CREATE INDEX IF NOT EXISTS idx_pf_dir_filename ON package_files(dir_path, filename);
        CREATE INDEX IF NOT EXISTS idx_pf_media ON package_files(media_id);

        CREATE TABLE files_xml_state (
            media_id INTEGER PRIMARY KEY,
            files_md5 TEXT,
            last_sync INTEGER,
            file_count INTEGER,
            pkg_count INTEGER,
            compressed_size INTEGER,
            FOREIGN KEY (media_id) REFERENCES media(id) ON DELETE CASCADE
        );
    """),
    17: (18, """
        -- Migration v17 -> v18: Add sync_files option to media
        ALTER TABLE media ADD COLUMN sync_files INTEGER DEFAULT 0;
    """),
    18: (19, """
        -- Migration v18 -> v19: Adding column filesize in packages
        ALTER TABLE packages ADD COLUMN filesize INTEGER DEFAULT 0;
    """),
    19: (20, """
        -- Migration v19 -> v20: FTS5 trigram index for fast file search
        -- Index on pkg_nevra for fast DELETE during incremental sync
        CREATE INDEX IF NOT EXISTS idx_pf_nevra ON package_files(pkg_nevra);

        -- Track FTS index state (FTS table created on first rebuild to avoid corruption)
        CREATE TABLE IF NOT EXISTS fts_state (
            table_name TEXT PRIMARY KEY,
            last_rebuild INTEGER,
            row_count INTEGER,
            is_current INTEGER DEFAULT 0
        );
    """),
    20: (21, """
        -- Migration v20 -> v21: adaptive media update scheduling
        CREATE TABLE IF NOT EXISTS media_update_deltas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            media_id INTEGER NOT NULL,
            changed_at INTEGER NOT NULL,
            delta_seconds INTEGER,
            FOREIGN KEY (media_id) REFERENCES media(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_mud_media ON media_update_deltas(media_id);
        ALTER TABLE media ADD COLUMN adaptive_period INTEGER;
        ALTER TABLE media ADD COLUMN adaptive_mu REAL;
        ALTER TABLE media ADD COLUMN adaptive_sigma REAL;
        ALTER TABLE media ADD COLUMN adaptive_last_changed INTEGER;
    """),
    21: (22, """
        -- Migration v21 -> v22: store Last-Modified from synthesis HEAD check
        ALTER TABLE media ADD COLUMN synthesis_last_modified TEXT;
    """),
    22: (23, """
        -- Migration v22 -> v23: transaction README storage
        CREATE TABLE IF NOT EXISTS transaction_readmes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            transaction_id INTEGER NOT NULL,
            package_name TEXT NOT NULL,
            readme_type TEXT NOT NULL DEFAULT 'generic',
            content TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            FOREIGN KEY (transaction_id) REFERENCES history(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_tr_transaction
            ON transaction_readmes(transaction_id);
    """),
    23: (24, """
        -- Migration v23 -> v24: FTS5 index for package search
        CREATE VIRTUAL TABLE IF NOT EXISTS packages_fts USING fts5(
            name,
            summary,
            description,
            content = 'packages',
            content_rowid = 'id'
        );
        -- Populate FTS from existing packages
        INSERT INTO packages_fts(rowid, name, summary, description)
            SELECT id, name, COALESCE(summary, ''), COALESCE(description, '')
            FROM packages;
    """),
    24: (25, """
        -- Migration v24 -> v25: country column for geo filtering
        ALTER TABLE server ADD COLUMN country TEXT;
    """),
    25: (26, """
        -- Migration v25 -> v26: unique constraint (host, base_path) instead of
        -- (protocol, host, base_path) — same host with HTTP/HTTPS is one server.
        --
        -- CRITICAL: disable foreign keys before DROP TABLE server, otherwise
        -- ON DELETE CASCADE wipes server_media rows.  Belt-and-suspenders:
        -- also backup server_media into a temp table.
        PRAGMA foreign_keys=OFF;
        CREATE TEMP TABLE _sm_bak AS SELECT * FROM server_media;
        CREATE TABLE server_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            protocol TEXT NOT NULL DEFAULT 'https',
            host TEXT NOT NULL,
            base_path TEXT NOT NULL DEFAULT '',
            is_official INTEGER DEFAULT 1,
            enabled INTEGER DEFAULT 1,
            priority INTEGER DEFAULT 50,
            ip_mode TEXT DEFAULT 'auto',
            country TEXT,
            latency_ms INTEGER,
            bandwidth_kbps INTEGER,
            failure_count INTEGER DEFAULT 0,
            success_count INTEGER DEFAULT 0,
            last_check INTEGER,
            added_timestamp INTEGER,
            UNIQUE(host, base_path)
        );
        -- Copy data with explicit columns — ALTER TABLE puts country at
        -- the end, but server_new has it after ip_mode. SELECT * would
        -- silently shift values.  INSERT OR REPLACE deduplicates rows
        -- that share (host, base_path) but differ by protocol.
        INSERT OR REPLACE INTO server_new
            (id, name, protocol, host, base_path, is_official, enabled,
             priority, ip_mode, country, latency_ms, bandwidth_kbps,
             failure_count, success_count, last_check, added_timestamp)
            SELECT id, name, protocol, host, base_path, is_official, enabled,
                   priority, ip_mode, country, latency_ms, bandwidth_kbps,
                   failure_count, success_count, last_check, added_timestamp
            FROM server ORDER BY id;
        DROP TABLE server;
        ALTER TABLE server_new RENAME TO server;
        CREATE INDEX IF NOT EXISTS idx_server_host ON server(host);
        CREATE INDEX IF NOT EXISTS idx_server_enabled ON server(enabled);
        -- Restore server_media links (ignore orphans from dedup)
        INSERT OR IGNORE INTO server_media SELECT * FROM _sm_bak;
        DROP TABLE IF EXISTS _sm_bak;
        PRAGMA foreign_keys=ON;
    """),
    26: (27, """
        CREATE TABLE IF NOT EXISTS history_scriptlet_output (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            history_id INTEGER NOT NULL,
            pkg_name TEXT NOT NULL,
            is_error INTEGER DEFAULT 0,
            output TEXT NOT NULL,
            FOREIGN KEY (history_id) REFERENCES history(id) ON DELETE CASCADE
        );
    """),
    # v27 -> v28: drop the package_files cache and its FTS5 sibling.
    # ``urpm f`` now streams the on-disk ``files.xml.lzma`` of each
    # enabled medium directly, so this multi-GB cache is dead weight.
    # See doc/TODO_SHRINK_FILES_DB.md.
    27: (28, """
        -- Drop the virtual FTS table first; SQLite cascades the
        -- _data/_idx/_docsize/_config shadow tables automatically.
        DROP TABLE IF EXISTS package_files_fts;
        DROP INDEX IF EXISTS idx_pf_filename;
        DROP INDEX IF EXISTS idx_pf_dir_filename;
        DROP INDEX IF EXISTS idx_pf_media;
        DROP INDEX IF EXISTS idx_pf_nevra;
        DROP TABLE IF EXISTS package_files;
        DROP TABLE IF EXISTS files_xml_state;
        DROP TABLE IF EXISTS fts_state;
        ALTER TABLE media DROP COLUMN sync_files;
    """),
    # v28 -> v29: track the per-media MD5 of files.xml.lzma so that
    # ``urpm media update`` can fetch it conditionally — same pattern
    # as ``synthesis_md5`` for synthesis.hdlist.cz.
    28: (29, """
        ALTER TABLE media ADD COLUMN files_xml_md5 TEXT;
    """),
    29: (30, """
        -- Migration v29 -> v30: server blacklist + reputation event log
        -- + cache_files provenance (bug #3 iteration B).
        --
        -- ``blacklisted_at`` is set by the install pipeline when a
        -- server is observed serving an RPM with a signature failure
        -- (active tampering signal).  The column survives across
        -- restarts and is only cleared by the explicit
        -- ``urpm server unblacklist`` CLI command after a human has
        -- verified media integrity.
        --
        -- ``server_failure_events`` records the continuous-scoring
        -- failures (corrupt body, 4xx/5xx, network glitches, slow
        -- downloads).  The mirror selector reads it through a
        -- sliding-window SUM(weight) query to compute a reputation
        -- score used only for ordering, never for exclusion.
        --
        -- ``cache_files.served_by_server_id`` lets the retry path
        -- know which mirror served a corrupt cached file even when
        -- the file landed there in a previous urpm-ng process
        -- (typically ``urpmd`` background predownload).
        ALTER TABLE server ADD COLUMN blacklisted_at INTEGER;
        ALTER TABLE server ADD COLUMN blacklist_reason TEXT;
        ALTER TABLE server ADD COLUMN blacklist_acknowledged_at INTEGER;

        CREATE TABLE IF NOT EXISTS server_failure_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            server_id INTEGER NOT NULL,
            ts INTEGER NOT NULL,
            category TEXT NOT NULL,
            weight INTEGER NOT NULL,
            detail TEXT,
            FOREIGN KEY (server_id) REFERENCES server(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_sfe_server_ts
            ON server_failure_events(server_id, ts);

        ALTER TABLE cache_files ADD COLUMN served_by_server_id INTEGER;
    """),
    30: (31, """
        -- Migration v30 -> v31: AppStream candidate scan cache.
        -- Populated by the AppStream catalog generator; keyed on
        -- (mtime, size) of files.xml.lzma so unchanged archives skip
        -- the ~1 s xzgrep+awk pass on subsequent ``urpm media update``.
        CREATE TABLE IF NOT EXISTS appstream_scan_cache (
            media_id INTEGER PRIMARY KEY,
            files_xml_mtime INTEGER NOT NULL,
            files_xml_size INTEGER NOT NULL,
            candidates_json TEXT NOT NULL,
            scanned_at INTEGER NOT NULL,
            FOREIGN KEY (media_id) REFERENCES media(id) ON DELETE CASCADE
        );
    """),
    31: (32, """
        -- Migration v31 -> v32: Track the URL-side version segment
        -- per server.  A Mageia mirror can serve release N under a
        -- different path segment than N itself — most notably during
        -- a freeze, when the mirrorlist API for ``--release 11``
        -- returns URLs pointing to ``.../distrib/cauldron/x86_64/``.
        -- Storing this segment separately from the release identity
        -- lets URL reconstruction stay truthful ("what does the
        -- mirror actually serve?") while on-disk paths and DB
        -- filters keep using the stable identity ("11", "10", …).
        -- NULL means "legacy row" — reconstruction falls back to
        -- the identity, preserving the pre-migration behaviour.
        ALTER TABLE server ADD COLUMN url_version TEXT;
    """),
    32: (33, """
        -- Migration v32 -> v33: Per-action history + running PID.
        -- Foundation for Phase B of SPEC_DISTUPGRADE §3.B (history
        -- écrit per-action) and Phase D (§3.D recovery détection
        -- des transactions orphelines via `history.pid_running`
        -- confronté à _pid_alive()).
        --
        -- history_packages gains lifecycle columns so each planned
        -- action is written before rpm's callback fires (`planned`),
        -- flipped to `done` / `failed` / `skipped` on completion,
        -- with started_at / finished_at epoch timestamps and an
        -- optional error_message on failure rows.  Consumers:
        -- `urpm history --details` and `urpm recover` (§3.D).
        --
        -- history.pid_running lets `check_orphaned_transactions()`
        -- (§3.D `urpm/core/recovery.py`) detect crashes: a row in
        -- status='running' with a dead PID is orphaned.  NULL on
        -- non-running rows to preserve today's behaviour.
        ALTER TABLE history_packages ADD COLUMN status TEXT NOT NULL DEFAULT 'planned';
        ALTER TABLE history_packages ADD COLUMN started_at INTEGER;
        ALTER TABLE history_packages ADD COLUMN finished_at INTEGER;
        ALTER TABLE history_packages ADD COLUMN error_message TEXT;
        ALTER TABLE history ADD COLUMN pid_running INTEGER;
    """),
    33: (34, """
        -- Migration v33 -> v34: history_scriptlets table.
        -- SPEC_DISTUPGRADE §3.C Phase C — scriptlets tracés avec
        -- type / status / timing / exit_code / sanitized output.
        -- L'ancienne history_scriptlet_output reste en lecture seule
        -- pour les rows antérieures ; migration explicite via
        -- `urpm cleanup --legacy-scriptlets` (§3.C).
        CREATE TABLE IF NOT EXISTS history_scriptlets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            history_id INTEGER NOT NULL,
            pkg_name TEXT NOT NULL,
            script_type TEXT NOT NULL,
            status TEXT NOT NULL,
            started_at INTEGER NOT NULL,
            finished_at INTEGER,
            exit_code INTEGER,
            output TEXT,
            FOREIGN KEY (history_id) REFERENCES history(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_hs_history ON history_scriptlets(history_id);
    """),
    34: (35, """
        -- Migration v34 -> v35: media.disabled_by.
        -- SPEC_DISTUPGRADE §4.1 Stage 1 — bascule des media.
        -- Enum values: 'user' | 'distupgrade' | 'distupgrade_orphan'.
        -- NULL preserves current 'enabled' semantics pour les rows
        -- existantes.
        ALTER TABLE media ADD COLUMN disabled_by TEXT;
    """),
    # v35 -> v36 : index pkg_id on the four weak-dependency tables
    # that were missing one.  Executed by
    # :meth:`PackageDatabase._migrate_v35_to_v36_indexes` after the
    # (empty) SQL leg, because we need to skip tables that older test
    # fixtures may not have created.  Real DBs always carry all four
    # tables (schema v22 introduced them), so the check is a no-op
    # there.
    35: (36, ""),
    # Migration v36 -> v37 : retire the ``mageia-version`` config pin.
    # Runs in Python (see :meth:`PackageDatabase._migrate_v36_to_v37`)
    # so it can skip cleanly when the ``config`` table doesn't exist
    # yet — that happens on old test fixtures that seed a DB at
    # schema v29-v31 and let the migration chain replay every hop up
    # to the current version.
    36: (37, ""),
    # Migration v37 -> v38 : server_media.relative_path, the per-pair
    # layout a removable disc needs (doc/NOTES_AMOVIBLE_MEDIA.md §7.3).
    # A disc is a server of media we already know, not a media of its
    # own — its packages are identical to the mirror's — but it serves
    # them at its own tree, and media.relative_path is shared by every
    # server of a media.  NULL on every existing row keeps the shared
    # layout, so this is a no-op for anyone without a disc.
    # Runs in Python (see
    # :meth:`PackageDatabase._migrate_v37_to_v38_server_media_path`) so
    # it can skip cleanly when ``server_media`` doesn't exist yet: old
    # test fixtures seed a DB at v29-v35 without the server tables and
    # let the chain replay every hop up to the current version.
    37: (38, ""),
    38: (39, ""),
    39: (40, """
        -- Migration v39 -> v40: the waiting line of a deferred action.
        -- Pure CREATE: nothing to carry over, and an operator's
        -- history is left untouched.
        CREATE TABLE IF NOT EXISTS history_actions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            history_id INTEGER NOT NULL,
            rule TEXT NOT NULL,
            action TEXT NOT NULL,
            subject TEXT,
            status TEXT NOT NULL,
            recorded_at INTEGER NOT NULL,
            finished_at INTEGER,
            detail TEXT,
            FOREIGN KEY (history_id) REFERENCES history(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_ha_history
            ON history_actions(history_id);
        CREATE INDEX IF NOT EXISTS idx_ha_status ON history_actions(status);
    """),
    40: (41, """
        -- Migration v40 -> v41: a release a server no longer serves.
        -- Pure CREATE, and empty on arrival: every existing server is
        -- presumed to carry what it is linked to, which is what the
        -- code assumed before this table existed.  The first survey
        -- fills it.
        CREATE TABLE IF NOT EXISTS server_release_absent (
            server_id INTEGER NOT NULL,
            release TEXT NOT NULL,
            arch TEXT NOT NULL,
            http_code INTEGER,
            checked_at INTEGER NOT NULL,
            PRIMARY KEY (server_id, release, arch),
            FOREIGN KEY (server_id) REFERENCES server(id) ON DELETE CASCADE
        );
    """),
}


class PackageDatabase(
    MediaMixin, ServerMixin, ConstraintsMixin,
    HistoryMixin, PeerMixin, CacheMixin, AppStreamMixin,
):
    """SQLite database for package metadata cache.

    Thread-safety: Uses thread-local connections to allow safe concurrent access
    from multiple threads (e.g., ThreadPoolExecutor in sync_all_media).

    Process-safety: Uses WAL mode and busy_timeout for concurrent access from
    multiple processes (CLI + urpmd daemon).

    Functionality is provided by mixins:
    - MediaMixin: Media CRUD operations
    - ServerMixin: Server CRUD and server-media linking
    - ConstraintsMixin: Package pins and holds
    - HistoryMixin: Transaction history
    - PeerMixin: Peer tracking and mirror configuration
    - CacheMixin: Cache file tracking
    """

    # Timeout for waiting on locked database (30 seconds)
    BUSY_TIMEOUT_MS = 30000

    def __init__(self, db_path: Optional[Path] = None,
                 *, read_only: Optional[bool] = None,
                 urpm_root: Optional[str] = None):
        """Initialize database connection.

        Args:
            db_path: Path to SQLite database file.
                     If None, auto-detects based on .urpm.local or environment.
            read_only: When ``True``, opens the database via ``mode=ro``
                regardless of the file's write permissions: no schema
                migration is attempted and no exclusive lock is taken,
                so the call never contends with a running urpmd.
                Required for short-lived read paths invoked from a
                privileged but timing-sensitive context — typically
                the RPM ``%post`` scriptlet — where triggering the
                lazy migration would block the rpm transaction for
                minutes against urpmd's connection.  ``None`` (default)
                keeps the historical auto-detection from ``os.W_OK``,
                so ALTER TABLEs still run lazily at the next normal
                CLI invocation that opens the database read-write.
            urpm_root: Filesystem root the DB lives under, when non-
                default (chroot, mkimage bootstrap, ``--urpm-root``).
                Callers that open a DB inside a chroot MUST set this
                so :meth:`_get_accepted_versions` reads the chroot's
                own ``/etc/os-release`` rather than the host's — the
                former identifies the DB, the latter is a lie.
                Auto-derived from ``db_path`` when it lives under the
                standard ``<root>/var/lib/urpm/packages.db`` layout ;
                pass explicitly for anything else.
        """
        if db_path is None:
            from .config import get_db_path
            db_path = get_db_path()
        self.db_path = Path(db_path)
        self.urpm_root = urpm_root or self._infer_urpm_root(self.db_path)

        import os
        # Read-only mode: caller forced it via ``read_only=True``, OR
        # the DB exists but the current user cannot write to it.
        # Non-root users open with mode=ro and rely on -wal/-shm files
        # being readable (644), maintained by root processes (urpm, urpmd).
        if read_only is True:
            self.read_only = True
        else:
            self.read_only = (self.db_path.exists()
                              and not os.access(self.db_path, os.W_OK))

        if not self.read_only:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)

        # Lock for thread-safe database access (used with ThreadingHTTPServer)
        self._lock = threading.RLock()

        # Thread-local storage for per-thread connections
        self._local = threading.local()

        # Track every connection produced by ``_create_connection`` so
        # ``close()`` can shut down worker-thread connections in
        # addition to the main-thread one.  ``threading.local`` scopes
        # the *lookup* per-thread but does not expose the storage of
        # other threads, so the main thread has no other way to reach
        # a worker's connection.  Without this registry,
        # ThreadPoolExecutor workers (download / resolver / import)
        # leak their sqlite3 fd until process exit -- which in mkimage
        # means ~13 fd still open on ``packages.db{,-wal,-shm}`` at
        # commit time, blocking the WAL checkpoint and leaving ~90 MB
        # of dead weight in the image.
        #
        # Keyed by the owning thread so that
        # ``_close_connections_of_dead_threads`` can reclaim an entry
        # as soon as that thread is gone.  The key is the thread
        # *object*, not its ``ident``, which the kernel reuses once a
        # thread has finished: a numeric key could name a live
        # thread's entry and have its connection closed underneath it.
        self._all_conns: Dict[threading.Thread, sqlite3.Connection] = {}
        # Connections reclaimed from finished threads, waiting to be
        # handed to the next thread that asks.  See
        # :meth:`_acquire_connection` for why they are kept open rather
        # than closed.
        self._idle_conns: List[sqlite3.Connection] = []
        self._all_conns_lock = threading.Lock()

        # Register in the module-level weak set so ``os.fork``ing
        # code paths (see ``transaction_queue._child_process``) can
        # invalidate every live instance post-fork without needing an
        # explicit hand-off.  WeakSet stores weak refs internally so
        # this doesn't extend the lifetime of ``self``.
        _all_forkable_dbs.add(self)

        # Main thread connection (also stored in _local for consistency)
        self._main_thread_id = threading.get_ident()
        self.conn = self._create_connection()
        self._local.conn = self.conn

        if not self.read_only:
            self._init_schema()

        # SPEC_DISTUPGRADE §3.D TD.2 : warn the operator at startup
        # when a previous transaction died mid-flight.  Silently no-op
        # when the DB is read-only, the schema doesn't have
        # ``pid_running`` yet (pre-v33 DB currently being migrated),
        # or the check itself fails — the warning is a nicety, never
        # a reason to fail :meth:`__init__`.
        if not self.read_only:
            try:
                self._warn_orphaned_transactions()
            except Exception:
                pass

        # The mirror case: a read-only consumer cannot migrate what it
        # reads, the file being root-owned in mode 644, so the schema
        # moves on the first privileged command and not before.  Say
        # so, rather than leave the operator to meet a missing column
        # in a query and wonder.
        if self.read_only:
            try:
                self._warn_pending_migration()
            except Exception:
                pass

    @staticmethod
    def _infer_urpm_root(db_path: Path) -> Optional[str]:
        """Guess the chroot root a DB lives under.

        Standard layout is ``<root>/var/lib/urpm/packages.db``.  When
        ``root == "/"`` (the host) we return ``None`` so
        :func:`get_system_version` sticks to its default probe.  Any
        other prefix — mkimage bootstrap, ``--urpm-root`` — hands the
        chroot's own root to the caller, and :meth:`_get_accepted_versions`
        then reads that root's ``/etc/os-release`` instead of the
        host's.  Non-standard db_paths (test fixtures, ad-hoc DBs)
        return ``None`` — callers must set ``urpm_root`` explicitly.
        """
        parts = db_path.parts
        if len(parts) < 4:
            return None
        if parts[-4:] != ("var", "lib", "urpm", "packages.db"):
            return None
        root = str(Path(*parts[:-4]) if parts[:-4] else Path("/"))
        return None if root == "/" else root

    def _warn_pending_migration(self) -> None:
        """Say that the schema is behind the code, once, on stderr.

        Only ever called in read-only mode, where applying the
        migration is not an option.  Silent when the version matches,
        and silent when the database is *ahead* of the code: that is
        the operator having downgraded urpm, which
        :meth:`_init_schema` reports for a writer and about which a
        reader can do nothing useful.
        """
        import sys
        try:
            row = self.conn.execute(
                "SELECT version FROM schema_info"
            ).fetchone()
        except sqlite3.Error:
            return
        if not row or row[0] >= SCHEMA_VERSION:
            return
        print(_("[urpm] a database upgrade is pending; run any urpm "
                "command as root to apply it"), file=sys.stderr)

    def _warn_orphaned_transactions(self) -> None:
        """Emit a stderr warning for each orphaned ``running`` row."""
        import sys
        try:
            from .recovery import check_orphaned_transactions
        except ImportError:
            return
        orphans = check_orphaned_transactions(self)
        if not orphans:
            return
        for row in orphans:
            action = row.get("action") or "?"
            pid = row.get("pid_running")
            print(
                f"[urpm] transaction #{row['id']} ({action}) "
                f"interrupted (pid={pid}). Run `urpm recover` to reconcile.",
                file=sys.stderr,
            )

    def _create_connection(self) -> sqlite3.Connection:
        """Create a new SQLite connection with proper settings.

        In read-only mode (non-root), opens via ``mode=ro`` URI so SQLite
        reads through the WAL shared memory without needing write access.
        This requires that -wal/-shm files exist and are world-readable
        (644), which is ensured by :meth:`ensure_wal_readable`.

        Returns:
            Configured SQLite connection
        """
        if self.read_only:
            uri = f"file:{self.db_path}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(f"PRAGMA busy_timeout={self.BUSY_TIMEOUT_MS}")
        else:
            conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
            conn.row_factory = sqlite3.Row
            # WAL mode for concurrent reads + single writer (urpmd)
            conn.execute("PRAGMA journal_mode=WAL")
            # NORMAL sync is safe with WAL (only FULL needed for rollback journal)
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(f"PRAGMA busy_timeout={self.BUSY_TIMEOUT_MS}")
        # Install the RPM-semantic collation so ORDER BY on version/release
        # columns orders by RPM semantics, not lexicographic ASCII.
        _register_rpm_collation(conn)
        with self._all_conns_lock:
            self._all_conns[threading.current_thread()] = conn
        return conn

    def _acquire_connection(self) -> sqlite3.Connection:
        """Give the calling thread a connection, reusing an idle one.

        A connection handed out by :meth:`_get_connection` lives in the
        thread's own storage, so once that thread is gone nothing can
        reach it again and the registry is the only thing still holding
        it.  Taking it back is therefore exact, not a guess.

        Reclaimed connections are *reused* and not closed, which is the
        whole point.  Closing one does not give its descriptors back :
        SQLite's unix VFS defers closing the main database file for as
        long as the process holds another connection to the same inode,
        because closing that descriptor would drop every POSIX lock the
        process holds on the file.  Verified on plain ``sqlite3``,
        outside this code : closing the second of two connections
        releases its ``-wal`` descriptor but keeps the one on the
        database, and only closing the last one releases both.  So in a
        process that always keeps one connection open, the only way not
        to accumulate descriptors is to stop opening new ones.

        Not a theoretical tidy-up.  ``urpmd`` serves every HTTP request
        in a fresh thread, so each request that touched the database
        used to strand descriptors; the usual 1024 soft limit is then
        reached in a few hundred requests, after which the daemon could
        no longer open the database, nor ``/proc/loadavg``, nor its own
        lock file, and burned a whole core in an accept loop that had
        no descriptor left to accept with.  Reported from the field on
        2026-10-14.  With reuse, the count settles at the number of
        threads that have ever been *concurrently* active, instead of
        growing with every request.
        """
        with self._all_conns_lock:
            # A finished thread's connection goes back in the pool.
            for thread in [t for t in self._all_conns if not t.is_alive()]:
                self._idle_conns.append(self._all_conns.pop(thread))

            while self._idle_conns:
                conn = self._idle_conns.pop()
                try:
                    # A thread that ended without committing would
                    # otherwise pass its open transaction to whoever
                    # gets this connection next.
                    conn.rollback()
                except sqlite3.Error:
                    # Unusable: drop it rather than hand it out.  Its
                    # descriptors are not recoverable anyway while the
                    # main connection stays open.
                    continue
                self._all_conns[threading.current_thread()] = conn
                return conn

        # Nothing to reuse.  Opened outside the lock, since this does
        # file I/O and runs the PRAGMAs.
        return self._create_connection()

    def _get_connection(self) -> sqlite3.Connection:
        """Get the connection for the current thread.

        A thread that already owns one gets it back with no locking at
        all, which is what keeps concurrent access from a
        ThreadPoolExecutor cheap.  A thread that does not goes through
        :meth:`_acquire_connection`, which prefers a connection left
        behind by a finished thread over opening another one.

        Returns:
            SQLite connection for current thread
        """
        # Check if this thread already has a connection
        conn = getattr(self._local, 'conn', None)
        if conn is not None:
            return conn

        conn = self._acquire_connection()
        self._local.conn = conn
        return conn

    @contextmanager
    def _conn_read(self):
        """Yield a per-thread SQLite connection for a read-only path.

        Two disciplined helpers front every SQLite access in the mixins :
        :meth:`_conn_read` for lookups and :meth:`_conn_write` for
        anything that mutates rows.  They exist because we open every
        connection with ``check_same_thread=False`` for
        ThreadPoolExecutor friendliness ; that unlocks concurrent
        sharing but does NOT auto-serialise writes, so any code path
        that touches ``self.conn`` directly (main-thread connection)
        from a worker thread has a live SQLITE_MISUSE window whenever
        another thread is mid-statement on the same handle.

        Reads use the thread-local connection with no lock — SQLite
        WAL supports many concurrent readers, each on its own
        connection, without contention.
        """
        yield self._get_connection()

    @contextmanager
    def _conn_write(self):
        """Yield a per-thread SQLite connection with the write lock held.

        Callers doing INSERT / UPDATE / DELETE / commit go through
        this to serialise writers against each other.  The per-thread
        connection stays the same as :meth:`_conn_read` — the lock
        only bounds the write critical section.

        See :meth:`_conn_read` for the rationale behind the two-helper
        discipline.
        """
        with self._lock:
            yield self._get_connection()

    def _detect_schema_version(self) -> int:
        """Detect schema version from existing tables when schema_info is missing.

        This handles databases created before schema_info was added.

        Returns:
            Detected schema version (0 if empty/unknown)
        """
        import logging
        logger = logging.getLogger(__name__)

        # Check if media table exists
        cursor = self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='media'"
        )
        if not cursor.fetchone():
            return 0  # Empty database

        # Check for v8 features (server table)
        cursor = self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='server'"
        )
        if cursor.fetchone():
            # v8 - has server table
            # Create schema_info if missing
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS schema_info (
                    version INTEGER PRIMARY KEY
                )
            """)
            self.conn.execute("INSERT OR REPLACE INTO schema_info (version) VALUES (8)")
            self.conn.commit()
            logger.info("Detected schema version 8 (has server table)")
            return 8

        # Check for v7 features (peer_downloads table)
        cursor = self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='peer_downloads'"
        )
        if cursor.fetchone():
            # v7 - has peer_downloads but no server
            # Create schema_info table and set version
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS schema_info (
                    version INTEGER PRIMARY KEY
                )
            """)
            self.conn.execute("INSERT OR REPLACE INTO schema_info (version) VALUES (7)")
            self.conn.commit()
            logger.info("Detected schema version 7 (has peer_downloads, no server)")
            return 7

        # Check for v6 features (config table with kernel_keep)
        cursor = self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='config'"
        )
        if cursor.fetchone():
            # v6 or earlier with config
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS schema_info (
                    version INTEGER PRIMARY KEY
                )
            """)
            self.conn.execute("INSERT OR REPLACE INTO schema_info (version) VALUES (6)")
            self.conn.commit()
            logger.info("Detected schema version 6 (has config table)")
            return 6

        # Has media table but nothing else - assume old version
        logger.warning("Unknown schema version, assuming version 6")
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS schema_info (
                version INTEGER PRIMARY KEY
            )
        """)
        self.conn.execute("INSERT OR REPLACE INTO schema_info (version) VALUES (6)")
        self.conn.commit()
        return 6

    def _init_schema(self):
        """Initialize or migrate database schema."""
        # Check existing schema version
        try:
            cursor = self.conn.execute("SELECT version FROM schema_info LIMIT 1")
            row = cursor.fetchone()
            current_version = row[0] if row else 0
        except sqlite3.OperationalError:
            # No schema_info table - detect version from existing schema
            current_version = self._detect_schema_version()

        if current_version == 0:
            # Fresh database - create full schema
            self.conn.executescript(SCHEMA)
            self.conn.execute(
                "INSERT OR REPLACE INTO schema_info (version) VALUES (?)",
                (SCHEMA_VERSION,)
            )
            self.conn.commit()
        elif current_version < SCHEMA_VERSION:
            # Apply migrations incrementally
            self._apply_migrations(current_version)
        elif current_version > SCHEMA_VERSION:
            # Future version - warn but try to continue
            import logging
            logging.warning(
                f"Database schema version {current_version} is newer than "
                f"supported version {SCHEMA_VERSION}. Consider upgrading urpm."
            )

    def _apply_migrations(self, from_version: int):
        """Apply all migrations from from_version to SCHEMA_VERSION."""
        import logging
        logger = logging.getLogger(__name__)

        version = from_version
        while version < SCHEMA_VERSION:
            if version not in MIGRATIONS:
                # No migration path - must recreate (shouldn't happen with proper migrations)
                logger.error(
                    f"No migration from version {version}. "
                    f"Database will be recreated (data loss!)."
                )
                self.conn.close()
                self.db_path.unlink(missing_ok=True)
                self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
                self.conn.row_factory = sqlite3.Row
                self.conn.execute("PRAGMA journal_mode=WAL")
                self.conn.execute("PRAGMA synchronous=NORMAL")
                self.conn.execute("PRAGMA foreign_keys=ON")
                _register_rpm_collation(self.conn)
                self.conn.executescript(SCHEMA)
                version = SCHEMA_VERSION
                break

            to_version, migration_sql = MIGRATIONS[version]
            logger.info(f"Migrating database schema v{version} -> v{to_version}")

            try:
                # Retry logic for database lock (urpmd may be running)
                max_retries = 10
                retry_delay = 0.5
                for attempt in range(max_retries):
                    try:
                        self.conn.executescript(migration_sql)
                        self.conn.execute(
                            "UPDATE schema_info SET version = ?", (to_version,)
                        )
                        self.conn.commit()
                        break
                    except sqlite3.OperationalError as e:
                        if "locked" in str(e) and attempt < max_retries - 1:
                            if attempt == 0:
                                logger.warning("Database locked (urpmd running?), waiting...")
                            import time
                            time.sleep(retry_delay)
                        else:
                            raise

                # Run post-migration data fixups
                if version == 7 and to_version == 8:
                    self._migrate_v7_to_v8_data(logger)
                elif version == 8 and to_version == 9:
                    # For databases that migrated v7->v8 before directory migration was added
                    self._migrate_media_directories(logger)
                elif version == 9 and to_version == 10:
                    self._migrate_v9_to_v10_test_servers(logger)
                elif version == 18 and to_version == 19:
                    print("A new column 'filesize' has been added in database. To populate it, launch the command:\n   'urpm media update'")
                elif version == 35 and to_version == 36:
                    self._migrate_v35_to_v36_indexes(logger)
                elif version == 36 and to_version == 37:
                    self._migrate_v36_to_v37_drop_mageia_version(logger)
                elif version == 37 and to_version == 38:
                    self._migrate_v37_to_v38_server_media_path(logger)
                elif version == 38 and to_version == 39:
                    self._migrate_v38_to_v39_held_evr(logger)
                version = to_version
            except sqlite3.Error as e:
                logger.error(f"Migration v{version} -> v{to_version} failed: {e}")
                if "locked" in str(e):
                    raise RuntimeError(
                        "Database migration failed: database is locked.\n"
                        "Try, in a root shell: systemctl stop urpmd && "
                        "urpm --version && systemctl start urpmd"
                    )
                raise RuntimeError(f"Database migration failed: {e}")

        logger.info(f"Database schema is now at version {SCHEMA_VERSION}")

    def _migrate_v38_to_v39_held_evr(self, logger):
        """Record which build a hold froze.

        A hold locks the installed build in place, and until now only
        the name was kept, so neither the operator nor the code could
        say what had been pinned or notice that the package had moved
        anyway.  The column is added rather than the table recreated:
        the holds are the operator's own decisions and must survive the
        upgrade that adds the column.

        Existing rows keep ``NULL``, which reads as "pinned, build
        unknown" — true of every hold set before this.

        Skips silently when ``held_packages`` doesn't exist yet, and
        when the column is already there: test fixtures seed a database
        at schema v29-v35 with a partial schema that predates the hold
        table, then let the chain replay every hop up to the current
        version.
        """
        exists = self.conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='held_packages'"
        ).fetchone()
        if not exists:
            logger.debug("v39: held_packages absent, nothing to alter")
            return
        columns = {row[1] for row in
                   self.conn.execute("PRAGMA table_info(held_packages)")}
        if "held_evr" in columns:
            logger.debug("v39: held_packages.held_evr already present")
            return
        self.conn.execute(
            "ALTER TABLE held_packages ADD COLUMN held_evr TEXT")

    def _migrate_v37_to_v38_server_media_path(self, logger):
        """Add the per-(server, media) layout column.

        Mageia's mirror convention is that every mirror serves the
        whole set of sub-media at identical relative paths, which is
        why the layout lives on ``media.relative_path`` and is shared
        by all of a media's servers.  A pressed disc is the one source
        that breaks it: a Mageia 10 DVD serves core at
        ``x86_64/media/core`` where a mirror serves the same packages,
        at identical versions, at ``10/x86_64/media/core/release``.  A
        server ``base_path`` cannot bridge that, being a prefix rather
        than a layout, so the exception is recorded on the link.

        Skips silently when ``server_media`` doesn't exist yet, and
        when the column is already there — test fixtures seed a DB at
        schema v29-v35 without the server tables and let the chain
        replay every hop up to the current version.
        """
        exists = self.conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='server_media'"
        ).fetchone()
        if not exists:
            logger.debug("v38: server_media absent, nothing to alter")
            return
        columns = {row[1] for row in
                   self.conn.execute("PRAGMA table_info(server_media)")}
        if "relative_path" in columns:
            logger.debug("v38: server_media.relative_path already present")
            return
        self.conn.execute(
            "ALTER TABLE server_media ADD COLUMN relative_path TEXT")
        self.conn.commit()

    def _migrate_v36_to_v37_drop_mageia_version(self, logger):
        """Retire the ``mageia-version`` config pin.

        ``version-mode`` (system|cauldron|auto) is now the single
        source of truth for release identity ; the numeric side lives
        in ``/etc/os-release`` (host, or a stub seeded by
        :func:`urpm.cli.commands.media._seed_stub_os_release` in
        cross-version chroots).  Any value still stored under
        ``mageia-version`` is stale and would silently outvote the
        new mechanism if left in place.

        Skips silently when the ``config`` table doesn't exist yet —
        replaying the full migration chain from an old test fixture
        can land here before the table gets created.
        """
        exists = self.conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='config'"
        ).fetchone()
        if not exists:
            logger.debug("v37: config table absent, nothing to delete")
            return
        self.conn.execute("DELETE FROM config WHERE key = 'mageia-version'")
        self.conn.commit()

    def _migrate_v35_to_v36_indexes(self, logger):
        """Back-fill pkg_id indexes on the four weak-dependency tables.

        Without an index on ``pkg_id`` each ``DELETE FROM packages``
        forces SQLite to full-scan each of these tables for FK
        integrity — on a 40k-package DB, dropping 50 media took
        31.84 s.  With the indexes the same operation is sub-second.

        Skips any table that doesn't exist in this DB (older test
        fixtures create only a subset of the schema).  Real DBs
        always carry all four tables since v22, so this is a no-op
        on production upgrades besides the desired index creation.
        """
        WEAK_DEP_TABLES = ("recommends", "suggests", "supplements", "enhances")
        existing = {
            r[0] for r in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        for tbl in WEAK_DEP_TABLES:
            if tbl not in existing:
                logger.debug(f"v36: table {tbl} absent, skipping index")
                continue
            self.conn.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{tbl}_pkg ON {tbl}(pkg_id)"
            )
        self.conn.commit()

    def _migrate_v7_to_v8_data(self, logger):
        """Migrate v7 media data to v8 format.

        - Parse existing media URLs
        - Fill in new columns (short_name, mageia_version, architecture, relative_path)
        - Create server entries
        - Link servers to media
        """
        from urllib.parse import urlparse

        # Known patterns for parsing
        KNOWN_VERSIONS = {'7', '8', '9', '10', 'cauldron'}
        KNOWN_ARCHES = {'x86_64', 'aarch64', 'armv7hl', 'i586', 'i686'}
        KNOWN_CLASSES = {'core', 'nonfree', 'tainted', 'debug'}
        KNOWN_TYPES = {'release', 'updates', 'backports', 'backports_testing',
                       'updates_testing', 'testing'}

        def parse_mageia_url(url):
            """Parse a Mageia media URL into components."""
            if not url:
                return None

            parsed = urlparse(url.rstrip('/'))
            if parsed.scheme == 'file':
                protocol = 'file'
                host = ''
                path = parsed.path
            elif parsed.scheme in ('http', 'https'):
                protocol = parsed.scheme
                host = parsed.netloc
                path = parsed.path
            else:
                return None

            parts = [p for p in path.split('/') if p]

            # Look for 'media' in path
            try:
                media_idx = parts.index('media')
            except ValueError:
                return None

            if media_idx < 2 or len(parts) < media_idx + 3:
                return None

            # Check for debug media: .../media/debug/{class}/{type}
            is_debug = False
            if parts[media_idx + 1] == 'debug':
                is_debug = True
                if len(parts) < media_idx + 4:
                    return None
                class_name = parts[media_idx + 2]
                type_name = parts[media_idx + 3]
            else:
                class_name = parts[media_idx + 1]
                type_name = parts[media_idx + 2]

            if class_name not in KNOWN_CLASSES:
                return None
            if type_name not in KNOWN_TYPES:
                return None

            arch = parts[media_idx - 1]
            version = parts[media_idx - 2]

            if arch not in KNOWN_ARCHES:
                return None
            if version not in KNOWN_VERSIONS:
                return None

            version_idx = media_idx - 2
            base_path_parts = parts[:version_idx]
            if base_path_parts:
                base_path = '/' + '/'.join(base_path_parts)
            else:
                base_path = ''

            relative_path = '/'.join(parts[version_idx:])
            if is_debug:
                short_name = f"debug_{class_name}_{type_name}"
            else:
                short_name = f"{class_name}_{type_name}"

            return {
                'protocol': protocol,
                'host': host,
                'base_path': base_path,
                'relative_path': relative_path,
                'version': version,
                'arch': arch,
                'class_name': class_name,
                'type_name': type_name,
                'short_name': short_name,
            }

        # Get all media with URLs
        cursor = self.conn.execute(
            "SELECT id, name, url FROM media WHERE url IS NOT NULL AND url != ''"
        )
        media_rows = cursor.fetchall()

        logger.info(f"Migrating {len(media_rows)} media entries to v8 format")

        # Track servers we've created (by protocol+host+base_path)
        servers = {}  # (protocol, host, base_path) -> server_id

        migrated = 0
        failed = 0

        for row in media_rows:
            media_id = row['id']
            media_name = row['name']
            url = row['url']

            parsed = parse_mageia_url(url)
            if not parsed:
                # Can't parse - keep as legacy
                logger.warning(f"Could not parse URL for media '{media_name}': {url}")
                # Set placeholder values so the schema is valid
                self.conn.execute("""
                    UPDATE media
                    SET short_name = ?, mageia_version = ?, architecture = ?,
                        relative_path = ?, is_official = 1
                    WHERE id = ?
                """, (media_name.lower().replace(' ', '_'), 'unknown', 'unknown',
                      '', media_id))
                failed += 1
                continue

            # Update media with parsed values
            self.conn.execute("""
                UPDATE media
                SET short_name = ?, mageia_version = ?, architecture = ?,
                    relative_path = ?, is_official = 1
                WHERE id = ?
            """, (parsed['short_name'], parsed['version'], parsed['arch'],
                  parsed['relative_path'], media_id))

            # Create or reuse server
            server_key = (parsed['protocol'], parsed['host'], parsed['base_path'])
            if server_key not in servers:
                # Generate server name
                if parsed['protocol'] == 'file':
                    server_name = 'local-mirror'
                else:
                    host = parsed['host']
                    if '.' in host:
                        first_part = host.split('.')[0]
                        if first_part in ('mirrors', 'mirror', 'ftp', 'www'):
                            parts = host.split('.')
                            if len(parts) > 1:
                                first_part = parts[1]
                        server_name = first_part
                    else:
                        server_name = host

                # Make unique if needed
                base_name = server_name
                counter = 1
                while True:
                    existing = self.conn.execute(
                        "SELECT id FROM server WHERE name = ?", (server_name,)
                    ).fetchone()
                    if not existing:
                        break
                    counter += 1
                    server_name = f"{base_name}-{counter}"

                # Insert server
                cursor = self.conn.execute("""
                    INSERT INTO server (name, protocol, host, base_path,
                                       is_official, enabled, priority, added_timestamp)
                    VALUES (?, ?, ?, ?, 1, 1, 50, ?)
                """, (server_name, parsed['protocol'], parsed['host'],
                      parsed['base_path'], int(time.time())))
                server_id = cursor.lastrowid
                servers[server_key] = server_id
                logger.info(f"Created server '{server_name}' (id={server_id})")
            else:
                server_id = servers[server_key]

            # Create server_media link
            self.conn.execute("""
                INSERT OR IGNORE INTO server_media (server_id, media_id, added_timestamp)
                VALUES (?, ?, ?)
            """, (server_id, media_id, int(time.time())))

            migrated += 1

        self.conn.commit()
        logger.info(f"Migration complete: {migrated} migrated, {failed} could not be parsed")

        # Migrate directory structure: <hostname>/<media_name>/ -> official/<relative_path>/
        self._migrate_media_directories(logger)

    def _migrate_media_directories(self, logger):
        """Migrate media directories from old to new structure.

        Old: <base_dir>/medias/<hostname>/<media_name>/
        New: <base_dir>/medias/official/<relative_path>/
             <base_dir>/medias/custom/<short_name>/
        """
        import shutil
        from .config import get_base_dir

        base_dir = get_base_dir()
        medias_dir = base_dir / "medias"

        if not medias_dir.exists():
            logger.info("No medias directory to migrate")
            return

        # Get all media with their old URL (for hostname extraction) and new paths
        cursor = self.conn.execute("""
            SELECT m.id, m.name, m.url, m.relative_path, m.is_official, m.short_name
            FROM media m
            WHERE m.relative_path IS NOT NULL AND m.relative_path != ''
        """)

        moved = 0
        for row in cursor:
            media_name = row['name']
            url = row['url']
            relative_path = row['relative_path']
            is_official = row['is_official']
            short_name = row['short_name']

            if not url:
                continue

            # Extract hostname from URL for old path
            from urllib.parse import urlparse
            parsed = urlparse(url)
            if parsed.scheme == 'file':
                hostname = 'local'
            else:
                hostname = parsed.netloc or 'local'

            # Old path: <medias>/<hostname>/<media_name>/
            old_path = medias_dir / hostname / media_name

            # New path based on official or custom
            if is_official:
                new_path = medias_dir / "official" / relative_path
            else:
                new_path = medias_dir / "custom" / short_name

            if not old_path.exists():
                continue

            if new_path.exists():
                logger.warning(f"Target path already exists, skipping: {new_path}")
                continue

            try:
                new_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(old_path), str(new_path))
                logger.info(f"Moved {old_path} -> {new_path}")
                moved += 1
            except Exception as e:
                logger.warning(f"Failed to move {old_path}: {e}")

        # Clean up empty hostname directories
        if medias_dir.exists():
            for item in medias_dir.iterdir():
                if item.is_dir() and item.name not in ('official', 'custom'):
                    try:
                        # Only remove if empty
                        if not any(item.iterdir()):
                            item.rmdir()
                            logger.info(f"Removed empty directory: {item}")
                    except Exception:
                        pass

        if moved:
            logger.info(f"Migrated {moved} media directories to new structure")

    def _migrate_v9_to_v10_test_servers(self, logger):
        """Test all servers for IPv4/IPv6 connectivity and update ip_mode."""
        from .config import test_server_ip_connectivity

        cursor = self.conn.execute(
            "SELECT id, name, protocol, host FROM server WHERE protocol IN ('http', 'https')"
        )
        servers = cursor.fetchall()

        if not servers:
            logger.info("No remote servers to test for IP connectivity")
            return

        logger.info(f"Testing IP connectivity for {len(servers)} server(s)...")

        for srv in servers:
            host = srv['host']
            port = 443 if srv['protocol'] == 'https' else 80

            try:
                ip_mode = test_server_ip_connectivity(host, port, timeout=5.0)
                self.conn.execute(
                    "UPDATE server SET ip_mode = ? WHERE id = ?",
                    (ip_mode, srv['id'])
                )
                logger.info(f"  {srv['name']} ({host}): {ip_mode}")
            except Exception as e:
                logger.warning(f"  {srv['name']} ({host}): test failed ({e}), keeping 'auto'")

        self.conn.commit()

    def ensure_wal_readable(self):
        """Ensure WAL auxiliary files exist and are world-readable.

        SQLite WAL mode uses two auxiliary files (-wal and -shm) that must
        be present and readable for ``mode=ro`` connections to work.  Root
        processes (urpm CLI, urpmd scheduler) call this method to guarantee
        that non-root users can read the database.

        Safe to call at any time — skips silently when not running as root
        or when the DB file doesn't exist yet.
        """
        import os
        if os.getuid() != 0 or not self.db_path.exists():
            return

        for suffix in ('-wal', '-shm'):
            aux = self.db_path.with_suffix(self.db_path.suffix + suffix)
            try:
                if aux.exists():
                    # Ensure world-readable
                    st = aux.stat()
                    if not (st.st_mode & 0o004):
                        aux.chmod(st.st_mode | 0o044)
                else:
                    # SQLite may have cleaned up after checkpoint — recreate
                    aux.touch()
                    aux.chmod(0o644)
            except OSError:
                pass

    def reset_after_fork(self) -> None:
        """Discard connections inherited from a pre-fork parent.

        SQLite's upstream guidance is unambiguous : « Do not carry
        an open database connection across a fork ».  A forked child
        that keeps its parent's connection risks WAL journal
        corruption because both processes share the ``-shm`` memory
        map for coordination.

        This method invalidates the tracked ``_all_conns`` and clears
        the thread-local pointer WITHOUT closing the underlying fds
        (the parent still needs them).  A subsequent
        :meth:`_get_connection` will open a fresh connection with a
        brand-new WAL setup, safe from the parent's activity.

        Call sites : any code that :func:`os.fork` s and expects the
        child to use the database.  See :func:`transaction_queue.
        _child_process` for the canonical example (SPEC_DISTUPGRADE
        §3.B TB.3).
        """
        with self._all_conns_lock:
            # Drop references without closing — the parent still owns
            # these fds and would notice a close in the middle of its
            # own operation.  The idle pool goes too : those are the
            # parent's connections just as much, and reusing one in the
            # child is exactly what SQLite forbids.
            self._all_conns.clear()
            self._idle_conns.clear()
        self.conn = None
        if hasattr(self._local, "conn"):
            self._local.conn = None

    def close(self):
        """Close database connection.

        Closes every connection tracked in ``_all_conns`` -- that
        includes the main-thread connection AND every per-thread
        connection handed out by ``_get_connection`` to a worker
        thread.  ``sqlite3.Connection.close()`` is safe to call from
        another thread when the connection was created with
        ``check_same_thread=False`` (which we do in
        ``_create_connection``), and calling ``close()`` twice on the
        same connection is a documented no-op, so this is safe for
        re-entrant ``close()`` calls too.

        When running as root, ensures -wal/-shm files persist with
        world-readable permissions so non-root users can open the DB
        in read-only mode.
        """
        if not self.read_only:
            self.ensure_wal_readable()
        # Close every tracked connection: the main thread's, every
        # live thread's, and the idle ones waiting to be reused.
        with self._all_conns_lock:
            for conn in list(self._all_conns.values()) + self._idle_conns:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            self._all_conns.clear()
            self._idle_conns.clear()
        self.conn = None
        # Clear thread-local reference if in main thread
        if hasattr(self._local, 'conn'):
            self._local.conn = None
        # After close, SQLite may checkpoint and delete -wal/-shm.
        # Re-ensure they exist for non-root readers.
        if not self.read_only:
            self.ensure_wal_readable()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    # =========================================================================
    # Package import
    # =========================================================================

    def import_packages(self, packages: Iterator[Dict], media_id: int = None,
                        source: str = 'synthesis', progress_callback=None,
                        batch_size: int = 1000):
        """Import packages from a parsed synthesis or hdlist.

        Uses bulk inserts for performance. Thread-safe via lock and
        thread-local connections.

        Args:
            packages: Iterator of package dictionaries
            media_id: Associated media ID (optional)
            source: Source type ('synthesis' or 'hdlist')
            progress_callback: Optional callback(count, pkg_name)
            batch_size: Number of packages per batch
        """
        with self._conn_write() as conn:
            return self._import_packages_unlocked(
                conn, packages, media_id, source, progress_callback, batch_size
            )

    def _import_packages_unlocked(self, conn: sqlite3.Connection,
                                  packages: Iterator[Dict], media_id: int = None,
                                  source: str = 'synthesis', progress_callback=None,
                                  batch_size: int = 1000):
        """Internal import implementation (must hold lock).

        Args:
            conn: SQLite connection to use (thread-local)
        """
        import os
        import logging
        pkg_logger = logging.getLogger(__name__)

        timestamp = int(time.time())

        # Collect all packages first
        all_packages = list(packages)
        total = len(all_packages)
        imported_nevras = {pkg['nevra'] for pkg in all_packages}

        if progress_callback:
            progress_callback(0, "preparing...")

        # Begin transaction
        conn.execute("BEGIN TRANSACTION")

        try:
            # Step 1: Delete all dependencies for this media (they can change)
            if media_id:
                if progress_callback:
                    progress_callback(0, "clearing dependencies...")
                for table in ('requires', 'provides', 'conflicts', 'obsoletes',
                              'recommends', 'suggests', 'supplements', 'enhances'):
                    conn.execute(f"""
                        DELETE FROM {table} WHERE pkg_id IN
                        (SELECT id FROM packages WHERE media_id = ?)
                    """, (media_id,))

            # Step 2: Find obsolete packages (in DB but not in new synthesis)
            obsolete_packages = []
            if media_id:
                cursor = conn.execute(
                    "SELECT id, nevra, name, version, release, arch FROM packages WHERE media_id = ?",
                    (media_id,)
                )
                for row in cursor:
                    if row['nevra'] not in imported_nevras:
                        obsolete_packages.append(dict(row))

            # Step 3: Delete local cached files for obsolete packages
            if obsolete_packages:
                if progress_callback:
                    progress_callback(0, f"removing {len(obsolete_packages)} obsolete packages...")

                from .config import get_base_dir
                base_dir = get_base_dir()

                for pkg in obsolete_packages:
                    filename = f"{pkg['name']}-{pkg['version']}-{pkg['release']}.{pkg['arch']}.rpm"
                    # Query and delete cache_files using the SAME connection
                    # already in transaction.  Calling self.get_cache_file() /
                    # self.delete_cache_file() would use _get_connection() which
                    # may return a different thread-local connection, and
                    # delete_cache_file() does its own commit() — which would
                    # prematurely commit the import transaction, corrupting the DB.
                    cursor = conn.execute(
                        "SELECT file_path FROM cache_files WHERE filename = ? AND media_id = ?",
                        (filename, media_id)
                    )
                    cache_row = cursor.fetchone()
                    if cache_row:
                        file_path = base_dir / "medias" / cache_row['file_path']
                        try:
                            if file_path.exists():
                                os.unlink(file_path)
                                pkg_logger.debug(f"Deleted obsolete cached file: {filename}")
                        except OSError as e:
                            pkg_logger.warning(f"Could not delete {file_path}: {e}")
                        conn.execute(
                            "DELETE FROM cache_files WHERE filename = ? AND media_id = ?",
                            (filename, media_id)
                        )

                # Delete obsolete packages from DB.
                #
                # ``json_each`` instead of a literal ``IN (?, ?, …)``:
                # that list has one parameter per obsolete package and
                # grows with the media, past SQLite's parameter limit
                # (32766 here, 999 on older builds).  Observed in the
                # field at 34373 rows, when a Core Release's metadata
                # source moved from a mirror to an installation disc:
                # the update died on "too many SQL variables" after
                # the download had already succeeded.  As a JSON array
                # the whole set is one bound parameter, so there is no
                # limit left to respect.
                obsolete_ids = [p['id'] for p in obsolete_packages]
                conn.execute(
                    "DELETE FROM packages "
                    "WHERE id IN (SELECT value FROM json_each(?))",
                    (json.dumps(obsolete_ids),)
                )

            # Step 4: UPSERT packages (preserves added_timestamp and server_last_modified)
            if progress_callback:
                progress_callback(0, "upserting packages...")

            pkg_rows = []
            for pkg in all_packages:
                hash_data = f"{pkg['nevra']}|{pkg.get('summary', '')}"
                pkg_hash = hashlib.sha256(hash_data.encode()).hexdigest()[:16]

                pkg_rows.append((
                    media_id,
                    pkg['name'],
                    pkg.get('epoch', 0),
                    pkg['version'],
                    pkg['release'],
                    pkg['arch'],
                    pkg['name'].lower(),
                    pkg['nevra'],
                    pkg['filesize'],
                    pkg.get('summary', ''),
                    pkg.get('description', ''),
                    pkg.get('size', 0),
                    pkg.get('group', ''),
                    pkg.get('url', ''),
                    pkg.get('license', ''),
                    source,
                    pkg_hash,
                    timestamp
                ))

            conn.executemany("""
                INSERT INTO packages
                (media_id, name, epoch, version, release, arch, name_lower, nevra,
                 filesize, summary, description, size, group_name, url, license,
                 source, pkg_hash, added_timestamp)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(nevra, media_id) DO UPDATE SET
                    name = excluded.name,
                    epoch = excluded.epoch,
                    version = excluded.version,
                    release = excluded.release,
                    arch = excluded.arch,
                    name_lower = excluded.name_lower,
                    filesize = excluded.filesize,
                    summary = excluded.summary,
                    description = excluded.description,
                    size = excluded.size,
                    group_name = excluded.group_name,
                    url = excluded.url,
                    license = excluded.license,
                    source = excluded.source,
                    pkg_hash = excluded.pkg_hash
                    -- added_timestamp and server_last_modified NOT updated
            """, pkg_rows)

            if progress_callback:
                progress_callback(total, "indexing deps...")

            # Build nevra -> pkg_id mapping
            cursor = conn.execute(
                "SELECT id, nevra FROM packages WHERE media_id = ?",
                (media_id,)
            )
            nevra_to_id = {row[1]: row[0] for row in cursor}

            # Step 5: Collect and insert all dependencies
            requires_rows = []
            provides_rows = []
            conflicts_rows = []
            obsoletes_rows = []
            recommends_rows = []
            suggests_rows = []
            supplements_rows = []
            enhances_rows = []

            for pkg in all_packages:
                pkg_id = nevra_to_id.get(pkg['nevra'])
                if not pkg_id:
                    continue

                for cap in pkg.get('requires', []):
                    requires_rows.append((pkg_id, cap))
                for cap in pkg.get('provides', []):
                    provides_rows.append((pkg_id, cap))
                for cap in pkg.get('conflicts', []):
                    conflicts_rows.append((pkg_id, cap))
                for cap in pkg.get('obsoletes', []):
                    obsoletes_rows.append((pkg_id, cap))
                for cap in pkg.get('recommends', []):
                    recommends_rows.append((pkg_id, cap))
                for cap in pkg.get('suggests', []):
                    suggests_rows.append((pkg_id, cap))
                for cap in pkg.get('supplements', []):
                    supplements_rows.append((pkg_id, cap))
                for cap in pkg.get('enhances', []):
                    enhances_rows.append((pkg_id, cap))

            # Bulk insert dependencies
            if requires_rows:
                conn.executemany(
                    "INSERT INTO requires (pkg_id, capability) VALUES (?, ?)",
                    requires_rows
                )
            if provides_rows:
                conn.executemany(
                    "INSERT INTO provides (pkg_id, capability) VALUES (?, ?)",
                    provides_rows
                )
            if conflicts_rows:
                conn.executemany(
                    "INSERT INTO conflicts (pkg_id, capability) VALUES (?, ?)",
                    conflicts_rows
                )
            if obsoletes_rows:
                conn.executemany(
                    "INSERT INTO obsoletes (pkg_id, capability) VALUES (?, ?)",
                    obsoletes_rows
                )
            # Weak dependencies
            if recommends_rows:
                conn.executemany(
                    "INSERT INTO recommends (pkg_id, capability) VALUES (?, ?)",
                    recommends_rows
                )
            if suggests_rows:
                conn.executemany(
                    "INSERT INTO suggests (pkg_id, capability) VALUES (?, ?)",
                    suggests_rows
                )
            if supplements_rows:
                conn.executemany(
                    "INSERT INTO supplements (pkg_id, capability) VALUES (?, ?)",
                    supplements_rows
                )
            if enhances_rows:
                conn.executemany(
                    "INSERT INTO enhances (pkg_id, capability) VALUES (?, ?)",
                    enhances_rows
                )

            conn.commit()

            # Rebuild FTS index after commit — external content FTS5
            # requires a full rebuild because targeted DELETE/INSERT
            # can desync when the content table changes mid-transaction.
            if media_id and self._has_packages_fts(conn):
                if progress_callback:
                    progress_callback(total, "updating search index...")
                conn.execute(
                    "INSERT INTO packages_fts(packages_fts) VALUES('rebuild')"
                )
                conn.commit()

            if progress_callback:
                progress_callback(total, "done")

            return total

        except Exception as e:
            conn.rollback()
            raise e

    def clear_media_packages(self, media_id: int):
        """Remove all packages from a media.

        Deletes from child tables first to avoid slow CASCADE.
        """
        with self._conn_write() as conn:
            # Delete dependencies first (faster than CASCADE)
            pkg_subquery = "(SELECT id FROM packages WHERE media_id = ?)"
            for table in ('requires', 'provides', 'conflicts', 'obsoletes',
                          'recommends', 'suggests', 'supplements', 'enhances'):
                conn.execute(
                    f"DELETE FROM {table} WHERE pkg_id IN {pkg_subquery}",
                    (media_id,)
                )

            # Now delete packages
            conn.execute("DELETE FROM packages WHERE media_id = ?", (media_id,))
            conn.commit()

            # Rebuild FTS index after delete (full rebuild is safest with
            # external content mode — targeted deletes can desync)
            if self._has_packages_fts(conn):
                conn.execute(
                    "INSERT INTO packages_fts(packages_fts) VALUES('rebuild')"
                )
                conn.commit()

    # =========================================================================
    # Package queries
    # =========================================================================

    def _get_accepted_versions(self) -> Optional[set]:
        """Get the set of accepted media versions for queries.

        Uses get_accepted_versions() which respects the version-mode config.
        Returns None if no version filtering should be applied.
        """
        from .config import get_accepted_versions, get_system_version

        # ``get_system_version(root=self.urpm_root)`` reads ``/etc/os-release``
        # from the DB's own filesystem : host for a normal DB, the
        # chroot's own root for a mkimage bootstrap.  ``cmd_init``
        # seeds a stub os-release inside cross-version chroots so
        # this call gives the right answer before any package is
        # installed there.  ``version-mode`` (system|cauldron|auto)
        # rides on top and is honoured by ``get_accepted_versions``.
        sv = get_system_version(root=self.urpm_root)
        accepted, needs_choice, info = get_accepted_versions(self, sv)

        if accepted:
            return accepted

        if needs_choice:
            # Ambiguous (mix of cauldron + numeric) - accept all
            return None

        # Fallback to system version
        return {sv} if sv else None

    def _build_version_filter(self, table_alias: str = "m") -> tuple:
        """Build SQL version filter clause and params.

        Returns:
            (join_clause, where_clause, params) where:
            - join_clause: JOIN media ... (or empty string)
            - where_clause: AND m.mageia_version IN (...) (or empty string)
            - params: tuple of version values
        """
        accepted = self._get_accepted_versions()
        if not accepted:
            return "", "", ()

        join_clause = f"JOIN media {table_alias} ON p.media_id = {table_alias}.id"
        placeholders = ','.join('?' * len(accepted))
        where_clause = f"AND {table_alias}.mageia_version IN ({placeholders})"
        return join_clause, where_clause, tuple(accepted)

    def _has_packages_fts(self, conn=None) -> bool:
        """Check if the packages_fts virtual table exists."""
        if conn is not None:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='packages_fts'"
            ).fetchone()
            return row is not None
        with self._conn_read() as c:
            row = c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='packages_fts'"
            ).fetchone()
        return row is not None

    def _augment_with_media_name(self, results: List[Dict]) -> None:
        """Fill the ``media_name`` key on each result dict.

        The various search / resolve SELECTs do not carry a
        ``LEFT JOIN media`` because they were designed before the
        PackageKit backend needed the repository origin.  Rather than
        touching every one of them, this helper resolves the join
        once at the Python layer via a single ``id IN (…)`` query.

        Rows that already have a ``media_name`` set (some callers do
        the join themselves) are left untouched.  Rows without a
        ``media_id`` fall through with ``media_name = None`` — the
        caller must then either read it from another source or fall
        back to a repository-agnostic placeholder.
        """
        need_id_lookup = [pkg for pkg in results
                          if 'media_name' not in pkg]
        if not need_id_lookup:
            return

        # ``packages.media_id`` is on the row already for anything that
        # went through get_package / get_package_smart, but the search
        # helpers do not project it.  Query it in batch here.
        pkg_ids = [pkg['id'] for pkg in need_id_lookup if pkg.get('id')]
        if not pkg_ids:
            for pkg in need_id_lookup:
                pkg['media_name'] = None
            return

        with self._conn_read() as conn:
            # ``json_each`` and not a literal ``IN (?, ?, …)``: this list
            # is as long as the caller's result set, which a bare search
            # or a full listing makes arbitrarily long, and one
            # parameter per id would pass SQLite's limit.
            cursor = conn.execute("""
                SELECT p.id, m.name AS media_name
                FROM packages p
                LEFT JOIN media m ON m.id = p.media_id
                WHERE p.id IN (SELECT value FROM json_each(?))
            """, (json.dumps(pkg_ids),))
            name_by_id = {row['id']: row['media_name'] for row in cursor}
        for pkg in need_id_lookup:
            pkg['media_name'] = name_by_id.get(pkg.get('id'))

    def search(self, pattern: str, limit: int = None, search_provides: bool = False) -> List[Dict]:
        """Search packages by name, summary, and optionally provides.

        Uses FTS5 full-text index when available (fast), falls back to
        LIKE queries otherwise.

        Search order (results are deduplicated):
            1. Package name + summary + description (via FTS or LIKE)
            2. Provides capabilities (if search_provides=True, always LIKE)

        Filters by system version to avoid returning packages from other
        Mageia versions (e.g., mga9 packages on a mga10 system).

        Args:
            pattern: Search pattern (case-insensitive substring match)
            limit: Maximum results to return (None = no limit)
            search_provides: If True, also search in provides capabilities

        Returns:
            List of package dicts. May include 'matched_provide' or
            'matched_summary' keys indicating how the package was found.
        """
        results = []
        seen_ids = set()

        # Build version filter (respects version-mode config)
        version_join, version_filter, version_params = self._build_version_filter()

        if self._has_packages_fts():
            results, seen_ids = self._search_fts(
                pattern, limit, version_join, version_filter, version_params)
        else:
            results, seen_ids = self._search_like(
                pattern, limit, version_join, version_filter, version_params)

        # Search in provides if requested (always LIKE — capabilities are not free text)
        if search_provides and (limit is None or len(results) < limit):
            pattern_lower = f'%{pattern.lower()}%'
            provides_params = (pattern_lower,) + version_params
            with self._conn_read() as conn:
                if limit:
                    remaining = limit - len(results)
                    cursor = conn.execute(f"""
                        SELECT DISTINCT p.id, p.name, p.version, p.release, p.arch,
                               p.nevra, p.summary, p.size, pr.capability as matched_provide
                        FROM packages p
                        JOIN provides pr ON pr.pkg_id = p.id
                        {version_join}
                        WHERE LOWER(pr.capability) LIKE ? {version_filter}
                        ORDER BY p.name_lower
                        LIMIT ?
                    """, provides_params + (remaining + len(seen_ids),))
                else:
                    cursor = conn.execute(f"""
                        SELECT DISTINCT p.id, p.name, p.version, p.release, p.arch,
                               p.nevra, p.summary, p.size, pr.capability as matched_provide
                        FROM packages p
                        JOIN provides pr ON pr.pkg_id = p.id
                        {version_join}
                        WHERE LOWER(pr.capability) LIKE ? {version_filter}
                        ORDER BY p.name_lower
                    """, provides_params)

                for row in cursor:
                    pkg = dict(row)
                    if pkg['id'] not in seen_ids:
                        seen_ids.add(pkg['id'])
                        results.append(pkg)
                        if limit and len(results) >= limit:
                            break

        # Deduplicate by NEVRA — the same noarch package can appear in
        # both x86_64 and i586 media with different database IDs.
        seen_nevras = set()
        unique = []
        for pkg in results:
            nevra = pkg.get('nevra') or f"{pkg['name']}-{pkg['version']}-{pkg['release']}.{pkg['arch']}"
            if nevra not in seen_nevras:
                seen_nevras.add(nevra)
                unique.append(pkg)
        results = unique

        # Install status, matched on the exact build.  A medium routinely
        # carries several versions of a name; keying on the name alone
        # flagged all of them installed at once, so the PackageKit backend
        # emitted five "installed" firefoxes at five different versions.
        #
        installed_builds = self._installed_build_keys()
        for pkg in results:
            pkg['installed'] = (
                pkg['name'], pkg.get('version', ''),
                pkg.get('release', ''), pkg.get('arch'),
            ) in installed_builds

        # Enrich with media_name — the PackageKit backend needs this
        # to build a proper ``package_id`` data field (repo name for
        # available packages, "installed" for installed ones).
        self._augment_with_media_name(results)

        return results

    def _search_fts(self, pattern: str, limit: int,
                    version_join: str, version_filter: str,
                    version_params: tuple) -> tuple:
        """Search packages using FTS5 index.

        FTS5 MATCH with prefix query (``term*``) matches word prefixes,
        so ``fire`` finds ``firefox``.  Name matches are ranked first
        (via ``rank`` column), then summary/description matches are
        flagged with ``matched_summary``.

        The ``CROSS JOIN`` is load-bearing and must not be relaxed to a
        plain ``JOIN``.  SQLite has no cost estimate for a virtual table,
        so as soon as the ``media`` join appears it picks the ruinous
        order ``media`` → ``packages`` → ``packages_fts``: instead of
        reading the match set once, it re-runs the full-text query for
        every package of the enabled media.  ``CROSS JOIN`` is SQLite's
        documented way to pin the loop nesting, and it forces the only
        sane order, ``packages_fts`` first, then each hit by rowid.
        Measured on a full Mageia 10 media set, searching ``lib`` went
        from over 45 seconds (killed, never completed) to 31 ms.

        Returns:
            (results, seen_ids) tuple
        """
        # Escape FTS5 special characters and build prefix query
        safe = pattern.replace('"', '""')
        fts_query = f'"{safe}"*'

        params = version_params
        limit_clause = f"LIMIT ?" if limit else ""
        limit_params = (limit,) if limit else ()

        with self._conn_read() as conn:
            cursor = conn.execute(f"""
                SELECT p.id, p.name, p.version, p.release, p.arch,
                       p.nevra, p.summary, p.size,
                       (p.name_lower LIKE ?) AS is_name_match
                FROM packages_fts fts
                CROSS JOIN packages p ON p.id = fts.rowid
                {version_join}
                WHERE packages_fts MATCH ? {version_filter}
                ORDER BY is_name_match DESC, p.name_lower
                {limit_clause}
            """, (f'%{pattern.lower()}%', fts_query) + params + limit_params)

            results = []
            seen_ids = set()
            for row in cursor:
                pkg = dict(row)
                if not pkg.pop('is_name_match', 0):
                    pkg['matched_summary'] = True
                results.append(pkg)
                seen_ids.add(pkg['id'])

        return results, seen_ids

    def _search_like(self, pattern: str, limit: int,
                     version_join: str, version_filter: str,
                     version_params: tuple) -> tuple:
        """Fallback search using LIKE queries (no FTS index).

        Three sequential queries: name, then summary/description.

        Returns:
            (results, seen_ids) tuple
        """
        pattern_lower = f'%{pattern.lower()}%'
        results = []
        seen_ids = set()
        base_params = (pattern_lower,) + version_params

        with self._conn_read() as conn:
            # Search by name
            if limit:
                cursor = conn.execute(f"""
                    SELECT p.id, p.name, p.version, p.release, p.arch, p.nevra, p.summary, p.size
                    FROM packages p
                    {version_join}
                    WHERE p.name_lower LIKE ? {version_filter}
                    ORDER BY p.name_lower
                    LIMIT ?
                """, base_params + (limit,))
            else:
                cursor = conn.execute(f"""
                    SELECT p.id, p.name, p.version, p.release, p.arch, p.nevra, p.summary, p.size
                    FROM packages p
                    {version_join}
                    WHERE p.name_lower LIKE ? {version_filter}
                    ORDER BY p.name_lower
                """, base_params)

            for row in cursor:
                pkg = dict(row)
                results.append(pkg)
                seen_ids.add(pkg['id'])

            # Search in summary/description
            if limit is None or len(results) < limit:
                if limit:
                    remaining = limit - len(results)
                    cursor = conn.execute(f"""
                        SELECT p.id, p.name, p.version, p.release, p.arch,
                               p.nevra, p.summary, p.size
                        FROM packages p
                        {version_join}
                        WHERE LOWER(p.summary) LIKE ? {version_filter}
                        ORDER BY p.name_lower
                        LIMIT ?
                    """, base_params + (remaining + len(seen_ids),))
                else:
                    cursor = conn.execute(f"""
                        SELECT p.id, p.name, p.version, p.release, p.arch,
                               p.nevra, p.summary, p.size
                        FROM packages p
                        {version_join}
                        WHERE LOWER(p.summary) LIKE ? {version_filter}
                        ORDER BY p.name_lower
                    """, base_params)

                for row in cursor:
                    pkg = dict(row)
                    if pkg['id'] not in seen_ids:
                        seen_ids.add(pkg['id'])
                        pkg['matched_summary'] = True
                        results.append(pkg)
                        if limit and len(results) >= limit:
                            break

        return results, seen_ids

    def get_package(self, name: str, arch: Optional[str] = None) -> Optional[Dict]:
        """Get a package by exact name (latest version).

        Filters by system version to avoid returning packages from other
        Mageia versions (e.g., mga9 packages on a mga10 system).

        Args:
            name: Package name (case-insensitive lookup).
            arch: Optional architecture hint. When provided, the query is
                restricted to packages whose ``arch`` matches ``arch`` or
                is ``noarch``. This avoids returning a row of a foreign
                arch (e.g. ``i686`` on an ``x86_64`` system with 32-bit
                media enabled), whose sonames in ``Requires`` would not
                match the capabilities provided by the system arch.
                When ``arch`` is ``None`` (default), no arch filter is
                applied — historical behaviour preserved for backward
                compatibility with all other callers.

        Returns:
            A dict describing the package (with deps populated) or
            ``None`` when no row matches.
        """
        # Build version filter (respects version-mode config)
        version_join, version_filter, version_params = self._build_version_filter()

        # Optional arch filter: keep the requested arch and noarch (which
        # is universally compatible). The filter is appended to the WHERE
        # clause so it composes with the version filter.
        arch_filter = ''
        arch_params: tuple = ()
        if arch is not None:
            arch_filter = "AND p.arch IN (?, 'noarch')"
            arch_params = (arch,)

        with self._conn_read() as conn:
            if version_join:
                cursor = conn.execute(f"""
                    SELECT p.* FROM packages p
                    {version_join}
                    WHERE p.name_lower = ? {version_filter} {arch_filter}
                    ORDER BY p.epoch COLLATE rpm_version_compare DESC,
                             p.version COLLATE rpm_version_compare DESC,
                             p.release COLLATE rpm_version_compare DESC
                    LIMIT 1
                """, (name.lower(),) + version_params + arch_params)
            else:
                # Without the version join we still need to alias as ``p`` so
                # the optional arch filter (referencing ``p.arch``) parses.
                cursor = conn.execute(f"""
                    SELECT p.* FROM packages p
                    WHERE p.name_lower = ? {arch_filter}
                    ORDER BY p.epoch COLLATE rpm_version_compare DESC,
                             p.version COLLATE rpm_version_compare DESC,
                             p.release COLLATE rpm_version_compare DESC
                    LIMIT 1
                """, (name.lower(),) + arch_params)

            row = cursor.fetchone()
        if not row:
            return None

        pkg = dict(row)
        pkg['requires'] = self._get_deps(pkg['id'], 'requires')
        pkg['provides'] = self._get_deps(pkg['id'], 'provides')
        pkg['conflicts'] = self._get_deps(pkg['id'], 'conflicts')
        pkg['obsoletes'] = self._get_deps(pkg['id'], 'obsoletes')
        pkg['recommends'] = self._get_deps(pkg['id'], 'recommends')
        pkg['suggests'] = self._get_deps(pkg['id'], 'suggests')
        pkg['installed'] = self._is_installed(pkg['name'])
        self._augment_with_media_name([pkg])

        return pkg

    def media_ids_carrying(self, name: str) -> List[int]:
        """Ids of the enabled media that carry a package of that name.

        :meth:`get_package` answers a different question, « the best
        build of that name », and answers it across all media at once.
        That is the wrong question when what the caller needs is a
        medium it can reach: the newest build may sit in a medium
        served from a local directory, which is useless to a container,
        while a mirror carrying an older one is exactly what was
        wanted.  See
        :func:`urpm.core.image_urpm_ng._detect_host_source`.

        Ordered by the best build each medium offers, newest first, so
        a caller walking the list keeps :meth:`get_package`'s
        preference and only departs from it when the medium it lands on
        cannot be reached.
        """
        with self._conn_read() as conn:
            cursor = conn.execute("""
                SELECT p.media_id
                FROM packages p
                JOIN media m ON m.id = p.media_id
                WHERE p.name_lower = ? AND m.enabled = 1
                ORDER BY p.epoch COLLATE rpm_version_compare DESC,
                         p.version COLLATE rpm_version_compare DESC,
                         p.release COLLATE rpm_version_compare DESC
            """, (name.lower(),))
            ordered: List[int] = []
            for (media_id,) in cursor:
                if media_id not in ordered:
                    ordered.append(media_id)
            return ordered

    def get_package_by_nevra(self, nevra: str) -> Optional[Dict]:
        """Get a package by exact NEVRA."""
        with self._conn_read() as conn:
            cursor = conn.execute("""
                SELECT * FROM packages
                WHERE nevra = ?
                LIMIT 1
            """, (nevra,))

            row = cursor.fetchone()
        if not row:
            return None

        pkg = dict(row)
        pkg['requires'] = self._get_deps(pkg['id'], 'requires')
        pkg['provides'] = self._get_deps(pkg['id'], 'provides')
        pkg['conflicts'] = self._get_deps(pkg['id'], 'conflicts')
        pkg['obsoletes'] = self._get_deps(pkg['id'], 'obsoletes')
        pkg['recommends'] = self._get_deps(pkg['id'], 'recommends')
        pkg['suggests'] = self._get_deps(pkg['id'], 'suggests')
        pkg['installed'] = self._is_installed(pkg['name'])
        self._augment_with_media_name([pkg])

        return pkg

    def get_package_exact(
        self,
        name: str,
        version: str,
        release: str,
        arch: str,
        epoch: Optional[int] = None,
    ) -> Optional[Dict]:
        """Look up the exact package row matching all NEVRA components.

        Unlike :meth:`get_package` (which returns the semantically latest
        version of ``name`` for ``arch``) and :meth:`get_package_by_nevra`
        (which matches a single textual NEVRA string), this method takes
        the components separately, so it is immune to NEVRA-format
        inconsistencies. In particular, the ``packages.nevra`` column
        produced by Mageia synthesis is stored **without** the epoch
        prefix (e.g. ``libreoffice-core-26.2.3.2-1.mga10.x86_64``) while
        the resolver's :attr:`PackageAction.nevra` includes ``"<E>:"``
        when ``E > 0`` — a textual match would miss every package with
        a non-zero epoch.

        When ``epoch`` is None, the epoch column is not constrained:
        the caller does not know or does not care about it. When
        ``epoch`` is provided, it is matched exactly against the
        stored column (``epoch INTEGER DEFAULT 0`` in the schema, so
        absent / ``0`` rows match ``epoch=0``).

        Args:
            name: Package name (case-insensitive lookup via ``name_lower``).
            version: Exact version string (e.g. ``"26.2.3.2"``).
            release: Exact release string (e.g. ``"1.mga10"``).
            arch: Exact arch (``"x86_64"``, ``"i686"``, ``"noarch"`` ...).
            epoch: Optional epoch (integer). When None, not constrained.

        Returns:
            A dict describing the package (with deps populated) or
            ``None`` when no row matches. Result shape matches
            :meth:`get_package` / :meth:`get_package_by_nevra`
            (``requires``, ``provides``, ``conflicts``, ``obsoletes``,
            ``recommends``, ``suggests``, ``installed`` keys populated).
        """
        # Component-based lookup: deliberately not joined against the
        # ``media`` version filter. The caller already knows the EVR they
        # want — typically because it came from a libsolv decision — and
        # version-mode filtering would only mask a legitimate match when
        # the row sits in a medium that is filtered out by the current
        # ``--accept-versions`` config.
        with self._conn_read() as conn:
            if epoch is None:
                cursor = conn.execute("""
                    SELECT * FROM packages
                    WHERE name_lower = ?
                      AND version = ?
                      AND release = ?
                      AND arch = ?
                    LIMIT 1
                """, (name.lower(), version, release, arch))
            else:
                cursor = conn.execute("""
                    SELECT * FROM packages
                    WHERE name_lower = ?
                      AND version = ?
                      AND release = ?
                      AND arch = ?
                      AND epoch = ?
                    LIMIT 1
                """, (name.lower(), version, release, arch, int(epoch)))

            row = cursor.fetchone()
        if not row:
            return None

        pkg = dict(row)
        pkg['requires'] = self._get_deps(pkg['id'], 'requires')
        pkg['provides'] = self._get_deps(pkg['id'], 'provides')
        pkg['conflicts'] = self._get_deps(pkg['id'], 'conflicts')
        pkg['obsoletes'] = self._get_deps(pkg['id'], 'obsoletes')
        pkg['recommends'] = self._get_deps(pkg['id'], 'recommends')
        pkg['suggests'] = self._get_deps(pkg['id'], 'suggests')
        pkg['installed'] = self._is_installed(pkg['name'])

        return pkg

    _installed_cache: Optional[Dict[str, List[InstalledRpm]]] = None
    _installed_cache_signature: Optional[Tuple[int, ...]] = None

    def _get_installed_index(self) -> Dict[str, List[InstalledRpm]]:
        """Map every installed package name to its installed instances.

        A single ``rpm -qa`` for the whole system, cached until the rpmdb
        moves under us. Callers that only need presence go through
        :meth:`_is_installed`; callers that report *which* version is
        installed need the full triple, otherwise they end up labelling a
        media row as installed (see :meth:`_installed_build_keys`).

        The cache is keyed on :func:`~urpm.core.rpmdb.rpmdb_signature`,
        four ``stat`` calls on the rpmdb backing files. That matters for
        long-lived processes: ``urpm-dbus.service`` and ``urpmd`` keep one
        :class:`PackageDatabase` alive for hours, and an ``urpm install``
        typed in a terminal changes the rpmdb without telling them. Until
        this check existed, Discover kept showing the pre-transaction
        state until the service was restarted.

        ``gpg-pubkey`` entries are skipped. The rpmdb stores imported GPG
        keys as pseudo-packages whose ``arch`` is the literal ``(none)``,
        which is not a valid segment in a PackageKit ``package_id``;
        :meth:`~urpm.core.operations.PackageOperations.get_installed_packages`
        filters them out for that same reason.

        A failure degrades to an empty index rather than raising: a
        package manager that reports "nothing looks installed" is
        recoverable, one that crashes the D-Bus service is not.
        """
        # Read the signature *before* the query, never after.  Sampled
        # first, a transaction landing mid-read merely costs one stale
        # generation that the next call corrects; sampled after, the
        # fresh signature would be stamped on a pre-transaction read and
        # the staleness would never expire.
        signature = rpmdb_signature()
        if (self._installed_cache is not None
                and self._installed_cache_signature == signature):
            return self._installed_cache

        index: Dict[str, List[InstalledRpm]] = {}
        try:
            import subprocess
            result = subprocess.run(
                ['rpm', '-qa', '--qf',
                 '%{NAME}\t%{VERSION}\t%{RELEASE}\t%{ARCH}\t%{SUMMARY}\n'],
                capture_output=True, text=True, timeout=30
            )
            if result.returncode == 0:
                for line in result.stdout.splitlines():
                    # Summary last, unsplit: it is free text and RPM does
                    # not escape tabs in it.
                    parts = line.split('\t', 4)
                    if len(parts) < 4 or parts[0] == 'gpg-pubkey':
                        continue
                    index.setdefault(parts[0], []).append(InstalledRpm(
                        version=parts[1],
                        release=parts[2],
                        arch=parts[3],
                        summary=parts[4] if len(parts) > 4 else '',
                    ))
        except Exception:
            index = {}

        self._installed_cache = index
        self._installed_cache_signature = signature
        return index

    def invalidate_installed_cache(self) -> None:
        """Force the next query to re-read the rpmdb.

        The signature check in :meth:`_get_installed_index` already
        catches every mutation that moves one of the rpmdb backing files
        it knows about. This is the explicit path, for a caller that has
        just run a transaction itself and does not want to depend on that
        list of filenames being right: a distribution that moves its
        rpmdb (as others did when adopting ``/usr/lib/sysimage/rpm``)
        would freeze the signature without any error to show for it.
        """
        self._installed_cache = None
        self._installed_cache_signature = None

    def _is_installed(self, name: str) -> bool:
        """Is a package of that name installed, in any version?

        The right question for :meth:`get_package`, which answers "do you
        have this software" and reads the file list and changelog from
        the rpmdb accordingly. It is the *wrong* question for anything
        that shows a version alongside the flag: see
        :meth:`_installed_build_keys`.
        """
        return name in self._get_installed_index()

    def _installed_build_keys(self) -> Set[Tuple[str, str, str, str]]:
        """Snapshot every installed build as ``(name, version, release, arch)``.

        One frozen view, meant to be taken once and reused across a whole
        result set. Querying the index row by row instead would let a
        transaction committing mid-loop split the answer, the first rows
        judged against the old rpmdb and the rest against the new one.
        """
        return {
            (name, inst.version, inst.release, inst.arch)
            for name, instances in self._get_installed_index().items()
            for inst in instances
        }

    def find_package_by_nevra(self, name: str, evr: str, arch: str) -> Optional[Dict]:
        """Find a package by name, evr (epoch:version-release), and arch.

        Args:
            name: Package name
            evr: Epoch:version-release (e.g., "3:4.4.3P1-4" or "4.4.3P1-4")
            arch: Architecture (e.g., "x86_64")

        Returns:
            Package dict if found, None otherwise.
        """
        # Parse evr to extract epoch, version, release
        if ':' in evr:
            epoch_str, ver_rel = evr.split(':', 1)
            epoch = int(epoch_str) if epoch_str else 0
        else:
            epoch = 0
            ver_rel = evr

        if '-' in ver_rel:
            version, release = ver_rel.rsplit('-', 1)
        else:
            version = ver_rel
            release = '1'

        with self._conn_read() as conn:
            # Search with all components
            cursor = conn.execute("""
                SELECT * FROM packages
                WHERE name_lower = ? AND version = ? AND release = ? AND arch = ?
                AND (epoch = ? OR (epoch IS NULL AND ? = 0))
                LIMIT 1
            """, (name.lower(), version, release, arch, epoch, epoch))

            row = cursor.fetchone()
            if not row:
                # Try without epoch constraint (some packages may not have epoch stored)
                cursor = conn.execute("""
                    SELECT * FROM packages
                    WHERE name_lower = ? AND version = ? AND release = ? AND arch = ?
                    LIMIT 1
                """, (name.lower(), version, release, arch))
                row = cursor.fetchone()

        if not row:
            return None

        pkg = dict(row)
        pkg['requires'] = self._get_deps(pkg['id'], 'requires')
        pkg['provides'] = self._get_deps(pkg['id'], 'provides')
        pkg['conflicts'] = self._get_deps(pkg['id'], 'conflicts')
        pkg['obsoletes'] = self._get_deps(pkg['id'], 'obsoletes')
        pkg['recommends'] = self._get_deps(pkg['id'], 'recommends')
        pkg['suggests'] = self._get_deps(pkg['id'], 'suggests')

        return pkg

    def resolve_spelling(self, token: str) -> Optional[str]:
        """The name of the package ``token`` names, or None.

        An operator pastes whatever their last command printed, and rpm
        prints several spellings of one package: a plain Name, the
        ``name-version-release`` that ``rpm -q`` gives on Mageia, a
        full NEVRA.  All of them have to reach the package they name.

        The arbitration is a query and not a parse, and it has to be.
        Mageia ships Names shaped exactly like a name-version-release —
        ``kernel-desktop-devel-6.18.22-1.mga10``, ``lua-rpm-macros-1``,
        ``xmltex-20020625`` — so no syntactic rule can tell those from
        a versioned spelling.  Among the token itself and every prefix
        of it ending before a hyphen, the longest one the catalogue
        carries wins, which gives a whole Name precedence over the
        reading that would treat its tail as a version.

        The version in a spelling therefore narrows the search without
        ever breaking it: a build the media do not carry still resolves
        to its name, and the caller decides what to do from there.

        No release filter is applied: this answers what a name is, not
        which row to use, and :meth:`get_package` filters when it looks
        the name up.
        """
        if not token:
            return None
        candidates = [token]
        head = token
        while "-" in head:
            head = head.rsplit("-", 1)[0]
            candidates.append(head)
        lowered = tuple(candidate.lower() for candidate in candidates)
        placeholders = ",".join("?" * len(lowered))
        with self._conn_read() as conn:
            row = conn.execute(f"""
                SELECT name FROM packages
                WHERE name_lower IN ({placeholders})
                ORDER BY length(name_lower) DESC
                LIMIT 1
            """, lowered).fetchone()
        return row["name"] if row else None

    def get_package_smart(self, identifier: str) -> Optional[Dict]:
        """Get a package from any spelling of it.

        The spelling is resolved to a name by
        :meth:`resolve_spelling`; when the operator named a precise
        build and the catalogue carries it, that build answers so the
        caller reports the version asked about rather than the latest.
        """
        name = self.resolve_spelling(identifier)
        if not name:
            return None
        if name != identifier:
            exact = self.get_package_by_nevra(identifier)
            if exact:
                return exact
        return self.get_package(name)

    def get_packages_by_names(self, names: List[str]) -> List[Dict]:
        """Batch resolve names to their installed and available faces.

        Serves the PackageKit ``Resolve`` verb, via ``ResolvePackages`` on
        the D-Bus service. For each requested name this returns up to two
        entries:

        * the **installed** one, whose version and release come from the
          rpmdb, flagged ``installed: True``;
        * the best candidate the enabled media offer, flagged
          ``installed: False``.

        Both are needed. A PackageKit client builds its "from version to
        version" line by pairing the entry whose ``package_id`` data field
        is ``installed`` with the one carrying a repository name; a single
        entry per name leaves it no way to tell them apart, which is how
        Discover came to display a media row as the installed version.

        When the media candidate *is* the installed build there is nothing
        to offer and a single installed entry comes back. A package
        installed but carried by no medium (built locally, or dropped from
        the media since) still yields its installed entry, where the
        previous name-keyed lookup returned nothing at all.

        Args:
            names: Package names to resolve.

        Returns:
            List of dicts with ``name``, ``version``, ``release``,
            ``arch``, ``summary``, ``installed`` and ``media_name``,
            following the order the names were given. Names that are
            neither installed nor available are absent.
        """
        if not names:
            return []

        version_join, version_filter, version_params = self._build_version_filter()

        names_lower = [n.lower() for n in names]

        # Same ordering as get_package(): RPM-semantic, highest first, so
        # the first row of a name is the candidate rather than whichever
        # one happened to be inserted first. Without it the media rows
        # come back in rowid order and the oldest wins.
        #
        # ``json_each`` and not a literal ``IN (?, ?, …)``: the caller
        # sizes this list, and a whole dependency closure or a full
        # package listing goes through here, which one parameter per
        # name would not fit into SQLite's limit.
        query = f"""
            SELECT p.id, p.name, p.version, p.release, p.arch, p.summary
            FROM packages p
            {version_join}
            WHERE p.name_lower IN (SELECT value FROM json_each(?))
                  {version_filter}
            ORDER BY p.name_lower,
                     p.epoch COLLATE rpm_version_compare DESC,
                     p.version COLLATE rpm_version_compare DESC,
                     p.release COLLATE rpm_version_compare DESC
        """
        params = (json.dumps(names_lower),) + version_params

        with self._conn_read() as conn:
            rows = conn.execute(query, params).fetchall()

        # Row layout: (id, name, version, release, arch, summary).
        candidates: Dict[str, Dict] = {}
        for row in rows:
            name = row[1]
            if name not in candidates:
                candidates[name] = {
                    'id': row[0],
                    'name': name,
                    'version': row[2],
                    'release': row[3],
                    'arch': row[4],
                    'summary': row[5] or '',
                }

        installed_index = self._get_installed_index()

        results: List[Dict] = []
        for name in names:
            candidate = candidates.get(name)
            emitted = set()

            for inst in installed_index.get(name, ()):
                results.append({
                    # No media row backs an installed build, so no id and
                    # no repository: the PK backend stamps the data field
                    # of an installed package_id with "installed" anyway.
                    'id': None,
                    'name': name,
                    'version': inst.version,
                    'release': inst.release,
                    'arch': inst.arch,
                    'summary': inst.summary,
                    'installed': True,
                    'media_name': '',
                })
                emitted.add((inst.version, inst.release, inst.arch))

            if candidate is None:
                continue
            key = (candidate['version'], candidate['release'], candidate['arch'])
            if key not in emitted:
                available = candidate.copy()
                available['installed'] = False
                results.append(available)

        # Same rationale as search(): the PK backend needs media_name
        # to distinguish repositories in the package_id data field.
        self._augment_with_media_name(results)

        return results

    def _get_deps(self, pkg_id: int, table: str) -> List[str]:
        """Get dependencies from a specific table."""
        with self._conn_read() as conn:
            cursor = conn.execute(
                f"SELECT capability FROM {table} WHERE pkg_id = ?",
                (pkg_id,)
            )
            return [row[0] for row in cursor]

    def whatprovides(self, capability: str) -> List[Dict]:
        """Find packages that provide a capability.

        Result rows include ``media_name`` so callers (e.g. ``cmd_
        whatprovides``) can annotate their output with which media
        each match comes from without a separate round-trip.
        """
        with self._conn_read() as conn:
            cursor = conn.execute("""
                SELECT p.id, p.name, p.version, p.release, p.arch, p.nevra,
                       m.name AS media_name
                FROM packages p
                JOIN provides pr ON pr.pkg_id = p.id
                LEFT JOIN media m ON p.media_id = m.id
                WHERE pr.capability = ?
                ORDER BY p.name_lower
            """, (capability,))

            return [dict(row) for row in cursor]

    def _requirers_of(self, table: str, capability: str,
                      provider_evr, limit: int) -> List[Dict]:
        """Who needs *capability*, at a version this provider satisfies.

        The synthesis stores a dependency as one string, constraint
        included : ``typelib(GnomeDesktop)[== 4.0]``.  An equality on
        the bare name therefore never matches a versioned entry, and
        that is 22.7 % of the ``requires`` rows on a full install.

        Two steps, and the second decides.  SQL brings back the
        candidates, the bare name and every ``name[...]`` form, which
        the index on ``capability`` serves as a prefix scan.  Then
        :mod:`urpm.core.resolution.depmatch` parses each one and keeps
        those the provider really satisfies, with rpm's own comparison
        rules : a version comparison is not expressible in SQL, and a
        second set of rules written here is how the two halves start
        disagreeing.

        Args:
            table: ``requires``, ``recommends`` or ``suggests``.
            capability: The bare capability name, no bracket.
            provider_evr: What the provider offers for it, ``''`` when
                it offers it without a version.  ``None`` means the
                caller has no package in hand and only the name is
                matched, which is the pre-0.9.15 behaviour.
            limit: Applied **after** filtering.  In SQL it would
                truncate before the version is looked at, keeping rows
                the filter was about to drop.
        """
        from .resolution.depmatch import parse_capability, provider_satisfies

        with self._conn_read() as conn:
            cursor = conn.execute(f"""
                SELECT p.id, p.name, p.version, p.release, p.arch,
                       p.nevra, d.capability AS required
                FROM packages p
                JOIN {table} d ON d.pkg_id = p.id
                WHERE d.capability = ? OR d.capability LIKE ?
                ORDER BY p.name_lower
            """, (capability, capability + '[%'))
            rows = [dict(row) for row in cursor]

        kept = []
        for row in rows:
            name, sense, evr = parse_capability(row.pop("required"))
            # The prefix scan is deliberately generous : a capability
            # name may itself carry brackets, as
            # ``python3.13dist(coverage[toml])`` does.  The parser
            # decides, never the LIKE.
            if name != capability:
                continue
            if provider_evr is not None and not provider_satisfies(
                    provider_evr, sense, evr):
                continue
            kept.append(row)
            if len(kept) >= limit:
                break
        return kept

    def whatrequires(self, capability: str, provider_evr=None,
                     limit: int = 50) -> List[Dict]:
        """Find packages that require a capability.

        See :meth:`_requirers_of` for ``provider_evr``.
        """
        return self._requirers_of("requires", capability,
                                  provider_evr, limit)

    def whatrecommends(self, capability: str, provider_evr=None,
                       limit: int = 50) -> List[Dict]:
        """Find packages that recommend a capability.

        See :meth:`_requirers_of` for ``provider_evr``.
        """
        return self._requirers_of("recommends", capability,
                                  provider_evr, limit)

    def whatsuggests(self, capability: str, provider_evr=None,
                     limit: int = 50) -> List[Dict]:
        """Find packages that suggest a capability.

        See :meth:`_requirers_of` for ``provider_evr``.
        """
        return self._requirers_of("suggests", capability,
                                  provider_evr, limit)

    def get_packages_for_media(self, media_id: int, with_filename: bool = True,
                                order_by: str = 'name') -> List[Dict]:
        """Get all packages in a media.

        Args:
            media_id: Media ID
            with_filename: If True, include the RPM filename
            order_by: 'name' (default), 'server_date' (newest first), 'added' (newest first)

        Returns:
            List of package dicts with name, version, release, arch, size, filename
        """
        order_clause = "p.name_lower"
        if order_by == 'server_date':
            order_clause = "p.server_last_modified DESC NULLS LAST, p.name_lower"
        elif order_by == 'added':
            order_clause = "p.added_timestamp DESC, p.name_lower"

        with self._conn_read() as conn:
            cursor = conn.execute(f"""
                SELECT p.id, p.name, p.version, p.release, p.epoch, p.arch,
                       p.nevra, p.size, p.server_last_modified, m.name as media_name
                FROM packages p
                LEFT JOIN media m ON p.media_id = m.id
                WHERE p.media_id = ?
                ORDER BY {order_clause}
            """, (media_id,))

            results = []
            for row in cursor:
                pkg = dict(row)
                if with_filename:
                    # Build RPM filename: name-version-release.arch.rpm
                    pkg['filename'] = f"{pkg['name']}-{pkg['version']}-{pkg['release']}.{pkg['arch']}.rpm"
                results.append(pkg)

        return results

    def get_media_packages_filenames(self, media_id: int) -> Set[str]:
        """Get set of all RPM filenames in a media.

        Efficient method for checking which packages exist.

        Args:
            media_id: Media ID

        Returns:
            Set of RPM filenames (e.g., {'foo-1.0-1.mga10.x86_64.rpm', ...})
        """
        with self._conn_read() as conn:
            cursor = conn.execute("""
                SELECT name, version, release, arch
                FROM packages
                WHERE media_id = ?
            """, (media_id,))

            return {
                f"{row['name']}-{row['version']}-{row['release']}.{row['arch']}.rpm"
                for row in cursor
            }

    def get_packages_needing_server_dates(self, media_id: int, limit: int = None) -> List[Dict]:
        """Get packages that don't have server_last_modified set.

        Used by the background job to fetch HEAD for these packages.

        Args:
            media_id: Media ID
            limit: Max number to return (None = all)

        Returns:
            List of package dicts with id, nevra, name, version, release, arch
        """
        query = """
            SELECT id, nevra, name, version, release, arch
            FROM packages
            WHERE media_id = ? AND server_last_modified IS NULL
            ORDER BY name_lower
        """
        if limit:
            query += f" LIMIT {limit}"

        with self._conn_read() as conn:
            cursor = conn.execute(query, (media_id,))
            results = []
            for row in cursor:
                pkg = dict(row)
                pkg['filename'] = f"{pkg['name']}-{pkg['version']}-{pkg['release']}.{pkg['arch']}.rpm"
                results.append(pkg)
        return results

    def update_server_last_modified(self, package_id: int, timestamp: int):
        """Update server_last_modified for a package.

        Args:
            package_id: Package ID
            timestamp: Unix timestamp from server's Last-Modified header
        """
        with self._conn_write() as conn:
            conn.execute(
                "UPDATE packages SET server_last_modified = ? WHERE id = ?",
                (timestamp, package_id)
            )
            conn.commit()

    def update_server_last_modified_batch(self, updates: List[tuple]):
        """Batch update server_last_modified for multiple packages.

        Args:
            updates: List of (package_id, timestamp) tuples
        """
        with self._conn_write() as conn:
            conn.executemany(
                "UPDATE packages SET server_last_modified = ? WHERE id = ?",
                [(ts, pkg_id) for pkg_id, ts in updates]
            )
            conn.commit()

    # =========================================================================
    # Statistics
    # =========================================================================

    def get_stats(self) -> Dict[str, Any]:
        """Get database statistics."""
        stats = {}

        with self._conn_read() as conn:
            cursor = conn.execute("SELECT COUNT(*) FROM packages")
            stats['packages'] = cursor.fetchone()[0]

            cursor = conn.execute("SELECT COUNT(*) FROM provides")
            stats['provides'] = cursor.fetchone()[0]

            cursor = conn.execute("SELECT COUNT(*) FROM requires")
            stats['requires'] = cursor.fetchone()[0]

            cursor = conn.execute("SELECT COUNT(*) FROM media")
            stats['media'] = cursor.fetchone()[0]

        stats['db_size_mb'] = self.db_path.stat().st_size / 1024 / 1024
        stats['db_path'] = str(self.db_path)

        return stats

    # =========================================================================
    # Configuration
    # =========================================================================

    def get_config(self, key: str, default: str = None) -> Optional[str]:
        """Get a configuration value."""
        with self._conn_read() as conn:
            cursor = conn.execute(
                "SELECT value FROM config WHERE key = ?", (key,)
            )
            row = cursor.fetchone()
        return row[0] if row else default

    def set_config(self, key: str, value: str):
        """Set a configuration value. If value is None, delete the key."""
        with self._conn_write() as conn:
            if value is None:
                conn.execute("DELETE FROM config WHERE key = ?", (key,))
            else:
                conn.execute(
                    "INSERT OR REPLACE INTO config (key, value) VALUES (?, ?)",
                    (key, value)
                )
            conn.commit()

    # =========================================================================
    # Multi-media package resolution
    # =========================================================================

    def get_all_versions(self, name: str) -> List[Dict]:
        """Get all versions of a package from all media.

        Filters by system version to avoid returning packages from other
        Mageia versions (e.g., mga9 packages on a mga10 system).

        Returns packages sorted by effective priority (pins + media priority),
        then by version (newest first).
        """
        # Build version filter (respects version-mode config)
        accepted = self._get_accepted_versions()

        with self._conn_read() as conn:
            if accepted:
                placeholders = ','.join('?' * len(accepted))
                cursor = conn.execute(f"""
                    SELECT p.*, m.name as media_name, m.priority as media_priority
                    FROM packages p
                    JOIN media m ON p.media_id = m.id
                    WHERE p.name_lower = ? AND m.mageia_version IN ({placeholders})
                    ORDER BY p.epoch COLLATE rpm_version_compare DESC,
                             p.version COLLATE rpm_version_compare DESC,
                             p.release COLLATE rpm_version_compare DESC
                """, (name.lower(),) + tuple(accepted))
            else:
                cursor = conn.execute("""
                    SELECT p.*, m.name as media_name, m.priority as media_priority
                    FROM packages p
                    LEFT JOIN media m ON p.media_id = m.id
                    WHERE p.name_lower = ?
                    ORDER BY p.epoch COLLATE rpm_version_compare DESC,
                             p.version COLLATE rpm_version_compare DESC,
                             p.release COLLATE rpm_version_compare DESC
                """, (name.lower(),))

            packages = [dict(row) for row in cursor]

        # Add effective priority considering pins
        for pkg in packages:
            pkg['effective_priority'] = self.get_pin_priority(
                pkg['name'],
                pkg.get('media_name', '')
            )

        # Sort by effective priority (desc), then version
        packages.sort(key=lambda p: (
            -p['effective_priority'],
            -p.get('epoch', 0),
            p.get('version', ''),
            p.get('release', '')
        ), reverse=False)

        # Re-sort properly: priority desc, then EVR desc
        packages.sort(key=lambda p: p['effective_priority'], reverse=True)

        return packages

    def get_best_package(self, name: str) -> Optional[Dict]:
        """Get the best version of a package considering priorities.

        Takes into account:
        1. Pin rules (highest priority)
        2. Media priority
        3. Package version (EVR comparison)
        """
        versions = self.get_all_versions(name)
        if not versions:
            return None

        # First package is best (sorted by priority, then version)
        best = versions[0]
        best['requires'] = self._get_deps(best['id'], 'requires')
        best['provides'] = self._get_deps(best['id'], 'provides')
        best['conflicts'] = self._get_deps(best['id'], 'conflicts')
        best['obsoletes'] = self._get_deps(best['id'], 'obsoletes')
        best['recommends'] = self._get_deps(best['id'], 'recommends')
        best['suggests'] = self._get_deps(best['id'], 'suggests')

        return best


    # =========================================================================
    # Dependency collection (for replication, not installation)
    # =========================================================================

    def collect_dependencies(self, package_names: set, media_ids: List[int] = None,
                              include_recommends: bool = True,
                              include_file_deps: bool = True) -> Dict:
        """Collect all dependencies recursively for a set of packages.

        Unlike resolve_install(), this does NOT check conflicts - it just collects
        all packages that would be needed. This is for replication purposes where
        conflicting packages can coexist as RPM files.

        Args:
            package_names: Set of package names to start from
            media_ids: Optional list of media IDs to limit search (None = all media)
            include_recommends: If True, also follow Recommends (weak deps) - default True
            include_file_deps: If True, also follow file dependencies (/usr/bin/...) - default True

        Returns:
            Dict with:
                - 'packages': Set of all package names (seeds + dependencies)
                - 'not_found': Set of package names that couldn't be resolved
                - 'total_size': Total size in bytes
        """
        # Load all data into memory for fast lookup
        media_filter = ""
        params = []
        if media_ids:
            placeholders = ",".join("?" * len(media_ids))
            media_filter = f" WHERE media_id IN ({placeholders})"
            params = list(media_ids)

        with self._conn_read() as conn:
            # Load packages: name_lower -> (id, name, size)
            cursor = conn.execute(f"""
                SELECT id, name, name_lower, COALESCE(size, 0) FROM packages {media_filter}
            """, params)
            pkg_by_name = {}  # name_lower -> (id, name, size)
            pkg_by_id = {}    # id -> (name, size)
            for pkg_id, name, name_lower, size in cursor:
                # Keep highest version (first seen due to ORDER BY in original)
                if name_lower not in pkg_by_name:
                    pkg_by_name[name_lower] = (pkg_id, name, size)
                pkg_by_id[pkg_id] = (name, size)

            # Load requires: pkg_id -> [capabilities]
            cursor = conn.execute("SELECT pkg_id, capability FROM requires")
            requires_by_pkg = {}
            for pkg_id, cap in cursor:
                if pkg_id not in requires_by_pkg:
                    requires_by_pkg[pkg_id] = []
                requires_by_pkg[pkg_id].append(cap)

            # Load recommends if needed: pkg_id -> [capabilities]
            recommends_by_pkg = {}
            if include_recommends:
                cursor = conn.execute("SELECT pkg_id, capability FROM recommends")
                for pkg_id, cap in cursor:
                    if pkg_id not in recommends_by_pkg:
                        recommends_by_pkg[pkg_id] = []
                    recommends_by_pkg[pkg_id].append(cap)

            # Load provides: capability_base -> [pkg_ids]
            # We strip version info for matching
            cursor = conn.execute("SELECT pkg_id, capability FROM provides")
            provides_by_cap = {}
            for pkg_id, cap in cursor:
                cap_base = cap.split()[0]  # Remove version constraints
                if cap_base not in provides_by_cap:
                    provides_by_cap[cap_base] = set()
                provides_by_cap[cap_base].add(pkg_id)

        # Now do the recursive collection in memory
        result_ids = set()
        not_found = set()
        to_process = set(package_names)
        processed_caps = set()

        while to_process:
            pkg_name = to_process.pop()

            if pkg_name.lower() in {pkg_by_id[pid][0].lower() for pid in result_ids}:
                continue

            pkg_info = pkg_by_name.get(pkg_name.lower())
            if not pkg_info:
                not_found.add(pkg_name)
                continue

            pkg_id, name, size = pkg_info
            result_ids.add(pkg_id)

            # Get all dependencies for this package (requires + recommends)
            all_deps = requires_by_pkg.get(pkg_id, [])
            if include_recommends:
                all_deps = all_deps + recommends_by_pkg.get(pkg_id, [])

            for cap in all_deps:
                if cap in processed_caps:
                    continue
                processed_caps.add(cap)

                # Skip rpmlib and config dependencies (internal RPM stuff)
                if cap.startswith(('rpmlib(', 'config(')):
                    continue

                # Skip file dependencies if not requested
                if cap.startswith('/') and not include_file_deps:
                    continue

                cap_base = cap.split()[0]
                provider_ids = provides_by_cap.get(cap_base, set())

                # Filter to packages in our media if needed
                if media_ids:
                    provider_ids = {pid for pid in provider_ids if pid in pkg_by_id}

                for prov_id in provider_ids:
                    if prov_id not in result_ids:
                        prov_name = pkg_by_id[prov_id][0]
                        to_process.add(prov_name)

        # Calculate total size
        total_size = sum(pkg_by_id[pid][1] for pid in result_ids if pid in pkg_by_id)
        result_names = {pkg_by_id[pid][0] for pid in result_ids if pid in pkg_by_id}

        return {
            'packages': result_names,
            'not_found': not_found,
            'total_size': total_size,
        }

