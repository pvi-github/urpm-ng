"""
Compression utilities for urpm

Auto-detects and handles multiple compression formats:
- zstd (current Mageia format)
- gzip (legacy)
- xz/lzma (legacy)
- bzip2 (legacy)
"""

import os
import shutil
import subprocess
from pathlib import Path
from threading import Lock
from typing import Union

# Magic bytes for format detection
MAGIC_ZSTD = b'\x28\xb5\x2f\xfd'
MAGIC_GZIP = b'\x1f\x8b'
MAGIC_XZ = b'\xfd7zXZ\x00'
MAGIC_BZ2 = b'BZ'


def _decompress_zstd_subprocess(data: bytes) -> bytes:
    """Decompress zstd data using zstdcat subprocess (fallback)."""
    result = subprocess.run(
        ['zstdcat'],
        input=data,
        capture_output=True
    )
    if result.returncode != 0:
        raise ValueError(f"zstdcat failed: {result.stderr.decode()}")
    return result.stdout


def _decompress_zstd_file_subprocess(filepath) -> bytes:
    """Decompress zstd file using zstdcat subprocess (fallback)."""
    result = subprocess.run(
        ['zstdcat', str(filepath)],
        capture_output=True
    )
    if result.returncode != 0:
        raise ValueError(f"zstdcat failed: {result.stderr.decode()}")
    return result.stdout


class _ZstdWrapper:
    """Wrapper to provide unified API for different zstd modules.

    Handles API differences between:
    - zstandard (pip): ZstdDecompressor().decompress(data), stream_reader()
    - zstd (Mageia): simpler API, may not support streaming well
    - subprocess: fallback to zstdcat command
    """

    def __init__(self):
        self._module = None
        self._api_type = None  # 'zstandard', 'zstd_simple', or 'subprocess'

        # 1. Try ``python3-zstandard``'s native C extension first — fastest
        # path (typically 2–3× the cffi backend on multi-MB synthesis).
        try:
            import zstandard
            self._module = zstandard
            self._api_type = 'zstandard'
            return
        except ImportError:
            pass

        # 2. The cext failed to load — usually an ABI mismatch between the
        # bindings' hardcoded zstd version and the installed
        # ``lib64zstd1``.  Retry with the pure-Python ``cffi`` backend,
        # which resolves the ABI at runtime through libffi and survives
        # any ``lib64zstd1`` bump.  Only requires ``python3-cffi``.
        #
        # Setting the env var alone isn't enough — Python has already
        # cached the failed ``zstandard`` import; we must evict it so the
        # re-import re-runs the module top-level with the new policy.
        import sys
        for cached in [m for m in list(sys.modules) if m.startswith('zstandard')]:
            del sys.modules[cached]
        os.environ['PYTHON_ZSTANDARD_IMPORT_POLICY'] = 'cffi'
        try:
            import zstandard
            self._module = zstandard
            self._api_type = 'zstandard'
            return
        except ImportError:
            pass

        # 3. Last resort: shell out to ``zstdcat``.  Slower (one fork per
        # decompression) but immune to any Python-side breakage and
        # linked dynamically against the current ``lib64zstd1``.
        if shutil.which('zstdcat'):
            self._api_type = 'subprocess'
            return

        raise ImportError(
            "No zstd decompression available. "
            "Install python3-zstandard (with python3-cffi as fallback) "
            "or the zstd package for zstdcat."
        )

    def decompress(self, data: bytes, max_output_size: int = None) -> bytes:
        """Decompress data."""
        if self._api_type == 'zstandard':
            dctx = self._module.ZstdDecompressor()
            if max_output_size:
                return dctx.decompress(data, max_output_size=max_output_size)
            return dctx.decompress(data)
        elif self._api_type == 'subprocess':
            return _decompress_zstd_subprocess(data)
        else:
            # zstd simple API
            return self._module.decompress(data)

    def stream_decompress(self, filepath) -> bytes:
        """Decompress a file and return bytes."""
        if self._api_type == 'zstandard':
            with open(filepath, 'rb') as f:
                dctx = self._module.ZstdDecompressor()
                with dctx.stream_reader(f) as reader:
                    return reader.read()
        elif self._api_type == 'subprocess':
            return _decompress_zstd_file_subprocess(filepath)
        else:
            # zstd simple API - read file and decompress
            with open(filepath, 'rb') as f:
                return self._module.decompress(f.read())


_zstd_wrapper = None
_zstd_init_lock = Lock()


def _reset_zstd_init_lock():
    # A daemon child may fork while another thread is selecting a backend.
    global _zstd_init_lock
    _zstd_init_lock = Lock()


os.register_at_fork(after_in_child=_reset_zstd_init_lock)


def _get_zstd():
    """Get the zstd wrapper (lazy singleton)."""
    global _zstd_wrapper
    if _zstd_wrapper is None:
        # The cffi fallback changes the import policy and retries the import.
        # Do this once, even when several media start decompressing together.
        with _zstd_init_lock:
            if _zstd_wrapper is None:
                _zstd_wrapper = _ZstdWrapper()
    return _zstd_wrapper


def detect_format(data: bytes) -> str:
    """Detect compression format from magic bytes.
    
    Args:
        data: First 8+ bytes of the file
        
    Returns:
        Format name: 'zstd', 'gzip', 'xz', 'bzip2', or 'plain'
    """
    if data[:4] == MAGIC_ZSTD:
        return 'zstd'
    elif data[:2] == MAGIC_GZIP:
        return 'gzip'
    elif data[:6] == MAGIC_XZ:
        return 'xz'
    elif data[:2] == MAGIC_BZ2:
        return 'bzip2'
    else:
        return 'plain'


def decompress_bytes(data: bytes) -> bytes:
    """Decompress bytes, auto-detecting format.
    
    Args:
        data: Compressed data
        
    Returns:
        Decompressed bytes
        
    Raises:
        ImportError: If zstandard module is not installed (for zstd files)
        ValueError: If decompression fails
    """
    fmt = detect_format(data)
    
    if fmt == 'zstd':
        return _get_zstd().decompress(data, max_output_size=len(data) * 20)
    
    elif fmt == 'gzip':
        import gzip
        return gzip.decompress(data)
    
    elif fmt == 'xz':
        import lzma
        return lzma.decompress(data)
    
    elif fmt == 'bzip2':
        import bz2
        return bz2.decompress(data)
    
    else:
        # Plain/uncompressed
        return data


def decompress(filename: Union[str, Path], encoding: str = 'utf-8') -> str:
    """Decompress a file and return as string.
    
    Args:
        filename: Path to compressed file
        encoding: Text encoding (default: utf-8)
        
    Returns:
        Decompressed content as string
    """
    path = Path(filename)
    
    with open(path, 'rb') as f:
        magic = f.read(8)
        f.seek(0)
        fmt = detect_format(magic)
        
        if fmt == 'zstd':
            # Close file, use wrapper's stream decompress
            f.close()
            data = _get_zstd().stream_decompress(path)
            return data.decode(encoding, errors='replace')
        
        elif fmt == 'gzip':
            import gzip
            with gzip.open(f, 'rt', encoding=encoding, errors='replace') as gz:
                return gz.read()
        
        elif fmt == 'xz':
            import lzma
            with lzma.open(f, 'rt', encoding=encoding, errors='replace') as xz:
                return xz.read()
        
        elif fmt == 'bzip2':
            import bz2
            with bz2.open(f, 'rt', encoding=encoding, errors='replace') as bz:
                return bz.read()
        
        else:
            return f.read().decode(encoding, errors='replace')


def decompress_stream(filename: Union[str, Path]):
    """Open a compressed file and return a binary stream.
    
    Args:
        filename: Path to compressed file
        
    Returns:
        File-like object for reading decompressed data
    """
    path = Path(filename)
    
    with open(path, 'rb') as f:
        magic = f.read(8)
    
    fmt = detect_format(magic)
    
    if fmt == 'zstd':
        # Return BytesIO with decompressed data
        import io
        data = _get_zstd().stream_decompress(path)
        return io.BytesIO(data)
    
    elif fmt == 'gzip':
        import gzip
        return gzip.open(path, 'rb')
    
    elif fmt == 'xz':
        import lzma
        return lzma.open(path, 'rb')
    
    elif fmt == 'bzip2':
        import bz2
        return bz2.open(path, 'rb')
    
    else:
        return open(path, 'rb')


# ─── Compression (write) ─────────────────────────────────────────


def compress_open(path: Path, compressor: str, level: int = 9):
    """Open a file for compressed binary writing.

    Args:
        path: Output file path.
        compressor: One of ``"gzip"``, ``"xz"``, ``"lzma"``.
        level: Compression level (0-9).

    Returns:
        A writable binary file-like object. Caller must close it.

    Raises:
        ValueError: If the compressor is not supported.
    """
    import gzip as _gzip
    import lzma as _lzma

    if compressor == 'gzip':
        return _gzip.open(path, 'wt', compresslevel=level)
    elif compressor in ('xz', 'lzma'):
        return _lzma.open(path, 'wt', preset=level)
    else:
        raise ValueError(f"Unsupported compressor: {compressor!r}")


def parse_compress_filter(filter_str: str):
    """Parse a compression filter string (compressor + level).

    Accepts either the full genhdlist3 format ``".ext:command -level"``
    or the short form ``"command -level"`` (without extension).

    Args:
        filter_str: e.g. ``"xz -7"``, ``"gzip -9"``,
            or ``".cz:gzip -9"``.

    Returns:
        Tuple of (compressor_name, level).  Example: ``("gzip", 9)``.
    """
    # Strip extension prefix if present (e.g. ".cz:gzip -9" → "gzip -9").
    if ':' in filter_str:
        filter_str = filter_str.split(':', 1)[1]

    parts = filter_str.strip().split()
    compressor = parts[0]
    level = 9  # default
    for part in parts[1:]:
        if part.startswith('-') and part[1:].isdigit():
            level = int(part[1:])

    return compressor, level
