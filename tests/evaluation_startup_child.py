"""Real evaluation worker stopped at an actual SQLite startup boundary."""

import json
import os
import socket
import sqlite3
import sys
import time
import warnings
from pathlib import Path
from typing import Any, NoReturn
from unittest.mock import patch

from pytest_socket import SocketBlockedError, disable_socket

disable_socket(allow_unix_socket=True)
blocked = []
with warnings.catch_warnings(record=True):
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            socket.socket(family)
        except SocketBlockedError:
            blocked.append(family.name)
        else:
            raise AssertionError("startup child IP guard absent")
assert blocked == ["AF_INET", "AF_INET6"]

# The guard and both denial proofs precede application imports.
from collider_kvm import journal  # noqa: E402
from collider_kvm.evaluation import worker  # noqa: E402

mode, proof_arg, database_arg = sys.argv[1:]
proof = Path(proof_arg)
expected = Path(database_arg).resolve()


def halt(code: int, connection: sqlite3.Connection | None = None) -> NoReturn:
    record: dict[str, Any] = {
        "mode": mode,
        "pid": os.getpid(),
        "blocked": blocked,
        "boundary_wall": time.time(),
        "journal_exists": expected.exists(),
        "journal_bytes": expected.stat().st_size if expected.exists() else None,
        "connection_in_transaction": connection.in_transaction if connection else None,
    }
    if connection is not None:
        record["tables_visible_inside_child"] = [
            row[0]
            for row in sqlite3.Connection.execute(
                connection, "SELECT name FROM sqlite_schema WHERE type='table'"
            )
        ]
        if "runs" in record["tables_visible_inside_child"]:
            row = sqlite3.Connection.execute(
                connection, "SELECT state_json FROM runs WHERE singleton=1"
            ).fetchone()
            record["run_visible_inside_child"] = json.loads(row[0]) if row else None
    for suffix in ("", "-journal", "-wal", "-shm"):
        path = Path(str(expected) + suffix)
        if path.is_file():
            proof.with_name(
                proof.stem + ".child-before" + suffix + ".sqlite"
            ).write_bytes(path.read_bytes())
    proof.write_text(json.dumps(record, indent=2) + "\n")
    os._exit(code)


original_init = journal.Journal.__init__
original_connect = sqlite3.connect


def init(self: journal.Journal, path: Path, *args: Any, **kwargs: Any) -> None:
    if path.resolve() == expected and mode == "before-create":
        halt(71)
    original_init(self, path, *args, **kwargs)
    if path.resolve() == expected and mode == "committed-no-job":
        halt(74, self._connection)


class CutoffConnection(sqlite3.Connection):
    def execute(self, sql: str, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
        if mode == "before-first-commit" and sql.strip().upper() == "COMMIT":
            halt(73, self)
        return super().execute(sql, *args, **kwargs)


def connect(database: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
    selected = Path(database).resolve() == expected
    if selected and mode == "before-first-commit":
        kwargs["factory"] = CutoffConnection
    connection: sqlite3.Connection = original_connect(database, *args, **kwargs)
    if selected and mode == "after-connect":
        halt(72, connection)
    return connection


with patch.object(journal.Journal, "__init__", init):
    with patch.object(sqlite3, "connect", connect):
        worker.main()
