--
-- This file is licensed under the Affero General Public License (AGPL) version 3.
--
-- Copyright (C) 2026 Element Creations Ltd
--
-- This program is free software: you can redistribute it and/or modify
-- it under the terms of the GNU Affero General Public License as
-- published by the Free Software Foundation, either version 3 of the
-- License, or (at your option) any later version.
--
-- See the GNU Affero General Public License for more details:
-- <https://www.gnu.org/licenses/agpl-3.0.html>.

-- The state of the experimental fermion arbiter (`fermion_arbiter_enabled`,
-- see `synapse/handlers/fermion_arbiter.py`).

-- One row per room this server has ruled on. `state` is a JSON object:
-- `rulings`, the most recent signed rulings keyed by the commit each names,
-- oldest first; and `index`, the number of rulings issued so far. It is
-- replaced as a whole whenever a ruling is issued.
CREATE TABLE fermion_arbiter_rooms (
    room_id TEXT NOT NULL PRIMARY KEY,
    state TEXT NOT NULL
);

-- The commit log of rooms that use the arbiter as a log ("vanilla MLS"
-- rooms): one row per ruling.
CREATE TABLE fermion_arbiter_commits (
    room_id TEXT NOT NULL,
    -- The ruling's `index`.
    idx BIGINT NOT NULL,
    -- The ruling's `canonical`: the unpadded base64 SHA-256 of the commit.
    name TEXT NOT NULL,
    -- The signed ruling, as JSON.
    ruling TEXT NOT NULL,
    -- The commit as the client sent it: unpadded base64 of an MLS message
    -- that is opaque to the server.
    blob TEXT NOT NULL,
    -- When the row was written, in milliseconds. Rows are deleted once they
    -- are older than the retention period.
    ts BIGINT NOT NULL,
    PRIMARY KEY (room_id, idx)
);

-- To find whether a room's log holds the commit another is built on.
CREATE INDEX fermion_arbiter_commits_name ON fermion_arbiter_commits (room_id, name);
