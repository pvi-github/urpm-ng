"""Tests for synthesis parser"""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from urpm.core import synthesis
from urpm.core.synthesis import parse_nevra


class TestParseNevra:
    """Tests for NEVRA parsing."""

    def test_simple_nevra(self):
        name, version, release, arch = parse_nevra("firefox-120.0-1.mga9.x86_64")
        assert name == "firefox"
        assert version == "120.0"
        assert release == "1.mga9"
        assert arch == "x86_64"

    def test_name_with_dashes(self):
        name, version, release, arch = parse_nevra("lib64-foo-bar-1.2.3-4.mga9.x86_64")
        assert name == "lib64-foo-bar"
        assert version == "1.2.3"
        assert release == "4.mga9"
        assert arch == "x86_64"

    def test_noarch(self):
        name, version, release, arch = parse_nevra("python-docs-3.11-1.mga9.noarch")
        assert name == "python-docs"
        assert arch == "noarch"

    def test_i586(self):
        name, version, release, arch = parse_nevra("glibc-2.38-1.mga9.i586")
        assert arch == "i586"


def test_parallel_parse_preserves_complete_records_and_order(tmp_path, monkeypatch):
    # CRLF, embedded @, indented tags, a record spanning cut targets, and
    # a final @info without a newline all occur on the ordinary parser path.
    records = [
        f"@summary@Résumé {i}\r\n"
        f"  @provides@bundled(npm(@scope/name-{i}))\r\n"
        f"@requires@dep{i}[>= 1]\r\n"
        f"@info@pkg-{i}-1.mga10.noarch@0@42@System"
        for i in range(12)
    ]
    records[4] = "@summary@" + "x" * 900 + "\r\n" + records[4]
    path = tmp_path / "synthesis"
    path.write_bytes("\r\n".join(records).encode())
    monkeypatch.setattr(synthesis, "_MIN_CHUNK_CHARS", 1)
    monkeypatch.setattr(synthesis, "synthesis_worker_limit", lambda: 1)
    expected = list(synthesis.parse_synthesis(path))
    assert [p["version"] for p in expected] == [str(i) for i in range(12)]
    assert expected[-1]["provides"] == ["bundled(npm(@scope/name-11))"]

    monkeypatch.setattr(synthesis, "synthesis_worker_limit", lambda: 4)
    with ThreadPoolExecutor(max_workers=2) as pool:
        mapped = Mock(wraps=pool.map)
        monkeypatch.setattr(pool, "map", mapped)
        assert list(synthesis.parse_synthesis(path, executor=pool)) == expected
        mapped.assert_called_once()
        # The caller still owns the shared pool after one medium is done.
        assert pool.submit(len, expected).result() == 12
    assert synthesis.parse_synthesis_to_list(path) == expected


@pytest.mark.parametrize("workers,min_chars", [(1, 1), (4, 1 << 20)])
def test_serial_parse_uses_no_pool(tmp_path, monkeypatch, workers, min_chars):
    path = tmp_path / "synthesis"
    path.write_text("@info@a-1-1.noarch\n@info@b-1-1.noarch\n@summary@unfinished")
    monkeypatch.setattr(synthesis, "_MIN_CHUNK_CHARS", min_chars)
    monkeypatch.setattr(synthesis, "synthesis_worker_limit", lambda: workers)
    pool = Mock()
    assert [p["name"] for p in synthesis.parse_synthesis(path, executor=pool)] == ["a", "b"]
    pool.map.assert_not_called()


def test_large_indivisible_record_uses_no_pool(tmp_path, monkeypatch):
    path = tmp_path / "synthesis"
    path.write_text("@summary@" + "x" * 1000 + "\n@info@only-1-1.noarch")
    monkeypatch.setattr(synthesis, "_MIN_CHUNK_CHARS", 1)
    monkeypatch.setattr(synthesis, "synthesis_worker_limit", lambda: 4)
    pool = Mock()
    assert [p["name"] for p in synthesis.parse_synthesis(path, executor=pool)] == ["only"]
    pool.map.assert_not_called()


@pytest.mark.parametrize("gil,cpus,expected", [(True, 8, 1), (False, None, 1),
                                               (False, 2, 2), (False, 8, 4)])
def test_worker_limit_follows_running_interpreter(monkeypatch, gil, cpus, expected):
    monkeypatch.setattr(synthesis.sys, "_is_gil_enabled", lambda: gil, raising=False)
    monkeypatch.setattr(synthesis.os, "process_cpu_count", lambda: cpus, raising=False)
    assert synthesis.synthesis_worker_limit() == expected


def test_concurrent_zstd_readers_select_one_backend(monkeypatch):
    from threading import Barrier, Event
    from urpm.core import compression

    ready = Barrier(3, timeout=5)
    initializing = Event()
    release = Event()

    def new_backend():
        initializing.set()
        assert release.wait(5)
        return object()

    def reader():
        ready.wait()
        return compression._get_zstd()

    monkeypatch.setattr(compression, "_zstd_wrapper", None)
    monkeypatch.setattr(compression, "_ZstdWrapper", new_backend)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(reader), pool.submit(reader)
        ready.wait()
        try:
            assert initializing.wait(5)
        finally:
            release.set()
        assert first.result() is second.result()

