#!/usr/bin/env bash
# Step 3: copy Alice's member keys from her first server to her second.
#
# This is the whole of "poor man's account portability": there is no migration
# protocol, no handshake and no consent. A member key is a private key in a
# table; whoever holds it is that member. Copying the row copies the member.

. "$(dirname "${BASH_SOURCE[0]}")/common.sh"
require_synapse_python
require_state

[ "${1:-}" = "--yes" ] && ASSUME_YES=1

say "Step 3: hand Alice's member keys to her second server"
explain "What is about to be copied is her rows of msc4430_member_keys, one per room:"
explain ""
explain "    room_id      the room the key is for (keys are per user, per room)"
explain "    user_id      which local account holds it — remapped on the way across"
explain "    member_key   the public half: what the room sees as sender and state_key"
explain "    signing_key  the PRIVATE half, which signs this member's events"
explain ""
explain "Nothing else moves. The room's state, its history and what Alice's server"
explain "knows about everybody else are all re-derived from the room's events when"
explain "the destination joins, so they are not worth carrying."

say "The rows, as they stand on Alice's first server"
explain "One per room she is in. All of them move: an account is just the set of"
explain "its member keys, and there is nothing else about Alice worth taking."
sqlite3 -header -column "$HS1_DB" "
    SELECT room_id, user_id, member_key, substr(signing_key, 1, 6) || '...' AS signing_key_prefix
    FROM msc4430_member_keys
    WHERE user_id = '@alice:$HS1_NAME';"
explain "(only the first characters of the private key are shown: it is a secret,"
explain "and unlike an access token MSC4430 gives no way to revoke one.)"

if [ -z "$(sql "$HS1_DB" "SELECT 1 FROM msc4430_member_keys WHERE user_id = '@alice:$HS1_NAME' LIMIT 1;")" ]; then
    warn "No keys for @alice:$HS1_NAME — has the move already been done?"
    exit 1
fi

EXISTING=$(sqlite3 "$HS3_DB" "
    ATTACH '$HS1_DB' AS src;
    SELECT dst.room_id FROM msc4430_member_keys dst
    JOIN src.msc4430_member_keys s ON s.room_id = dst.room_id
    WHERE dst.user_id = '@alice:$HS3_NAME' AND s.user_id = '@alice:$HS1_NAME';")
if [ -n "$EXISTING" ]; then
    warn "The destination already holds a key for: $EXISTING"
    warn "Keys must be imported BEFORE that server ever tries to join a room, or it"
    warn "will have minted one of its own and you would be moving a different member."
    exit 1
fi

say "Why the servers have to be stopped first"
explain "Both of them cache what they know about their own member keys, so editing"
explain "the database underneath a running server would leave it answering from a"
explain "cache that no longer matches. stop.sh stops all three; start.sh brings"
explain "them back with their databases intact."
confirm "Stop all three demo servers, move the key, and start them again?"

run "$DEMO_DIR/stop.sh" || true
sleep 2

say "Writing the key into Alice's second server"
explain "The user_id changes and nothing else does: the key is the same key, so to"
explain "the room this is the same member. That is the entire trick — the room"
explain "identifies members by key, and the key did not change."
sqlite3 "$HS3_DB" "
    ATTACH '$HS1_DB' AS src;
    INSERT INTO msc4430_member_keys (room_id, user_id, member_key, signing_key, created_ts)
    SELECT room_id, '@alice:$HS3_NAME', member_key, signing_key, created_ts
    FROM src.msc4430_member_keys WHERE user_id = '@alice:$HS1_NAME';"
note "@alice:$HS3_NAME now holds $(sql "$HS3_DB" "SELECT count(*) FROM msc4430_member_keys WHERE user_id = '@alice:$HS3_NAME';") key(s), including $ALICE_KEY"

say "Leaving the first server's copy in place, for now"
explain "For the moment both servers hold the keys, and MSC4430 is not bothered by"
explain "that: whoever holds a key is that member, and now two servers do. The"
explain "first server has to keep its copies until the second has joined, because"
explain "a server is in a member key room exactly when it holds a key there: the"
explain "moment it deletes them it has left every one of these rooms, and a room"
explain "nobody else is in would have no server left to serve the join."
explain "04-rejoin.sh deletes them once the joins are through."

run "$DEMO_DIR/start.sh" --no-rate-limit
sleep 5

say "Nothing has changed in the room yet"
explain "No event has been sent, so Bob's server still believes Alice is at"
explain "$HS1_NAME and still routes the room's traffic there. The keys have been"
explain "copied; the room has not been told. Run inspect.sh to see that, then"
explain "04-rejoin.sh to tell it."
