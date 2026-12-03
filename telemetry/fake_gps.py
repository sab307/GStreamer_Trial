#!/usr/bin/env python3
"""Fake GPS source: moves a point around a circle and publishes NavSatFix.

Stands in for a real GPS driver until one exists.
    python3 fake_gps.py [--lat 52.1402 --lon 11.6446 --radius 100 --speed 5 --hz 1 --topic /gps/fix]
Defaults: 100 m radius circle near OVGU Magdeburg, 5 m/s, 1 Hz.
"""
import argparse
import math

import rclpy
from rclpy.node import Node
from sensor_msgs.msg import NavSatFix, NavSatStatus

EARTH_R = 6378137.0  # WGS84 equatorial radius, metres


class FakeGps(Node):
    def __init__(self, a):
        super().__init__("fake_gps")
        self.a = a
        self.pub = self.create_publisher(NavSatFix, a.topic, 10)
        self.angle = 0.0
        self.create_timer(1.0 / a.hz, self._tick)
        self.get_logger().info(f"Publishing fake fixes on {a.topic}")

    def _tick(self):
        a = self.a
        # Local tangent plane offsets (metres) -> degrees
        dn = a.radius * math.cos(self.angle)
        de = a.radius * math.sin(self.angle)
        lat = a.lat + math.degrees(dn / EARTH_R)
        lon = a.lon + math.degrees(de / (EARTH_R * math.cos(math.radians(a.lat))))
        # advance along the arc: angular rate = speed / radius
        self.angle = (self.angle + (a.speed / a.radius) / a.hz) % (2 * math.pi)

        m = NavSatFix()
        m.header.stamp = self.get_clock().now().to_msg()
        m.header.frame_id = "gps"
        m.status.status = NavSatStatus.STATUS_FIX
        m.status.service = NavSatStatus.SERVICE_GPS
        m.latitude, m.longitude, m.altitude = lat, lon, 50.0
        m.position_covariance_type = NavSatFix.COVARIANCE_TYPE_UNKNOWN
        self.pub.publish(m)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--lat", type=float, default=52.1402)
    p.add_argument("--lon", type=float, default=11.6446)
    p.add_argument("--radius", type=float, default=100.0, help="metres")
    p.add_argument("--speed", type=float, default=5.0, help="m/s")
    p.add_argument("--hz", type=float, default=1.0)
    p.add_argument("--topic", default="/gps/fix")
    a = p.parse_args()
    rclpy.init()
    node = FakeGps(a)
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == "__main__":
    main()
