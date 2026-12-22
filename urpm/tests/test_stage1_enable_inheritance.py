"""Target media must inherit the user's own choice.

On a tester's machine, a 9 to 10 distupgrade created sixty target
media, enabled none of them, synchronised "0/0", and blamed the
resolver:

    distupgrade solve returned ZERO actions - every candidate was held
    by libsolv.  ... this is a resolver anomaly.  Please report

The resolver had nothing to do with it, it had been handed an empty
pool.  Enable inheritance keyed on ``short_name``, which only our own
catalogue produces: those media came from urpmi's configuration and
carried something else, so nothing matched, so everything was
disabled.  And an empty match set was read as "the user had nothing
enabled".

The catalogue is served over ``file://``: no network, but the real
function, the real upsert primitive and the real database.
"""

from __future__ import annotations

import pathlib
import tempfile

import pytest

from urpm.core.database import PackageDatabase
from urpm.core.distupgrade.stage1 import (
    _collect_source_enabled_sections, _cross_arch_trees,
    _disable_source_media, _insert_target_media, _section_key,
)
from urpm.core.distupgrade.version import ReleaseIdentity

MEDIA_CFG = """[media_info]
version=10
arch=x86_64

[core/release]
name=Core Release
media_type=official:release

[nonfree/release]
name=Nonfree Release
media_type=official:release
noauto=1
"""

#: The target's 32-bit catalogue, as the mirror serves it.  It sits
#: under ``10/i586/`` and declares ``arch=i686``: that is Mageia 10's
#: real alias, measured on a mirror, and it is what the old tree name
#: must cross to find its media again.
MEDIA_CFG_32 = """[media_info]
version=10
arch=i686

[core/release]
name=Core Release
media_type=official:release
"""


@pytest.fixture
def world():
    """A fresh database and the target catalogues on disk."""
    root = pathlib.Path(tempfile.mkdtemp())
    cfg = root / "10/x86_64/media/media_info"
    cfg.mkdir(parents=True)
    (cfg / "media.cfg").write_text(MEDIA_CFG)
    for arch in ("i586", "i686"):
        cfg32 = root / f"10/{arch}/media/media_info"
        cfg32.mkdir(parents=True)
        (cfg32 / "media.cfg").write_text(MEDIA_CFG_32)

    db = PackageDatabase(str(root / "packages.db"))
    conn = db._get_connection()
    conn.execute(
        "INSERT INTO server (name, protocol, host, base_path, is_official,"
        " enabled, priority, added_timestamp)"
        " VALUES ('local','file','',?,1,1,50,0)", (str(root),))
    conn.commit()
    return db, conn


def _source_media(conn, name, short_name, section="core/release",
                  is_official=1, enabled=1, version="9", arch="x86_64"):
    conn.execute(
        "INSERT INTO media (name, short_name, is_official, mageia_version,"
        " architecture, relative_path, enabled, added_timestamp)"
        " VALUES (?,?,?,?,?,?,?,0)",
        (name, short_name, is_official, version, arch,
         f"{version}/{arch}/media/{section}", enabled))
    conn.commit()


def _stage1_with_32bit(db, sections=None):
    """The same sequence, following the foreign tree as well.

    The real function's order: both collections read ``enabled``, so
    they come before the disabling.
    """
    if sections is None:
        sections = _collect_source_enabled_sections(db, "9")
    cross = _cross_arch_trees(db, "9", "x86_64")
    _disable_source_media(db, "9")
    return _insert_target_media(
        db, ReleaseIdentity(identity="10", numeric="10"), "x86_64",
        cross_arches=tuple(cross),
        source_identity="9", source_enabled_sections=sections)


def _stage1(db, sections=None):
    """The real sequence: collect, disable, insert.

    The order matters: the collection comes before the disabling, which
    suffixes the source names with ``[dg:9]`` and so frees the
    canonical name for the target medium.  Skipping that step makes the
    insert fail on the uniqueness constraint, which is not the subject
    here.
    """
    if sections is None:
        sections = _collect_source_enabled_sections(db, "9")
    _disable_source_media(db, "9")
    return _insert_target_media(
        db, ReleaseIdentity(identity="10", numeric="10"), "x86_64",
        source_identity="9", source_enabled_sections=sections)


def _enabled(conn):
    return {r["short_name"]: r["enabled"] for r in conn.execute(
        "SELECT short_name, enabled FROM media WHERE mageia_version='10'")}


class TestTheInheritanceKey:

    def test_the_version_is_no_part_of_the_key(self):
        assert (_section_key("9/x86_64/media/core/release", "x86_64")
                == _section_key("10/x86_64/media/core/release", "x86_64"))

    def test_the_architecture_is_part_of_it(self):
        assert (_section_key("10/i686/media/core/release", "i686")
                != _section_key("10/x86_64/media/core/release", "x86_64"))

    def test_a_path_without_a_media_segment_has_no_key(self):
        # A third-party repository's shape: handled elsewhere, not by
        # inheritance.
        assert _section_key("rpms/x86_64", "x86_64") is None

    def test_both_names_of_the_32bit_tree_are_the_same_place(self):
        """The defect reported from the field, cut down to one line.

        9 publishes ``i586``, 10 publishes ``i686``: compared
        literally, the two never meet and the user's 32-bit media come
        out of the upgrade switched off.
        """
        assert (_section_key("9/i586/media/core/release", "i586")
                == _section_key("10/i686/media/core/release", "i686"))


class TestWhichForeignTreesToFollow:
    """The x86_64 catalogue mentions no 32-bit medium at all.

    Measured: sixty-one sections, none of them cross-arch.  The 32-bit
    media come from a second catalogue, which Stage 1 never went for.
    """

    def test_an_enabled_32bit_medium_gives_its_tree(self, world):
        db, conn = world
        _source_media(conn, "Core Release", "core_release")
        _source_media(conn, "Core 32bit Release", "core_release_i586",
                      arch="i586")

        assert _cross_arch_trees(db, "9", "x86_64") == ["i586"]

    def test_the_machines_own_architecture_is_not_foreign(self, world):
        db, conn = world
        _source_media(conn, "Core Release", "core_release")

        assert _cross_arch_trees(db, "9", "x86_64") == []

    def test_what_was_switched_off_is_not_followed(self, world):
        # We only go looking for what the user had enabled.
        db, conn = world
        _source_media(conn, "Core 32bit Release", "core_release_i586",
                      arch="i586", enabled=0)

        assert _cross_arch_trees(db, "9", "x86_64") == []

    def test_noarch_is_not_a_tree(self, world):
        # ``noarch`` is content, not a mirror tree.
        db, conn = world
        _source_media(conn, "Noarch", "noarch_release", arch="noarch")

        assert _cross_arch_trees(db, "9", "x86_64") == []

    def test_a_32bit_machine_does_not_follow_itself(self, world):
        # i586 and i686 are the same place: on a 32-bit machine the
        # native tree must not be asked for again as a foreign one.
        db, conn = world
        _source_media(conn, "Core Release", "core_release", arch="i586")

        assert _cross_arch_trees(db, "9", "i686") == []


class TestTheForeignTreeIsFollowed:
    """End to end, with the 32-bit tree's real renaming."""

    def test_the_target_32bit_media_are_created_and_enabled(self, world):
        db, conn = world
        _source_media(conn, "Core Release", "core_release")
        _source_media(conn, "Core 32bit Release", "core_release_i586",
                      arch="i586")

        _created, _failed, skipped, cross = _stage1_with_32bit(db)

        assert skipped == []
        assert cross == []
        # The target 32-bit medium exists, under the target's tree
        # name, and it inherits the user's choice.  The pair
        # (short_name, architecture) is what identifies a medium: one
        # short name lives on two architectures.
        rows = {(r["short_name"], r["architecture"]): r for r in conn.execute(
            "SELECT short_name, architecture, relative_path, enabled, name"
            " FROM media WHERE mageia_version='10'")}
        medium = rows[("core_release", "i686")]
        assert medium["relative_path"] == "10/i686/media/core/release"
        assert medium["enabled"] == 1
        # And its display name carries the architecture, without which
        # two "Core Release" would look identical.
        assert "i686" in medium["name"]

    def test_the_server_stays_the_native_trees_own(self, world):
        """The alias must not create a second, degenerate server.

        Entering through ``10/i586/`` while the catalogue declares
        ``i686`` would break the ``<version>/<arch>/media`` split, and
        the medium would land on a server with an empty base path.
        """
        db, conn = world
        _source_media(conn, "Core Release", "core_release")
        _source_media(conn, "Core 32bit Release", "core_release_i586",
                      arch="i586")

        _stage1_with_32bit(db)

        servers = [dict(r) for r in conn.execute(
            "SELECT id, base_path FROM server")]
        assert len(servers) == 1
        assert servers[0]["base_path"]

    def test_one_lagging_mirror_does_not_make_a_lost_tree(self, world):
        """One server carrying the tree is enough, as for the native one.

        Reporting every mirror that lacks it would print six lines
        about a tree that was found anyway, and the operator would
        learn to stop reading those lines.
        """
        db, conn = world
        _source_media(conn, "Core Release", "core_release")
        _source_media(conn, "Core 32bit Release", "core_release_i586",
                      arch="i586")
        # A second mirror that serves the native tree only.
        bare = pathlib.Path(tempfile.mkdtemp())
        cfg = bare / "10/x86_64/media/media_info"
        cfg.mkdir(parents=True)
        (cfg / "media.cfg").write_text(MEDIA_CFG)
        conn.execute(
            "INSERT INTO server (name, protocol, host, base_path,"
            " is_official, enabled, priority, added_timestamp)"
            " VALUES ('other','file','',?,1,1,50,0)", (str(bare),))
        conn.commit()

        created, failed, _skipped, cross = _stage1_with_32bit(db)

        assert len(created) == 2
        assert failed == []
        assert cross == []

    def test_a_missing_tree_is_named_and_not_fatal(self, world):
        """A mirror without the foreign tree must not stop the stage.

        Without the native catalogue there is nothing to upgrade to and
        the stage stops; without the foreign tree the user loses media,
        which is worth saying.
        """
        db, conn = world
        _source_media(conn, "Core Release", "core_release")
        _source_media(conn, "Core ARM Release", "core_release_armv7hl",
                      arch="armv7hl")

        created, failed, skipped, cross = _stage1_with_32bit(db)

        assert created  # the native tree did go through
        assert failed == []
        assert skipped == []
        assert [what for what, _reason in cross] == ["armv7hl tree"]


class TestTheInheritance:

    def test_the_users_choice_is_carried_over(self, world):
        """Control: source media produced by our own catalogue."""
        db, conn = world
        _source_media(conn, "Core Release", "core_release")
        _source_media(conn, "Nonfree Release", "nonfree_release",
                      section="nonfree/release")

        _stage1(db)

        # Nonfree is noauto in the catalogue, but the user had enabled
        # it: their choice wins.
        assert _enabled(conn) == {"core_release": 1, "nonfree_release": 1}

    def test_a_database_coming_from_urpmi_inherits_too(self, world):
        """The tester's case, the one that started all this."""
        db, conn = world
        _source_media(conn, "Core Release (HDnoire1)", "core_release_hdnoire1")

        _stage1(db)

        assert _enabled(conn)["core_release"] == 1

    def test_what_was_not_enabled_does_not_become_so(self, world):
        db, conn = world
        _source_media(conn, "Core Release", "core_release")
        _source_media(conn, "Nonfree Release", "nonfree_release",
                      section="nonfree/release", enabled=0)

        _stage1(db)

        assert _enabled(conn) == {"core_release": 1, "nonfree_release": 0}

    def test_without_a_match_we_fall_back_on_the_catalogues_rule(self, world):
        """An empty set does not mean "nothing was enabled".

        That is the other half of the defect: taken literally, it
        disabled the sixty target media without a word.
        """
        db, conn = world

        _stage1(db, set())

        # noauto honoured, and nothing else: core yes, nonfree no.
        assert _enabled(conn) == {"core_release": 1, "nonfree_release": 0}


class TestWhatCannotBeCreated:

    def test_a_skipped_medium_is_named_and_reported(self, world):
        """The primitive gives the reason, Stage 1 threw it away.

        An unofficial source medium keeps its display name, which the
        schema's uniqueness constraint then reserves at the expense of
        the target medium of the same name.
        """
        db, conn = world
        _source_media(conn, "Core Release", "core_release", is_official=0)

        _created, _failed, skipped, _cross = _stage1(db, set())

        assert [name for name, _reason in skipped] == ["core_release"]
        assert "already taken" in skipped[0][1]


class TestWeDoNotSolveOnAnEmptyPool:
    """The last link: do not blame the resolver.

    When no target medium could be synchronised, the resolution has
    nothing to resolve and returns zero actions.  The message that
    followed sent the user to report a resolver anomaly for a cause two
    steps further up.
    """

    def test_the_guard_comes_before_the_resolution(self):
        import ast

        src = (pathlib.Path(__file__).resolve().parents[2]
               / "urpm/cli/commands/distupgrade.py").read_text()
        tree = ast.parse(src)

        def line_of(fragment):
            for node in ast.walk(tree):
                if (isinstance(node, ast.Constant)
                        and isinstance(node.value, str)
                        and fragment in node.value):
                    return node.lineno
            raise AssertionError(f"{fragment!r} not found")

        synced = line_of("synced {n_ok}/{n_total} media")
        guard = line_of("No target-release medium could be synchronised")
        resolving = line_of("Resolving the target-release package plan")

        assert synced < guard < resolving, (
            "the guard must sit between the synchronisation report and "
            "the resolution")
