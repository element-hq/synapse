#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# Copyright (C) 2026 Element Creations Ltd
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#

"""
Drop `NOT NULL` from `state_groups_state.event_id`.

A row with a NULL `event_id` is a tombstone: the key is absent from the group's
state, although a group further back in the chain has it. Readers have skipped
such rows since schema version 96.

Neither engine rewrites the table.
"""

import logging
import re

from synapse.storage.database import LoggingTransaction
from synapse.storage.engines import BaseDatabaseEngine, PostgresEngine

logger = logging.getLogger(__name__)

# The column is `TEXT` in databases created from recent full schemas, and
# `VARCHAR(n)` in some created from older ones.
_NOT_NULL_EVENT_ID = re.compile(
    r"(\bevent_id\s+(?:TEXT|VARCHAR\(\d+\)))\s+NOT\s+NULL", re.IGNORECASE
)


def run_create(cur: LoggingTransaction, database_engine: BaseDatabaseEngine) -> None:
    if isinstance(database_engine, PostgresEngine):
        # This only changes the catalogue.
        cur.execute(
            "ALTER TABLE state_groups_state ALTER COLUMN event_id DROP NOT NULL"
        )
        return

    # SQLite cannot drop a constraint. Rebuilding the table would copy every
    # row, so we edit the table's definition instead. Dropping a NOT NULL
    # constraint does not change how rows are stored, which SQLite documents
    # as safe: https://www.sqlite.org/lang_altertable.html
    # ../../../main/delta/50/make_event_content_nullable.py does the same.
    cur.execute(
        "SELECT \"notnull\" FROM pragma_table_info('state_groups_state')"
        " WHERE name = 'event_id'"
    )
    row = cur.fetchone()
    assert row is not None
    if not row[0]:
        # The column is already nullable, so there is nothing to do.
        return

    cur.execute(
        "SELECT sql FROM sqlite_master"
        " WHERE tbl_name = 'state_groups_state' AND type = 'table'"
    )
    row = cur.fetchone()
    assert row is not None
    (oldsql,) = row

    sql, count = _NOT_NULL_EVENT_ID.subn(r"\1", oldsql)
    if count != 1:
        raise Exception(f"Couldn't find the event_id NOT NULL constraint in {oldsql}")

    logger.info("Replacing definition of 'state_groups_state' with: %s", sql)

    cur.execute("PRAGMA schema_version")
    row = cur.fetchone()
    assert row is not None
    (oldver,) = row
    cur.execute("PRAGMA writable_schema=ON")
    cur.execute(
        "UPDATE sqlite_master SET sql = ?"
        " WHERE tbl_name = 'state_groups_state' AND type = 'table'",
        (sql,),
    )
    cur.execute("PRAGMA schema_version=%i" % (oldver + 1,))
    cur.execute("PRAGMA writable_schema=OFF")
