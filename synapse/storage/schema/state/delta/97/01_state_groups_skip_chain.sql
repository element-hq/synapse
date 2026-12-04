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

-- A state group's position on its room's skip chain, which decides which earlier
-- group the next group is stored against. NULL for groups written by an older
-- Synapse or by `store_state_deltas_for_batched`. Reads only follow
-- `state_group_edges`, so a missing or wrong position is never a correctness
-- problem.
ALTER TABLE state_groups ADD COLUMN chain_pos BIGINT;

-- Set for a skip group, which has no event of its own. It has the same state as
-- the group named here, stored as one delta against an earlier group on the
-- skip chain.
ALTER TABLE state_groups ADD COLUMN same_state_as BIGINT;
