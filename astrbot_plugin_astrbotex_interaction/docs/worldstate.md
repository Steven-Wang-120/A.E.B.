# Read EX perception in an AstrBot conversation

1. In the EX Dashboard, open **感知订阅**.
2. Select the desired source fields.
3. Select **上层 AstrBot** and save the view.
4. Configure the trusted EX control connection for this robot.

A.E.B. uses the active JetMax control connection or upper control connection. For an independent reader, enable `worldstate_enabled` and set `control_peer_id`, `robot_id` and `control_route_ref`. Reload the plugin. Connect EX to the configured bind host on port 8771. Use the same peer, robot and route identifiers on both ends.

The session tool is `read_astrbotex_worldstate`. Use `list` to find assigned views. Use `read` with a view ID to get the current field values. For a visual read, use `image` with the same view ID and the exact frame reference. The tool checks the route and the JPEG hash. It returns the JPEG to the same conversation.

A text-only model can read field values. A request for a JPEG returns `session_model_no_image` for that model. If a frame reference expires, read the view again.
