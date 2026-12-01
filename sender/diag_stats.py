"""
Diagnostic stats logger (observe-only). Enable with --diag.

Every INTERVAL_S seconds, for every stream/receiver, logs one [DIAG] line with
what the RECEIVER reports back over RTCP (loss, jitter, RTT), what this sender
sent (packets, retransmits, NACK/PLI counts) and the state of the
per-receiver queue, plus one [NET] line with the host's UDP error counters.

Reading it when packets start being lost:
  lost / fraction  growing, rtt flat   -> network drops (wifi, congestion)
  rtt growing too                      -> congestion / bufferbloat on the path
  nack / rtx growing, lost flat        -> loss is being repaired
  queue_ms high, overruns growing      -> the sender is not sending fast enough
  [NET] SndbufErrors / RcvbufErrors up -> kernel socket buffers on this host
"""
import logging
import threading
import time

import gi
gi.require_version("Gst", "1.0")
from gi.repository import Gst

logger = logging.getLogger(__name__)

INTERVAL_S = 10
WANTED = {
    "outbound-rtp": ("packets-sent", "bytes-sent", "retransmitted-packets-sent",
                     "nack-count", "pli-count", "fir-count"),
    "remote-inbound-rtp": ("packets-lost", "fraction-lost", "jitter",
                           "round-trip-time"),
}


def _fields(struct):
    out = {}
    for i in range(struct.n_fields()):
        name = struct.nth_field_name(i)
        out[name] = struct.get_value(name)
    return out


def _udp_counters():
    try:
        with open("/proc/net/snmp") as f:
            rows = [l.split() for l in f if l.startswith("Udp:")]
        return dict(zip(rows[0][1:], rows[1][1:]))
    except Exception:
        return {}


class DiagStats:
    def __init__(self, builders: dict):
        self.builders = builders        # stream_id -> GstPipelineBuilder
        self._stop = threading.Event()
        self._last = {}                 # (stream, receiver) -> (time, packets-sent)

    def start(self):
        threading.Thread(target=self._run, name="diag-stats", daemon=True).start()
        logger.info(f"[DIAG] stats logging every {INTERVAL_S}s")

    def stop(self):
        self._stop.set()

    def _run(self):
        udp0 = _udp_counters()
        while not self._stop.wait(INTERVAL_S):
            for stream_id, builder in list(self.builders.items()):
                for rid, br in list(getattr(builder, "receiver_branches", {}).items()):
                    self._request(stream_id, rid, br)
            udp = _udp_counters()
            keys = ("InErrors", "RcvbufErrors", "SndbufErrors")
            logger.info("[NET] udp since start: " + " ".join(
                f"{k}={int(udp.get(k, 0)) - int(udp0.get(k, 0))}" for k in keys))

    def _request(self, stream_id, rid, br):
        wb = br["webrtcbin"]
        q = br["queue"]

        def done(promise, _data=None):
            try:
                reply = promise.get_reply()
                info = {}
                for _, val in _fields(reply).items():
                    if not isinstance(val, Gst.Structure):
                        continue
                    f = _fields(val)
                    typ = str(f.get("type", "")).rsplit("-", 0)[0]
                    for t, keys in WANTED.items():
                        if t in typ.replace("_", "-").lower():
                            for k in keys:
                                if k in f:
                                    info[f"{t.split('-')[0]}.{k}"] = f[k]
                lvl_ms = q.get_property("current-level-time") / 1e6
                lvl_buf = q.get_property("current-level-buffers")
                body = " ".join(f"{k}={round(v, 4) if isinstance(v, float) else v}"
                                for k, v in sorted(info.items()))
                logger.info(f"[DIAG] {stream_id}/{rid} queue={lvl_ms:.0f}ms/"
                            f"{lvl_buf}pkts {body or '(no stats yet)'}")
            except Exception as e:
                logger.warning(f"[DIAG] stats parse failed: {e}")

        wb.emit("get-stats", None, Gst.Promise.new_with_change_func(done, None))
