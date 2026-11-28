"""Cached payloads live under the base directory, nowhere else.

``urpm cache stats`` looked for them in ``~/.cache/urpm``, which holds
mkimage's throwaway chroots and never a payload.  On a machine carrying
1.5 GB of cached packages it answered « no RPM cache found », and an
operator short of disk had no reason to look further.  ``cache clean``
had been fixed for the same reason long before, and kept the
explanation in a comment; ``stats`` was left behind, which is how a
whole family of defects hides: one site repaired, its siblings not.

The base directory is also what ``--urpm-root`` moves, so the same
question has a second half: whichever root the command was given is the
one whose cache it must weigh.
"""

from __future__ import annotations

import argparse

import pytest

from urpm.cli.commands import cache as cache_mod


class _FakeDB:
    """The statistics ``cmd_cache_stats`` reads before the cache."""

    def __init__(self):
        self.conn = self
        self._media = []

    def get_stats(self):
        return {'db_path': '/nowhere/packages.db', 'db_size_mb': 1.0,
                'packages': 0, 'provides': 0, 'requires': 0, 'media': 0}

    def list_media(self):
        return self._media

    def execute(self, *args, **kwargs):
        return self

    def fetchone(self):
        return (0,)

    def get_history_stats(self):
        return {'transactions': 0, 'packages': 0}


@pytest.fixture
def payload(tmp_path):
    """One cached ``.rpm`` where a real medium would keep it."""
    path = (tmp_path / "var/lib/urpm/medias/official/10/x86_64/media"
            / "core/release")
    path.mkdir(parents=True)
    (path / "foo-1.0-1.mga10.x86_64.rpm").write_bytes(b"x" * 4096)
    return path


def test_the_payloads_of_the_given_root_are_counted(
        payload, tmp_path, capsys):
    """The cache is weighed where it is, not where it used to be."""
    cache_mod.cmd_cache_stats(
        argparse.Namespace(urpm_root=str(tmp_path)), _FakeDB())

    out = capsys.readouterr().out
    assert "core/release" in out
    assert "1 RPM" in out


def test_another_root_is_not_credited_with_them(tmp_path, payload, capsys):
    """Two roots, two caches: a sweep must not weigh the neighbour's."""
    other = tmp_path / "elsewhere"
    other.mkdir()

    cache_mod.cmd_cache_stats(
        argparse.Namespace(urpm_root=str(other)), _FakeDB())

    assert "core/release" not in capsys.readouterr().out


def test_the_home_cache_is_never_consulted(monkeypatch, payload, tmp_path,
                                           capsys):
    """``~/.cache/urpm`` is mkimage's scratch space.

    Pointing ``HOME`` at a decoy with a payload-shaped tree inside it
    proves the lookup no longer goes there: the old code would have
    reported the decoy and ignored the real root.
    """
    decoy = tmp_path / "home"
    (decoy / ".cache/urpm/medias/official/decoy").mkdir(parents=True)
    (decoy / ".cache/urpm/medias/official/decoy/bar-1.0-1.mga10.noarch.rpm"
     ).write_bytes(b"y" * 2048)
    monkeypatch.setenv("HOME", str(decoy))

    cache_mod.cmd_cache_stats(
        argparse.Namespace(urpm_root=str(tmp_path)), _FakeDB())

    out = capsys.readouterr().out
    assert "decoy" not in out
    assert "core/release" in out
