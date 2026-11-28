# Monitor CSV log guide

Reference for the CSV files written by `monitor.py` into `sender/monitorlogs/`.
Read this once; the files themselves have only column names.

## Files

Each monitor run creates three files, named by the monitor's start time:

| File | One row per | Use it for |
|---|---|---|
| `<run>_streams.csv` | camera stream, per sample | CPU cost of each camera |
| `<run>_receivers.csv` | stream + receiver (browser), per sample | cost of sending to each viewer |
| `<run>_shared.csv` | thread group, per sample | everything that is not one camera's |

`<run>` looks like `20261128_114916` (date_time the monitor started).
The files are "long format": one row per thing per sample. To plot, filter by
stream / receiver / bucket and put `ts_epoch` on the x-axis.

Sampling: once per `--interval` (default 1 s). A sender restart keeps writing to
the same files; the `pid` column changes.

## Units

- **CPU %** is percent of **one** core. 100 = one core fully busy, 200 = two.
  This machine has 8 cores, so the process maximum is 800.
- `fps` is frames per second. `ms_per_frame` is milliseconds of CPU.

## Columns in every file

| Column | Meaning |
|---|---|
| `ts_iso` | Sample time, human-readable local time, e.g. `2026-11-28T11:49:16.158`. |
| `ts_epoch` | The same instant as seconds since 1 Jan 1970, e.g. `1795862956.158`. Use this for sorting, plotting and subtracting. |
| `pid` | Process id of the sender. A new value means the sender was restarted. |

Both timestamps come from the monitor's clock when it reads the sample. They are
not timestamps from the sender or from the video frames.

## `*_streams.csv`

One camera = one `stream` (the topic name with `/` replaced by `_`,
e.g. `camera1_image_raw`).

| Column | Unit | Meaning |
|---|---|---|
| `stream` | text | Which camera. |
| `fps` | frames/s | Frames received from ROS for this camera in the last interval. |
| `ros_cb_pct` | % core | CPU inside **your ROS callback** (numpy convert + push into GStreamer). Exact per camera. |
| `ros_rx_pct` | % core | CPU ROS spends **receiving/deserializing** the message before your callback runs. **Estimate**: it is not measurable per camera, so the ROS thread's remaining CPU is shared out by fps. |
| `conv_enc_pct` | % core | The one GStreamer thread per camera: RGB to I420 conversion + encoder main thread + RTP packaging + hand-off to the tee. The "head chef". |
| `enc_wrk_pct` | % core | The encoder's own **worker threads** (x264/libvpx pool, about 14 per camera). The heavy compression work. The "line cooks". Exact per camera. |
| `send_pct` | % core | CPU sending this camera's RTP/SRTP/UDP packets to all its receivers. Equals the sum of this stream's rows in `receivers.csv`. |
| `total_pct` | % core | `ros_cb + ros_rx + conv_enc + enc_wrk + send`. |
| `ms_per_frame` | ms | CPU time per frame: `total_pct / 100 / fps * 1000`. Blank when `fps < 0.5`. |

Reading it:
- **Encode cost = `conv_enc_pct + enc_wrk_pct`.** Neither alone is the cost.
- `conv_enc_pct` is the serial part (one thread). If it nears 100, frames queue up
  and latency grows. `enc_wrk_pct` is the part that scales with the encoder's
  thread count.
- `ros_cb_pct` + `ros_rx_pct` is everything ROS costs you per camera.

## `*_receivers.csv`

| Column | Unit | Meaning |
|---|---|---|
| `stream` | text | Camera the receiver is attached to. |
| `receiver` | text | One connected browser, e.g. `browser_mwzmvkzx`. |
| `send_pct` | % core | CPU spent pushing this camera to this receiver. |
| `ms_per_frame` | ms | `send_pct` per ROS frame of that camera. Blank when `fps < 0.5`. |

Adding receivers adds rows here; the encoder cost in `streams.csv` does not grow,
because there is one encoder per camera shared by all receivers.

## `*_shared.csv`

CPU that is not tied to one camera.

| Column | Unit | Meaning |
|---|---|---|
| `bucket` | text | Name of a thread group (see below). |
| `threads` | count | How many OS threads are in that group. |
| `cpu_pct` | % core | Combined CPU of those threads. |

### Summary rows (names wrapped in `__`)

| `bucket` | Meaning |
|---|---|
| `__process_total__` | Whole sender process. `threads` = total thread count. |
| `__attributed__` | The part assigned to a camera: ROS thread + conv_enc + enc_wrk + send. |
| `__unattributed__` | `process_total - attributed`. Equals the sum of the named buckets below. |

### Thread-group rows

A bucket is a set of threads filed under one label by the thread's name.

| `bucket` | What it is |
|---|---|
| `ROS/DDS transport` | ROS 2 middleware network threads. |
| `DTLS / SCTP` | WebRTC encryption (DTLS/SRTP) and data-channel (SCTP) threads. |
| `RTP session / RTX / RTCP` | RTP session, retransmission (NACK/RTX) and feedback threads. |
| `GStreamer queues / appsrc` | Threads moving data between GStreamer elements. |
| `ICE receive (libnice)` | Connection setup and keep-alive with the browser. |
| `GLib main loop` | Dispatches GStreamer bus messages and webrtcbin signals. |
| `main thread (asyncio/signaling)` | Python main thread: WebSocket signaling and clock sync. |
| `monitor export` | The sender thread that writes the file this monitor reads. |
| `libvpx workers` | VP8/VP9 encoder workers not tied to a camera. |
| `GStreamer/WebRTC internals` | Other GStreamer/webrtcbin threads not matched above. |
| `python (unnamed thread)` | Python threads without a name. |

Any other value is a raw thread name the monitor did not recognise (for example
`dconf worker`); these are normally near 0%.

## Caveats

- Per-camera values are measured from the OS (`/proc`) except `ros_cb_pct`
  (timed inside the callback) and `ros_rx_pct` (estimated, see above).
- A thread that exits between samples drops out of the bucket rows, but is still
  counted in `__process_total__`, so `__unattributed__` can briefly include it.
- The first sample after the monitor starts is skipped (it needs two readings to
  compute a rate).
