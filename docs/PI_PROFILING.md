# Measuring ChessAI on the Raspberry Pi

These measurements must be collected on your own Pi with its real camera,
physical board and screen. The development environment cannot measure your Pi.
Profiling is **off by default** and adds timing, CSV writes, and roughly
one-second resource samples; these add overhead. Compare an ordinary run with
the profiled run if you need to quantify that overhead.

## 1. Prepare

1. Make sure your intended ChessAI branch is up to date on the Pi. First run
   `git status` in `~/chessai`; do not overwrite local edits. Resolve any Git
   warning before switching branches or pulling. Make sure the game, camera
   and Pikafish work normally.
2. Keep the phone or browser connected, and use your usual board, camera
   resolution, lighting, cooling and difficulty. Record those conditions and
   the Pi OS, power supply, model and engine versions in your report.
3. This procedure restarts the ChessAI game service and **ends its current
   game**. The separate remote controller remains running. The commands below
   assume the `chessai.service` described in `android_app/README.md` is set up.

## Start a measured session using the Android phone

The phone does not switch profiling on by itself. First prepare the Pi in a
terminal (directly on the Pi or over SSH); then use the phone to start
ChessAI. The phone and Pi must be able to connect over the local network.
The `chessai-control.service` and token must already be set up as described in
`android_app/README.md`. Stopping `chessai.service` below ends the current
game, but does not stop the separate controller.

1. In a terminal **on the Pi**, prepare a fresh output path and stop the game
   service:

```bash
cd ~/chessai
source .venv/bin/activate
mkdir -p ~/chessai-profiles
PROFILE_DIR="$HOME/chessai-profiles/$(date +%Y%m%d-%H%M%S)-$$"
echo "$PROFILE_DIR"
systemctl --user stop chessai.service
```

   Save the printed path. This creates only the parent folder, not the
   run-specific folder. The profiler creates that folder on startup and refuses
   to overwrite it if it already exists.

2. Check for another server before starting. This command should print no line:

```bash
ss -ltnp | grep ':5678 ' || echo "No listener found on port 5678"
```

   If a listener is shown, identify and stop that specific process before
   continuing. For example, stop an earlier manually launched ChessAI with
   Ctrl+C in its terminal. The phone's controller normally uses port 5679;
   it does not need to be stopped.

3. Tell the user service manager to enable profiling for the next start:

```bash
systemctl --user set-environment "CHESSAI_PROFILE_DIR=$PROFILE_DIR"
```

4. On the phone, open **Start / Stop ChessAI**, enter the controller token if
   requested, and tap **Start**. Wait for ChessAI to start. Do not start a
   second copy manually.

5. Back in the Pi terminal, check the service and that the profiler created its
   files:

```bash
systemctl --user status chessai.service --no-pager
ls -l "$PROFILE_DIR"
```

   The service should be active and the folder should contain `frames.csv`,
   `engine.csv`, `resources.csv` and `metadata.txt`. If not, do not assume
   recording is running: check the service status and the port, and resolve
   any startup error first. The service inherits its existing `ENGINE_PATH`.

6. Once the service is running, remove the setting from the service manager:

```bash
systemctl --user unset-environment CHESSAI_PROFILE_DIR
```

   The current process keeps profiling, but a later restart is unprofiled.
   If startup fails or you decide not to record, also run this command to
   avoid accidentally profiling a later start. Do not stop or restart ChessAI
   from the phone during this session.

`PROFILE_DIR` is a shell variable, so keep this terminal open for the commands
below. In a new terminal, restore it using the exact path printed above:

```bash
PROFILE_DIR="/home/jaden021204/chessai-profiles/PASTE-YOUR-RUN-FOLDER-HERE"
```

Alternatively, instead of using the phone's **Start** button in step 4, run
`systemctl --user start chessai.service` on the Pi after step 3 and continue
with steps 5 and 6.

If you normally run ChessAI manually instead of the service, stop any other
ChessAI instance first. In the Pi terminal, use the same `cd`, activation,
`mkdir`, and `PROFILE_DIR` commands above, then start with your actual engine
path, for example:

```bash
CHESSAI_PROFILE_DIR="$PROFILE_DIR" ENGINE_PATH="/full/path/to/pikafish" \
  python -m chessai.app --run_app
```

Leave that process running and use a second terminal for the remaining
commands; set `PROFILE_DIR` there to the exact path printed by the first
terminal.

## 2. Record gameplay

1. Start an Analyzer game in the web UI or Android app. Play normally, making
   moves and using hints so Pikafish actually handles requests.
2. The profiler skips 20 distinct processed camera captures for warm-up, then
   saves **1,000 distinct processed captures while a game is active**. A game
   ending pauses frame collection; starting another continues it. It can
   reprocess the same camera capture during normal operation, but records that
   capture only once. If processing is slower than the camera, intermediate
   captures are skipped.
3. In the Pi terminal, check progress:

   ```bash
   wc -l "$PROFILE_DIR/frames.csv"
   ```

   The line count includes the header: `1` means no frames saved yet, and
   **1001 means all 1,000 frames are saved** (with the default settings).
   There is no completion indicator in the phone app. Repeat the command to
   see progress; collection pauses if no unfinished Analyzer game is active.
   The default 20 warm-up frames are not written to this file.

   If it does not grow, check that the game is active, the camera works, and
   the service is running:

   ```bash
   systemctl --user status chessai.service --no-pager -l
   journalctl --user -u chessai.service -n 50 --no-pager
   ```

   The journal may be unavailable on some Pi setups; an empty journal does
   **not** by itself mean that recording failed. Check the CSV and service
   status instead. Engine and resource logging continue after 1,000 frames
   until ChessAI stops; see section 4 to stop and generate the report.

`frames.csv` records the associated camera capture, actual capture dimensions,
individual processing stages, whether homography updating was attempted and
whether a warp was applied. `engine.csv` records each legal-move or search
event separately, including errors; `resources.csv` records CPU, system
memory, swap, process-tree RSS, temperature, clock and throttle flags.
`metadata.txt` records the run settings. Records are flushed as they are
written; an interrupted run may be incomplete.

> **Performance changes:** the published board now needs the same result in
> at least 2 of the last 3 processed frames, so recovery trials include about
> one to two extra processed frames. Debug images (`debug_render_ms`) are
> rendered only while a client requested them within the last 2 seconds, and
> `board_render_ms` appears only when the board or hint changed, so those
> columns can be blank. Pikafish now stays running between calls. Re-measure
> on your Pi; these changes have not been benchmarked here.

## 3. Optional: repeatable detected-board recovery trials

This estimates **keypress-to-detected-board API response**, not the physical
hand-removal-to-screen time. Human reaction time, polling and the camera's
internal buffering make it unsuitable to prove the 300 ms screen target.
The trial program runs **on the same Pi**, using the same clock as the server.
Keep profiling enabled, use a steady board position, and don't make moves or
change its orientation during the trials.

1. With the hand absent and all pieces correctly detected, save a candidate
   reference. This command refuses to overwrite an existing reference:

   ```bash
   python -c 'import json,sys,urllib.request; d=json.load(urllib.request.urlopen("http://127.0.0.1:5678/api/vision/profile_board")); f=open(sys.argv[1],"x"); json.dump(d["board"],f,indent=2); f.close()' "$PROFILE_DIR/reference-board.json"
   cat "$PROFILE_DIR/reference-board.json"
   ```

2. **Independently verify every one of the 90 entries** against the physical
   board in the same orientation as Debug View. `""` is empty; `b` and `r`
   mean black and red, followed by `k` king, `a` advisor, `b` elephant, `n`
   horse, `r` rook, `c` cannon or `p` pawn. The saved detected array is only a
   candidate, not independent ground truth until you verify it. Fix
   `"$PROFILE_DIR/reference-board.json"` with a text editor if needed, or
   correct detection before proceeding.
3. Run 10 trials:

   ```bash
   python tools/recovery_probe.py --reference "$PROFILE_DIR/reference-board.json" \
     --output "$PROFILE_DIR/recovery.csv" --trials 10
   ```

   For each trial cover some pieces, wait for the displayed board to change,
   and press Enter. If the detector has not changed, the trial is marked
   `not_occluded`. Then remove your hand and immediately press Enter. The
   program waits up to 10 seconds for a complete 90-cell match from a capture
   whose **capture call started after the keypress**. A match, timeout or
   undetected occlusion is written to the CSV. Buffered camera frames may
   nonetheless be older than that capture call. API polling and screen refresh
   are different; this experiment adds load and does not determine screen
   latency. Never omit failed trials when reporting results.

For the actual hand-to-screen metric, record the board, hand and actual
display together with an independent high-frame-rate camera. Confirm the
display really changes during occlusion and returns to the independently
verified board; record both successful and failed trials. Identify the last
video frame where the hand still blocks the board and the first frame showing
the fully correct screen; use video timestamps and report frame-interval
uncertainty and any rolling-shutter or variable-frame-rate limitations.
At 240 recorded frames per second, one frame interval is about 4.17 ms.
This method measures the whole visible chain, including the web/Android
refresh interval (currently approximately one second), rather than assuming
the Pi-side canvas is already on screen.

## 4. Stop and summarize

After gameplay and any recovery trials, stop the profiling run and generate a
report. Stopping ChessAI ends the game. With the service:

```bash
systemctl --user stop chessai.service
python tools/profile_report.py "$PROFILE_DIR" > "$PROFILE_DIR/report.json"
cat "$PROFILE_DIR/report.json"
systemctl --user start chessai.service
```

The last command starts the normal, unprofiled service. For a manually
started application, stop it in its terminal instead and run the report
command in the other terminal. CSV output is already flushed.

The report includes counts, means, medians, 95th percentiles and maxima.
`complete` is false if fewer than 1,000 frames were recorded. If no engine
events occurred, there is no engine result. Missing firmware or resource
data are reported as inconclusive; check the CSV `errors` field and logs.
Sensor samples are restricted to the first recorded capture through the last
recorded canvas publication.

## 5. Interpret the numbers correctly

- **Capture:** `capture_read_ms` is the OpenCV read call, including driver
  wait and decoding/buffering; it is not isolated USB transfer time. Camera
  capture and processing overlap on separate threads.
- **Alignment:** `align_ms` covers ArUco detection, marker drawing and the
  warp. The existing code attempts to update homography about once per
  second, not on every frame; the attempt and warp counts are in the report.
- **YOLO:** `ncnn_extract_ms` is wall time around CPU-configured NCNN
  extraction, the closest available forward-pass measurement; it includes
  runtime overhead and scheduling. Preprocessing, input setup, output copying,
  postprocessing and overlays are listed separately. It is not a measurement
  of CPU cycles or pure mathematical computation.
- **Grid:** `grid_snap_ms` includes the mapping to the 90 positions and
  reshaping the board. Grid drawing is separate.
- **Pikafish:** `perft1` is legal-move generation, not all validation work.
  `search` is best-move calculation. The total includes validation, process
  startup/shutdown and lock wait; the UCI interval covers command to response.
  These happen per event, **not once per frame**. Both statistics include all
  logged events during the run, including game preparation.
- **GUI:** `board_render_ms` is creating and resizing the Pi-side image, not
  transmitting it, decoding it on Android, or showing it on a screen.
  `capture_start_to_canvas_ms` ends when that image is published in server
  memory. It excludes physical exposure, buffered-frame age, network, client
  refresh and screen presentation.
- **Pie chart:** `processing_pie_mean_ms` partitions mean **processing-thread
  wall time** into non-overlapping measured sections plus other processing.
  Use this only for that explicitly labeled pie chart. Do not add capture
  time, end-to-end time, or engine-event time to it; those overlap or have
  different frequencies. Determine the largest measured share instead of
  assuming YOLO is the bottleneck.
- **CPU, memory and temperature:** `system_used_gib` is total RAM minus
  available RAM, not just ChessAI's memory; process-tree RSS can count shared
  memory more than once. The 14 GB comparison uses **14,000,000,000 bytes**,
  about 13.04 GiB. Inspect swap use over time as well; the report gives its
  first-to-last sampled change when enough readings are available. Threshold messages
  describe only samples and cannot exclude short-lived peaks.
- **Throttling:** `get_throttled` current bits 1–3 indicate frequency capping,
  throttling or a soft temperature limit. Bits 16–19 are historical since
  boot and may predate the run; bit 0 and bit 16 indicate current and past
  undervoltage. Check the raw flags and investigate any active flag. Missing
  data or too few samples is inconclusive; a clock change alone can be normal
  power management. Even normal samples cannot rule out every transient.

Keep the raw CSVs, report and environmental conditions together. No result
from this tool proves all temperatures were under 80°C or that all physical
screen recovery times were under 300 ms.
