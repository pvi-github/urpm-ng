"""Server management database operations."""

import time
from typing import Dict, List, Optional


# ── Reputation event categories ───────────────────────────────────────
# Penalty applied to the rolling reputation score per failure.  Higher
# numbers deprioritise the server faster in mirror selection.  Kept here
# because the values are referenced by both the recording site
# (downloader / retry path) and the read site (``get_servers_for_media``)
# and we want a single source of truth.
REPUTATION_WEIGHTS = {
    "corrupt": 10,    # RPM body fails preflight or rpm-level digest
    "http_5xx": 5,    # Server-side error response
    "network": 5,     # Timeout / DNS / connreset / partial transfer
    "http_4xx": 3,    # Not-found / not-allowed: missing content on this mirror
    "slow": 2,        # Sustained slow transfer (informational deprioritisation)
}


class ServerMixin:
    """Mixin providing server CRUD operations.

    Requires:
        - self._conn_read(): context manager yielding a per-thread
          connection for read-only paths.
        - self._conn_write(): context manager yielding a per-thread
          connection with the write lock held.
    """

    def add_server(self, name: str, protocol: str, host: str, base_path: str = '',
                   is_official: bool = True, enabled: bool = True,
                   priority: int = 50, country: Optional[str] = None,
                   url_version: Optional[str] = None) -> int:
        """Add a new server.

        Args:
            name: Display name for the server
            protocol: 'http', 'https', 'file', or 'cdrom'.  The last
                one stands for a removable disc and is an identity
                rather than a location: see
                :mod:`urpm.core.removable`, which resolves it to a
                ``file`` server against the current mount table every
                time the disc is actually used.
            host: FQDN, 'localhost' for file://, or the disc label for
                cdrom:// — the label is what distinguishes two
                pressings and what the operator sees in the mount
                path, and it is part of the (host, base_path) unique
                key.
            base_path: Base path on the server (e.g., '/mageia').
                Empty for cdrom://, whose layout lives on the
                ``server_media`` link instead because it differs from
                the mirror layout the media row carries.
            is_official: True for official Mageia mirrors
            enabled: Whether the server is enabled
            priority: Manual priority (higher = preferred)
            country: ISO 3166 two-letter country code (e.g. 'FR'),
                or None if unknown.
            url_version: URL path segment this mirror uses for the
                target release (e.g. ``'cauldron'`` when the release
                identity is ``'11'`` during freeze).  ``None`` when
                unknown — URL reconstruction then falls back to the
                release identity, matching pre-v32 behaviour.

        Returns:
            Server ID
        """
        with self._conn_write() as conn:
            cursor = conn.execute("""
                INSERT INTO server (name, protocol, host, base_path, is_official,
                                   enabled, priority, country, url_version,
                                   added_timestamp)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (name, protocol, host, base_path, int(is_official),
                  int(enabled), priority, country, url_version,
                  int(time.time())))
            conn.commit()
            return cursor.lastrowid

    def get_server(self, name: str) -> Optional[Dict]:
        """Get server info by name."""
        with self._conn_read() as conn:
            cursor = conn.execute(
                "SELECT * FROM server WHERE name = ?", (name,)
            )
            row = cursor.fetchone()
        return dict(row) if row else None

    def get_server_by_id(self, server_id: int) -> Optional[Dict]:
        """Get server info by ID."""
        with self._conn_read() as conn:
            cursor = conn.execute(
                "SELECT * FROM server WHERE id = ?", (server_id,)
            )
            row = cursor.fetchone()
        return dict(row) if row else None

    def get_server_by_location(self, protocol: str, host: str,
                                base_path: str = '') -> Optional[Dict]:
        """Get server by host/base_path (unique key).

        *protocol* is accepted for call-site convenience but is **not**
        part of the lookup — the unique constraint is ``(host, base_path)``.
        """
        with self._conn_read() as conn:
            cursor = conn.execute(
                "SELECT * FROM server WHERE host = ? AND base_path = ?",
                (host, base_path)
            )
            row = cursor.fetchone()
        return dict(row) if row else None

    def list_servers(self, enabled_only: bool = False) -> List[Dict]:
        """List all servers, ordered by priority (descending)."""
        with self._conn_read() as conn:
            if enabled_only:
                cursor = conn.execute(
                    "SELECT * FROM server WHERE enabled = 1 ORDER BY priority DESC, name"
                )
            else:
                cursor = conn.execute(
                    "SELECT * FROM server ORDER BY priority DESC, name"
                )
            return [dict(row) for row in cursor]

    def remove_server(self, name: str):
        """Remove a server (cascades to server_media links)."""
        with self._conn_write() as conn:
            conn.execute("DELETE FROM server WHERE name = ?", (name,))
            conn.commit()

    def enable_server(self, name: str, enabled: bool = True):
        """Enable or disable a server."""
        with self._conn_write() as conn:
            conn.execute(
                "UPDATE server SET enabled = ? WHERE name = ?",
                (int(enabled), name)
            )
            conn.commit()

    def set_server_priority(self, name: str, priority: int):
        """Set server priority."""
        with self._conn_write() as conn:
            conn.execute(
                "UPDATE server SET priority = ? WHERE name = ?",
                (priority, name)
            )
            conn.commit()

    def set_server_country_by_id(self, server_id: int, country: str):
        """Set the ISO 3166 country code for a server.

        Used by :func:`~urpm.core.mirrorlist.backfill_server_countries`
        to populate the ``country`` column for servers added before geo
        filtering was available.

        Args:
            server_id: Server ID.
            country: Two-letter ISO 3166 country code (e.g. ``'FR'``).
        """
        with self._conn_write() as conn:
            conn.execute(
                "UPDATE server SET country = ? WHERE id = ?",
                (country, server_id)
            )
            conn.commit()

    def set_server_ip_mode(self, name: str, ip_mode: str):
        """Set server IP mode.

        Args:
            name: Server name
            ip_mode: 'auto', 'ipv4', 'ipv6', or 'dual'
        """
        if ip_mode not in ('auto', 'ipv4', 'ipv6', 'dual'):
            raise ValueError(f"Invalid ip_mode: {ip_mode}")
        with self._conn_write() as conn:
            conn.execute(
                "UPDATE server SET ip_mode = ? WHERE name = ?",
                (ip_mode, name)
            )
            conn.commit()

    def set_server_ip_mode_by_id(self, server_id: int, ip_mode: str):
        """Set server IP mode by ID.

        Args:
            server_id: Server ID
            ip_mode: 'auto', 'ipv4', 'ipv6', or 'dual'
        """
        if ip_mode not in ('auto', 'ipv4', 'ipv6', 'dual'):
            raise ValueError(f"Invalid ip_mode: {ip_mode}")
        with self._conn_write() as conn:
            conn.execute(
                "UPDATE server SET ip_mode = ? WHERE id = ?",
                (ip_mode, server_id)
            )
            conn.commit()

    # =========================================================================
    # Server-Media links
    # =========================================================================

    def link_server_media(self, server_id: int, media_id: int,
                          relative_path: Optional[str] = None):
        """Create a link between a server and a media.

        Args:
            server_id: Server that serves the media.
            media_id: Media served.
            relative_path: Layout of this media *on this server*,
                overriding ``media.relative_path``.  Leave ``None``
                for a mirror — Mageia's convention is that every
                mirror serves the whole set at identical relative
                paths, so the layout belongs to the media row.  Pass
                a value only for a source with its own tree, which in
                practice means a pressed disc : a Mageia 10 DVD
                serves core at ``x86_64/media/core``.

        Re-linking an existing pair is not an error, as it never was.
        It refreshes ``relative_path`` when one is supplied and leaves
        it untouched otherwise, so re-reading a disc's ``media.cfg``
        can correct a layout without a caller having to know whether
        the link already existed.
        """
        with self._conn_write() as conn:
            conn.execute("""
                INSERT INTO server_media
                    (server_id, media_id, added_timestamp, relative_path)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(server_id, media_id) DO UPDATE SET
                    relative_path = COALESCE(excluded.relative_path,
                                             server_media.relative_path)
            """, (server_id, media_id, int(time.time()), relative_path))
            conn.commit()

    def link_official_mesh(self) -> int:
        """Ensure every official server is linked to every official media.

        Mageia's mirror convention is that any mirror carrying
        ``/distrib/<release>/<arch>/media/`` also carries the full set
        of sub-media at the same relative paths.  Discovery, however,
        walks each server's catalogue one at a time and only creates
        the ``server_media`` rows for media that server's catalogue
        actively advertised.  A catalogue timeout, a partial mirror
        that dropped one sub-tree, or a race with a syncing mirror all
        leave holes in the mesh — and any package sitting in an
        under-linked media falls back to whatever narrow subset of
        servers *did* advertise it.  In the field this shows up as
        "All servers failed" on a single hard 404 from one clone of a
        CDN even though other perfectly good mirrors were configured.

        Filling the mesh restores the assumption the download failover
        already implicitly relies on.  Custom media (user-added
        third-party repos, private mirrors) and their servers keep
        their explicit link topology — the mesh only pairs
        ``is_official=1`` rows on both sides.

        Removable discs are excluded even though an official pressing
        is official : the convention the mesh rests on is false for
        them.  A Mageia DVD carries a subset of ``Core Release`` and
        ``Nonfree Release`` and no ``updates`` media at all, so
        meshing it would advertise a disc as a source for packages it
        does not contain and for media it never heard of, and each of
        those would then cost a disc request to discover.

        One kind of hole is left alone : a server a survey found not to
        serve a release any more (``server_release_absent``, v41+).
        That is the one case where the convention this mesh rests on is
        known to be false rather than merely unverified, so re-linking
        would overwrite a measurement with an assumption and put a dead
        mirror back in front of every download.  See
        :func:`urpm.core.archive.survey_release`.

        Returns:
            Number of link rows newly inserted.  ``0`` when the mesh
            was already complete.
        """
        from ..removable import PROTOCOL as REMOVABLE_PROTOCOL

        added_at = int(time.time())
        with self._conn_write() as conn:
            cursor = conn.execute("""
                INSERT OR IGNORE INTO server_media (server_id, media_id, added_timestamp)
                SELECT s.id, m.id, ?
                FROM server s
                CROSS JOIN media m
                WHERE s.is_official = 1
                  AND m.is_official = 1
                  AND s.protocol <> ?
                  AND NOT EXISTS (
                      SELECT 1 FROM server_media sm
                      WHERE sm.server_id = s.id AND sm.media_id = m.id
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM server_release_absent a
                      WHERE a.server_id = s.id
                        AND a.release = m.mageia_version
                        AND a.arch = m.architecture
                  )
            """, (added_at, REMOVABLE_PROTOCOL))
            added = cursor.rowcount or 0
            conn.commit()
        return added

    def unlink_server_media(self, server_id: int, media_id: int):
        """Remove a link between a server and a media."""
        with self._conn_write() as conn:
            conn.execute(
                "DELETE FROM server_media WHERE server_id = ? AND media_id = ?",
                (server_id, media_id)
            )
            conn.commit()

    def record_release_absent(self, server_id: int, release: str, arch: str,
                              http_code: Optional[int] = None):
        """Write down that *server_id* no longer serves this release.

        A measurement, not a penalty: the server keeps its ``enabled``
        bit, its stats and its links to every other release, because
        all of those are still true.  Re-recording refreshes the date,
        which is what tells a later reader how old the verdict is.

        Args:
            server_id: Server concerned.
            release: Release as served in the URL, ``'9'``.
            arch: Architecture, ``'x86_64'``.
            http_code: The refusal that established it, for the reader.
        """
        with self._conn_write() as conn:
            conn.execute("""
                INSERT INTO server_release_absent
                    (server_id, release, arch, http_code, checked_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(server_id, release, arch) DO UPDATE SET
                    http_code = excluded.http_code,
                    checked_at = excluded.checked_at
            """, (server_id, release, arch, http_code, int(time.time())))
            conn.commit()

    def clear_release_absent(self, server_id: int, release: str, arch: str):
        """Forget that verdict: this server serves the release again."""
        with self._conn_write() as conn:
            conn.execute("""
                DELETE FROM server_release_absent
                 WHERE server_id = ? AND release = ? AND arch = ?
            """, (server_id, release, arch))
            conn.commit()

    def list_release_absences(self, release: Optional[str] = None,
                              arch: Optional[str] = None) -> List[Dict]:
        """Every recorded absence, newest first, optionally one release.

        Returns:
            Rows carrying the absence (``server_id``, ``release``,
            ``arch``, ``http_code``, ``checked_at``) joined with the
            server's ``name``, ``host`` and ``enabled`` bit, so a
            caller can show the verdict without a second query.
        """
        sql = """
            SELECT a.server_id, a.release, a.arch, a.http_code, a.checked_at,
                   s.name, s.host, s.protocol, s.base_path, s.enabled
              FROM server_release_absent a
              JOIN server s ON s.id = a.server_id
        """
        params: List = []
        where = []
        if release is not None:
            where.append("a.release = ?")
            params.append(release)
        if arch is not None:
            where.append("a.arch = ?")
            params.append(arch)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY a.checked_at DESC, s.name"
        with self._conn_read() as conn:
            return [dict(row) for row in conn.execute(sql, params)]

    def update_server_stats(self, server_id: int, *,
                             bandwidth_kbps: int = None,
                             success: bool = None,
                             latency_ms: int = None):
        """Update server performance statistics using exponential moving average.

        Uses EWMA (α=0.3): new_avg = 0.3 × measurement + 0.7 × current_avg.
        This gives inertia — a single slow download won't trash a good server,
        and a single fast download won't rescue a bad one. Sustained performance
        changes are reflected after several downloads.

        Args:
            server_id: Server ID to update
            bandwidth_kbps: Measured download speed in KB/s (None = no update)
            success: True if download succeeded, False if failed (None = no update)
            latency_ms: Measured round-trip latency in ms (None = no update)
        """
        # EWMA weight for the new measurement vs accumulated history.
        # Using SQL CASE expressions keeps the read-modify-write fully inside
        # SQLite, making it atomic — no separate SELECT needed, no race condition
        # when multiple download workers update the same server concurrently.
        ALPHA = 0.3

        now = int(time.time())

        set_parts = ["last_check = ?"]
        params: list = [now]

        if bandwidth_kbps is not None and bandwidth_kbps > 0:
            set_parts.append(
                "bandwidth_kbps = CASE "
                "WHEN bandwidth_kbps IS NULL THEN ? "
                f"ELSE CAST({ALPHA} * ? + {1 - ALPHA} * bandwidth_kbps AS INTEGER) "
                "END"
            )
            # Same value used for both the NULL branch and the EWMA branch.
            params += [bandwidth_kbps, bandwidth_kbps]

        if latency_ms is not None and latency_ms > 0:
            set_parts.append(
                "latency_ms = CASE "
                "WHEN latency_ms IS NULL THEN ? "
                f"ELSE CAST({ALPHA} * ? + {1 - ALPHA} * latency_ms AS INTEGER) "
                "END"
            )
            params += [latency_ms, latency_ms]

        if success is True:
            set_parts.append("success_count = COALESCE(success_count, 0) + 1")
        elif success is False:
            set_parts.append("failure_count = COALESCE(failure_count, 0) + 1")

        params.append(server_id)
        with self._conn_write() as conn:
            conn.execute(
                f"UPDATE server SET {', '.join(set_parts)} WHERE id = ?",
                params
            )
            conn.commit()

    def get_servers_for_media(self, media_id: int, enabled_only: bool = True,
                               limit: int = None,
                               reputation_window_hours: int = 24,
                               include_blacklisted: bool = False) -> List[Dict]:
        """Get all servers that can serve a media, ordered by preference. Thread-safe.

        Ordering precedence (bug #3 iteration B):

        1. Manual priority (user intent — highest first).
        2. Sliding-window reputation score — servers with recent
           corruption / 4xx / 5xx / network / slow events sink to the
           bottom of their priority tier.  Servers with no events score
           a clean 100.
        3. Measured bandwidth as tiebreaker (higher = faster).  Servers
           never measured count as 0 KB/s.

        Blacklisted servers (``blacklisted_at`` IS NOT NULL — set by
        :meth:`blacklist_server` on a signature failure) are filtered
        out unconditionally unless ``include_blacklisted=True`` is
        passed.  That flag exists only for diagnostic / admin commands
        like ``urpm server list``.

        Args:
            media_id: Media ID.
            enabled_only: Only return enabled servers.
            limit: Maximum number of servers to return.
            reputation_window_hours: Width of the sliding window used
                to compute the reputation score.  24 by default.
            include_blacklisted: When True, do not filter out
                blacklisted servers (used by admin UIs).

        Returns:
            List of server dicts, best server first.  Each dict carries
            a ``reputation_score`` key (integer 0-100) computed inline,
            and a ``media_relative_path`` key holding this pair's
            layout override (``None`` for every mirror).  The latter is
            what :func:`urpm.core.config.media_relative_path` reads, so
            a disc's own tree travels with the server dict rather than
            being looked up again downstream.
        """
        cutoff = int(time.time()) - reputation_window_hours * 3600
        # Subquery uses the (server_id, ts) index for an efficient
        # sliding-window SUM(weight).  No event rows → 0 penalty →
        # score 100, preserving today's ordering for healthy mirrors.
        query = """
            SELECT s.*,
                   sm.relative_path AS media_relative_path,
                   MAX(0, 100 - COALESCE((
                       SELECT SUM(weight)
                       FROM server_failure_events
                       WHERE server_id = s.id AND ts > ?
                   ), 0)) AS reputation_score
            FROM server s
            JOIN server_media sm ON s.id = sm.server_id
            WHERE sm.media_id = ?
        """
        params: List = [cutoff, media_id]
        if enabled_only:
            query += " AND s.enabled = 1"
        if not include_blacklisted:
            query += " AND s.blacklisted_at IS NULL"
        query += (
            " ORDER BY s.priority DESC, reputation_score DESC, "
            "COALESCE(s.bandwidth_kbps, 0) DESC, s.name"
        )
        if limit:
            query += f" LIMIT {limit}"

        with self._conn_read() as conn:
            cursor = conn.execute(query, params)
            return [dict(row) for row in cursor]

    # ── Security blacklist ────────────────────────────────────────────

    def blacklist_server(self, server_id: int, reason: str,
                         detail: Optional[str] = None) -> None:
        """Mark a server as compromised — out of every mirror pool.

        Triggered when the install pipeline observes a signature
        failure on an RPM the server just served.  Reactivation
        requires a human running ``urpm server unblacklist <name>``
        after manual verification (intentional: a security
        blacklisting does not auto-clear).

        Also appends an event row to ``server_failure_events`` with
        category ``'signature'`` and weight 0, so ``urpm server status``
        can show the full compromise history (filename, message, when)
        — the short ``blacklist_reason`` on the server row only
        captures the most recent event.

        Args:
            server_id: Server that just served the tampered RPM.
            reason: Short human-readable summary stored on the
                server row (last-write-wins).  Shown in the alert
                banner and ``urpm server list``.
            detail: Optional longer context for the event log.  When
                ``None``, ``reason`` is reused so the event row is
                self-explanatory.
        """
        now = int(time.time())
        with self._conn_write() as conn:
            # Reset acknowledgement: a fresh blacklisting event always
            # re-arms the persistent banner reminder even if the user had
            # acknowledged a previous one.
            conn.execute(
                "UPDATE server SET blacklisted_at = ?, blacklist_reason = ?, "
                "blacklist_acknowledged_at = NULL WHERE id = ?",
                (now, reason, server_id),
            )
            conn.execute(
                "INSERT INTO server_failure_events "
                "(server_id, ts, category, weight, detail) VALUES (?, ?, ?, ?, ?)",
                (server_id, now, "signature", 0, detail or reason),
            )
            conn.commit()

    def unblacklist_server(self, server_id: int) -> bool:
        """Clear the security blacklist on a server.

        Also clears the acknowledgement timestamp so a subsequent
        blacklisting event will trigger the banner again from
        scratch.

        Returns:
            True if a row was actually cleared (the server existed and
            was blacklisted), False if it was not blacklisted to begin
            with.
        """
        with self._conn_write() as conn:
            cursor = conn.execute(
                "UPDATE server SET blacklisted_at = NULL, blacklist_reason = NULL, "
                "blacklist_acknowledged_at = NULL "
                "WHERE id = ? AND blacklisted_at IS NOT NULL",
                (server_id,),
            )
            conn.commit()
            return cursor.rowcount > 0

    def acknowledge_blacklist(self, server_id: int) -> bool:
        """Stop nagging the persistent banner for this server.

        The server stays in the mirror-pool exclusion list (manual
        ``unblacklist`` still required to reactivate); this only marks
        "the user has seen the alert and is handling it".

        Returns:
            True when an acknowledgement was actually stored, False
            when the server is not blacklisted or already
            acknowledged.
        """
        with self._conn_write() as conn:
            cursor = conn.execute(
                "UPDATE server SET blacklist_acknowledged_at = ? "
                "WHERE id = ? AND blacklisted_at IS NOT NULL "
                "AND blacklist_acknowledged_at IS NULL",
                (int(time.time()), server_id),
            )
            conn.commit()
            return cursor.rowcount > 0

    def is_blacklisted(self, server_id: int) -> bool:
        """Return True when ``server_id`` is currently blacklisted."""
        with self._conn_read() as conn:
            row = conn.execute(
                "SELECT blacklisted_at FROM server WHERE id = ?", (server_id,),
            ).fetchone()
        return bool(row and row["blacklisted_at"] is not None)

    def list_blacklisted_servers(self, unacknowledged_only: bool = False) -> List[Dict]:
        """Return every currently blacklisted server with its reason.

        Used by the persistent banner reminder shown at the start of
        ``urpm install`` / ``upgrade`` / ``media update`` runs while
        any compromise is unresolved, and by ``urpm server list`` /
        ``urpm server status`` for admin inspection.

        Args:
            unacknowledged_only: When True, skip servers the user
                already acknowledged with ``urpm server ack-blacklist``.
                Used by the persistent banner so it stops nagging
                after the user has seen the alert.
        """
        query = "SELECT * FROM server WHERE blacklisted_at IS NOT NULL"
        if unacknowledged_only:
            query += " AND blacklist_acknowledged_at IS NULL"
        query += " ORDER BY blacklisted_at DESC"
        with self._conn_read() as conn:
            cursor = conn.execute(query)
            return [dict(row) for row in cursor]

    # ── Reputation event log ──────────────────────────────────────────

    def record_server_failure(self, server_id: int, category: str,
                              detail: Optional[str] = None,
                              weight: Optional[int] = None) -> None:
        """Append a failure event for ``server_id``.

        The reputation score consulted by :meth:`get_servers_for_media`
        is a sliding-window ``SUM(weight)`` over this table.

        Args:
            server_id: Server that misbehaved.
            category: One of the keys in :data:`REPUTATION_WEIGHTS`.
                Unknown categories are recorded with weight 0 so the
                row stays in the audit log but does not move the
                score — callers should still use the canonical names.
            detail: Optional debugging context (filename, error
                message…).  Not consulted by the scoring path; visible
                in ``urpm server status`` for forensics.
            weight: Override the category default (rarely needed).
        """
        if weight is None:
            weight = REPUTATION_WEIGHTS.get(category, 0)
        with self._conn_write() as conn:
            conn.execute(
                "INSERT INTO server_failure_events "
                "(server_id, ts, category, weight, detail) VALUES (?, ?, ?, ?, ?)",
                (server_id, int(time.time()), category, weight, detail),
            )
            conn.commit()

    def get_server_reputation_score(self, server_id: int,
                                    window_hours: int = 24) -> int:
        """Return the reputation score in ``[0, 100]`` for ``server_id``.

        Score is ``100 - SUM(weight)`` of events recorded within the
        last ``window_hours`` hours, clamped to 0 below.  100 means no
        recent failures.
        """
        cutoff = int(time.time()) - window_hours * 3600
        with self._conn_read() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(weight), 0) AS total "
                "FROM server_failure_events "
                "WHERE server_id = ? AND ts > ?",
                (server_id, cutoff),
            ).fetchone()
        return max(0, 100 - (row["total"] if row else 0))

    def get_server_recent_failures(self, server_id: int,
                                   window_hours: int = 24,
                                   limit: int = 20) -> List[Dict]:
        """Return the recent failure events for forensic inspection.

        Used by ``urpm server status <name>`` to show why a mirror's
        reputation is low.
        """
        cutoff = int(time.time()) - window_hours * 3600
        with self._conn_read() as conn:
            cursor = conn.execute(
                "SELECT * FROM server_failure_events "
                "WHERE server_id = ? AND ts > ? "
                "ORDER BY ts DESC LIMIT ?",
                (server_id, cutoff, limit),
            )
            return [dict(row) for row in cursor]

    def get_media_for_server(self, server_id: int) -> List[Dict]:
        """Get all media served by a server. Thread-safe."""
        with self._conn_read() as conn:
            cursor = conn.execute("""
                SELECT m.* FROM media m
                JOIN server_media sm ON m.id = sm.media_id
                WHERE sm.server_id = ?
                ORDER BY m.name
            """, (server_id,))
            return [dict(row) for row in cursor]

    def get_best_server_for_media(self, media_id: int) -> Optional[Dict]:
        """Get the best available server for a media.

        Returns the enabled server with highest priority.
        """
        servers = self.get_servers_for_media(media_id, enabled_only=True, limit=1)
        return servers[0] if servers else None

    def server_media_link_exists(self, server_id: int, media_id: int) -> bool:
        """Check if a server-media link exists."""
        with self._conn_read() as conn:
            cursor = conn.execute(
                "SELECT 1 FROM server_media WHERE server_id = ? AND media_id = ?",
                (server_id, media_id)
            )
            return cursor.fetchone() is not None
