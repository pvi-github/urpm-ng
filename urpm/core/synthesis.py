"""
Synthesis file parser for urpm

Parses synthesis.hdlist.cz files containing lightweight package metadata.
Format: Tags (@provides, @requires, etc.) followed by @info which terminates
each package definition.
"""

import logging
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from typing import Dict, Iterator, List, Any, Optional, Tuple

from .capability import balanced, split_capability
from .compression import decompress

logger = logging.getLogger(__name__)

# Count decoded characters, so the cutoff is independent of compression.
_MIN_CHUNK_CHARS = 1 << 20


def parse_nevra(nevra: str) -> Tuple[str, str, str, str]:
    """Parse a NEVRA string into components.

    Args:
        nevra: String like "firefox-120.0-1.mga9.x86_64"

    Returns:
        Tuple of (name, version, release, arch)
    """
    # Split off architecture
    parts = nevra.rsplit('.', 1)
    if len(parts) == 2:
        arch = parts[1]
        name_ver_rel = parts[0]
    else:
        arch = 'noarch'
        name_ver_rel = nevra

    # Split name-version-release (tricky because name can contain -)
    parts = name_ver_rel.rsplit('-', 2)
    if len(parts) >= 3:
        name = parts[0]
        version = parts[1]
        release = parts[2]
    elif len(parts) == 2:
        name = parts[0]
        version = parts[1]
        release = ''
    else:
        name = name_ver_rel
        version = ''
        release = ''

    return name, version, release, arch


def parse_evr(evr: str) -> Tuple[Optional[int], str, str]:
    """Parse an EVR string of the form ``[epoch:]version-release``.

    Used to extract individual components from
    :attr:`PackageAction.evr` so callers can match a row in the
    ``packages`` table by separate columns rather than by a textual
    NEVRA whose epoch-prefix convention can drift (the database stores
    NEVRA without the epoch prefix while libsolv-derived actions
    include it whenever ``epoch > 0``).

    Args:
        evr: EVR string. ``"1.0-1.mga9"``, ``"1:24.2.7.2-1.4.mga9"``,
            an empty string or a version-only string are all accepted.

    Returns:
        A triple ``(epoch, version, release)`` where ``epoch`` is
        ``None`` when no ``epoch:`` prefix is present (i.e. the
        package has no explicit epoch, equivalent to 0 in RPM
        semantics), an ``int`` otherwise. ``version`` and ``release``
        are strings; ``release`` is empty when the input lacks a
        ``-release`` suffix.
    """
    if ':' in evr:
        epoch_str, vr = evr.split(':', 1)
        try:
            epoch: Optional[int] = int(epoch_str)
        except ValueError:
            # Malformed epoch — treat as unspecified rather than 0,
            # so the caller's lookup is not silently restricted.
            epoch = None
    else:
        epoch = None
        vr = evr
    if '-' in vr:
        version, release = vr.rsplit('-', 1)
    else:
        # Malformed EVR — version-only (or empty). Use as-is, empty
        # release. The caller's exact-match query will simply miss.
        version = vr
        release = ''
    return (epoch, version, release)


def _split_synthesis_line(line: str) -> List[str]:
    """Split a synthesis line on its ``@`` separators.

    ``@`` is the separator *and* a legal character inside a capability
    name: ``bundled(npm(@xterm/addon-canvas))`` is one capability, and
    so is ``application(wine-wineconsole@cmd.desktop)``.  The format
    leaves one way to tell them apart, which is to split only on an
    ``@`` seen outside any parenthesis.

    That holds while the line is intact.  It is not always: a tool that
    joined a *sorted* list of capabilities having itself split them on
    ``@`` without counting parentheses scrambles the line beyond
    repair.  Mageia's ``core/release`` carries two such lines today,
    ``wine64`` and ``wine64-wow64``, where ``application(wine-wineconsole``
    and ``cmd.desktop)`` sit at opposite ends of the alphabet and
    everything between them was swallowed into a single 550-character
    token.

    A token whose parentheses do not balance cannot be a capability, so
    it is re-split on every ``@`` and only the fragments that do
    balance are kept.  That recovers the capabilities the scrambling
    merely displaced — ``wine64[== 1:11.0-2.mga10]`` among them, which
    is the package's own provide — and drops only what it destroyed.
    Dropping is explicit and logged: the alternative, which is what
    happened until now, was to store the whole token as one capability
    that nothing can ever match, and to lose the real ones silently.

    Args:
        line: A synthesis line starting with ``@``.

    Returns:
        List of parts (first element is empty since the line starts
        with ``@``).
    """
    parts = []
    current = ""
    paren_depth = 0

    for char in line:
        if char == '(':
            paren_depth += 1
            current += char
        elif char == ')':
            # Clamped: a stray ``)`` would otherwise leave the depth
            # negative and no later ``@`` would ever split again, so
            # one scrambled capability would swallow the whole line.
            paren_depth = max(0, paren_depth - 1)
            current += char
        elif char == '@' and paren_depth == 0:
            parts.append(current)
            current = ""
        else:
            current += char

    if current:
        parts.append(current)

    return [part for token in parts for part in _recover(token)]


def _recover(token: str) -> List[str]:
    """Yield *token* as is, or the capabilities a scrambled one hides.

    The tell is grammatical: a version constraint can only *end* a
    capability, so an ``[op evr]`` group sitting in the middle of a
    token proves the token is several capabilities that something
    joined after losing their boundary.  Counting parentheses cannot
    tell: the scrambling only reorders characters, so the token still
    balances.

    ``application(wine-wineconsole@cmd.desktop)`` has no constraint in
    the middle and stays one capability, which is what it is.  See
    :func:`_split_synthesis_line` for where the scrambling comes from.
    """
    fragments = token.split('@')
    if len(fragments) < 2:
        return [token]
    if not any(split_capability(f)[1] for f in fragments[:-1]):
        return [token]

    kept = [f for f in fragments if f and balanced(f)]
    logger.warning(
        "Scrambled synthesis line: %d of %d capabilities unrecoverable "
        "in a %d-character token (%.60s...)",
        len(fragments) - len(kept), len(fragments), len(token), token,
    )
    return kept


def synthesis_worker_limit() -> int:
    """Maximum number of CPU workers useful to a synthesis parser."""
    gil_enabled = getattr(sys, '_is_gil_enabled', None)
    if gil_enabled is None or gil_enabled():
        return 1
    return min(4, os.process_cpu_count() or 1)


def _package_ranges(content: str, workers: int) -> List[Tuple[int, int]]:
    """Place each cut after a complete, unambiguous @info record."""
    cuts = [0]
    for part in range(1, workers):
        target = len(content) * part // workers
        if target <= cuts[-1]:
            continue
        info = content.find('\n@info@', target)
        if info == -1:
            break
        end = content.find('\n', info + 1)
        if end == -1 or end + 1 == len(content):
            break
        cuts.append(end + 1)
    cuts.append(len(content))
    return list(zip(cuts, cuts[1:]))


def _parse_chunk(content: str, bounds: Tuple[int, int]) -> List[Dict[str, Any]]:
    # Consume the iterator on the worker thread.
    start, end = bounds
    return list(_parse_synthesis_text(content[start:end]))


def parse_synthesis(
    filename: Path, *, executor: Optional[ThreadPoolExecutor] = None,
) -> Iterator[Dict[str, Any]]:
    """Parse a synthesis file and yield package dictionaries.

    The synthesis format has tags BEFORE @info. When we encounter @info,
    we create the package with all accumulated tags.

    Args:
        filename: Path to synthesis.hdlist.cz file
        executor: Optional CPU pool shared by concurrent media refreshes.

    Yields:
        Package dictionaries
    """
    content = decompress(filename)
    workers = min(len(content) // _MIN_CHUNK_CHARS, synthesis_worker_limit())
    ranges = _package_ranges(content, workers) if workers > 1 else []
    if len(ranges) < 2:
        yield from _parse_synthesis_text(content)
        return

    pool_context = (nullcontext(executor) if executor is not None
                    else ThreadPoolExecutor(max_workers=len(ranges)))
    with pool_context as pool:
        for packages in pool.map(partial(_parse_chunk, content), ranges):
            yield from packages


def _parse_synthesis_text(content: str) -> Iterator[Dict[str, Any]]:
    """Parse a sequence of complete packages in source order."""

    current_tags: Dict[str, Any] = {}

    for line in content.split('\n'):
        line = line.strip()
        if not line or not line.startswith('@'):
            continue

        parts = _split_synthesis_line(line)
        if len(parts) < 2:
            continue

        tag = parts[1]

        if tag == 'info':
            # @info terminates the package definition
            nevra = parts[2] if len(parts) > 2 else ''
            epoch_str = parts[3] if len(parts) > 3 else '0'
            size_str = parts[4] if len(parts) > 4 else '0'
            group = parts[5] if len(parts) > 5 else ''

            name, version, release, arch = parse_nevra(nevra)

            try:
                epoch = int(epoch_str)
            except ValueError:
                epoch = 0

            try:
                size = int(size_str)
            except ValueError:
                size = 0

            try:
                filesize = int(current_tags.get('filesize', "0"))
            except ValueError:
                filesize = 0

            pkg = {
                'name': name,
                'version': version,
                'release': release,
                'epoch': epoch,
                'arch': arch,
                'nevra': nevra,
                'size': size,
                'group': group,
                'summary': current_tags.get('summary', ''),
                'provides': current_tags.get('provides', []),
                'requires': current_tags.get('requires', []),
                'conflicts': current_tags.get('conflicts', []),
                'obsoletes': current_tags.get('obsoletes', []),
                'suggests': current_tags.get('suggests', []),
                'recommends': current_tags.get('recommends', []),
                'supplements': current_tags.get('supplements', []),
                'enhances': current_tags.get('enhances', []),
                'filesize': filesize,
            }

            yield pkg
            current_tags = {}

        else:
            # Accumulate tags for the next @info
            if tag == 'summary':
                current_tags['summary'] = parts[2] if len(parts) > 2 else ''
            elif tag == 'provides':
                current_tags['provides'] = list(parts[2:]) if len(parts) > 2 else []
            elif tag == 'requires':
                current_tags['requires'] = list(parts[2:]) if len(parts) > 2 else []
            elif tag == 'conflicts':
                current_tags['conflicts'] = list(parts[2:]) if len(parts) > 2 else []
            elif tag == 'obsoletes':
                current_tags['obsoletes'] = list(parts[2:]) if len(parts) > 2 else []
            elif tag == 'suggests':
                current_tags['suggests'] = list(parts[2:]) if len(parts) > 2 else []
            elif tag == 'recommends':
                current_tags['recommends'] = list(parts[2:]) if len(parts) > 2 else []
            elif tag == 'supplements':
                current_tags['supplements'] = list(parts[2:]) if len(parts) > 2 else []
            elif tag == 'enhances':
                current_tags['enhances'] = list(parts[2:]) if len(parts) > 2 else []
            elif tag == 'filesize':
                current_tags['filesize'] = parts[2] if len(parts) > 2 else "0"


def parse_synthesis_to_list(filename: Path) -> List[Dict[str, Any]]:
    """Parse a synthesis file and return list of packages.

    Args:
        filename: Path to synthesis.hdlist.cz file

    Returns:
        List of package dictionaries
    """
    return list(parse_synthesis(filename))


# ─── Write API (used by urpm.genmedia) ────────────────────────────


def write_synthesis(
    output_path: Path,
    packages,
    *,
    compression_filter: str = 'xz -7',
) -> int:
    """Write a synthesis.hdlist.cz file from RPM metadata.

    Output format is the standard ``@field@value`` line-delimited text,
    compressed with LZMA/XZ.  Fields per package (in order):

    - ``@requires@dep1@dep2@...``
    - ``@suggests@...``
    - ``@obsoletes@...``
    - ``@conflicts@...``
    - ``@provides@...``
    - ``@summary@text``
    - ``@filesize@size``
    - ``@info@NEVRA@epoch@size@group``

    Dependencies use the ``name[op version]`` format, e.g.
    ``foo[>= 1.0]``.  The ``@info`` line terminates each package
    entry.

    Args:
        output_path: Destination file
            (e.g. ``media_info/tmp/synthesis.hdlist.cz``).
        packages: Iterable of :class:`~urpm.genmedia.RpmMetadata`.
        compression_filter: Compressor and level, e.g. ``"xz -7"``.

    Returns:
        Number of packages written.
    """
    from .compression import compress_open, parse_compress_filter
    compressor, level = parse_compress_filter(compression_filter)

    count = 0
    with compress_open(output_path, compressor, level) as f:
        for pkg in packages:
            # @requires@dep1@dep2@...
            if pkg.requires:
                f.write('@requires@' + '@'.join(pkg.requires) + '\n')
            # @suggests@...
            if pkg.suggests:
                f.write('@suggests@' + '@'.join(pkg.suggests) + '\n')
            # @obsoletes@...
            if pkg.obsoletes:
                f.write('@obsoletes@' + '@'.join(pkg.obsoletes) + '\n')
            # @conflicts@...
            if pkg.conflicts:
                f.write('@conflicts@' + '@'.join(pkg.conflicts) + '\n')
            # @provides@...
            if pkg.provides:
                f.write('@provides@' + '@'.join(pkg.provides) + '\n')
            # @summary@text
            f.write(f'@summary@{pkg.summary}\n')
            # @filesize@size
            f.write(f'@filesize@{pkg.filesize}\n')
            # @info@NEVRA@epoch@installed_size@group — terminates the entry
            f.write(f'@info@{pkg.nevra}@{pkg.epoch}@{pkg.size}@{pkg.group}\n')
            count += 1

    return count
