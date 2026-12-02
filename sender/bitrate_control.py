"""Adaptive encoder bitrate (enable with --bitrate adaptive).

Every INTERVAL_S seconds, per stream, the loss and RTT that the receiver (or
the SFU) reports back over RTCP are read from webrtcbin. If the link looks
congested the encoder bitrate is cut quickly; after a stretch of clean
intervals it is raised slowly (AIMD: fast down, slow up, which avoids the
bitrate swinging up and down).

  congested  = packet loss over the interval >= LOSS_HIGH, or RTT >= RTT_HIGH_S,
               or the send queue holds >= QUEUE_HIGH_MS of data
  decrease   = bitrate * DECREASE_FACTOR (not below min), then wait HOLD_S
  increase   = + INCREASE_STEP of max, after CLEAN_NEEDED clean intervals in a row

With several receivers on one encoder (peer-to-peer mode) the worst receiver
decides, because one encoder serves them all. With --sfu there is one receiver
(the SFU), so this follows the robot-to-server link.

Not applicable to IP-camera passthrough (no encoder in the sender).
"""
import logging
import threading
import time

import gi
gi.require_version("Gst", "1.0")
from gi.repository import Gst

logger = logging.getLogger(__name__)

INTERVAL_S = 2.0
LOSS_HIGH = 0.03          # 3 % of packets lost in one interval
RTT_HIGH_S = 0.35         # 350 ms
QUEUE_HIGH_MS = 120       # send queue (limit is 200 ms)
DECREASE_FACTOR = 0.7
HOLD_S = 4.0              # no increase for this long after a decrease
CLEAN_NEEDED = 5          # clean intervals (x INTERVAL_S) before one increase step
INCREASE_STEP = 0.08      # fraction of max per step
MIN_PACKETS = 20          # fewer packets than this in an interval: not enough data
STATUS_EVERY = 5          # log a [BITRATE] status line every N intervals (10 s)


def _fields(struct):
    out = {}
    for i in range(struct.n_fields()):
        name = struct.nth_field_name(i)
        out[name] = struct.get_value(name)
    return out


class AdaptiveBitrate:
    def __init__(self, builders: dict, max_kbps: int, min_kbps: int, adapt: bool = True):
        self.builders = builders              # stream_id -> GstPipelineBuilder
        self.adapt = adapt                    # False: only log the (fixed) bitrate, never change it
        self.max_kbps = max_kbps
        self.min_kbps = min(min_kbps, max_kbps)
        self._stop = threading.Event()
        self._state = {}                      # stream_id -> dict

    def start(self):
        for sid, b in self.builders.items():
            if getattr(b, "encoder", None) is None:
                continue
            self._state[sid] = {"kbps": self.max_kbps, "clean": 0, "ticks": 0,
                                "hold_until": 0.0, "prev": {},
                                "loss": None, "rtt": None, "q": None}
            b.set_bitrate_kbps(self.max_kbps)
        if not self._state:
            logger.warning("[BITRATE] no encoder streams, nothing to control")
            return
        threading.Thread(target=self._run, name="abr", daemon=True).start()
        mode = (f"adaptive {self.min_kbps}-{self.max_kbps} kbps" if self.adapt
                else f"fixed {self.max_kbps} kbps")
        logger.info(f"[BITRATE] {mode} per stream, status every {STATUS_EVERY * INTERVAL_S:g}s "
                    f"({', '.join(self._state)})")

    def stop(self):
        self._stop.set()

    # ------------------------------------------------------------------
    def _run(self):
        while not self._stop.wait(INTERVAL_S):
            for sid in list(self._state):
                try:
                    self._step(sid)
                except Exception as e:
                    logger.warning(f"[BITRATE] {sid}: {e}")

    def _read(self, wb, timeout=1.0):
        """Fetch RTCP-derived stats from one webrtcbin; None if not available."""
        box, done = {}, threading.Event()

        def cb(promise, _d=None):
            try:
                reply = promise.get_reply()
                for _, val in _fields(reply).items():
                    if not isinstance(val, Gst.Structure):
                        continue
                    f = _fields(val)
                    typ = str(f.get("type", "")).replace("_", "-").lower()
                    if "remote-inbound" in typ:
                        box["lost"] = f.get("packets-lost")
                        box["rtt"] = f.get("round-trip-time")
                    elif "outbound-rtp" in typ and "remote" not in typ:
                        box["sent"] = f.get("packets-sent")
            finally:
                done.set()

        wb.emit("get-stats", None, Gst.Promise.new_with_change_func(cb, None))
        done.wait(timeout)
        return box if "sent" in box else None

    def _step(self, sid):
        st, builder = self._state[sid], self.builders[sid]
        worst_loss, worst_rtt, worst_q = 0.0, 0.0, 0.0
        have_data = False
        for rid, br in list(builder.receiver_branches.items()):
            s = self._read(br["webrtcbin"])
            if not s:
                continue
            try:
                q_ms = br["queue"].get_property("current-level-time") / 1e6
            except Exception:
                q_ms = 0.0
            worst_q = max(worst_q, q_ms)
            sent, lost = int(s.get("sent") or 0), int(s.get("lost") or 0)
            prev = st["prev"].get(rid)
            st["prev"][rid] = (sent, lost)
            if prev is None:
                continue
            d_sent, d_lost = sent - prev[0], max(0, lost - prev[1])
            if d_sent >= MIN_PACKETS:
                have_data = True
                worst_loss = max(worst_loss, d_lost / (d_sent + d_lost))
            worst_rtt = max(worst_rtt, float(s.get("rtt") or 0.0))
        for rid in list(st["prev"]):                 # branch gone (e.g. republished)
            if rid not in builder.receiver_branches:
                del st["prev"][rid]
        if have_data:
            st["loss"], st["rtt"], st["q"] = worst_loss, worst_rtt, worst_q
        else:
            st["loss"] = st["rtt"] = st["q"] = None
        st["ticks"] += 1
        if st["ticks"] % STATUS_EVERY == 0:
            m = ("no data yet" if st["loss"] is None else
                 f"loss {st['loss'] * 100:.1f}%, rtt {st['rtt'] * 1000:.0f} ms, queue {st['q']:.0f} ms")
            logger.info(f"[BITRATE] {sid}: {st['kbps']} kbps ({m})")
        if not have_data or not self.adapt:
            return

        now = time.monotonic()
        congested = (worst_loss >= LOSS_HIGH or worst_rtt >= RTT_HIGH_S
                     or worst_q >= QUEUE_HIGH_MS)
        cur = st["kbps"]
        if congested:
            st["clean"] = 0
            st["hold_until"] = now + HOLD_S
            new = max(self.min_kbps, int(cur * DECREASE_FACTOR))
        else:
            st["clean"] += 1
            new = cur
            if st["clean"] >= CLEAN_NEEDED and now >= st["hold_until"] and cur < self.max_kbps:
                new = min(self.max_kbps, cur + max(50, int(self.max_kbps * INCREASE_STEP)))
                st["clean"] = 0
        if new != cur:
            builder.set_bitrate_kbps(new)
            st["kbps"] = new
            logger.info(f"[BITRATE] {sid}: {cur} -> {new} kbps "
                        f"(loss {worst_loss * 100:.1f}%, rtt {worst_rtt * 1000:.0f} ms, "
                        f"queue {worst_q:.0f} ms)")
