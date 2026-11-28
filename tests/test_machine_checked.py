"""The Machines tab says how fresh each status is (AC-STORE-1 `checked`, AC-UI-MACH-2)."""

import sqlite3
from datetime import datetime

from declarative_agent_sdk.agent_board.store import Store


def test_a_new_machine_was_never_checked(tmp_path):
    store = Store(str(tmp_path / "b.db"))
    machine = store.add_machine("box", "localhost", is_local=True)
    assert store.machine(machine["id"])["checked"] == ""


def test_setting_the_status_records_when(tmp_path):
    store = Store(str(tmp_path / "b.db"))
    machine = store.add_machine("box", "localhost", is_local=True)
    store.set_machine_status(machine["id"], "unreachable", "ssh: timed out")
    checked = store.machine(machine["id"])["checked"]
    assert datetime.fromisoformat(checked).year >= 2026


def test_an_old_database_gets_the_column(tmp_path):
    path = tmp_path / "old.db"
    Store(str(path)).add_machine("box", "localhost", is_local=True)
    db = sqlite3.connect(path)
    db.execute("ALTER TABLE machines DROP COLUMN checked")
    db.commit()
    db.close()
    (machine,) = Store(str(path)).machines()
    assert machine["checked"] == ""
