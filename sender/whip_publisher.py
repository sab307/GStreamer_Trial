"""WHIP publisher: sends one camera stream to an SFU (mediamtx) over WebRTC.

Replaces the per-browser webrtcbin branches. Per stream there is ONE branch on
the RTP tee whose webrtcbin negotiates with the SFU via WHIP (HTTP POST of the
SDP offer, SDP answer in the response). A supervisor thread re-publishes with
backoff if the connection fails or the SFU restarts.

Signalling is non-trickle: the offer is sent after ICE gathering completes.
"""
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import gi
gi.require_version('Gst', '1.0')
gi.require_version('GstWebRTC', '1.0')
gi.require_version('GstSdp', '1.0')
from gi.repository import Gst, GstWebRTC, GstSdp

logger = logging.getLogger(__name__)

STUN_SERVER = "stun://stun.l.google.com:19302"
GATHER_TIMEOUT_S = 5.0
HTTP_TIMEOUT_S = 10.0
BAD_STATE_GRACE_S = 5.0          # 'disconnected' this long => republish
BACKOFF_START_S, BACKOFF_MAX_S = 1.0, 10.0


class WhipPublisher:
    def __init__(self, base_url: str, stream_id: str, builder):
        self.url = f"{base_url.rstrip('/')}/{stream_id}/whip"
        self.stream_id = stream_id
        self.builder = builder
        self._stop = threading.Event()
        self._thread = None
        self._attempt = 0
        self.state = "idle"           # idle | connecting | publishing | retrying

    def start(self):
        self._thread = threading.Thread(target=self._supervise, daemon=True,
                                        name=f"whip-{self.stream_id}"[:15])
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    # ------------------------------------------------------------------
    def _supervise(self):
        backoff = BACKOFF_START_S
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                self._publish_until_failure()
            except Exception as e:
                logger.error(f"[WHIP] {self.stream_id}: {e}")
            if time.monotonic() - started > 30:
                backoff = BACKOFF_START_S      # it ran for a while: not a crash loop
            self.state = "retrying"
            logger.info(f"[WHIP] {self.stream_id}: retrying in {backoff:.0f}s")
            self._stop.wait(backoff)
            backoff = min(backoff * 2, BACKOFF_MAX_S)

    def _publish_until_failure(self):
        self._attempt += 1
        rid = f"whip{self._attempt}"
        self.state = "connecting"
        offer_set = threading.Event()
        gathered = threading.Event()
        bad_since = [None]
        resource = None

        webrtcbin = self.builder.add_receiver_branch(rid)
        try:
            webrtcbin.set_property("stun-server", STUN_SERVER)
            # WHIP publishers are send-only.
            branch = self.builder.receiver_branches[rid]
            tr = branch["sink_pad"].get_property("transceiver")
            if tr is not None:
                tr.set_property(
                    "direction", GstWebRTC.WebRTCRTPTransceiverDirection.SENDONLY)

            def on_gather(wb, _p):
                if wb.get_property("ice-gathering-state") == \
                        GstWebRTC.WebRTCICEGatheringState.COMPLETE:
                    gathered.set()

            def on_ice(wb, _p):
                st = wb.get_property("ice-connection-state")
                logger.info(f"[WHIP] {self.stream_id}: ICE {st.value_nick}")
                bad = st in (GstWebRTC.WebRTCICEConnectionState.FAILED,
                             GstWebRTC.WebRTCICEConnectionState.DISCONNECTED,
                             GstWebRTC.WebRTCICEConnectionState.CLOSED)
                if not bad:
                    bad_since[0] = None
                elif bad_since[0] is None:
                    bad_since[0] = time.monotonic()
                if st == GstWebRTC.WebRTCICEConnectionState.FAILED:
                    bad_since[0] = time.monotonic() - BAD_STATE_GRACE_S

            webrtcbin.connect("notify::ice-gathering-state", on_gather)
            webrtcbin.connect("notify::ice-connection-state", on_ice)

            # 1. wait until media actually flows into the branch (caps on the
            #    webrtcbin sink pad); an offer made earlier has no media section
            #    and set-local-description rejects it.
            sink_pad = branch["sink_pad"]
            deadline = time.monotonic() + HTTP_TIMEOUT_S
            while sink_pad.get_current_caps() is None:
                if self._stop.is_set() or time.monotonic() > deadline:
                    raise RuntimeError("no media reached webrtcbin (no caps)")
                time.sleep(0.05)

            # 2. create + set local offer. Everything touching the offer happens
            #    inside the callback: it is owned by the promise and must not be
            #    kept after the callback returns (doing so segfaults).
            offer_box = []

            def on_offer(promise, wb):
                promise.wait()
                reply = promise.get_reply()
                offer = reply.get_value("offer") if reply else None
                if offer is not None and offer.sdp is not None \
                        and offer.sdp.medias_len() > 0:
                    wb.emit("set-local-description", offer, None)
                    offer_box.append(offer.sdp.as_text())
                offer_set.set()

            webrtcbin.emit("create-offer", None,
                           Gst.Promise.new_with_change_func(on_offer, webrtcbin))
            if not offer_set.wait(HTTP_TIMEOUT_S) or not offer_box:
                raise RuntimeError("create-offer failed (no valid offer)")

            # 3. wait for candidates so the offer is complete (non-trickle)
            if not gathered.wait(GATHER_TIMEOUT_S):
                logger.warning(f"[WHIP] {self.stream_id}: ICE gathering not complete "
                               f"after {GATHER_TIMEOUT_S:.0f}s, sending anyway")
            local = webrtcbin.get_property("local-description")
            offer_sdp = local.sdp.as_text() if local is not None else offer_box[0]

            # 4. WHIP exchange
            answer_sdp, resource = self._post_offer(offer_sdp)
            res, sdpmsg = GstSdp.SDPMessage.new()
            GstSdp.sdp_message_parse_buffer(answer_sdp.encode(), sdpmsg)
            answer = GstWebRTC.WebRTCSessionDescription.new(
                GstWebRTC.WebRTCSDPType.ANSWER, sdpmsg)
            webrtcbin.emit("set-remote-description", answer, None)
            self.state = "publishing"
            logger.info(f"[WHIP] {self.stream_id}: published to {self.url}")

            # 5. hold until failure
            while not self._stop.is_set():
                if bad_since[0] is not None and \
                        time.monotonic() - bad_since[0] >= BAD_STATE_GRACE_S:
                    raise RuntimeError("ICE connection lost")
                self._stop.wait(1.0)
        finally:
            if resource:
                self._delete_resource(resource)
            try:
                self.builder.remove_receiver_branch(rid)
            except Exception as e:
                logger.warning(f"[WHIP] {self.stream_id}: branch cleanup: {e}")

    # ------------------------------------------------------------------
    def _post_offer(self, offer_sdp: str):
        req = urllib.request.Request(
            self.url, data=offer_sdp.encode(), method="POST",
            headers={"Content-Type": "application/sdp"})
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as r:
                if r.status not in (200, 201):
                    raise RuntimeError(f"WHIP POST returned {r.status}")
                loc = r.headers.get("Location")
                resource = urllib.parse.urljoin(self.url, loc) if loc else None
                return r.read().decode(), resource
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"WHIP POST failed: HTTP {e.code} {e.read()[:200]!r}")

    def _delete_resource(self, resource: str):
        try:
            req = urllib.request.Request(resource, method="DELETE")
            urllib.request.urlopen(req, timeout=3).close()
        except Exception:
            pass
