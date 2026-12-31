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
-- <https://www.gnu.org/licenses/agpl-3.0.html>
--

-- Rebuild the user directory search index. The localpart and domain are now
-- lowercased before indexing, like the display name already was, so that
-- users with uppercase non-ASCII characters (for example umlauts) in their
-- localpart can be found by user search. Existing index rows need to be
-- rewritten for the fix to apply to them.
INSERT INTO background_updates (ordering, update_name, progress_json, depends_on) VALUES
  -- Set up user directory staging tables.
  (9701, 'populate_user_directory_createtables', '{}', NULL),
  -- Run through each room and update the user directory according to who is in it.
  (9701, 'populate_user_directory_process_rooms', '{}', 'populate_user_directory_createtables'),
  -- Insert all users into the user directory, if search_all_users is on.
  (9701, 'populate_user_directory_process_users', '{}', 'populate_user_directory_process_rooms'),
  -- Clean up user directory staging tables.
  (9701, 'populate_user_directory_cleanup', '{}', 'populate_user_directory_process_users')
ON CONFLICT (update_name) DO NOTHING;
