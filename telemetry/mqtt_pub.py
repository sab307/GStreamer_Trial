"""Small paho-mqtt (2.x) wrapper: TLS, auto-reconnect, QoS 1 JSON publish."""
import json
import logging
from urllib.parse import urlparse

import paho.mqtt.client as mqtt

logger = logging.getLogger(__name__)


class MqttPublisher:
    def __init__(self, broker_url, username, password, client_id, max_queued=100):
        u = urlparse(broker_url)
        self.host = u.hostname
        self.port = u.port or (8883 if u.scheme in ("tls", "ssl", "mqtts") else 1883)
        self.tls = u.scheme in ("tls", "ssl", "mqtts")

        # clean_session=True: a publisher receives nothing, so no session state needed.
        self._c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                              client_id=client_id, clean_session=True)
        if username:
            self._c.username_pw_set(username, password)
        if self.tls:
            self._c.tls_set()  # system CA bundle
        # Bound the backlog while offline so stale fixes don't pile up.
        self._c.max_queued_messages_set(max_queued)
        self._c.reconnect_delay_set(min_delay=1, max_delay=30)
        self._c.on_connect = self._on_connect
        self._c.on_disconnect = self._on_disconnect

    def _on_connect(self, client, userdata, flags, rc, props=None):
        if rc == 0:
            logger.info(f"MQTT connected to {self.host}:{self.port}")
        else:
            logger.error(f"MQTT connect failed: {rc}")

    def _on_disconnect(self, client, userdata, flags, rc, props=None):
        logger.warning(f"MQTT disconnected (rc={rc}); paho will auto-reconnect")

    def start(self):
        # connect_async + loop_start: never blocks, retries in the background
        self._c.connect_async(self.host, self.port, keepalive=30)
        self._c.loop_start()

    def stop(self):
        self._c.loop_stop()
        self._c.disconnect()

    @property
    def connected(self) -> bool:
        return self._c.is_connected()

    def publish_json(self, topic: str, payload: dict, qos: int = 1):
        info = self._c.publish(topic, json.dumps(payload), qos=qos)
        return info
