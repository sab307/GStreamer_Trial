#!/usr/bin/env python3
"""
CPU monitor for the GStreamer WebRTC sender. Run it in its own terminal:

    python3 monitor.py                 # live table, refreshed every second
    python3 monitor.py --log           # one plain line per interval (pipe to a file)

It reads /proc/<pid>/task/*/stat for per-thread CPU and the registry file the
sender exports (thread -> stream / receiver mapping, plus per-stream CPU spent
in the shared ROS2 callback thread). It adds no load or Python callbacks to
the sender.

Percentages are of ONE core (200% = two cores busy).

Attribution:
  ROS     CPU in the shared ROS2 callback thread (exact, per topic)
  ENCODE  appsrc -> convert -> encode -> payload thread of that stream
  SEND    thread that pushes RTP into one receiver's webrtcbin (RTP/SRTP/UDP)
  other   everything else (libvpx worker threads, ICE/DTLS, GLib, Python...)
"""

import argparse
import collections
import csv
import datetime
import json
import os
import sys
import tempfile
import time

DEFAULT_PATH = os.environ.get(
    "GST_SENDER_REGISTRY",
    os.path.join(tempfile.gettempdir(), "gst_sender_registry.json"),
)


def load_registry(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def read_threads(pid):
    """tid -> (comm, cpu_ticks). Unreadable/exited threads are skipped."""
    out = {}
    try:
        tids = os.listdir(f"/proc/{pid}/task")
    except OSError:
        return None
    for tid in tids:
        try:
            with open(f"/proc/{pid}/task/{tid}/stat") as f:
                s = f.read()
            comm = s[s.index("(") + 1:s.rindex(")")]
            fields = s[s.rindex(")") + 2:].split()
            out[int(tid)] = (comm, int(fields[11]) + int(fields[12]))
        except (OSError, ValueError, IndexError):
            pass
    return out


def read_process_ticks(pid):
    """Process total incl. already-exited threads."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            s = f.read()
        fields = s[s.rindex(")") + 2:].split()
        return int(fields[11]) + int(fields[12])
    except (OSError, ValueError, IndexError):
        return None


def bucket(comm, tid, pid):
    """Turn a raw thread name into a label that explains what it is."""
    if tid == pid:
        return "main thread (asyncio/signaling)"
    if comm == "ros-spin":
        return "ROS spin (receive/deserialize)"
    if comm.startswith(("dds", "fastdds", "rtps", "dp.")):
        return "ROS/DDS transport"
    if comm == "glib-loop":
        return "GLib main loop"
    if comm == "cpu-registry":
        return "monitor export"
    if comm.startswith(("vpx", "libvpx")):
        return "libvpx workers"
    if comm.startswith("nicesrc") or comm.startswith("nice"):
        return "ICE receive (libnice)"
    if comm.startswith(("dtls", "sctp", "SCTP")):
        return "DTLS / SCTP"
    if comm.startswith(("rtpsession", "rtprtx", "rtpbin", "rtpssrc")):
        return "RTP session / RTX / RTCP"
    if comm.startswith(("queue", "appsrc", "tee")):
        return "GStreamer queues / appsrc"
    if ":src" in comm or ":sink" in comm or comm.startswith(
            ("queue", "appsrc", "tee", "webrtc", "rtp", "nice", "gst")):
        return "GStreamer/WebRTC internals"
    if comm == "python3":
        return "python (unnamed thread)"
    return comm


class Sampler:
    def __init__(self, path):
        self.path = path
        self.prev = None        # (time, thread_ticks, proc_ticks, pid)
        self.prev_ros = None    # (registry_updated, ros_cpu_s dict)
        self.ros_pct = {}       # last computed per-stream ROS %
        self.fps = {}           # last computed per-stream frames/s

    def sample(self):
        """Return a result dict, or a string describing why there is none."""
        reg = load_registry(self.path)
        if not reg:
            return f"waiting for sender (no registry at {self.path})"
        pid = reg["pid"]
        age = time.time() - reg["updated"]
        threads = read_threads(pid)
        if threads is None:
            self.prev = None
            return f"sender pid {pid} is not running"
        proc_ticks = read_process_ticks(pid)
        now = time.monotonic()
        hz = reg.get("clk_tck", 100)

        # ROS callback CPU: cumulative seconds -> % using the registry's own clock
        ros = reg.get("ros_cpu_s", {})
        if self.prev_ros and reg["updated"] > self.prev_ros[0]:
            dt = reg["updated"] - self.prev_ros[0]
            self.ros_pct = {s: max(0.0, (c - self.prev_ros[1].get(s, c)) / dt * 100)
                            for s, c in ros.items()}
            frames = reg.get("ros_frames", {})
            self.fps = {s: max(0.0, (n - self.prev_ros[2].get(s, n)) / dt)
                        for s, n in frames.items()}
        if not self.prev_ros or reg["updated"] > self.prev_ros[0]:
            self.prev_ros = (reg["updated"], ros, reg.get("ros_frames", {}))

        prev, self.prev = self.prev, (now, threads, proc_ticks, pid)
        if not prev or prev[3] != pid:
            return "sampling..."
        dt = now - prev[0]
        pct = {tid: (v - prev[1].get(tid, (c, v))[1]) / hz / dt * 100
               for tid, (c, v) in threads.items()}
        total = (proc_ticks - prev[2]) / hz / dt * 100

        new_stream = lambda: {"encode": 0.0, "workers": 0.0, "send": {}}
        streams = collections.OrderedDict()
        claimed = set()
        for t in reg["threads"]:
            tid = t["tid"]
            if tid not in pct:
                continue            # thread has exited
            claimed.add(tid)
            st = streams.setdefault(t["stream"], new_stream())
            if t["role"] == "encode":
                st["encode"] += pct[tid]
            elif t["role"] == "send":
                st["send"][t["receiver"]] = st["send"].get(t["receiver"], 0.0) + pct[tid]
        for sid in self.ros_pct:
            streams.setdefault(sid, new_stream())

        # Encoder worker pools (x264/libvpx) inherit the name of the thread that
        # created them: "source_<stream id>" cut to 15 chars. Claim them per stream.
        by_comm = {("source_" + sid)[:15]: sid for sid in streams}
        for tid, (comm, _) in threads.items():
            sid = by_comm.get(comm)
            if tid not in claimed and sid:
                streams[sid]["workers"] += pct.get(tid, 0.0)
                claimed.add(tid)

        # The single ROS spin thread = per-topic callbacks (exact, from the registry)
        # + receive/deserialize that happens before the callback (not measurable
        # per topic, so it is shared out by frame rate: all topics have equal size).
        ros_thread = 0.0
        for tid, (comm, _) in threads.items():
            if comm == "ros-spin" and tid not in claimed:
                ros_thread += pct.get(tid, 0.0)
                claimed.add(tid)
        cb_total = sum(self.ros_pct.values())
        ros_thread = max(ros_thread, cb_total)
        deser = ros_thread - cb_total
        wsum = sum(self.fps.get(sid, 0.0) for sid in streams)
        deser_by = {sid: (deser * self.fps.get(sid, 0.0) / wsum if wsum > 0
                          else deser / max(1, len(streams)))
                    for sid in streams}

        attributed = ros_thread + sum(
            s["encode"] + s["workers"] + sum(s["send"].values()) for s in streams.values())
        unreg = collections.defaultdict(lambda: [0, 0.0])
        for tid, (comm, _) in threads.items():
            if tid not in claimed:
                b = bucket(comm, tid, pid)
                unreg[b][0] += 1
                unreg[b][1] += pct.get(tid, 0.0)
        return {"pid": pid, "age": age, "dt": dt, "total": total,
                "streams": streams, "ros": dict(self.ros_pct), "fps": dict(self.fps),
                "deser": deser_by,
                "other": max(0.0, total - attributed), "unreg": unreg,
                "nthreads": len(threads)}


def render_table(r):
    ncpu = os.cpu_count() or 1
    lines = [f"sender pid {r['pid']}   threads {r['nthreads']}   "
             f"load {os.getloadavg()[0]:.1f} on {ncpu} cores   "
             f"(CPU % of ONE core)"]
    if r["age"] > 5:
        lines.append(f"!! registry is {r['age']:.0f}s old - sender stuck or stopped?")
    lines.append("")
    lines.append(f"{'STREAM / RECEIVER':<28}{'FPS':>5}{'ROS cb':>8}{'ROS rx':>8}"
                 f"{'CONV+ENC':>10}{'ENC-WRK':>9}{'SEND':>7}{'TOTAL':>8}{'ms/frame':>10}")
    for sid, s in r["streams"].items():
        cb = r["ros"].get(sid, 0.0)
        rx = r["deser"].get(sid, 0.0)
        send = sum(s["send"].values())
        total = cb + rx + s["encode"] + s["workers"] + send
        fps = r["fps"].get(sid, 0.0)
        ms = f"{total / 100 / fps * 1000:>8.1f}ms" if fps >= 0.5 else f"{'--':>10}"
        lines.append(f"{sid:<28}{fps:>5.1f}{cb:>7.1f}%{rx:>7.1f}%{s['encode']:>9.1f}%"
                     f"{s['workers']:>8.1f}%{send:>6.1f}%{total:>7.1f}%{ms}")
        for rxid, v in sorted(s["send"].items()):
            lines.append(f"  - rx {rxid:<22}{'':>5}{'':>8}{'':>8}{'':>10}{'':>9}{v:>6.1f}%")
    lines.append("")
    lines.append(f"process total: {r['total']:.1f}%  of {ncpu * 100}%   "
                 f"attributed {r['total'] - r['other']:.1f}%   unattributed {r['other']:.1f}%")
    lines.append("shared / not per stream:")
    top = sorted(r["unreg"].items(), key=lambda x: -x[1][1])[:10]
    for label, (n, v) in top:
        if v >= 0.1:
            lines.append(f"   {label:<34}{v:>6.1f}%   ({n} thread{'s' if n != 1 else ''})")
    lines.append("")
    lines.append("ROS cb   = your callback (numpy convert + push), exact per topic")
    lines.append("ROS rx   = ROS receive/deserialize before the callback (estimate: shared by fps)")
    lines.append("CONV+ENC = RGB->I420 convert + encoder main thread + RTP payload")
    lines.append("ENC-WRK  = encoder worker pool (x264/libvpx threads), exact per stream")
    lines.append("SEND     = RTP/SRTP/UDP send per receiver     ms/frame = CPU per ROS frame")
    return "\n".join(lines)


def render_log(r):
    parts = []
    for sid, s in r["streams"].items():
        rx = ",".join(f"{k}={v:.0f}" for k, v in sorted(s["send"].items()))
        parts.append(f"{sid}: fps={r['fps'].get(sid, 0):.0f} ros={r['ros'].get(sid, 0):.0f}"
                     f" rx={r['deser'].get(sid, 0):.0f} enc={s['encode']:.0f} wrk={s['workers']:.0f} send[{rx}]")
    return (f"{time.strftime('%H:%M:%S')} [CPU] " + " | ".join(parts)
            + f" | other={r['other']:.0f} total={r['total']:.0f}")


class CsvLogger:
    """Appends every sample to three CSV files (flushed per row, safe to read live).

      <run>_streams.csv    one row per stream per sample
      <run>_receivers.csv  one row per stream/receiver per sample (SEND cost)
      <run>_shared.csv     process total + one row per shared bucket per sample

    Long format, one header per file, so pandas/Grafana/a JS dashboard can load
    each file directly. All CPU values are % of ONE core (200 = two cores).
    <run> is the monitor start time; a sender restart keeps the same files
    (the pid column tells runs apart).
    """

    STREAMS = ["ts_iso", "ts_epoch", "pid", "stream", "fps", "ros_cb_pct", "ros_rx_pct",
               "conv_enc_pct", "enc_wrk_pct", "send_pct", "total_pct", "ms_per_frame"]
    RECEIVERS = ["ts_iso", "ts_epoch", "pid", "stream", "receiver", "send_pct", "ms_per_frame"]
    SHARED = ["ts_iso", "ts_epoch", "pid", "bucket", "threads", "cpu_pct"]

    def __init__(self, directory):
        os.makedirs(directory, exist_ok=True)
        run = time.strftime("%Y%m%d_%H%M%S")
        self.paths = {k: os.path.join(directory, f"{run}_{k}.csv")
                      for k in ("streams", "receivers", "shared")}
        self._files = {}
        self._writers = {}
        for key, cols in (("streams", self.STREAMS), ("receivers", self.RECEIVERS),
                          ("shared", self.SHARED)):
            f = open(self.paths[key], "w", newline="")
            w = csv.writer(f)
            w.writerow(cols)
            f.flush()
            self._files[key], self._writers[key] = f, w

    def write(self, r):
        now = time.time()
        iso = datetime.datetime.fromtimestamp(now).isoformat(timespec="milliseconds")
        base = [iso, f"{now:.3f}", r["pid"]]
        ncpu = os.cpu_count() or 1
        for sid, s in r["streams"].items():
            cb = r["ros"].get(sid, 0.0)
            rx = r["deser"].get(sid, 0.0)
            send = sum(s["send"].values())
            total = cb + rx + s["encode"] + s["workers"] + send
            fps = r["fps"].get(sid, 0.0)
            mspf = f"{total / 100 / fps * 1000:.3f}" if fps >= 0.5 else ""
            self._writers["streams"].writerow(base + [
                sid, f"{fps:.2f}", f"{cb:.2f}", f"{rx:.2f}", f"{s['encode']:.2f}",
                f"{s['workers']:.2f}", f"{send:.2f}", f"{total:.2f}", mspf])
            for rxid, v in sorted(s["send"].items()):
                mspf_rx = f"{v / 100 / fps * 1000:.3f}" if fps >= 0.5 else ""
                self._writers["receivers"].writerow(base + [sid, rxid, f"{v:.2f}", mspf_rx])
        w = self._writers["shared"]
        w.writerow(base + ["__process_total__", r["nthreads"], f"{r['total']:.2f}"])
        w.writerow(base + ["__attributed__", "", f"{r['total'] - r['other']:.2f}"])
        w.writerow(base + ["__unattributed__", "", f"{r['other']:.2f}"])
        for label, (n, v) in sorted(r["unreg"].items(), key=lambda x: -x[1][1]):
            w.writerow(base + [label, n, f"{v:.2f}"])
        for f in self._files.values():
            f.flush()

    def close(self):
        for f in self._files.values():
            f.close()


def main():
    ap = argparse.ArgumentParser(description="CPU monitor for the GStreamer WebRTC sender")
    ap.add_argument("--registry", default=DEFAULT_PATH,
                    help="registry file written by the sender")
    ap.add_argument("--interval", type=float, default=1.0, help="seconds between samples")
    ap.add_argument("--log", action="store_true",
                    help="print one plain line per sample instead of a live table")
    ap.add_argument("--csv-dir", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                      "monitorlogs"),
                    help="folder for CSV logs (default: monitorlogs/ next to monitor.py)")
    ap.add_argument("--no-csv", action="store_true", help="do not write CSV logs")
    args = ap.parse_args()

    sampler = Sampler(args.registry)
    csv_log = None            # created at the first real sample, not while waiting
    live = sys.stdout.isatty() and not args.log
    last_msg = None
    try:
        while True:
            r = sampler.sample()
            if isinstance(r, str):
                if r != last_msg:          # don't spam the same status line
                    print(r, flush=True)
                    last_msg = r
            else:
                last_msg = None
                if not args.no_csv:
                    if csv_log is None:
                        csv_log = CsvLogger(args.csv_dir)
                        print(f"CSV logs: {os.path.dirname(csv_log.paths['streams'])}/"
                              f"{os.path.basename(csv_log.paths['streams']).split('_streams')[0]}_*.csv",
                              file=sys.stderr, flush=True)
                    csv_log.write(r)
                if live:
                    sys.stdout.write("\033[H\033[J" + render_table(r) + "\n")
                    sys.stdout.flush()
                else:
                    print(render_log(r), flush=True)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        pass
    finally:
        if csv_log:
            csv_log.close()


if __name__ == "__main__":
    main()
