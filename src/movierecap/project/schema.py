"""Migration runner. Its caller owns the transaction."""

import sqlite3
from importlib.resources import files

from . import migrations

APPLICATION_ID = 0x4D525354  # MRST


def migrate(connection: sqlite3.Connection, *, creating: bool = False) -> None:
    application_id = connection.execute("PRAGMA application_id").fetchone()[0]
    if not creating and application_id != APPLICATION_ID:
        raise ValueError("This database is not a MovieRecap project")

    version = connection.execute("PRAGMA user_version").fetchone()[0]
    resources = files(migrations)
    scripts = sorted(
        (file for file in resources.iterdir() if file.name.endswith(".sql")),
        key=lambda file: int(file.name.split("_", 1)[0]),
    )
    numbers = [int(file.name.split("_", 1)[0]) for file in scripts]
    if not numbers or numbers != list(range(1, len(numbers) + 1)):
        raise RuntimeError("MovieRecap schema migrations are missing or out of sequence")
    if not 0 <= version <= len(scripts):
        raise ValueError(f"Unsupported MovieRecap schema version: {version}")

    for number, script in enumerate(scripts[version:], start=version + 1):
        # executescript would commit the surrounding transaction before running DDL.
        statement = ""
        for line in script.read_text(encoding="utf-8").splitlines(keepends=True):
            statement += line
            if sqlite3.complete_statement(statement):
                connection.execute(statement)
                statement = ""
        if statement.strip():
            raise RuntimeError(f"Incomplete SQL statement in {script.name}")
        connection.execute(f"PRAGMA user_version = {number}")
    if creating:
        connection.execute(f"PRAGMA application_id = {APPLICATION_ID}")
