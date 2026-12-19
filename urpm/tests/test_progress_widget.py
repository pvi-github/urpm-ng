"""Tests for the transaction progress widget (scroll-region variant).

Focus on the scroll-region plumbing added to handle terminal resize
cleanly : setup / teardown / SIGWINCH handling / fallback for non-TTY
and tiny terminals.  The visual output can only really be judged by a
human, but the escape codes emitted at each lifecycle step are stable
enough to assert on.
"""

from __future__ import annotations

import io
import signal
import sys
from unittest.mock import patch

import pytest

from urpm.cli.helpers import progress as pw
from urpm.core.transaction_queue import TransactionPhase, TransactionProgress


def _fake_progress(done=1, total=5, name="pkg-a", phase=None):
    """Build a minimal :class:`TransactionProgress` for one event."""
    if phase is None:
        phase = TransactionPhase.INSTALL
    return TransactionProgress(
        phase=phase,
        package_name=name,
        packages_done=done,
        packages_total=total,
        bytes_done=0,
        bytes_total=100,
        script_name=None,
    )


class _TTYBuf(io.StringIO):
    """StringIO that reports as a TTY, for widget-under-test captures."""

    def isatty(self) -> bool:  # noqa: D401
        return True


class _FakeSys:
    """Minimal sys stand-in : we only care about ``stdout``."""

    def __init__(self, buf):
        self.stdout = buf


@pytest.fixture
def captured_stdout(monkeypatch):
    """Inject a fake ``sys`` into the widget module so we capture writes
    without fighting pytest's own stdout capture.  The real ``sys``
    keeps working for pytest ; the widget sees our TTY-faking buffer.
    """
    buf = _TTYBuf()
    monkeypatch.setattr(pw, "sys", _FakeSys(buf))
    return buf


def _tty_size(rows, cols):
    """Return a monkeypatch closure for ``_detect_term_size``."""
    return lambda: (rows, cols)


class TestFallbackModes:
    """When the environment can't host a scroll region, the widget
    must degrade silently rather than emit half-broken escapes into
    a log file."""

    def test_non_tty_disables_scroll_region(self, monkeypatch):
        # sys.stdout is a real pipe here — isatty() returns False.
        cb = pw.make_progress_callback("Installing {count}", total=3)
        assert cb.state["scroll_region_ok"] is False
        cb.cleanup()

    def test_tiny_terminal_disables_scroll_region(self, monkeypatch, captured_stdout):
        # 5 rows is below the 6-row minimum for the widget.
        monkeypatch.setattr(pw, "_detect_term_size", _tty_size(5, 80))
        cb = pw.make_progress_callback("Installing {count}", total=3)
        assert cb.state["scroll_region_ok"] is False
        # And no escape codes emitted on a callback either.
        cb(_fake_progress())
        assert "\033[" not in captured_stdout.getvalue()
        cb.cleanup()

    def test_fallback_callback_is_a_noop(self, monkeypatch, captured_stdout):
        monkeypatch.setattr(pw, "_detect_term_size", lambda: None)
        cb = pw.make_progress_callback("Installing {count}", total=3)
        cb(_fake_progress())
        assert captured_stdout.getvalue() == ""
        cb.cleanup()


class TestScrollRegionSetup:
    """Happy path : real TTY, generous geometry."""

    def test_first_render_installs_region(self, monkeypatch, captured_stdout):
        monkeypatch.setattr(pw, "_detect_term_size", _tty_size(24, 80))
        cb = pw.make_progress_callback("Installing {count}", total=3)
        assert cb.state["scroll_region_ok"] is True
        assert cb.state["region_active"] is False  # deferred to 1st render
        cb(_fake_progress())
        out = captured_stdout.getvalue()
        # DECSTBM : rows 1..(24 - 3) = 1..21
        assert "\033[1;21r" in out
        assert "\033[?25l" in out  # cursor hidden
        assert cb.state["region_active"] is True
        cb.cleanup()

    def test_render_uses_absolute_positioning(self, monkeypatch, captured_stdout):
        monkeypatch.setattr(pw, "_detect_term_size", _tty_size(24, 80))
        cb = pw.make_progress_callback("Installing {count}", total=3)
        cb(_fake_progress())
        out = captured_stdout.getvalue()
        # Widget top row = 24 - 3 + 1 = 22.  Header at row 22, bar 23, sub 24.
        assert "\033[22;1H" in out
        assert "\033[23;1H" in out
        assert "\033[24;1H" in out
        # And DECSC/DECRC bracketing.
        assert "\0337" in out
        assert "\0338" in out
        cb.cleanup()

    def test_cleanup_restores_terminal(self, monkeypatch, captured_stdout):
        monkeypatch.setattr(pw, "_detect_term_size", _tty_size(24, 80))
        cb = pw.make_progress_callback("Installing {count}", total=3)
        cb(_fake_progress())
        captured_stdout.truncate(0)
        captured_stdout.seek(0)
        cb.cleanup()
        out = captured_stdout.getvalue()
        assert "\033[r" in out       # reset scroll region
        assert "\033[?25h" in out    # cursor shown


class TestTheCursorComesBackWhereTheTextIs:
    """The widget borrows the bottom rows; it must borrow nothing else.

    Each of the three escapes checked here was missing or wrong, and
    each left a visible trace on a real terminal: a band of blank rows
    for the whole transaction, a leftover widget row above the final
    summary, and output written over the widget after a resize.
    """

    @pytest.fixture
    def tty(self, monkeypatch, captured_stdout):
        monkeypatch.setattr(pw, "_detect_term_size", _tty_size(24, 80))
        return captured_stdout

    def test_the_region_does_not_park_the_cursor_at_its_bottom(self, tty):
        """``\\033[21;1H`` is what made every later line jump down."""
        cb = pw.make_progress_callback("Installing {count}", total=3)

        cb(_fake_progress())

        assert "\033[21;1H" not in tty.getvalue()
        cb.cleanup()

    def test_the_rows_it_opened_are_walked_back(self, tty):
        """Three newlines out, three rows up, so the text keeps its place.

        DECSTBM homes the cursor by itself, which is why the save and
        the restore around it are part of the contract and not decoration.
        """
        cb = pw.make_progress_callback("Installing {count}", total=3)

        cb(_fake_progress())

        out = tty.getvalue()
        setup = out[:out.index("\033[1;21r")]
        assert setup.count("\n") == pw._WIDGET_LINES
        assert f"\0337\033[1;21r\0338\033[{pw._WIDGET_LINES}A" in out
        cb.cleanup()

    def test_cleanup_erases_the_widget(self, tty):
        """Without this the topmost widget row stayed in the scrollback."""
        cb = pw.make_progress_callback("Installing {count}", total=3)
        cb(_fake_progress())
        tty.truncate(0)
        tty.seek(0)

        cb.cleanup()

        assert "\033[J" in tty.getvalue()

    def test_cleanup_erases_before_showing_the_cursor_again(self, tty):
        """Order matters: the erase must not blink a visible cursor."""
        cb = pw.make_progress_callback("Installing {count}", total=3)
        cb(_fake_progress())
        tty.truncate(0)
        tty.seek(0)

        cb.cleanup()

        out = tty.getvalue()
        assert out.index("\033[J") < out.index("\033[?25h")

    def test_cleanup_never_erases_from_the_top_left(self, tty):
        """DECSTBM homes the cursor, parameters or none.

        Erasing right after the region reset would erase from the top
        left down, which is the entire screen: the transaction summary
        the operator is about to read would go with the widget.  The
        restore has to come between the two.
        """
        cb = pw.make_progress_callback("Installing {count}", total=3)
        cb(_fake_progress())
        tty.truncate(0)
        tty.seek(0)

        cb.cleanup()

        out = tty.getvalue()
        assert "\0337\033[r\0338\033[J" in out, (
            "the region reset must be bracketed, and the erase must "
            "come after the restore")

    def test_cleanup_is_idempotent(self, tty):
        """``atexit`` holds a reference to it, so it runs twice."""
        cb = pw.make_progress_callback("Installing {count}", total=3)
        cb(_fake_progress())
        cb.cleanup()
        tty.truncate(0)
        tty.seek(0)

        cb.cleanup()

        assert tty.getvalue() == ""


class TestResize:
    """SIGWINCH plumbing : flag flip + next-render redraw."""

    def test_sigwinch_flips_pending_flag(self, monkeypatch, captured_stdout):
        monkeypatch.setattr(pw, "_detect_term_size", _tty_size(24, 80))
        cb = pw.make_progress_callback("Installing {count}", total=3)
        cb(_fake_progress())
        # Simulate SIGWINCH by directly poking the handler.  The
        # currently-installed SIGWINCH handler is the widget's own
        # chained handler.
        handler = signal.getsignal(signal.SIGWINCH)
        assert callable(handler)
        handler(signal.SIGWINCH, None)
        assert cb.state["resize_pending"] is True
        cb.cleanup()

    def test_next_render_after_resize_redefines_region(
            self, monkeypatch, captured_stdout):
        # Start at 24x80, resize to 30x100.
        size_ref = {"val": (24, 80)}
        monkeypatch.setattr(
            pw, "_detect_term_size", lambda: size_ref["val"])
        cb = pw.make_progress_callback("Installing {count}", total=3)
        cb(_fake_progress(done=1))
        # Simulate resize : geometry changes then SIGWINCH fires.
        size_ref["val"] = (30, 100)
        signal.getsignal(signal.SIGWINCH)(signal.SIGWINCH, None)
        captured_stdout.truncate(0)
        captured_stdout.seek(0)
        cb(_fake_progress(done=2))
        out = captured_stdout.getvalue()
        # Old region reset + new region installed (rows 1..27).
        assert "\033[r" in out
        assert "\033[1;27r" in out
        # New widget top = 30 - 3 + 1 = 28.
        assert "\033[28;1H" in out
        assert cb.state["rows"] == 30
        assert cb.state["cols"] == 100
        cb.cleanup()

    def test_the_resize_gives_the_cursor_back(self, monkeypatch,
                                              captured_stdout):
        """It walks to the widget top to wipe it, and must come back.

        The new region stops one row above where that walk lands, so
        leaving the cursor there put the caller's next line on the
        widget and outside the scrolling area.
        """
        size_ref = {"val": (24, 80)}
        monkeypatch.setattr(pw, "_detect_term_size", lambda: size_ref["val"])
        cb = pw.make_progress_callback("Installing {count}", total=3)
        cb(_fake_progress(done=1))
        size_ref["val"] = (30, 100)
        signal.getsignal(signal.SIGWINCH)(signal.SIGWINCH, None)
        captured_stdout.truncate(0)
        captured_stdout.seek(0)

        cb(_fake_progress(done=2))

        out = captured_stdout.getvalue()
        assert out.index("\0337") < out.index("\033[22;1H\033[J")
        assert "\033[1;27r\0338" in out
        cb.cleanup()

    def test_a_terminal_that_grows_loses_its_old_widget(
            self, monkeypatch, captured_stdout):
        """Growing moves nothing, so the old widget stays where it was.

        24 rows put it on 22 to 24; at 30 rows the new one is on 28 to
        30, and an erase starting at 28 walks straight past the three
        rows still painted higher up.
        """
        size_ref = {"val": (24, 80)}
        monkeypatch.setattr(pw, "_detect_term_size", lambda: size_ref["val"])
        cb = pw.make_progress_callback("Installing {count}", total=3)
        cb(_fake_progress(done=1))
        size_ref["val"] = (30, 100)
        signal.getsignal(signal.SIGWINCH)(signal.SIGWINCH, None)
        captured_stdout.truncate(0)
        captured_stdout.seek(0)

        cb(_fake_progress(done=2))

        out = captured_stdout.getvalue()
        assert "\033[22;1H\033[J" in out
        assert "\033[28;1H\033[J" not in out
        cb.cleanup()

    def test_a_terminal_that_shrinks_erases_from_what_is_left(
            self, monkeypatch, captured_stdout):
        """The other way round the old rows are gone or below the new.

        Starting the erase at the new top is then both correct and the
        only position still on screen.
        """
        size_ref = {"val": (30, 100)}
        monkeypatch.setattr(pw, "_detect_term_size", lambda: size_ref["val"])
        cb = pw.make_progress_callback("Installing {count}", total=3)
        cb(_fake_progress(done=1))
        size_ref["val"] = (24, 80)
        signal.getsignal(signal.SIGWINCH)(signal.SIGWINCH, None)
        captured_stdout.truncate(0)
        captured_stdout.seek(0)

        cb(_fake_progress(done=2))

        assert "\033[22;1H\033[J" in captured_stdout.getvalue()
        cb.cleanup()

    def test_resize_to_tiny_disables_widget(
            self, monkeypatch, captured_stdout):
        size_ref = {"val": (24, 80)}
        monkeypatch.setattr(
            pw, "_detect_term_size", lambda: size_ref["val"])
        cb = pw.make_progress_callback("Installing {count}", total=3)
        cb(_fake_progress(done=1))
        size_ref["val"] = (4, 80)  # below _MIN_TERM_ROWS
        signal.getsignal(signal.SIGWINCH)(signal.SIGWINCH, None)
        captured_stdout.truncate(0)
        captured_stdout.seek(0)
        cb(_fake_progress(done=2))
        # Widget is now disabled — no positioning codes emitted.
        out = captured_stdout.getvalue()
        assert "\033[28;1H" not in out
        assert cb.state["scroll_region_ok"] is False
        cb.cleanup()
