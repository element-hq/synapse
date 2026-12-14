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

-- When each user last changed secret storage while it held their master signing key.
-- Some clients wipe secret storage just before resetting their cross-signing keys, so
-- a recent change means the user had recovery.
CREATE TABLE e2e_secret_storage_changes (
    user_id TEXT NOT NULL PRIMARY KEY,
    changed_ts BIGINT NOT NULL
);
