"""
GStreamer pipeline builder for ROS2 image topics.
Supports VP8, VP9, H264, H265 encoding with timestamp injection.

Uses webrtcbin for WebRTC transport (GstWebRTC).
"""

import gi
gi.require_version('Gst', '1.0')
gi.require_version('GstWebRTC', '1.0')
gi.require_version('GstSdp', '1.0')
from gi.repository import Gst, GstWebRTC, GstSdp, GLib

import re
import time
import logging

from thread_registry import REGISTRY

logger = logging.getLogger(__name__)

# Codec configuration: encoder element, RTP payloader, caps
CODEC_CONFIG = {
    "vp8": {
        "encoder": "vp8enc",
        "encoder_props": {
            "deadline": 1,          # realtime
            "cpu-used": 8,          # fastest encoding
            "target-bitrate": 2000000,
            "keyframe-max-dist": 30,
        },
        "payloader": "rtpvp8pay",
        "encoding_name": "VP8",
        "clock_rate": 90000,
        "payload_type": 96,
    },
    "vp9": {
        "encoder": "vp9enc",
        "encoder_props": {
            "deadline": 1,
            "cpu-used": 8,
            "target-bitrate": 2000000,
            "keyframe-max-dist": 30,
        },
        "payloader": "rtpvp9pay",
        "encoding_name": "VP9",
        "clock_rate": 90000,
        "payload_type": 97,
    },
    "h264": {
        "encoder": "x264enc",
        "encoder_props": {
            "tune": 4,             # zerolatency
            "speed-preset": 1,     # ultrafast
            "bitrate": 2000,
            "key-int-max": 30,
            "threads": 2,          # default 0 = auto (~14 workers/stream); see MONITOR_LOG_GUIDE.md
        },
        "payloader": "rtph264pay",
        "payloader_props": {
            "config-interval": -1,
            "aggregate-mode": 1,    # zero-latency
        },
        "encoding_name": "H264",
        "clock_rate": 90000,
        "payload_type": 96,
    },
    "h265": {
        "encoder": "x265enc",
        "encoder_props": {
            "tune": 4,
            "speed-preset": 1,
            "bitrate": 2000,
            "key-int-max": 30,
        },
        "payloader": "rtph265pay",
        "payloader_props": {
            "config-interval": -1,
        },
        "encoding_name": "H265",
        "clock_rate": 90000,
        "payload_type": 99,
    },
}


class GstPipelineBuilder:
    """Builds GStreamer pipelines for encoding ROS2 camera frames."""

    def __init__(self, codec: str, width: int = 640, height: int = 480, fps: int = 30):
        if codec.lower() not in CODEC_CONFIG:
            raise ValueError(f"Unsupported codec: {codec}. Choose from: {list(CODEC_CONFIG.keys())}")

        self.codec = codec.lower()
        self.config = CODEC_CONFIG[self.codec]
        self.width = width
        self.height = height
        self.fps = fps
        self.stream_id = None
        self.pipeline = None
        self.appsrc = None
        self.encoder = None   # x264/vp8 element; None for IP-camera passthrough
        self.rtp_tee = None
        self.receiver_branches = {}
        self._branch_sequence = 0

        # Timestamp tracking — probe-based EMA averages
        # Probes measure real encode/packetize time; we track rolling averages
        # because PTS values can change through the pipeline (B-frame reorder,
        # RTP payloader timestamp conversion), making per-frame PTS matching
        # unreliable.
        self._enc_sink_last_ns = 0       # last encoder-sink probe time (monotonic)
        self._enc_src_last_ns = 0        # last encoder-src probe time (monotonic)
        self._pay_src_last_ns = 0        # last payloader-src probe time (monotonic)
        self._encode_time_ema = 0.0      # EMA of encode time (ms)
        self._packetize_time_ema = 0.0   # EMA of packetize time (ms)
        self._probe_frame_count = 0      # frames seen by probes (for initial averaging)
        self._enc_thread_registered = False  # CPU monitor: encode thread mapped?
        self._frame_counter = 0
        self._push_ok_count = 0
        self._push_err_count = 0

        # Running-time base: first frame's capture timestamp becomes PTS=0.
        # Without this, ROS2 wall-clock nanoseconds (e.g. 1.7e18) are set as
        # PTS, which GStreamer rejects because its running time starts at 0.
        self._pts_base_ns = None

        # Callback fired per frame with timing data.
        # Signature: on_frame_timed(stream_id, timing_dict)
        self.on_frame_timed = None

    def create_pipeline(self, stream_id: str) -> Gst.Pipeline:
        """Create and configure the GStreamer pipeline."""
        Gst.init(None)
        self.stream_id = stream_id

        enc = self.config["encoder"]
        pay = self.config["payloader"]
        enc_name = self.config["encoding_name"]
        pt = self.config["payload_type"]
        clk = self.config["clock_rate"]

        # Shared media path: appsrc -> encoder -> payloader -> tee.
        # Each receiver attaches an independent queue and webrtcbin branch.
        pipeline_str = (
            f'appsrc name=source_{stream_id} is-live=true format=time '
            f'caps=video/x-raw,format=RGB,width={self.width},height={self.height},'
            f'framerate={self.fps}/1 '
            f'! videoconvert '
            f'! video/x-raw,format=I420 '
            f'! {enc} name=encoder_{stream_id} '
            f'! {pay} name=payloader_{stream_id} '
            f'! application/x-rtp,media=video,encoding-name={enc_name},'
            f'payload={pt},clock-rate={clk} '
            f'! tee name=rtp_tee_{stream_id} '
            f'rtp_tee_{stream_id}. ! queue ! fakesink sync=false async=false'
        )

        logger.info(f"Creating pipeline for stream '{stream_id}'")
        logger.info(f"  Pipeline: {pipeline_str}")

        try:
            self.pipeline = Gst.parse_launch(pipeline_str)
        except GLib.GError as e:
            logger.error(f"parse_launch failed: {e.message}")
            logger.error("Trying fallback: inline linking (without dot notation)")
            # Fallback: inline linking
            pipeline_str_fallback = (
                f'appsrc name=source_{stream_id} is-live=true format=time '
                f'caps=video/x-raw,format=RGB,width={self.width},height={self.height},'
                f'framerate={self.fps}/1 '
                f'! videoconvert '
                f'! video/x-raw,format=I420 '
                f'! {enc} name=encoder_{stream_id} '
                f'! {pay} name=payloader_{stream_id} '
                f'! application/x-rtp,media=video,encoding-name={enc_name},'
                f'payload={pt},clock-rate={clk} '
                f'! tee name=rtp_tee_{stream_id} '
                f'rtp_tee_{stream_id}. ! queue ! fakesink sync=false async=false'
            )
            logger.info(f"  Fallback pipeline: {pipeline_str_fallback}")
            self.pipeline = Gst.parse_launch(pipeline_str_fallback)

        # Get element references
        self.appsrc = self.pipeline.get_by_name(f"source_{stream_id}")
        self.rtp_tee = self.pipeline.get_by_name(f"rtp_tee_{stream_id}")
        encoder = self.pipeline.get_by_name(f"encoder_{stream_id}")
        self.encoder = encoder
        payloader = self.pipeline.get_by_name(f"payloader_{stream_id}")

        if not self.appsrc:
            raise RuntimeError("appsrc not found in pipeline")
        if not self.rtp_tee:
            raise RuntimeError("RTP tee not found in pipeline")
        if not encoder:
            raise RuntimeError("encoder not found in pipeline")

        logger.info(f"  Elements: appsrc={self.appsrc is not None}, "
                     f"encoder={encoder is not None}, "
                     f"payloader={payloader is not None}, "
                     f"rtp_tee={self.rtp_tee is not None}")

        # Apply encoder properties
        for prop, val in self.config["encoder_props"].items():
            try:
                encoder.set_property(prop, val)
            except Exception as e:
                logger.warning(f"Could not set encoder prop {prop}={val}: {e}")

        # Apply payloader properties if any
        if "payloader_props" in self.config and payloader:
            for prop, val in self.config["payloader_props"].items():
                try:
                    payloader.set_property(prop, val)
                except Exception as e:
                    logger.warning(f"Could not set payloader prop {prop}={val}: {e}")

        # Add probe on encoder sink pad for encode-start timestamp
        encoder_sink = encoder.get_static_pad("sink")
        if encoder_sink:
            encoder_sink.add_probe(
                Gst.PadProbeType.BUFFER,
                self._on_encode_start,
                stream_id
            )

        # Add probe on encoder src pad for encode-complete timestamp
        encoder_src = encoder.get_static_pad("src")
        if encoder_src:
            encoder_src.add_probe(
                Gst.PadProbeType.BUFFER,
                self._on_encode_complete,
                stream_id
            )

        # Add probe on payloader src pad — final timing before webrtcbin
        if payloader:
            payloader_src = payloader.get_static_pad("src")
            if payloader_src:
                payloader_src.add_probe(
                    Gst.PadProbeType.BUFFER,
                    self._on_packetized,
                    stream_id
                )

        # --- Pipeline bus monitoring ---
        # Watch for errors/warnings that indicate linking or data flow issues
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message::error", self._on_bus_error, stream_id)
        bus.connect("message::warning", self._on_bus_warning, stream_id)
        bus.connect("message::state-changed", self._on_bus_state, stream_id)

        return self.pipeline

    # ------------------------------------------------------------------
    # IP camera (RTSP / H.264 passthrough)
    # ------------------------------------------------------------------
    @staticmethod
    def _mask_url(url: str) -> str:
        """Hide user:password in logs."""
        return re.sub(r"://[^@/]+@", "://***@", url)

    def create_pipeline_rtsp(self, stream_id: str, url: str) -> Gst.Pipeline:
        """Pipeline for an IP camera: the camera already encodes H.264, so the
        sender only depayloads, parses and re-payloads it (no raw frames, no
        encoder). The tee and per-receiver/WHIP branches are identical to the
        ROS path. url 'test://' uses a local test source instead of a camera.
        """
        if self.codec != "h264":
            raise ValueError("IP-camera passthrough supports --codec h264 only")
        Gst.init(None)
        self.stream_id = stream_id
        self.rtsp_url = url
        pay = self.config["payloader"]
        enc_name = self.config["encoding_name"]
        pt = self.config["payload_type"]
        clk = self.config["clock_rate"]

        if url.startswith("test://"):
            src = (f'videotestsrc is-live=true pattern=ball '
                   f'! video/x-raw,width={self.width},height={self.height},'
                   f'framerate={self.fps}/1 '
                   f'! x264enc tune=zerolatency speed-preset=ultrafast '
                   f'key-int-max=30 bitrate=2000 ')
        else:
            # rtspsrc has dynamic pads; gst-launch syntax links them on pad-added.
            src = (f'rtspsrc name=rtspsrc_{stream_id} latency=0 protocols=tcp '
                   f'! rtph264depay ')
        pipeline_str = (
            f'{src}'
            f'! h264parse name=parse_{stream_id} config-interval=-1 '
            f'! video/x-h264,stream-format=byte-stream,alignment=au '
            f'! {pay} name=payloader_{stream_id} '
            f'! application/x-rtp,media=video,encoding-name={enc_name},'
            f'payload={pt},clock-rate={clk} '
            f'! tee name=rtp_tee_{stream_id} '
            f'rtp_tee_{stream_id}. ! queue ! fakesink sync=false async=false'
        )
        logger.info(f"Creating RTSP pipeline for '{stream_id}' from {self._mask_url(url)}")
        self.pipeline = Gst.parse_launch(pipeline_str)

        self.appsrc = None
        self.rtp_tee = self.pipeline.get_by_name(f"rtp_tee_{stream_id}")
        payloader = self.pipeline.get_by_name(f"payloader_{stream_id}")
        parse = self.pipeline.get_by_name(f"parse_{stream_id}")
        if not self.rtp_tee or not payloader or not parse:
            raise RuntimeError("RTSP pipeline elements not found")

        for prop, val in self.config.get("payloader_props", {}).items():
            try:
                payloader.set_property(prop, val)
            except Exception as e:
                logger.warning(f"Could not set payloader prop {prop}={val}: {e}")

        self._rtspsrc = self.pipeline.get_by_name(f"rtspsrc_{stream_id}")
        if self._rtspsrc is not None:
            self._rtspsrc.set_property("location", url)   # not in the string: passwords may hold odd characters
            for prop, val in (("tcp-timeout", 5_000_000), ("timeout", 5_000_000)):
                try:
                    self._rtspsrc.set_property(prop, val)  # stalled camera => error => restart
                except Exception:
                    pass

        # One access unit (= one frame) leaves h264parse per buffer.
        parse.get_static_pad("src").add_probe(
            Gst.PadProbeType.BUFFER, self._on_source_frame, stream_id)
        payloader.get_static_pad("src").add_probe(
            Gst.PadProbeType.BUFFER, self._on_packetized, stream_id)

        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message::error", self._on_bus_error, stream_id)
        bus.connect("message::warning", self._on_bus_warning, stream_id)
        bus.connect("message::state-changed", self._on_bus_state, stream_id)
        return self.pipeline

    def _on_source_frame(self, pad, info, stream_id):
        """Probe on h264parse src: one call per camera frame (replaces push_frame)."""
        if not self._enc_thread_registered:
            REGISTRY.register_current_thread("encode", stream_id)
            self._enc_thread_registered = True
        now_ns = time.monotonic_ns()
        self._enc_src_last_ns = now_ns       # lets _on_packetized time packetization
        self._frame_counter += 1
        if self.on_frame_timed:
            wall_ms = time.time() * 1000
            pkt = self._packetize_time_ema
            # No local encode stage: enc=0. Dashboard keeps working unchanged.
            self.on_frame_timed(stream_id, {
                "fid": self._frame_counter,
                "enc": 0.0,
                "pkt": round(pkt, 3),
                "spl": round(pkt, 3),
                "wst": round(wall_ms, 3),
                "t": round(wall_ms, 3),
            })
        return Gst.PadProbeReturn.OK

    def _restart_rtsp_source(self):
        """Reconnect only the camera source; the tee and viewers stay up."""
        src = getattr(self, "_rtspsrc", None)
        if src is None:
            return False
        logger.warning(f"[RTSP] {self.stream_id}: reconnecting to camera")
        src.set_state(Gst.State.NULL)
        src.set_state(Gst.State.PLAYING)
        return False   # one-shot GLib timeout

    def set_bitrate_kbps(self, kbps: int):
        """Change the encoder bitrate while running. No-op without an encoder."""
        if self.encoder is None:
            return
        prop = "target-bitrate" if self.codec in ("vp8", "vp9") else "bitrate"
        val = kbps * 1000 if prop == "target-bitrate" else kbps      # vpXenc: bit/s, x26Xenc: kbit/s
        try:
            self.encoder.set_property(prop, val)
        except Exception as e:
            logger.warning(f"Could not set bitrate {kbps} kbps: {e}")

    def add_receiver_branch(self, receiver_id: str):
        """Attach an isolated queue and webrtcbin to the shared RTP tee."""
        if receiver_id in self.receiver_branches:
            return self.receiver_branches[receiver_id]["webrtcbin"]

        suffix = str(self._branch_sequence)
        self._branch_sequence += 1
        queue = Gst.ElementFactory.make("queue", f"queue_{self.stream_id}_{suffix}")
        capsfilter = Gst.ElementFactory.make("capsfilter", f"caps_{self.stream_id}_{suffix}")
        webrtcbin = Gst.ElementFactory.make("webrtcbin", f"webrtc_{self.stream_id}_{suffix}")
        if not queue or not capsfilter or not webrtcbin:
            raise RuntimeError(f"Could not create WebRTC branch for {receiver_id}")

        # Limits are OR'd (whichever is hit first). The queue sits before
        # webrtcbin, so packets it drops cannot be recovered by NACK.
        #  - max-size-time bounds staleness: a stalled peer can never hold
        #    more than ~200 ms of old video (all packets of a frame share one
        #    timestamp, so a keyframe burst still fits).
        #  - max-size-buffers is a safety cap on packet count so a huge burst
        #    cannot grow the queue without bound.
        queue.set_property("max-size-buffers", 150)
        queue.set_property("max-size-bytes", 0)
        queue.set_property("max-size-time", 200 * Gst.MSECOND)
        queue.set_property("leaky", 2)  # downstream: discard old frames for slow peers
        # Count queue overruns (each one = packets dropped by the leaky queue).
        overrun_state = {"count": 0, "last_log": 0.0}

        def on_overrun(_queue, rid=receiver_id, state=overrun_state):
            state["count"] += 1
            now = time.monotonic()
            if now - state["last_log"] >= 1.0:
                state["last_log"] = now
                logger.warning(f"[QUEUE] {self.stream_id}/{rid}: overrun, "
                               f"packets dropped (overruns so far: {state['count']})")

        queue.connect("overrun", on_overrun)
        capsfilter.set_property("caps", Gst.Caps.from_string(
            "application/x-rtp,media=video,"
            f"encoding-name={self.config['encoding_name']},"
            f"payload={self.config['payload_type']},"
            f"clock-rate={self.config['clock_rate']},"
            # Advertise loss-recovery feedback so the browser can send NACK
            # (retransmit) and PLI/FIR (keyframe) requests instead of freezing
            # until the next periodic keyframe.
            "rtcp-fb-nack=true,rtcp-fb-nack-pli=true,rtcp-fb-ccm-fir=true"
        ))
        webrtcbin.set_property("bundle-policy", "max-bundle")

        sink_pad = None
        tee_pad = None
        added_elements = []
        try:
            for element in (queue, capsfilter, webrtcbin):
                self.pipeline.add(element)
                added_elements.append(element)
            if not queue.link(capsfilter):
                raise RuntimeError(f"Could not link queue for {receiver_id}")

            sink_pad = webrtcbin.request_pad_simple("sink_%u")
            tee_pad = self.rtp_tee.request_pad_simple("src_%u")
            if not sink_pad or not tee_pad:
                raise RuntimeError(f"Could not request branch pads for {receiver_id}")
            if tee_pad.link(queue.get_static_pad("sink")) != Gst.PadLinkReturn.OK:
                raise RuntimeError(f"Could not link RTP tee for {receiver_id}")
            if capsfilter.get_static_pad("src").link(sink_pad) != Gst.PadLinkReturn.OK:
                raise RuntimeError(f"Could not link WebRTC sink for {receiver_id}")
            # do-nack defaults to FALSE: without it webrtcbin keeps no
            # retransmit history and ignores NACKs.
            transceiver = sink_pad.get_property("transceiver")
            if transceiver is not None:
                transceiver.set_property("do-nack", True)
        except Exception:
            if tee_pad:
                tee_pad.unlink(queue.get_static_pad("sink"))
                self.rtp_tee.release_request_pad(tee_pad)
            if sink_pad and capsfilter.get_static_pad("src").is_linked():
                capsfilter.get_static_pad("src").unlink(sink_pad)
            for element in reversed(added_elements):
                element.set_state(Gst.State.NULL)
                self.pipeline.remove(element)
            raise

        self.receiver_branches[receiver_id] = {
            "queue": queue,
            "capsfilter": capsfilter,
            "webrtcbin": webrtcbin,
            "tee_pad": tee_pad,
            "sink_pad": sink_pad,
        }
        # CPU monitor: the queue's src thread pushes RTP into webrtcbin
        # (RTP/SRTP/UDP send) for this receiver. Map it on the first buffer.
        def map_send_thread(pad, info, rid=receiver_id):
            REGISTRY.register_current_thread("send", self.stream_id, rid)
            return Gst.PadProbeReturn.REMOVE

        queue.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, map_send_thread)

        for element in (queue, capsfilter, webrtcbin):
            element.sync_state_with_parent()
        logger.info(f"Added WebRTC branch for receiver {receiver_id}")
        return webrtcbin

    def remove_receiver_branch(self, receiver_id: str):
        """Remove only one receiver branch without stopping the encoder."""
        branch = self.receiver_branches.pop(receiver_id, None)
        if not branch:
            return

        REGISTRY.unregister_receiver(self.stream_id, receiver_id)
        branch["tee_pad"].unlink(branch["queue"].get_static_pad("sink"))
        self.rtp_tee.release_request_pad(branch["tee_pad"])
        branch["capsfilter"].get_static_pad("src").unlink(branch["sink_pad"])
        for element in (branch["webrtcbin"], branch["capsfilter"], branch["queue"]):
            element.set_state(Gst.State.NULL)
            self.pipeline.remove(element)
        logger.info(f"Removed WebRTC branch for receiver {receiver_id}")

    def _log_webrtcbin_pads(self, stream_id: str):
        """Log all receiver WebRTC pads for this stream."""
        for receiver_id, branch in self.receiver_branches.items():
            pads = []
            it = branch["webrtcbin"].iterate_pads()
            while True:
                ok, pad = it.next()
                if ok != Gst.IteratorResult.OK:
                    break
                caps = pad.get_current_caps()
                caps_str = caps.to_string() if caps else "no-caps"
                pads.append(f"{pad.get_name()}({pad.get_direction()}): {caps_str}")

            if pads:
                logger.info(f"  webrtcbin {receiver_id} pads: {pads}")
            else:
                logger.warning(f"  webrtcbin {receiver_id} has NO pads")

    def _on_bus_error(self, bus, msg, stream_id):
        err, debug = msg.parse_error()
        logger.error(f"[GST ERROR] {stream_id}: {err.message}")
        logger.error(f"  debug: {debug}")
        # Camera dropped / stalled: reconnect just the source after a short delay.
        src = getattr(self, "_rtspsrc", None)
        if src is not None and (msg.src == src or msg.src.has_as_ancestor(src)):
            GLib.timeout_add_seconds(2, self._restart_rtsp_source)

    def _on_bus_warning(self, bus, msg, stream_id):
        warn, debug = msg.parse_warning()
        logger.warning(f"[GST WARNING] {stream_id}: {warn.message}")
        logger.warning(f"  debug: {debug}")

    def _on_bus_state(self, bus, msg, stream_id):
        if msg.src == self.pipeline:
            old, new, pending = msg.parse_state_changed()
            logger.info(f"[GST STATE] {stream_id}: {old.value_nick} → {new.value_nick}")
            # When pipeline reaches PLAYING, check pads again
            if new == Gst.State.PLAYING:
                self._log_webrtcbin_pads(stream_id)

    def push_frame(self, frame_data: bytes, capture_timestamp_ns: int, stream_id: str = ""):
        """Push a raw frame into the pipeline with running-time PTS.

        capture_timestamp_ns is the ROS2 wall-clock capture time (nanoseconds).
        We convert it to running time (relative to first frame) because
        GStreamer's pipeline clock starts at 0. Using raw ROS2 timestamps
        (e.g. 1.7e18 ns since Unix epoch) causes the encoder to drop every
        frame since the PTS is astronomically far from the pipeline clock.
        """
        if not self.appsrc:
            logger.error("Pipeline not created yet")
            return

        wall_ms = time.time() * 1000

        # Compute running-time PTS
        if self._pts_base_ns is None:
            self._pts_base_ns = capture_timestamp_ns
            logger.info(f"PTS base set: {self._pts_base_ns} ns "
                        f"(wall-clock offset from epoch)")

        running_pts = capture_timestamp_ns - self._pts_base_ns
        if running_pts < 0:
            running_pts = 0

        buf = Gst.Buffer.new_allocate(None, len(frame_data), None)
        buf.fill(0, frame_data)

        buf.pts = running_pts
        buf.dts = running_pts
        buf.duration = Gst.SECOND // self.fps

        self._frame_counter += 1

        ret = self.appsrc.emit("push-buffer", buf)
        if ret == Gst.FlowReturn.OK:
            self._push_ok_count += 1
        else:
            self._push_err_count += 1
            if self._push_err_count <= 5:
                logger.warning(f"Push buffer returned {ret} "
                               f"(frame={self._frame_counter}, pts={running_pts}ns)")

        # TEMP DEBUG: appsrc backlog (remove after diagnosis)
        if self._frame_counter % self.fps == 0:
            try:
                lvl_bytes = self.appsrc.get_property("current-level-bytes")
                try:
                    lvl_bufs = self.appsrc.get_property("current-level-buffers")
                except TypeError:
                    lvl_bufs = -1
                logger.info(f"[APPSRC-BACKLOG] {self.stream_id}: "
                            f"{lvl_bufs} buffers, {lvl_bytes/1e6:.2f} MB queued")
            except Exception as e:
                logger.warning(f"[APPSRC-BACKLOG] read failed: {e}")

        # Periodic status
        if self._frame_counter % 300 == 0:
            logger.info(f"[FRAMES] pushed={self._frame_counter}, "
                        f"ok={self._push_ok_count}, err={self._push_err_count}, "
                        f"pts={running_pts/1e6:.1f}ms, "
                        f"enc_ema={self._encode_time_ema:.1f}ms, "
                        f"pkt_ema={self._packetize_time_ema:.1f}ms")

        # Fire timing callback directly from the frame thread.
        # Uses probe-measured EMA values for encode/packetize timing.
        # This is reliable because it doesn't depend on PTS matching
        # across pipeline elements (which fails with B-frames, RTP
        # timestamp conversion, and payloader packet splitting).
        if self.on_frame_timed and stream_id:
            enc_ms = self._encode_time_ema
            pkt_ms = self._packetize_time_ema
            self.on_frame_timed(stream_id, {
                "fid": self._frame_counter,
                "enc": round(enc_ms, 3),
                "pkt": round(pkt_ms, 3),
                "spl": round(enc_ms + pkt_ms, 3),
                "wst": round(wall_ms, 3),
                "t": round(wall_ms, 3),
            })

    def _on_encode_start(self, pad, info, stream_id):
        """Probe on encoder SINK: records when frame enters encoder."""
        buf = info.get_buffer()
        if buf:
            self._enc_sink_last_ns = time.monotonic_ns()
        return Gst.PadProbeReturn.OK

    def _on_encode_complete(self, pad, info, stream_id):
        """Probe on encoder SRC: records when frame exits encoder.
        
        Computes real encode time and updates EMA.
        """
        buf = info.get_buffer()
        if not buf:
            return Gst.PadProbeReturn.OK

        if not self._enc_thread_registered:
            # This probe runs on the stream's appsrc -> convert -> encode ->
            # payload streaming thread; map it for the CPU monitor.
            REGISTRY.register_current_thread("encode", stream_id)
            self._enc_thread_registered = True

        now_ns = time.monotonic_ns()
        self._enc_src_last_ns = now_ns

        if self._enc_sink_last_ns > 0:
            encode_ms = (now_ns - self._enc_sink_last_ns) / 1_000_000
            # Sanity check: encode shouldn't take more than 500ms
            if 0 < encode_ms < 500:
                self._probe_frame_count += 1
                if self._probe_frame_count <= 5:
                    # Use raw value for first few samples
                    self._encode_time_ema = encode_ms
                else:
                    self._encode_time_ema = 0.2 * encode_ms + 0.8 * self._encode_time_ema

                if self._probe_frame_count == 1:
                    logger.info(f"[PROBE] First encode measurement: {encode_ms:.1f}ms")

        return Gst.PadProbeReturn.OK

    def _on_packetized(self, pad, info, stream_id):
        """Probe on payloader SRC: measures packetization time.
        
        Computes time from encoder output to payloader output and updates EMA.
        Note: fires multiple times per frame (one per RTP packet), but timing
        is relative to the last encoder output so it's still correct.
        """
        buf = info.get_buffer()
        if not buf:
            return Gst.PadProbeReturn.OK

        now_ns = time.monotonic_ns()

        if self._enc_src_last_ns > 0:
            pkt_ms = (now_ns - self._enc_src_last_ns) / 1_000_000
            # Sanity check
            if 0 <= pkt_ms < 200:
                if self._probe_frame_count <= 5:
                    self._packetize_time_ema = pkt_ms
                else:
                    self._packetize_time_ema = 0.2 * pkt_ms + 0.8 * self._packetize_time_ema

        return Gst.PadProbeReturn.OK

    def start(self):
        if self.pipeline:
            ret = self.pipeline.set_state(Gst.State.PLAYING)
            logger.info(f"Pipeline set_state(PLAYING) returned: {ret}")

    def stop(self):
        if self.pipeline:
            self.pipeline.set_state(Gst.State.NULL)
            logger.info("Pipeline stopped")