"""Telemetry publisher configuration, read from environment variables.

A `telemetry/.env` file (KEY=VALUE per line) is loaded first if present;
real environment variables take precedence over it.
"""
import os
from pathlib import Path


def _load_dotenv():
    path = Path(__file__).with_name(".env")
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv()


def _get(key, default=""):
    return os.environ.get(key, default)


# --- Broker (CloudAMQP RabbitMQ, MQTT over TLS) ---
MQTT_BROKER = _get("MQTT_BROKER", "tls://cow.rmq2.cloudamqp.com:8883")
MQTT_USERNAME = _get("MQTT_USERNAME")        # "<vhost>:<user>"
MQTT_PASSWORD = _get("MQTT_PASSWORD")

# --- Robot identity ---
ROBOT_ID = int(_get("ROBOT_ID", "1"))        # must match robot_id in the payload
# Must be unique on the broker and different from the server's "teleopserver"
MQTT_CLIENT_ID = _get("MQTT_CLIENT_ID", f"robot-{ROBOT_ID}-gps")

# --- GPS ---
GPS_TOPIC = _get("GPS_TOPIC", "/gps/fix")            # ROS2 topic (NavSatFix)
GPS_PUBLISH_HZ = float(_get("GPS_PUBLISH_HZ", "1"))  # MQTT publish rate cap


def gps_mqtt_topic() -> str:
    return f"teleopserver/robots/{ROBOT_ID}/gps"
