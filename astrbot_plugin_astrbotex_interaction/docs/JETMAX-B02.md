# JetMax B02 integration contract

The new business client uses the existing `astrbotex-zmq` v1 envelope on a separate control listener. Its seven methods and request budgets are C01 v1. No text/vision fallback is permitted. The exact DEALER peer is configured; `default_peer` and online-list guessing are never used.

Configuration fields: `jetmax_enabled=false`, `jetmax_control_port=8771`, `jetmax_peer_id`, `jetmax_robot_id`, `jetmax_route_ref`. The legacy upper enable and input receipt semantics remain separate. If both components share a listener, peer, robot and port must match exactly. Existing 8766..8770 camera/interaction ports are preserved. Live-only dual-camera changes were imported with source hashes before adding these features.

`upper.capabilities.get` remains the old protocol. Its `ex_session` is used to bind the current process generation. It does not currently contain robot/route fields. Accordingly, B08 must return the following identity in the **new** catalog result, derived from the trusted ConnectionManager context, never echoed from model fields:

```json
{
  "capability":"jetmax.control.v1", "schema_version":1,
  "binding":{"robot_id":"fixture-robot","route_ref":"fixture-route","ex_session":"fixture-session"},
  "catalog_version":"fixture-catalog", "prompt_version":"fixture-prompt", "group":"A",
  "execution_gate":false, "profile_ready":false,
  "prompt":{"version":"fixture-prompt","content":"versioned common instructions","sha256":"SHA256_OF_UTF8_CONTENT"}
}
```

This is a required B08 new-result adaptation, not a change to the old upper receipt. More than one route without trusted resolution is rejected. The new client rejects any mismatch or later EX session change and requires rebinding/reload. A five-second real request/response heartbeat renews readiness, with a fifteen-second freshness window; failed requests immediately revoke it. No local timestamp is refreshed without a validated response.

Skills return `skill_ref`, `catalog_version`, independent `version`, UTF-8 `content` and `sha256`. A normal get returns C01 fields; `observation` uses `{bundle_id,assets:[{sha256,...}]}` for fixed images. Asset chunks follow C01 exactly, up to 49152 bytes each and 128 KiB response size. This representation is the concrete B02/B04/B06/B08 handoff adapter.

The request journal is an AEB input fence, not a physical ledger. SQLite FULL durability precedes writes. Scope includes peer, robot, route and caller. Same request/content returns the stored result; changed content conflicts. A timed-out or interrupted mutation remains delivery_unknown across reload and is never resent. When the submit response was lost before receiving an opaque execution_ref, C01 has no request-id lookup method. The client exposes the original request_id and query_only status; B06/B08 must reconcile that request through their persisted administration view. It must not be solved with a fresh submission ID.

Caller identity is SHA256 of the trusted Host chat origin and sender; request identity includes Host message ID and operation. EX remains responsible for execution ownership, stale assessment and help-reply checks. A group success verdict cannot release physical resources. Cancel registration is separate from stop proof.

The imported facade protocol is newline-delimited JSON v1 on `/run/astrex-astrbot/bridge.sock`. AEB is the server; the existing facade sends `{schema_version:1,kind:hello,client:astrbot_ros2_facade}`. Status/stopping frames preserve plugin_instance_id and increasing seq, adding epoch, pid, alive and heartbeat_at. Unix lock/inode ownership prevents late old cleanup from deleting a new socket. AEB starts no ROS executor. Disabled lifecycle creates no resources; failure leaves visual caches running.

B08 still owns production handlers in ConnectionManager, EX ExecutionService composition, catalog/observation providers and deployment. This branch does not register guessed EX endpoints or modify AstrBot/EX core safety rules.
