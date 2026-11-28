"""
Thread registry for CPU monitoring.

The sender learns which OS thread does which job (encode a stream, send to a
receiver) the first time a GStreamer pad probe fires on that thread. This
module keeps that mapping and exports it, once per second, as a small JSON
file that the separate `monitor.py` process reads together with /proc.

It also accumulates per-stream CPU time spent in the shared ROS2 callback
thread (all cameras share one spin thread, so /proc alone cannot split it).

The registry is passive: nothing is written until start() is called.
"""

import ctypes
import json
import logging
import os
import tempfile
import threading
import time

logger = logging.getLogger(__name__)

DEFAULT_PATH = os.environ.get(
    "GST_SENDER_REGISTRY",
    os.path.join(tempfile.gettempdir(), "gst_sender_registry.json"),
)


def set_os_thread_name(name: str):
    """Name the calling OS thread (shown in /proc and top -H, max 15 chars).

    Python threads otherwise all appear as "python3", which makes the CPU
    monitor's "other" bucket unreadable. Best-effort, Linux only.
    """
    try:
        ctypes.CDLL(None).prctl(15, name.encode()[:15], 0, 0, 0)  # PR_SET_NAME
    except Exception:
        pass


def stream_id_for_topic(topic: str) -> str:
    """Same mapping as VideoSenderApp._create_stream_id."""
    return topic.strip('/').replace('/', '_')


class ThreadRegistry:
    def __init__(self, path: str = DEFAULT_PATH):
        self.path = path
        self._lock = threading.Lock()
        self._threads = {}     # tid -> {"role", "stream", "receiver"}
        self._ros_cpu_s = {}   # stream_id -> cumulative thread CPU seconds
        self._ros_frames = {}  # stream_id -> frames received from ROS
        self._writer = None
        self._stop = threading.Event()

    # ---- registration (called from streaming threads) ----

    def register_current_thread(self, role: str, stream_id: str,
                                receiver_id: str = None):
        tid = threading.get_native_id()
        with self._lock:
            self._threads[tid] = {"role": role, "stream": stream_id,
                                  "receiver": receiver_id}

    def unregister_receiver(self, stream_id: str, receiver_id: str):
        with self._lock:
            for tid in [t for t, v in self._threads.items()
                        if v["stream"] == stream_id
                        and v["receiver"] == receiver_id]:
                del self._threads[tid]

    def add_ros_cpu(self, topic: str, seconds: float):
        sid = stream_id_for_topic(topic)
        with self._lock:
            self._ros_cpu_s[sid] = self._ros_cpu_s.get(sid, 0.0) + seconds
            self._ros_frames[sid] = self._ros_frames.get(sid, 0) + 1

    # ---- export ----

    def start(self):
        if self._writer:
            return
        self._stop.clear()
        self._writer = threading.Thread(target=self._write_loop,
                                        name="cpu-registry", daemon=True)
        self._writer.start()
        logger.info(f"CPU registry exporting to {self.path}")

    def stop(self):
        self._stop.set()
        if self._writer:
            self._writer.join(timeout=2)
            self._writer = None
        try:
            os.remove(self.path)
        except OSError:
            pass

    def _snapshot(self) -> dict:
        with self._lock:
            threads = [{"tid": t, **v} for t, v in self._threads.items()]
            ros = dict(self._ros_cpu_s)
            frames = dict(self._ros_frames)
        return {"pid": os.getpid(), "updated": time.time(),
                "clk_tck": os.sysconf("SC_CLK_TCK"),
                "threads": threads, "ros_cpu_s": ros, "ros_frames": frames}

    def _write_loop(self):
        set_os_thread_name("cpu-registry")
        while not self._stop.wait(1.0):
            try:
                tmp = self.path + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(self._snapshot(), f)
                os.replace(tmp, self.path)   # atomic: reader never sees a partial file
            except Exception as e:
                logger.warning(f"CPU registry write failed: {e}")


REGISTRY = ThreadRegistry()
