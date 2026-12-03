# telemetry — robot -> MQTT publishers for TeleOpServer

Runs as its own process so MQTT/TLS stalls can't affect video.

    ROS2 /gps/fix (NavSatFix) -> gps_publisher.py -> MQTT teleopserver/robots/<ROBOT_ID>/gps (QoS 1)
                                                      -> TeleOpServer gps consumer -> TimescaleDB

## Setup
    pip install -r requirements.txt        # or a venv with --system-site-packages
    cp .env.example .env                   # fill in broker credentials (robot-specific user)

## Run (3 terminals, each: source /opt/ros/jazzy/setup.bash)
    python3 fake_gps.py                    # moving fake GPS (100 m circle near OVGU, 5 m/s, 1 Hz)
    python3 gps_publisher.py               # bridge to MQTT
    ros2 topic echo /gps/fix               # optional: inspect

Check: `GET /api/v1/gps?robot_id=1&from=...&to=...` on TeleOpServer (JWT required).

## Notes
- Payload = TeleOpServer `CreateGPSRequest`: `{time (RFC3339 UTC), robot_id, latitude, longitude}`.
  The server reads `robot_id` from the JSON, so it must equal the one in the topic.
- MQTT client id must be unique and != `teleopserver`, or the broker kicks one of them off.
- Fixes with `NO_FIX` status are dropped. Publish rate capped by `GPS_PUBLISH_HZ`.
- A real GPS driver publishing NavSatFix replaces `fake_gps.py`; set `GPS_TOPIC` if its topic differs.
