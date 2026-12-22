"""urpmi's own file, read and written as it is.

The format is not invented: it comes from ``urpm::sys::get_packages_list``
for the parsing, and from ``urpmi.files`` for the shape of an entry, a
name or an expression between slashes compared against the full name
``name-version-release.arch``.
"""

from __future__ import annotations

import pathlib

import pytest

from urpm.core import skip_list as sl


@pytest.fixture
def listing(tmp_path):
    return tmp_path / "skip.list"


class TestParsingFollowsUrpmi:

    @pytest.mark.parametrize("line,expected", [
        ("thunderbird", "thunderbird"),
        ("  thunderbird  ", "thunderbird"),
        ("thunderbird # we mean it", "thunderbird"),
        ("# all commented out", ""),
        ("", ""),
        ("   ", ""),
        ("/^apache/", "/^apache/"),
    ])
    def test_a_line_yields_its_entry(self, line, expected):
        assert sl.parse_line(line) == expected

    def test_mageias_default_file_carries_no_entry(self, listing):
        # The one urpmi ships: three lines, all commented.
        listing.write_text(
            "# Here you can specify the packages that won't be upgraded\n"
            "# for example, to exclude all apache packages :\n"
            "# /^apache/\n")

        assert sl.read_entries(listing) == []

    def test_a_missing_file_masks_nothing(self, tmp_path):
        assert sl.read_entries(tmp_path / "not-there") == []


class TestTheMasking:

    def test_an_exact_name(self):
        skips = sl.SkipList(["thunderbird"])

        assert skips.masks("thunderbird", "140.0-1.mga10", "x86_64")
        assert not skips.masks("thunderbird-l10n-fr", "140.0-1.mga10",
                               "x86_64")

    def test_an_expression_applies_to_the_full_name(self):
        # What urpmi says: "matched against the full name of the
        # package, which has the form name-version-release.arch".
        skips = sl.SkipList(["/^libreoffice/"])

        assert skips.masks("libreoffice-core", "26.2.4.2-1.mga10", "x86_64")
        assert not skips.masks("autocorr-fr", "26.2.4.2-1.mga10", "x86_64")

    def test_an_expression_may_target_a_version(self):
        skips = sl.SkipList([r"/^firefox-153\./"])

        assert skips.masks("firefox", "153.3.0-1.mga10", "x86_64")
        assert not skips.masks("firefox", "154.0-1.mga10", "x86_64")

    def test_the_epoch_is_no_part_of_the_full_name(self):
        # urpmi's ``fullname`` carries no epoch, so it is handed the EVR
        # without one, and an expression containing an epoch would not
        # match, just as it would not over there.
        skips = sl.SkipList(["/1:25.12/"])

        assert not skips.masks("dolphin", "25.12.1-1.1.mga10", "x86_64")

    def test_an_invalid_expression_is_reported_and_dropped(self):
        skips = sl.SkipList(["/[/", "thunderbird"])

        assert skips.invalid and skips.invalid[0][0] == "/[/"
        assert skips.masks("thunderbird")          # the rest still works

    def test_an_empty_list_masks_nothing(self):
        assert not sl.SkipList([])
        assert not sl.SkipList([]).masks("thunderbird")


class TestTheWriting:

    def test_adding_creates_the_file_with_urpmis_header(self, listing):
        assert sl.add_entry("thunderbird", path=listing)

        content = listing.read_text()
        assert content.startswith("# Here you can specify")
        assert sl.read_entries(listing) == ["thunderbird"]

    def test_adding_twice_does_not_duplicate(self, listing):
        sl.add_entry("thunderbird", path=listing)

        assert sl.add_entry("thunderbird", path=listing) is False
        assert sl.read_entries(listing) == ["thunderbird"]

    def test_comments_and_the_unknown_survive_to_the_character(self,
                                                               listing):
        listing.write_text("# my own policy\n"
                           "/^apache/\n"
                           "\n"
                           "# and a note\n"
                           "firefox\n")

        sl.add_entry("thunderbird", path=listing)
        sl.remove_entry("firefox", path=listing)

        assert listing.read_text() == ("# my own policy\n"
                                       "/^apache/\n"
                                       "\n"
                                       "# and a note\n"
                                       "thunderbird\n")

    def test_removing_what_is_not_there_says_so(self, listing):
        listing.write_text("firefox\n")

        assert sl.remove_entry("thunderbird", path=listing) is False

    def test_the_files_mode_is_kept(self, listing):
        listing.write_text("firefox\n")
        listing.chmod(0o640)

        sl.add_entry("thunderbird", path=listing)

        assert listing.stat().st_mode & 0o777 == 0o640

    def test_a_name_covered_by_an_expression_can_be_named(self, listing):
        listing.write_text("/^libre/\n")

        assert sl.covering_patterns("libreoffice-core", path=listing) == [
            "/^libre/"]
        assert sl.covering_patterns("firefox", path=listing) == []


class TestTheRoot:

    def test_the_path_follows_the_root(self, tmp_path):
        assert sl.skip_list_path(root=str(tmp_path)) == (
            tmp_path / "etc/urpmi/skip.list")

    def test_without_a_root_it_is_urpmis_own(self):
        assert sl.skip_list_path() == pathlib.Path("/etc/urpmi/skip.list")
        assert sl.skip_list_path(root="/") == pathlib.Path(
            "/etc/urpmi/skip.list")
