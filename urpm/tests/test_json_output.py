"""``--json`` rend du JSON, et rien d'autre.

Le drapeau existe depuis longtemps sur trente-trois commandes et
n'était honoré par aucune : ``urpm show urpm-ng-core --json``
imprimait le bloc humain, codes ANSI compris, même dans un tube.  Un
drapeau qui ment est pire que pas de drapeau, parce qu'on écrit du code
par-dessus.

Deux commandes le tiennent maintenant, ``search`` et ``show``, et ce
fichier épingle ce qu'elles promettent : un seul document sur la sortie
standard, les clés publiées et elles seules, et le code de retour qui
distingue « rien trouvé » de « ça s'est mal passé ».
"""

from __future__ import annotations

import json

import pytest

from urpm.cli import display
from urpm.cli.commands import query as query_mod
from urpm.cli.commands.query import (
    JSON_PACKAGE_DEPS, JSON_PACKAGE_FIELDS, _json_package,
)

#: Une ligne de recherche, telle que la base la rend.
ROW = {
    "id": 971614,
    "name": "urpm-ng-core",
    "version": "0.9.14",
    "release": "40.mga10",
    "arch": "noarch",
    "nevra": "urpm-ng-core-0.9.14-40.mga10.noarch",
    "summary": "Core CLI and resolver for urpm-ng",
    "size": 8600000,
    "installed": True,
    "media_name": "URPM Testing",
}

#: Une fiche complète, telle que ``get_package_info`` la rend : les
#: champs publiables et, mêlés dedans, les nôtres.
INFO = dict(ROW, **{
    "epoch": 0,
    "description": "The resolver, the CLI and the database.",
    "license": "GPLv3+",
    "url": "https://www.mageia.org/",
    "group_name": "System/Packaging",
    "media_id": 49,
    "name_lower": "urpm-ng-core",
    "pkg_hash": "deadbeef",
    "added_timestamp": 1764000000,
    "server_last_modified": "Sun, 29 Nov 2026 02:19:46 GMT",
    "source": "synthesis",
    "filesize": 1234,
    "requires": ["/bin/sh", "python(abi)[== 3.13]"],
    "provides": ["urpm-ng-core[== 0.9.14-40.mga10]"],
    "conflicts": [],
})

#: Ce que la base porte pour elle-même et qui ne doit jamais sortir :
#: une clé publiée est un contrat, et celles-ci sont des détails
#: d'implémentation.
OURS = ("id", "media_id", "name_lower", "pkg_hash", "added_timestamp",
        "server_last_modified", "source", "filesize")


class _Ops:
    """``PackageOperations`` réduit à ce que les deux commandes lisent."""

    def __init__(self, _db=None):
        self.rows = [dict(ROW)]
        self.info = dict(INFO)

    def search_packages(self, pattern, search_provides=False):
        return list(self.rows)

    def get_package_info(self, name):
        return dict(self.info) if self.info else None


class _DB:
    def resolve_spelling(self, pattern):
        return None

    def get_media_by_id(self, media_id):
        return {"id": media_id, "name": "URPM Testing"}


@pytest.fixture
def as_json(monkeypatch):
    """Put the CLI in JSON mode and stub the operations layer."""
    monkeypatch.setattr("urpm.core.operations.PackageOperations", _Ops)
    display.init(mode="json", show_all=True)
    yield
    display.init(mode="columns", show_all=False)


@pytest.fixture
def args():
    class _Args:
        pattern = "urpm-ng-core"
        package = "urpm-ng-core"
        unavailable = False
        installed = False
    return _Args()


def _document(capsys):
    """The whole of standard output, read as one JSON document."""
    out = capsys.readouterr().out
    assert "\x1b[" not in out, "ANSI attributes in a JSON document"
    return json.loads(out)


class TestShow:

    def test_it_prints_one_document_and_nothing_else(self, as_json, args,
                                                     capsys):
        assert query_mod.cmd_show(args, _DB()) == 0

        assert _document(capsys)["nevra"] == ROW["nevra"]

    def test_the_published_names_are_the_readable_ones(self, as_json, args,
                                                       capsys):
        query_mod.cmd_show(args, _DB())
        document = _document(capsys)

        assert document["media"] == "URPM Testing"
        assert document["group"] == "System/Packaging"
        assert "media_name" not in document
        assert "group_name" not in document

    def test_what_is_ours_stays_ours(self, as_json, args, capsys):
        query_mod.cmd_show(args, _DB())
        document = _document(capsys)

        assert [key for key in OURS if key in document] == []

    def test_the_dependencies_travel_whole(self, as_json, args, capsys):
        """Constraint included, as every other interface spells them."""
        query_mod.cmd_show(args, _DB())
        document = _document(capsys)

        assert document["requires"] == INFO["requires"]
        assert document["provides"] == INFO["provides"]
        # An empty array says « none », and is left out rather than
        # published as a fact.
        assert "conflicts" not in document

    def test_a_package_that_is_not_there(self, as_json, args, capsys,
                                         monkeypatch):
        class _Nothing(_Ops):
            def get_package_info(self, name):
                return None

        monkeypatch.setattr("urpm.core.operations.PackageOperations",
                            _Nothing)

        assert query_mod.cmd_show(args, _DB()) == 1
        assert _document(capsys) is None


class TestSearch:

    def test_it_prints_a_list(self, as_json, args, capsys):
        assert query_mod.cmd_search(args, _DB()) == 0

        document = _document(capsys)
        assert isinstance(document, list)
        assert document[0]["name"] == "urpm-ng-core"

    def test_a_search_row_carries_no_description(self, as_json, args,
                                                 capsys):
        """Absent is absent: the row has none, so the key is not there.

        Publishing an empty string would state that the package has no
        description, which is a different thing and not true.
        """
        query_mod.cmd_search(args, _DB())

        assert "description" not in _document(capsys)[0]

    def test_nothing_found_is_an_empty_list_and_a_failure(
            self, as_json, args, capsys, monkeypatch):
        class _Empty(_Ops):
            def search_packages(self, pattern, search_provides=False):
                return []

        monkeypatch.setattr("urpm.core.operations.PackageOperations", _Empty)

        assert query_mod.cmd_search(args, _DB()) == 1
        assert _document(capsys) == []


class TestTheContractItself:

    def test_the_published_list_holds_nothing_of_ours(self):
        """Guard the guard: the table is what the tests above read."""
        published = {field if isinstance(field, str) else field[0]
                     for field in JSON_PACKAGE_FIELDS}

        assert published.isdisjoint(OURS)
        assert published.isdisjoint(JSON_PACKAGE_DEPS)

    def test_a_row_without_a_field_simply_omits_it(self):
        assert "summary" not in _json_package({"name": "x"})
        assert _json_package({"name": "x"}) == {"name": "x"}
