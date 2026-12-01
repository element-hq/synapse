# HTTP Replication

The term 'HTTP Replication' refers to HTTP requests made by Synapse workers and directed at other Synapse workers,
beginning with the path prefix `/_synapse/replication`.
Other systems would probably call these RPC (Remote Procedure Calls).

HTTP Replication is different (and complementary) to Redis Replication.
(HTTP Replication is for making a specific request at a specific worker, expecting a response,
whereas we use Redis Replication as a cross-worker publish/subscribe notification system,
with no concept of 'responses' and no direct targeting.)
