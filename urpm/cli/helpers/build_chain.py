"""Multi-spec builds inside a shared container.

Called by ``urpm build`` when ``--parallel`` is not requested (the
default).  A single container is instantiated for the whole run;
shared phases (``urpm upgrade``, ``rpm-build`` install, host CA
trust bootstrap) execute once, and each spec then compiles in its
own ``/root/<pkg-name>`` topdir so the ``BUILD`` / ``BUILDROOT`` /
``SOURCES`` trees never collide.

Design notes
------------

- **Topdir per package.**  We set ``%_topdir /root/<pkg-name>`` on
  every ``rpmbuild`` and ``rpmspec`` invocation.  The rest of the
  urpm plumbing (``urpm install --buildrequires``) does not care
  about ``_topdir``; it only reads the spec file.

- **Output paths preserved.**  Even though the container-side
  topdir moves, the host-side destination for RPMs/SRPMs and the
  build log follows exactly what ``_build_single_package`` did:
  workspace-relative for spec builds, ``output_dir/<name>/`` for
  SRPM builds.  Existing packagers see no change.

- **Produced RPMs re-injected as a local media.**  After each
  successful spec, its RPMs are copied to ``/root/produced-rpms/``
  and the media metadata is regenerated on the fly, so a later
  spec whose BuildRequires depends on one of the newly-built
  packages picks it up naturally via the resolver.  The
  ``--rollback-between-builds`` flag rewinds the container to the
  post-setup baseline between specs, which does NOT touch the
  ``produced-rpms`` media — the artefacts remain available.

- **``--parallel`` untouched.**  Isolated multi-container builds
  (one spec per container, N in flight) still run through
  ``_build_single_package``; that path stays useful for
  build-system-of-the-poor experiments.  See
  ``doc/TODO_BUILD_MULTI_IMAGE_DASHBOARD.md`` for the long-term
  vision.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
from pathlib import Path
from typing import Callable, List, Optional, Tuple, TYPE_CHECKING

from ...i18n import _, ngettext

if TYPE_CHECKING:
    from ...core.container import Container


# The Mageia ``produced-rpms`` local media lives here inside the
# container; the resolver picks it up as soon as ``urpm media add``
# is called during the shared setup.  Kept as a constant so tests
# can assert against it and future callers do not invent variants.
PRODUCED_MEDIA_DIR = "/root/produced-rpms"
PRODUCED_MEDIA_NAME = "chain-produced"


# rpm's documented "more BuildRequires needed" exit code.
# Mirrors the value used in ``_build_single_package`` — kept local
# so this module has no build.py dependency.
RPMBUILD_MISSING_BR = 11
MAX_DYNBR_PASSES = 16
# No version-stripping regex here, deliberately: dynamic
# BuildRequires go to ``urpm install`` verbatim, constraints included,
# and a boolean dependency does not survive that kind of surgery at
# all.  One used to sit here, unused, which is how the same mistake
# gets made twice.

# Capabilities the build container needs so ``unshare --net`` can
# create a network namespace: ``SYS_ADMIN`` to create it at all,
# ``NET_ADMIN`` to bring the loopback interface up inside it.  Neither
# is in podman's default set.
#
# Rootless — the normal case — both stay confined to the operator's
# user namespace and convey nothing on the host.  Running as root they
# are real inside the container, which is why the grant is opt-out
# through ``--net-isolation=off``.
NET_ISOLATION_CAPS = ('SYS_ADMIN', 'NET_ADMIN')

# Granted in every mode, isolation or not: ``ping`` opens a raw socket
# and podman dropped ``NET_RAW`` from its default set.  A ``%check``
# that pings therefore fails without it — which is what specs saw when
# the nested user namespace went away, since that namespace used to
# hand the build every capability for free.
#
# This is about being able to use a network, not about leaving one
# open: under ``unshare --net`` a raw socket reaches the loopback and
# nothing else, there being no route out.  Verified in
# ``mageia:10-build``: ``ping 127.0.0.1`` answers while an external
# address and name resolution both stay dead.
NET_PING_CAPS = ('NET_RAW',)

# Command prefix that runs ``rpmbuild`` without network access, so a
# spec's %prep/%build/%install/%check cannot pull unaudited content
# into the RPM.
#
# This used to open with ``unshare --user --map-root-user`` because a
# plain ``unshare --net`` needs CAP_SYS_ADMIN and the container had
# none, while a nested user namespace grants it for free.  That detour
# cost more than it bought: ``--map-root-user`` writes a one-line
# ``uid_map`` (``0 0 1``), so uid 0 is the *only* translatable
# identity in there.  Any ``chown`` towards another uid answers
# EINVAL, and python's %prep died unpacking its documentation tarball,
# whose files belong to uid 1000::
#
#     tar: …/genindex-T.html: Cannot change ownership to uid 1000,
#          gid 1000: Invalid argument
#
# Every spec unpacking an archive owned by a non-root user, or
# chowning to a system user in %install, hit the same wall.  The
# capabilities are now granted on the container itself (see
# :data:`NET_ISOLATION_CAPS`), no user namespace is created, and the
# identity map stays whole.
#
# The loopback has to be brought up by hand.  A fresh network namespace
# does contain ``lo``, but it is created DOWN, so ``127.0.0.1`` is
# unreachable.  Checking that the interface *exists* is not checking
# that it *works*, and every ``%check`` that binds a local socket
# failed on it : Test::TCP, Plack, anything starting a server or a
# daemon and talking to it.  The errors never mention the network, so
# two Perl packages were nearly patched to work around this instead.
# Isolating a build from the network must not isolate it from itself.
#
# That includes ICMP, but only because of :data:`NET_PING_CAPS`.  A
# fresh network namespace resets ``net.ipv4.ping_group_range`` to
# ``65534 65534`` and ``/proc/sys`` is read-only in the container, so
# ``ping`` falls back to a raw socket — unusable without ``NET_RAW``.
#
# ``sh -c '…' _`` puts ``_`` in ``$0`` so the appended command lands in
# ``"$@"``, and ``exec`` keeps the process tree and the exit status
# identical to the unwrapped form.  ``2>/dev/null`` with no ``&&``
# means an image without iproute2 degrades to a down loopback rather
# than failing the build.
#
# What stays cut : every route off the container, DNS, and any external
# address.  Nothing can enter the build through ``127.0.0.1`` that is
# not already inside the container.
NET_ISOLATION_WRAP = (
    'unshare --net '
    'sh -c \'ip link set lo up 2>/dev/null; exec "$@"\' _ '
)

#: Accepted values of ``urpm build --net-isolation``.
NET_ISOLATION_MODES = ('auto', 'strict', 'off')


class NetIsolationUnavailable(RuntimeError):
    """``--net-isolation=strict`` asked for isolation we cannot provide.

    Raised by :func:`resolve_net_wrap` when the container cannot create
    a network namespace.  The message is user-facing and names the
    escape hatches.
    """


def start_build_container(
    container: "Container",
    image: str,
    limits: "BuildLimits | None" = None,
    net_isolation: str = 'auto',
) -> str:
    """Start the long-lived build container and return its id.

    Always grants :data:`NET_PING_CAPS`, and :data:`NET_ISOLATION_CAPS`
    on top unless isolation is turned off.  A runtime that refuses the
    grant makes us retry once without it: the container still builds,
    only unisolated, and :func:`resolve_net_wrap` is what reports that
    to the operator.  A failure for any other reason fails the retry
    too and propagates.

    Args:
        container: Container runtime wrapper.
        image: Image tag to boot.
        limits: Resolved resource caps, or ``None`` for uncapped.
        net_isolation: One of :data:`NET_ISOLATION_MODES`.

    Returns:
        The container id.
    """
    kwargs = dict(
        detach=True,
        rm=False,
        network='host',
        memory=limits.memory if limits else None,
        memory_swap=limits.memory_swap if limits else None,
        cpus=limits.cpus if limits else None,
    )
    caps = list(NET_PING_CAPS)
    if net_isolation != 'off':
        caps += list(NET_ISOLATION_CAPS)
    try:
        return container.run(
            image, ['sleep', 'infinity'], cap_add=caps, **kwargs)
    except RuntimeError:
        return container.run(image, ['sleep', 'infinity'], **kwargs)


def resolve_net_wrap(
    container: "Container",
    cid: str,
    net_isolation: str = 'auto',
) -> str:
    """Return the command prefix to put in front of every ``rpmbuild``.

    The empty string means the build runs with the container's ambient
    network.  Anything else is :data:`NET_ISOLATION_WRAP`.

    The verdict comes from running ``unshare --net true`` in the
    container rather than from what we asked podman for: that answers
    the only question that matters, and it stays correct whichever way
    the capability grant went.

    Args:
        container: Container runtime wrapper.
        cid: Id of the running build container.
        net_isolation: One of :data:`NET_ISOLATION_MODES`.

    Raises:
        NetIsolationUnavailable: in ``strict`` mode, when the container
            cannot create a network namespace.
    """
    from .. import colors

    if net_isolation == 'off':
        return ''

    probe = container.exec(cid, ['unshare', '--net', 'true'])
    if probe.returncode == 0:
        return NET_ISOLATION_WRAP

    detail = (probe.stderr or probe.stdout or '').strip().splitlines()
    reason = detail[-1] if detail else _("unknown reason")
    if net_isolation == 'strict':
        raise NetIsolationUnavailable(_(
            "Network isolation is unavailable in this container "
            "({reason}).\nThe runtime would not grant SYS_ADMIN / "
            "NET_ADMIN. Build with --net-isolation=auto to continue "
            "with the network open, or --net-isolation=off to stop "
            "asking."
        ).format(reason=reason))
    print(colors.warning(_(
        "  Warning: building with the network OPEN — this container "
        "cannot isolate it ({reason}). The spec's %prep / %build / "
        "%install / %check can reach the outside."
    ).format(reason=reason)))
    return ''


def apply_media_scope(container, cid, enablemedia, disablemedia) -> None:
    """Apply ``--enablemedia`` / ``--disablemedia`` inside the container.

    Unlike the install/upgrade path, this cannot resolve anything
    host-side : the container has its own package database, its own
    media, and its own short names.  Identifiers are passed through
    verbatim to the container's ``urpm media enable|disable``.

    That subcommand pair has existed for a long time, which is the whole
    reason this needs no new inner flag.  The ``urpm`` inside the image
    is whatever version the image was built with — possibly older than
    the host — and handing an unknown flag to it aborts the run outright
    (see the ``--no-readme`` regression noted in
    ``cli/commands/build.py``).  Reusing a long-standing subcommand
    sidesteps version skew entirely.

    Name the media as the *container* knows it.  Short-name resolution
    in ``media enable|disable`` is newer than most images, so against
    one of those only the exact display name matches.

    A media that cannot be applied aborts the build.  Continuing would
    produce a package whose build inputs are not the ones the operator
    specified, and they would have no way to tell from the artefact —
    an unusable result is better than a misleading one.

    Raises:
        RuntimeError: naming the media that could not be applied.  The
            shared-chain caller already turns this into a per-source
            failure; ``_build_single_package`` catches it likewise.
    """
    # Disable before enable : an operator doing both wants the widening
    # applied last, so it is the one that wins on any overlap.
    for verb, values in (('disable', disablemedia), ('enable', enablemedia)):
        for identifier in _iter_media_identifiers(values):
            print(_("  Media '{name}': {verb} for this build...").format(
                name=identifier, verb=verb))
            if container.exec(
                cid, ['urpm', 'media', verb, identifier],
            ).returncode != 0:
                raise RuntimeError(_(
                    "Cannot {verb} media '{name}' in the build container. "
                    "Name it as the container knows it — an older image "
                    "may only accept the exact display name, not the "
                    "short name."
                ).format(verb=verb, name=identifier))


def _iter_media_identifiers(values):
    """Flatten argparse ``append`` values, each possibly comma-separated.

    ``--enablemedia a --enablemedia b`` and ``--enablemedia a,b`` are
    equivalent, matching the install/upgrade flags.
    """
    if not values:
        return
    if isinstance(values, str):
        values = [values]
    for raw in values:
        for part in str(raw).split(','):
            part = part.strip()
            if part:
                yield part


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _spec_pkg_name(container: "Container", cid: str, spec_path: str) -> str:
    """Return the source-package name declared inside ``spec_path``.

    Uses ``rpmspec -q --srpm --qf '%{name}'`` inside the container
    so macros defined in ``.rpmmacros`` are expanded.  Falls back to
    the spec file stem when ``rpmspec`` fails so we still get a
    stable, unique-per-spec topdir name.
    """
    result = container.exec(
        cid, ['rpmspec', '-q', '--srpm', '--qf', '%{name}', spec_path])
    if result.returncode == 0 and result.stdout.strip():
        return result.stdout.strip()
    return Path(spec_path).stem


def _topdir_for(pkg_name: str) -> str:
    """Container-side ``_topdir`` for the given package."""
    return f"/root/{pkg_name}"


def _get_last_txn_id(container: "Container", cid: str) -> Optional[int]:
    """Return the id of the newest transaction in the container's history.

    ``urpm history`` prints newest first; we grab the first numeric
    token of the first non-header line.  ``None`` when the history
    is empty or unreadable.
    """
    result = container.exec(cid, ['urpm', 'history'])
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        # Header lines start with the ``#`` glyph or with spaces;
        # transaction rows start with a bare integer.
        stripped = line.strip()
        if not stripped:
            continue
        # Some formats show ``#123`` — accept both.
        token = stripped.lstrip('#').split()[0]
        try:
            return int(token)
        except ValueError:
            continue
    return None


def _rollback_to(container: "Container", cid: str, baseline_id: int) -> bool:
    """Run ``urpm rollback to <baseline_id>`` inside the container.

    Returns True on success.  Failures are logged by the caller so
    it can decide whether to abort the chain or fall through.
    """
    result = container.exec(
        cid, ['urpm', 'rollback', '--auto', 'to', str(baseline_id)])
    return result.returncode == 0


def _add_produced_media_if_missing(container: "Container", cid: str) -> None:
    """Ensure the local ``produced-rpms`` media exists in the container.

    Idempotent — safe to call every time we publish a new artefact:
    adding it a second time reuses the server, the media and the link
    already there, and succeeds.

    It used to pass the name twice as bare arguments, where ``media
    add`` takes a single positional, the URL.  Three positionals for
    one: argparse answered « unrecognized arguments » and exited
    before doing anything, every time, so the media was never created.
    The RPMs were still copied into its directory and the refresh that
    follows failed on a media that did not exist, which is how a chain
    build could not see the package the step before it had just
    produced.

    The release this media belongs to is decided **here** and passed
    with ``--version``, rather than left to the container to work out.
    Its URL carries no release, so the urpm inside the image falls back
    to naming its own, and on a cauldron it names the *number*: a media
    tagged ``11`` among ``cauldron`` media makes the whole
    configuration ambiguous and nothing resolves at all, « both 11 and
    cauldron media are enabled ».  That is what a chain build in a
    Mageia 11 image answered, on both its specs, before any package was
    built.  Deciding from here also means it works with the urpm
    already in the image, whatever its age, where a fix inside it would
    have to be published first.
    """
    from ...core.image_urpm_ng import _container_identity

    container.exec(cid, ['mkdir', '-p', PRODUCED_MEDIA_DIR])
    identity = _container_identity(container, cid)
    release = ['--version', identity] if identity else []
    # ``--custom`` because ``file:///…`` is not an official Mageia
    # URL; ``--allow-unsigned`` because the RPMs we just built are
    # not signed (this is a local scratchpad, not a distribution
    # channel); ``--auto`` because nobody is at the keyboard.
    container.exec(cid, [
        'urpm', 'media', 'add', '--custom', '--auto',
        '--name', PRODUCED_MEDIA_NAME,
        '--shortname', PRODUCED_MEDIA_NAME,
        *release,
        '--allow-unsigned',
        f'file://{PRODUCED_MEDIA_DIR}',
    ])


def _publish_produced_rpms(container: "Container", cid: str,
                           produced_rpms_in_container: List[str]) -> None:
    """Copy freshly built RPMs into the local media and refresh it.

    ``produced_rpms_in_container`` is a list of container-side paths
    (typically ``/root/<pkg>/RPMS/<arch>/foo-*.rpm``).  Empty list
    → nothing to do (a spec that produced only debuginfo, for
    example).
    """
    if not produced_rpms_in_container:
        return
    _add_produced_media_if_missing(container, cid)
    # Batch-copy under the media dir.  ``cp -f`` keeps the target
    # writable across successive publishes for the same package name
    # (rebuild after a source tweak).
    for rpm_path in produced_rpms_in_container:
        container.exec(cid, ['cp', '-f', rpm_path, PRODUCED_MEDIA_DIR])
    # Regenerate synthesis so the resolver sees the new packages.
    container.exec(
        cid, ['urpm', 'media', 'update', PRODUCED_MEDIA_NAME])


# ---------------------------------------------------------------------------
# Shared-container setup + per-spec build
# ---------------------------------------------------------------------------


def _setup_shared_container(
    container: "Container",
    cid: str,
    with_rpms: List[Path],
    no_update: bool,
    rpmmacros_path: Optional[Path],
    subrel: Optional[str],
    enablemedia=None,
    disablemedia=None,
) -> Optional[int]:
    """Run the phases every spec shares against an already-created cid.

    The caller instantiates the container so that a setup failure
    still leaves a reachable ``cid`` for teardown.  Returns the
    baseline transaction id used by ``--rollback-between-builds`` as
    its rewind target, or ``None`` when the container has no
    readable history (which should not occur after ``rpm-build``
    install, but the caller tolerates it).
    """
    from .. import colors  # local import to avoid cycles at module load

    container.probe_arch(cid)

    if rpmmacros_path or subrel:
        macros_content = ''
        if rpmmacros_path:
            print(_("  rpmmacros: {path}").format(path=rpmmacros_path))
            macros_content = rpmmacros_path.read_text()
            if macros_content and not macros_content.endswith('\n'):
                macros_content += '\n'
        if subrel:
            print(_("  Sub-release tag: {tag}").format(tag=subrel))
            macros_content += f'%subrel {subrel}\n'
        with tempfile.NamedTemporaryFile(
                mode='w', suffix='.rpmmacros',
                prefix='urpm-build-', delete=False,
        ) as macros_tmp:
            macros_tmp.write(macros_content)
            macros_tmp_path = macros_tmp.name
        try:
            container.cp(macros_tmp_path, f'{cid}:/root/.rpmmacros')
        finally:
            Path(macros_tmp_path).unlink(missing_ok=True)

    # Bootstrap CA trust so signed downloads through pip/curl inside
    # rpmbuild resolve properly.
    container.exec(cid, ['/bin/update-ca-trust', 'extract'])

    # Media scoping, before the first ``media update`` so the sync
    # already reflects the requested perimeter.
    apply_media_scope(container, cid, enablemedia, disablemedia)

    if not no_update:
        print(_("  Updating media..."))
        ret = container.exec_stream(cid, ['urpm', 'media', 'update'])
        if ret != 0:
            print(colors.warning(
                _("  Warning: media update failed, continuing...")))
        print(_("  Updating packages..."))
        ret = container.exec_stream(cid, ['urpm', 'upgrade', '--auto'])
        if ret != 0:
            print(colors.warning(
                _("  Warning: package update failed, continuing...")))

    print(_("  Installing rpm-build..."))
    ret = container.exec_stream(cid, [
        'urpm', 'install', '--auto', '--without-recommends', '--sync',
        'rpm-build',
    ])
    if ret != 0:
        raise RuntimeError(_("Failed to install rpm-build in shared container"))

    if with_rpms:
        print(ngettext(
            "  Pre-installing {count} local RPM...",
            "  Pre-installing {count} local RPMs...",
            len(with_rpms)).format(count=len(with_rpms)))
        container.exec(cid, ['mkdir', '-p', '/tmp/local-rpms'])
        rpm_paths_in_container = []
        for rpm_path in with_rpms:
            if not container.cp(str(rpm_path), f"{cid}:/tmp/local-rpms/"):
                raise RuntimeError(
                    _("Failed to copy {name} into shared container").format(
                        name=rpm_path.name))
            rpm_paths_in_container.append(
                f"/tmp/local-rpms/{rpm_path.name}")
        ret = container.exec_stream(cid, [
            'urpm', 'install', '--auto', '--without-recommends', '--sync',
            '--nosignature',
        ] + rpm_paths_in_container)
        if ret != 0:
            raise RuntimeError(
                _("Failed to install --with-rpms into shared container"))

    # Prepare the local media directory now so its ``urpm media add``
    # is idempotent even if the very first spec produces nothing.
    _add_produced_media_if_missing(container, cid)

    return _get_last_txn_id(container, cid)


def _build_one_spec_in_container(
    container: "Container",
    cid: str,
    source_path: Path,
    output_dir: Path,
    _find_workspace_fn: Callable,
    _diagnose_fn: Callable,
    limits: "BuildLimits | None" = None,
    bcond_args: str = '',
    net_wrap: str = '',
    nocheck: bool = False,
) -> Tuple[Path, bool, str, List[str]]:
    """Build one spec inside a container that has already been set up.

    ``_find_workspace_fn`` and ``_diagnose_fn`` are injected so this
    module does not import ``build.py`` and risk a cycle.  The
    caller (``run_shared_container_chain``) passes them from
    ``build.py`` when it dispatches.

    ``limits``, when set, contributes an extra
    ``--define "_smp_mflags -jN"`` argument to every rpmbuild
    invocation so the spec's ``%build`` runs at the requested
    parallelism instead of rpm's default (typically ``-j$(nproc)``).

    ``net_wrap`` is the network-isolation prefix decided once for the
    whole run by :func:`resolve_net_wrap` — empty string to build with
    the network open.  It is passed in rather than recomputed here so
    the probe runs once per container, not once per spec.

    ``nocheck`` adds ``--nocheck`` to the final ``rpmbuild``, skipping
    the spec's ``%check`` section.  Only the ``-ba`` pass takes it:
    ``-br`` stops before ``%build`` and never reaches ``%check``.

    Returns ``(source, success, message, produced_rpm_paths)`` where
    ``produced_rpm_paths`` is the container-side list of the RPMs
    that were just built — the caller feeds them to
    :func:`_publish_produced_rpms` so the next spec can consume them.
    """
    smp_define = (
        f'--define "_smp_mflags {limits.smp_mflags}" '
        if limits and limits.smp_mflags else ''
    )
    from .. import colors

    is_spec_build = source_path.suffix == '.spec'
    workspace = None
    sources_dir = None

    # Copy spec / sources into a package-scoped topdir.  The
    # per-package topdir is what keeps parallel-inside-container
    # BUILD trees from collide, and also what makes cleanup
    # trivially safe: we never wipe another package's WIP.
    if source_path.suffix == '.rpm' and '.src.' in source_path.name:
        # SRPM install path — use its own top-level dir named after
        # the SRPM stem (minus ``.src``) to keep the same layout as
        # spec builds.
        stem = source_path.stem.replace('.src', '')
        # The name field is embedded in the SRPM but we don't need
        # to know it upfront: rpm's own ``rpm -ivh`` will drop the
        # spec into whatever ``_topdir`` we pass.  Guess a name for
        # the topdir first (SRPM stem), then reconcile once the spec
        # is on disk.
        pkg_topdir = _topdir_for(stem)
        container.exec(cid, [
            'mkdir', '-p',
            f'{pkg_topdir}/SPECS', f'{pkg_topdir}/SOURCES',
            f'{pkg_topdir}/BUILD', f'{pkg_topdir}/BUILDROOT',
            f'{pkg_topdir}/RPMS',  f'{pkg_topdir}/SRPMS',
        ])
        if not container.cp(str(source_path), f"{cid}:{pkg_topdir}/SRPMS/"):
            return (source_path, False, "Failed to copy SRPM", [])
        print(_("  Installing SRPM..."))
        result = container.exec(cid, [
            'rpm', '--define', f'_topdir {pkg_topdir}',
            '-ivh', f'{pkg_topdir}/SRPMS/{source_path.name}',
        ])
        if result.returncode != 0:
            return (source_path, False,
                    f"SRPM install failed: {result.stderr}", [])
        name_parts = source_path.stem.replace('.src', '').rsplit('-', 2)
        spec_name = name_parts[0] + '.spec'
        spec_path = f'{pkg_topdir}/SPECS/{spec_name}'
        pkg_name = name_parts[0]

    elif is_spec_build:
        workspace, sources_dir, _is_rpmbuild_layout = _find_workspace_fn(
            source_path)
        # Provisional topdir name from the spec file — refined once
        # rpmspec has told us the real ``%{name}``.  Two-pass rename
        # is not worth it: build layouts always use the file's stem
        # as the package identity in practice.
        pkg_topdir = _topdir_for(source_path.stem)
        container.exec(cid, [
            'mkdir', '-p',
            f'{pkg_topdir}/SPECS', f'{pkg_topdir}/SOURCES',
            f'{pkg_topdir}/BUILD', f'{pkg_topdir}/BUILDROOT',
            f'{pkg_topdir}/RPMS',  f'{pkg_topdir}/SRPMS',
        ])
        if not container.cp(str(source_path), f"{cid}:{pkg_topdir}/SPECS/"):
            return (source_path, False, "Failed to copy spec file", [])
        spec_path = f'{pkg_topdir}/SPECS/{source_path.name}'
        if sources_dir and sources_dir.exists():
            source_files = [f for f in sources_dir.iterdir() if f.is_file()]
            print(ngettext(
                "  Copying {count} source file from {path}...",
                "  Copying {count} source files from {path}...",
                len(source_files)).format(
                count=len(source_files), path=sources_dir))
            container.cp(f"{sources_dir}/.",
                         f"{cid}:{pkg_topdir}/SOURCES/")
        else:
            print(colors.warning(_("  Warning: No SOURCES directory found")))
        pkg_name = _spec_pkg_name(container, cid, spec_path)
        # Reconcile if the real name differs from the stem — most
        # of the time it won't, but Mageia has a handful of specs
        # whose file basename does not match ``%{name}``.
        if pkg_name != source_path.stem:
            new_topdir = _topdir_for(pkg_name)
            container.exec(cid, ['mkdir', '-p', new_topdir])
            container.exec(
                cid, ['sh', '-c',
                      f'mv {pkg_topdir}/* {new_topdir}/ 2>/dev/null; '
                      f'rmdir {pkg_topdir} 2>/dev/null; true'])
            pkg_topdir = new_topdir
            spec_path = f'{pkg_topdir}/SPECS/{source_path.name}'

    else:
        return (source_path, False,
                f"Unsupported source type: {source_path.suffix}", [])

    container_log = f'/tmp/log.{pkg_name}'

    # Static BuildRequires — resolves via all enabled media,
    # including the produced-rpms one from earlier chain steps.
    print(_("  Installing BuildRequires..."))
    ret = container.exec_stream(cid, [
        'urpm', 'install', '--auto', '--without-recommends', '--sync',
        '--buildrequires', spec_path,
    ])
    if ret != 0:
        return (source_path, False, "BuildRequires install failed", [])

    # Dynamic BuildRequires convergence loop.  Identical logic to
    # ``_build_single_package`` — kept inline because factoring it
    # out would require an even bigger surface to move, and the
    # subtle interactions with the container log and the retry cap
    # are easier to reason about locally.
    for dynbr_pass in range(MAX_DYNBR_PASSES):
        result = container.exec(cid, [
            'bash', '-c',
            f'set -o pipefail; '
            f'{net_wrap}rpmbuild --define "_topdir {pkg_topdir}" {smp_define}{bcond_args}-br {spec_path} '
            f'2>&1 | tee -a {container_log}',
        ])
        rc = result.returncode
        if rc == 0:
            break
        if rc != RPMBUILD_MISSING_BR:
            if result.stdout:
                print(result.stdout, end='')
            return (source_path, False,
                    _("rpmbuild -br failed before %build (rc={rc}, see log)"
                      ).format(rc=rc), [])

        result = container.exec(cid, [
            'bash', '-c',
            f'rpm -qp --requires {pkg_topdir}/SRPMS/*.buildreqs.nosrc.rpm '
            f'2>/dev/null',
        ])
        if result.returncode != 0:
            return (source_path, False,
                    _("rpmbuild reported missing BRs but "
                      ".buildreqs.nosrc.rpm could not be read"), [])
        new_deps = []
        for line in result.stdout.splitlines():
            dep = line.strip()
            if dep and not dep.startswith('rpmlib('):
                new_deps.append(dep)
        new_deps = sorted(set(new_deps))
        if not new_deps:
            return (source_path, False,
                    _("rpmbuild requested more BRs but emitted no "
                      "installable requirements"), [])
        print(colors.warning(
            _("Getting dynamic buildrequires (round {n}), found :").format(
                n=dynbr_pass + 1)))
        for dep in new_deps:
            if '(' in dep:
                print("  " + colors.dim(colors.light_purple(dep)))
            else:
                print("  " + colors.light_purple(dep))
        ret = container.exec_stream(cid, [
            'urpm', 'install', '--auto', '--without-recommends', '--sync',
        ] + new_deps)
        if ret != 0:
            _diagnose_fn(cid, container, new_deps)
            return (source_path, False,
                    _("Dynamic BuildRequires install failed"), [])
    else:
        return (source_path, False,
                _("Dynamic BuildRequires did not converge in {n} passes"
                  ).format(n=MAX_DYNBR_PASSES), [])

    # Actual build.
    print(_("  Building..."))
    nocheck_arg = '--nocheck ' if nocheck else ''
    result = container.exec_stream(cid, [
        'bash', '-c',
        f'set -o pipefail; '
        f'{net_wrap}rpmbuild --define "_topdir {pkg_topdir}" '
        f'{smp_define}{bcond_args}{nocheck_arg}-ba {spec_path} '
        f'2>&1 | tee -a {container_log}',
    ])
    build_failed = result != 0

    # Determine host-side destinations exactly as
    # ``_build_single_package`` did.
    if is_spec_build and workspace:
        rpms_dir = workspace / 'RPMS'
        srpms_dir = workspace / 'SRPMS'
        log_dir = workspace / 'SPECS'
    else:
        pkg_output = output_dir / source_path.stem.replace('.src', '')
        pkg_output.mkdir(parents=True, exist_ok=True)
        rpms_dir = pkg_output / 'RPMS'
        srpms_dir = pkg_output / 'SRPMS'
        log_dir = pkg_output
    rpms_dir.mkdir(parents=True, exist_ok=True)
    srpms_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"log.{pkg_name}"
    if container.cp(f"{cid}:{container_log}", str(log_file)):
        print(_("  Build log: {path}").format(path=log_file))

    if build_failed:
        return (source_path, False,
                f"rpmbuild failed (see {log_file})", [])

    print(_("  Copying RPMs to {path}/").format(path=rpms_dir))
    container.cp(f"{cid}:{pkg_topdir}/RPMS/.", str(rpms_dir))
    print(_("  Copying SRPMs to {path}/").format(path=srpms_dir))
    container.cp(f"{cid}:{pkg_topdir}/SRPMS/.", str(srpms_dir))
    rpm_count = len(list(rpms_dir.rglob('*.rpm')))
    srpm_count = len(list(srpms_dir.rglob('*.rpm')))

    # Enumerate the produced RPMs container-side so the caller can
    # publish them into the local media without a round-trip
    # through the host.
    result = container.exec(cid, [
        'bash', '-c', f'ls {pkg_topdir}/RPMS/*/*.rpm 2>/dev/null || true'])
    produced = [line.strip() for line in result.stdout.splitlines()
                if line.strip()]

    return (source_path, True,
            f"{rpm_count} RPMs, {srpm_count} SRPMs", produced)


def run_shared_container_chain(
    container: "Container",
    image: str,
    valid_sources: List[Path],
    output_dir: Path,
    keep_container: bool,
    with_rpms: List[Path],
    no_update: bool,
    subrel: Optional[str],
    rpmmacros_path: Optional[Path],
    stop_on_fail: bool,
    rollback_between_builds: bool,
    _find_workspace_fn: Callable,
    _diagnose_fn: Callable,
    limits: "BuildLimits | None" = None,
    bcond_args: str = '',
    net_isolation: str = 'auto',
    nocheck: bool = False,
    enablemedia=None,
    disablemedia=None,
) -> List[Tuple[Path, bool, str]]:
    """Compile each spec in ``valid_sources`` in a single container.

    Returns a list of ``(source_path, success, message)`` tuples
    parallel to ``valid_sources``.  When ``stop_on_fail`` is set, the
    remaining entries after the first failure are added with a
    "skipped" message so the caller can still report a full status
    table.  Never raises: any exception during setup fails the
    whole chain gracefully.
    """
    from .. import colors

    cid: Optional[str] = None
    baseline_id: Optional[int] = None
    results: List[Tuple[Path, bool, str]] = []
    try:
        # Create the container first so a setup failure still leaves
        # a reachable ``cid`` for the ``finally`` block to reap.
        cid = start_build_container(container, image, limits, net_isolation)
        print(_("  Container: {cid}").format(cid=cid[:12]))
        try:
            baseline_id = _setup_shared_container(
                container, cid,
                with_rpms=with_rpms, no_update=no_update,
                rpmmacros_path=rpmmacros_path, subrel=subrel,
                enablemedia=enablemedia, disablemedia=disablemedia,
            )
        except RuntimeError as e:
            # Setup failure — nothing built, mark every source as
            # failed with the same reason so the caller's summary
            # is correct.
            for src in valid_sources:
                results.append((src, False, str(e)))
            return results

        # One probe for the whole run : every spec shares this
        # container, so the verdict cannot differ between them.
        try:
            net_wrap = resolve_net_wrap(container, cid, net_isolation)
        except NetIsolationUnavailable as exc:
            for src in valid_sources:
                results.append((src, False, str(exc)))
            return results

        for idx, source_path in enumerate(valid_sources):
            print(f"\n{'=' * 60}")
            print(_("Building: {name}").format(name=source_path.name))
            print(f"{'=' * 60}")
            src, ok, msg, produced = _build_one_spec_in_container(
                container, cid, source_path, output_dir,
                _find_workspace_fn=_find_workspace_fn,
                _diagnose_fn=_diagnose_fn,
                limits=limits,
                bcond_args=bcond_args,
                net_wrap=net_wrap,
                nocheck=nocheck,
            )
            results.append((src, ok, msg))
            if ok:
                _publish_produced_rpms(container, cid, produced)
            elif stop_on_fail:
                # Skip remaining specs but include them in the
                # summary so the caller can print a complete table.
                for rest in valid_sources[idx + 1:]:
                    results.append(
                        (rest, False,
                         _("skipped (--stop-on-fail)")))
                break

            # Roll back per-spec BuildRequires between specs, if
            # requested.  Only fires when the last build succeeded
            # AND we have a baseline id AND there's another spec
            # to come — after the final spec the container will be
            # reaped anyway, so the rollback would be wasted work.
            has_next = idx + 1 < len(valid_sources)
            if (rollback_between_builds and ok
                    and baseline_id is not None
                    and has_next):
                if not _rollback_to(container, cid, baseline_id):
                    print(colors.warning(_(
                        "  Warning: rollback to baseline #{n} failed; "
                        "next spec starts from the current state."
                    ).format(n=baseline_id)))
        return results
    finally:
        if cid and not keep_container:
            container.rm(cid)
