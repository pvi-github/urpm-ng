"""The two places that order version strings, pinned on the real code.

ASCII order puts ``8.9`` after ``8.10``.  Both sites of
:mod:`urpm.cli.helpers.alternatives` that order versions made that
mistake; the ``--prefer`` dialog was fixed first, the bloc choice was
not, and the bloc choice is the one that decides.  Its
non-interactive arm takes the last element of the ordered list as « the
highest version », so on a pool offering 8.4, 8.9 and 8.10 it installed
8.9 with nothing to say so.

These tests call :func:`~urpm.cli.helpers.alternatives.rpm_version_order`
and :func:`~urpm.cli.helpers.alternatives._handle_bloc_choice`
themselves.  The previous version of this file reproduced the sort key
in the test instead, which would have kept passing had the call site
lost it.
"""

from __future__ import annotations

import pytest

rpm = pytest.importorskip("rpm")

from urpm.cli.helpers.alternatives import (  # noqa: E402
    PreferencesMatcher,
    _handle_bloc_choice,
    rpm_version_order,
)


def _sort(versions):
    """Order through the helper the call sites use, not a copy of it."""
    return sorted(versions, key=rpm_version_order())


def _bloc_info(*keys):
    """The shape ``detect_blocs`` returns, reduced to what is ordered.

    One bloc-defining capability, one provider per bloc: the choice
    under test is the top-level version one, and nothing below it is
    read by :func:`_handle_bloc_choice`.
    """
    return {
        'blocs': {key: {'php-common': [f"php{key.split(':')[-1]}-fpm"]}
                  for key in keys},
        'bloc_defining_caps': {'php-common': list(keys)},
        'providers_info': {},
    }


class TestTheHelperOrdersAsRpmDoes:
    """Version strings, with and without an epoch."""

    def test_double_digit_minor_beats_single_digit(self):
        """The historical bug: ``"5.10" < "5.9"`` under lex sort."""
        assert _sort(["5.10", "5.9"]) == ["5.9", "5.10"]

    def test_full_php_range(self):
        assert _sort(["8.4", "8.10", "8.9"]) == ["8.4", "8.9", "8.10"]

    def test_an_epoch_is_read_as_an_epoch(self):
        """Bloc keys carry one, and it outranks the version."""
        assert _sort(["3:8.4", "2:8.10"]) == ["2:8.10", "3:8.4"]

    def test_epochs_do_not_compare_as_text(self):
        assert _sort(["10:1.0", "9:2.0"]) == ["9:2.0", "10:1.0"]

    def test_a_missing_epoch_is_zero_not_empty(self):
        """``8.4`` and ``0:8.4`` name the same version."""
        ordered = _sort(["1:1.0", "8.4"])
        assert ordered == ["8.4", "1:1.0"]

    def test_release_component_is_treated_correctly(self):
        assert _sort(["8.4-1", "8.4-10", "8.4-2"]) == [
            "8.4-1", "8.4-2", "8.4-10"]

    def test_duplicates_are_stable(self):
        assert _sort(["8.4", "8.4"]) == ["8.4", "8.4"]

    def test_single_element_is_identity(self):
        assert _sort(["8.4"]) == ["8.4"]

    def test_empty_is_empty(self):
        assert _sort([]) == []


class TestTheAutomaticChoiceTakesTheHighestVersion:
    """What the ordering is actually for, and what it got wrong."""

    def test_two_digit_minor_wins_without_a_prompt(self):
        """8.10 is higher than 8.9, and nobody is there to correct it."""
        chosen, aborted = _handle_bloc_choice(
            _bloc_info("3:8.4", "3:8.9", "3:8.10"),
            PreferencesMatcher(""), interactive=False)

        assert aborted is False
        assert chosen == "3:8.10"

    def test_a_higher_epoch_wins_over_a_higher_version(self):
        chosen, _aborted = _handle_bloc_choice(
            _bloc_info("2:9.0", "3:8.4"),
            PreferencesMatcher(""), interactive=False)

        assert chosen == "3:8.4"

    def test_a_single_bloc_is_chosen_without_ordering_anything(self):
        chosen, _aborted = _handle_bloc_choice(
            _bloc_info("3:8.4"), PreferencesMatcher(""), interactive=False)

        assert chosen == "3:8.4"

    def test_no_bloc_is_no_choice(self):
        assert _handle_bloc_choice(
            _bloc_info(), PreferencesMatcher(""), interactive=False
        ) == (None, False)

    def test_a_remembered_bloc_still_wins_over_the_order(self):
        """The previous iteration's choice is not a version comparison."""
        chosen, _aborted = _handle_bloc_choice(
            _bloc_info("3:8.4", "3:8.10"), PreferencesMatcher(""),
            interactive=False, remembered_bloc="3:8.4")

        assert chosen == "3:8.4"
