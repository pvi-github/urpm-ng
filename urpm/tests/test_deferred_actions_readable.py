"""The actions a rule owed after the process was gone must be readable.

``after-exit`` rules are carried out once urpm has left, so the
operator never sees them happen.  The line is written before leaving
and completed by whoever acts, which is the whole point of
``history_actions``.  That table had no reader: an action that failed
after everybody stopped looking was recorded and shown nowhere, and
``urpm history --detail`` printed scriptlet output only.

These tests pin the reader on the command itself rather than on the
table, since the table was never the part that was missing.
"""

from __future__ import annotations

import argparse

import pytest

from urpm.cli.commands.history import cmd_history
from urpm.core.database import PackageDatabase


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "urpm.core.config.get_system_version", lambda root=None: "10")
    instance = PackageDatabase(db_path=tmp_path / "packages.db")
    yield instance
    instance.close()


def _detail(transaction_id):
    return argparse.Namespace(detail=transaction_id, delete=None,
                              install=False, remove=False, upgrade=False,
                              limit=None, json=False, flat=False,
                              show_all=False)


class TestTheDetailViewShowsWhatWasDeferred:

    def test_a_deferred_action_is_named_with_its_rule(self, db, capsys):
        tx = db.begin_transaction("upgrade", command="urpm upgrade")
        db.record_deferred_action(tx, rule="70-db-schema",
                                  action="migrate-db", subject="urpm-ng")
        db.complete_transaction(tx, return_code=0)

        assert cmd_history(_detail(tx), db) == 0

        out = capsys.readouterr().out
        assert "migrate-db" in out
        assert "70-db-schema" in out
        assert "urpm-ng" in out

    def test_one_that_failed_carries_its_detail(self, db, capsys):
        tx = db.begin_transaction("install", command="urpm install foo")
        action = db.record_deferred_action(tx, rule="50-declared-restarts",
                                           action="restart-service",
                                           subject="urpm-dbus")
        db.complete_deferred_action(action, "failed",
                                    detail="unit refused to start")
        db.complete_transaction(tx, return_code=0)

        assert cmd_history(_detail(tx), db) == 0

        out = capsys.readouterr().out
        assert "restart-service" in out
        assert "failed" in out
        assert "unit refused to start" in out

    def test_one_still_owed_is_not_reported_as_done(self, db, capsys):
        """Nobody came back for it, which is neither success nor failure."""
        tx = db.begin_transaction("upgrade")
        db.record_deferred_action(tx, rule="70-db-schema",
                                  action="migrate-db")
        db.complete_transaction(tx, return_code=0)

        cmd_history(_detail(tx), db)

        out = capsys.readouterr().out
        assert "deferred" in out
        assert "done" not in out

    def test_a_transaction_without_any_says_nothing(self, db, capsys):
        """The block must not appear for the overwhelming majority."""
        tx = db.begin_transaction("install", command="urpm install foo")
        db.complete_transaction(tx, return_code=0)

        assert cmd_history(_detail(tx), db) == 0

        assert "Deferred actions" not in capsys.readouterr().out
