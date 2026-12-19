"""Shared pytest fixtures for the urpm-ng test suite.

The main job here is to keep the tests off the network by default.
``ensure_minimum_servers`` (in ``urpm.core.server_pool``) would
otherwise probe the Mageia mirrorlist, latency-test candidate mirrors,
and add servers into whatever chroot DB the test is running against —
resulting in ``Auto-added N mirrors for parallel downloads: …`` lines
in every test's stdout and a real risk of flakes when the CI or dev
box has intermittent network access.

The ``URPM_SKIP_MIRROR_DISCOVERY=1`` env var short-circuits the
discovery function; the fixture below sets it for every test via
``autouse=True``.  Tests that specifically want to exercise the
discovery logic (see ``test_server_pool_auto_add.py``) clear the
variable in their own ``monkeypatch``.
"""

from __future__ import annotations

import gettext

import pytest


@pytest.fixture(autouse=True)
def _disable_mirror_discovery(monkeypatch):
    """Prevent ``ensure_minimum_servers`` from hitting the network."""
    monkeypatch.setenv("URPM_SKIP_MIRROR_DISCOVERY", "1")


@pytest.fixture(autouse=True)
def _the_userns_child_runs_the_tree_under_test(monkeypatch):
    """Make the user namespace child import this tree, not the RPM.

    An install into a test root forks a child under ``podman unshare``,
    and that child is a fresh ``python3 -c`` whose environment is
    rebuilt from scratch by :func:`urpm.core.userns_env.bootstrap_env`
    and whose ``sys.path[0]`` is dropped.  Both scrubs exist to stop a
    directory the operator stands in from shadowing the package;
    neither has anything to say about a working tree, and nothing
    replaced what they removed.  So the child imported
    ``/usr/lib/python3*/site-packages/urpm``: the parent ran the code
    under test and the child ran whatever build happens to be installed
    on the machine, which is how a change to the install path could be
    green here and broken in the package, or the reverse.

    Only the environment handed to the child is touched, and only from
    the tests.  ``PYTHONPATH`` is an absolute path to the tree this
    very file belongs to, so the scrubs keep doing their job against
    everything else.
    """
    from pathlib import Path

    from urpm.core import userns_env

    tree = str(Path(__file__).resolve().parents[2])
    original = userns_env.bootstrap_env

    def bootstrap_env_of_this_tree(*args, **kwargs):
        env = original(*args, **kwargs)
        env["PYTHONPATH"] = tree
        return env

    monkeypatch.setattr(userns_env, "bootstrap_env",
                        bootstrap_env_of_this_tree)


@pytest.fixture(autouse=True)
def _no_medium_probing(monkeypatch):
    """Keep ``sync_urpmi_config`` from asking a real server anything.

    The rewrite checks that what it just wrote exists, with a ``HEAD``
    per medium.  Left alone, every test that exercises the rewrite
    would resolve ``mir.example.org`` for real.  Answering ``None``,
    the value the code already reads as *host unreachable*, disables
    nothing and leaves those tests exactly as they were.  The tests
    that are about the check pass their own ``probe``, which wins
    because it is an argument rather than a default.
    """
    from urpm.core import urpmi_config
    monkeypatch.setattr(urpmi_config, "_http_status", lambda url, **kw: None)


@pytest.fixture(autouse=True)
def _no_release_survey(monkeypatch):
    """Keep the release survey off the network, and out of the next test.

    ``urpm.core.archive.survey_release`` asks every server of a release
    whether it still serves it, once per process, and remembers the
    answer.  Both halves need neutralising here: the ``HEAD`` would be
    real, and the memory would leak one test's verdict into the next,
    since the key is only ``(release, arch)``.  ``None`` is the value
    the code already reads as *no answer*, which changes nothing and
    leaves the servers exactly as they were.  Tests about the survey
    pass their own ``status``, which wins because it is an argument
    rather than a default.
    """
    from urpm.core import archive
    archive.forget_surveys()
    monkeypatch.setattr(archive, "_status_of", lambda url, **kw: None)


@pytest.fixture(autouse=True)
def _force_null_translations(monkeypatch):
    """Force ``_()`` to return the untranslated msgid in tests.

    Assertions on user-facing strings should be written against the
    canonical English msgid — otherwise the suite fails on any
    machine whose locale ships a translation for the message (Mageia
    developer box, i18n first-pass rollouts, ...).  Swapping in
    :class:`gettext.NullTranslations` neutralises every catalogue for
    the duration of the test.
    """
    from urpm import i18n
    monkeypatch.setattr(i18n, "_translation", gettext.NullTranslations())


@pytest.fixture(autouse=True)
def _force_c_locale_for_subprocesses(monkeypatch):
    """Pin the locale a spawned process will speak.

    :func:`_force_null_translations` only reaches code running in this
    interpreter.  A test that shells out — to ``rpm``, to ``rpmbuild``,
    or to ``urpm`` itself — hands the child whatever locale the
    developer's session happens to use, and an assertion on the child's
    output then passes in English and fails in French.

    ``LC_ALL=C`` is enough on its own: GNU gettext stops consulting
    ``LANGUAGE`` once the locale is C, which is the same reasoning
    ``Container._locale_env`` relies on when it pins a container's
    locale.

    Tests that are *about* locale handling override this from their own
    ``monkeypatch``, which runs after this fixture and therefore wins.
    """
    monkeypatch.setenv("LC_ALL", "C")
