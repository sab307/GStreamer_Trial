#!/usr/bin/env python3
"""ROS2 NavSatFix -> MQTT bridge for TeleOpServer.

Subscribes to a sensor_msgs/NavSatFix topic and publishes the latest fix as JSON
to `teleopserver/robots/<ROBOT_ID>/gps` (QoS 1) at most GPS_PUBLISH_HZ times/s.

Payload matches TeleOpServer's CreateGPSRequest:
    {"time": "<RFC3339 UTC>", "robot_id": <int>, "latitude": <f>, "longitude": <f>}
"""
import logging
import math
from datetime import datetime, timezone

import rclpy
from rclpy.node import Node
from rclpy.qos import qos_profile_sensor_data
from sensor_msgs.msg import NavSatFix, NavSatStatus

import config
from mqtt_pub import MqttPublisher

logger = logging.getLogger("gps_publisher")


def rfc3339(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class GpsPublisher(Node):
    def __init__(self):
        super().__init__("gps_mqtt_publisher")
        self.mqtt = MqttPublisher(config.MQTT_BROKER, config.MQTT_USERNAME,
                                  config.MQTT_PASSWORD, config.MQTT_CLIENT_ID)
        self.mqtt.start()
        self.mqtt_topic = config.gps_mqtt_topic()
        self._latest = None      # newest unsent fix
        self._sent = 0

        # sensor_data QoS (best-effort) also receives from reliable publishers.
        self.create_subscription(NavSatFix, config.GPS_TOPIC, self._on_fix,
                                 qos_profile_sensor_data)
        self.create_timer(1.0 / config.GPS_PUBLISH_HZ, self._tick)
        logger.info(f"ROS {config.GPS_TOPIC} -> MQTT {self.mqtt_topic} "
                    f"@ <= {config.GPS_PUBLISH_HZ} Hz (robot_id={config.ROBOT_ID})")

    def _on_fix(self, msg: NavSatFix):
        self._latest = msg

    def _tick(self):
        msg, self._latest = self._latest, None
        if msg is None:
            return
        if msg.status.status == NavSatStatus.STATUS_NO_FIX:
            return  # don't store bogus positions
        if not (math.isfinite(msg.latitude) and math.isfinite(msg.longitude)):
            return

        s = msg.header.stamp
        if s.sec == 0 and s.nanosec == 0:
            t = datetime.now(timezone.utc)
        else:
            t = datetime.fromtimestamp(s.sec + s.nanosec * 1e-9, timezone.utc)

        payload = {
            "time": rfc3339(t),
            "robot_id": config.ROBOT_ID,
            "latitude": msg.latitude,
            "longitude": msg.longitude,
        }
        self.mqtt.publish_json(self.mqtt_topic, payload, qos=1)
        self._sent += 1
        logger.info(f"#{self._sent} {payload} (mqtt connected={self.mqtt.connected})")

    def shutdown(self):
        self.mqtt.stop()


def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    rclpy.init()
    node = GpsPublisher()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.shutdown()
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == "__main__":
    main()
