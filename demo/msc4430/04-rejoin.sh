#!/usr/bin/env bash
# Step 4: Alice joins the room again, from her new server, with the same key.

. "$(dirname "${BASH_SOURCE[0]}")/common.sh"
require_state

say "Step 4: join the room again from Alice's second server"
explain "This is an ordinary /join. No migration code runs: the server looks for a"
explain "member key for this user in this room, finds the one that was just"
explain "imported, and uses it. Because that key is already a joined member of the"
explain "room, the join it sends is a membership event for an existing member —"
explain "signed by the same key as before, but now carrying content.domain of the"
explain "new server, co-signed by the new server's signing key."
explain ""
explain "Alice's old server is not asked, and could not refuse."

explain ""
explain "Every room the imported keys are for is joined the same way; the demo room"
explain "is the one examined below."
for room in $(sql "$HS3_DB" "SELECT room_id FROM msc4430_member_keys WHERE user_id = '@alice:$HS3_NAME';"); do
    run "${CURL[@]}" -XPOST \
        "$HS3_CLIENT/_matrix/client/v3/join/$room?server_name=$HS2_NAME&server_name=$HS1_NAME" \
        -H "Authorization: Bearer $ALICE3_TOKEN" -d '{}' -o /dev/null
done
explain "(joined via Bob's server where he is in the room, since Alice's first"
explain "server is not the one that has to be reachable for this to work; it is"
explain "only the fallback for rooms Bob was never in.)"
sleep 3

say "The membership event the room now holds for that key"
sqlite3 -header -column "$HS2_DB" "
    SELECT json_extract(ej.json, '\$.content.localpart') AS localpart,
           json_extract(ej.json, '\$.content.domain')    AS domain,
           json_extract(ej.json, '\$.content.membership') AS membership
    FROM current_state_events c
    JOIN event_json ej ON ej.event_id = c.event_id
    WHERE c.room_id = '$ROOM_ID' AND c.type = 'm.room.member'
      AND c.state_key = '$ALICE_KEY';"
explain "Same member key, new domain. Bob's server verified that claim by fetching"
explain "the new server's current signing key and checking its signature on this"
explain "event, which is why the link below is verified rather than merely claimed."

say "Alice says something from her new server"
"${CURL[@]}" -XPUT "$HS3_CLIENT/_matrix/client/v3/rooms/$ROOM_ID/send/m.room.message/a2" \
    -H "Authorization: Bearer $ALICE3_TOKEN" \
    -d '{"msgtype":"m.text","body":"Same me, new server"}' -o /dev/null
sleep 2

say "What Bob received"
explain "If the link had not verified, this message would have been soft failed:"
explain "accepted into the room but not shown to clients, because a member whose"
explain "server has not vouched for them could be anybody."
"${CURL[@]}" "$HS2_CLIENT/_matrix/client/v3/rooms/$ROOM_ID/messages?dir=b&limit=6" \
    -H "Authorization: Bearer $BOB_TOKEN" \
  | "$PYTHON" -c '
import json, sys
for e in reversed(json.load(sys.stdin)["chunk"]):
    if e["type"] == "m.room.message":
        who = e.get("unsigned", {}).get("org.matrix.msc4428.stable_id", e["sender"])
        print("  %s: %s" % (who, e["content"]["body"]))
'

say "And Bob replies, which now has to reach a different server"
"${CURL[@]}" -XPUT "$HS2_CLIENT/_matrix/client/v3/rooms/$ROOM_ID/send/m.room.message/b2" \
    -H "Authorization: Bearer $BOB_TOKEN" \
    -d '{"msgtype":"m.text","body":"Welcome back"}' -o /dev/null
sleep 3
"${CURL[@]}" "$HS3_CLIENT/_matrix/client/v3/rooms/$ROOM_ID/messages?dir=b&limit=2" \
    -H "Authorization: Bearer $ALICE3_TOKEN" \
  | "$PYTHON" -c '
import json, sys
chunk = [e for e in json.load(sys.stdin)["chunk"] if e["type"] == "m.room.message"]
print("  Alice on her new server received:" if chunk else "  (nothing arrived)")
for e in chunk:
    print("    %s" % (e["content"]["body"],))
'
explain "Bob's server worked out where to send that from the domain Alice's key now"
explain "claims. Her first server is no longer in the room's routing at all."

say "Pulling the history across while the first server is still in the rooms"
explain "A join hands over the room's state, not its history: that arrives by"
explain "backfill, when a client scrolls back. For the demo room any server in it"
explain "can serve that, but the second room has only ever had Alice's first"
explain "server in it, and once that server deletes its keys it has left and can"
explain "serve nothing. So paginate each room now, before it lets go."
for room in $(sql "$HS3_DB" "SELECT room_id FROM msc4430_member_keys WHERE user_id = '@alice:$HS3_NAME';"); do
    "${CURL[@]}" "$HS3_CLIENT/_matrix/client/v3/rooms/$room/messages?dir=b&limit=50" \
        -H "Authorization: Bearer $ALICE3_TOKEN" \
      | "$PYTHON" -c '
import json, sys
room = sys.argv[1]
chunk = [e for e in json.load(sys.stdin)["chunk"] if e["type"] == "m.room.message"]
print("  %s: %d message(s), oldest: %r" % (room, len(chunk), chunk[-1]["content"]["body"] if chunk else None))
' "$room"
done

say "Now the first server lets go"
explain "Until this point both servers held the keys. The honest version of this"
explain "demo should show what the MSC itself says: nothing stops the old server"
explain "from keeping them and carrying on as that member. Deleting them is a"
explain "courtesy the old server extends, not a rule anyone enforces. Note what we"
explain "do NOT do: deactivating Alice there would send a leave event signed with"
explain "her key, which would forget the link and undo the move."
explain ""
explain "It also forgets she was ever in those rooms. Nothing would tell it: the"
explain "room's state now says her keys live elsewhere, so nobody routes the rooms'"
explain "traffic here any more, and left alone it would show her as joined for"
explain "ever; a client acting on that would mint fresh keys and put her back in"
explain "as a second, new member. This is a leave only this server knows about,"
explain "and her first client is not told either (there is no event to tell it"
explain "with): clear its cache and the rooms are gone."
explain ""
explain "The servers are stopped for this for the same reason as in step 3: they"
explain "cache what they know about their own keys and memberships."
run "$DEMO_DIR/stop.sh" || true
sleep 2
sqlite3 "$HS1_DB" "
    DELETE FROM local_current_membership
    WHERE user_id = '@alice:$HS1_NAME'
      AND room_id IN (SELECT room_id FROM msc4430_member_keys WHERE user_id = '@alice:$HS1_NAME');
    DELETE FROM sliding_sync_membership_snapshots
    WHERE user_id = '@alice:$HS1_NAME'
      AND room_id IN (SELECT room_id FROM msc4430_member_keys WHERE user_id = '@alice:$HS1_NAME');
    DELETE FROM msc4430_member_keys WHERE user_id = '@alice:$HS1_NAME';"
note "@alice:$HS1_NAME holds no keys and is in no member key rooms"
run "$DEMO_DIR/start.sh" --no-rate-limit
sleep 5

explain "Her old client is not told: there is no event to tell it with (the only"
explain "thing her old server could still sign is a leave, which would undo the"
explain "move), so it shows the rooms until it next does a full sync. Clear its"
explain "cache and they are gone."

say "Done. Run demo/msc4430/inspect.sh to compare with before."
