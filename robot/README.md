# SCARA robot controller

The sketch at `SCARA_GRBL_TEST_V01/SCARA_GRBL_TEST_V01.ino` is the original
firmware supplied by the user. It runs from Arduino flash after power-up; it
does not need to be uploaded for each match. `robot_controller.py` can be
imported without connecting to hardware and has a standalone test menu.

**Important:** this controller is not yet connected to ChessAI's “vs ROBOT”
match option. The example below is an integration interface, not a feature
already wired into the app. Captures are not handled automatically.

## Firmware protocol and safety

The original firmware supports `HOME` (or `$H`), `OPEN`, `CLOSE`, `E1`, `E0`
and `MOVE <j1> <j2> <z>`. It prints `SCARA_ROBOT_READY` at startup, but has no
version query, `PING`, `STATUS`, `SESSION` or `ZERO` command. The controller's
`ready` and `status` menu entries describe only what Python has observed;
they are **not** a live device or physical-position check.

The original homing routine reports `ERR HOME ...` for a failed axis, but
continues homing the other axes and finally prints `ok` even after an error.
Python waits for that final response, reports any errors, and does not treat the
robot as homed if one occurred. The firmware itself does not prevent moves
after a failed home: Python rejects `MOVE` until a complete error-free `HOME`
response is observed on the current connection. Other serial programs can
bypass that Python check. A successful response does not prove that the arm
has not slipped or moved, or that its switches and wiring are working properly.

The firmware does not monitor limit switches during `MOVE`, enforce travel
limits, or provide an emergency-stop command. It disables the motors after
movement; an axis may move under load. A serial timeout or closing the port
does **not** guarantee the robot stops or resets: it may continue its current
command. Do not reconnect or send another command while it may be moving.
Keep the workspace clear, supervise all powered tests, and have a safe,
accessible way to remove motor power. Inspect and resolve any fault before
reconnecting and homing again. After an uncertain serial failure, the
controller blocks reconnecting in that instance; after inspecting the robot,
restart the controller before reconnecting. The worker stops on an error and
does not automatically move or open the gripper.

## Standalone testing

In the Pi terminal, from the repository root:

```bash
cd ~/chessai/robot
python robot_controller.py --mock board
python robot_controller.py --mock
```

In the mock menu, enter `session`, then `cellmove 0 0 0 1`, then `quit`.
Mock mode simulates serial responses; it cannot validate actual motion or
homing. For real use, install `pyserial` in the active virtual environment if
it is missing, choose the actual serial port, and start the menu:

```bash
python robot_controller.py --port /dev/ttyACM0
```

Replace `/dev/ttyACM0` with your Arduino's port. `ready` connects and waits for
the startup banner. Opening a serial port can reset some Arduino boards.
`home` physically homes all axes. `session` homes, then moves to the safe zone
and opens the gripper. Run a supervised `home` only when the physical setup is
safe; do not assume the safe-zone coordinates have been verified.

Use the **same menu session** for subsequent commands: closing and reopening
the port clears Python's homed state and may reset the board. A one-command
invocation such as `python robot_controller.py --mock cellmove ...` opens a new
connection without homing, so it is rejected.

## Integration interface

```python
import robot_controller as rc

robot = rc.get_controller()
robot.connect()  # waits for startup banner, no automatic firmware upload
# On starting a robot match, once the workspace is safe:
robot.begin_match(drain_queue=vs.move_queue)  # sends HOME, then parks
worker = rc.start_robot_thread(vision=vs, controller=robot)
# At the end, wait for the worker before closing:
worker.stop()
robot.close()
```

`begin_match` raises `RobotError` or `RobotTimeout` on failure and must succeed
before the worker starts. The worker stops on a move failure; the caller must
notice and handle it. `worker.stop()` requests a stop between moves, not an
emergency stop.

## Uploading firmware

Upload only if explicitly needed; fetching this repository does **not** change
the firmware already on the Arduino. With `arduino-cli`, the AVR core and
Arduino Servo library installed, close other serial users, confirm the board
type and port, then explicitly run:

```bash
python robot_controller.py --port /dev/ttyACM0 flash
```

Change the port if necessary. The helper uses `arduino:avr:uno` by default;
check that this matches your board. No firmware version can be detected through
the original protocol and there is no automatic flash option.

## Geometry checks

The original mapping is preserved: row increases X and column increases Y.
`ROW_AXIS`, `ROW_SIGN` and `COL_SIGN` make that mapping inspectable and
adjustable in `robot_controller.py`. The mathematical reach check currently
finds only 51 of 90 board points reachable using the supplied constants; it
does not check collisions, joint limits, calibration, or actual hardware.
Verify the board position and home pose before attempting physical moves.
`GRAVEYARD_POS` is retained but not used automatically.

## Live-camera position measurement (`live_position.py`)

`live_position.py` is a standalone helper. It is **not** imported by ChessAI's
game loop and does not change the ARUCO alignment or the 10x9 board detection.
It uses the **raw** camera view, the board's four 25.2 mm ARUCO markers (IDs
0-3, same dictionary as the game) as the ruler, and one extra marker (default
ID 10, same size) stuck on the gripper/end effector. It reuses `L1`, `L2` from
`robot_controller.py`. Pieces are located from the centre of the YOLO box on
the raw frame, using the detected class as-is (no colour guessing).

By default it downloads one snapshot from the running ChessAI
(`/api/vision/original_snapshot`), so the camera is not opened twice. Use
`--image file.jpg` for a saved image, or `--camera N` only while ChessAI is
stopped. Run from the `chessai` folder with the virtual environment active:

```bash
# 1. Robot parked at home (J1=0, J2=0), gripper marker visible to the camera
python robot/live_position.py sample --home
# 2. A second known pose, e.g. J1=30, J2=40 degrees (a third pose also checks for a mirror)
python robot/live_position.py sample --j1 30 --j2 40
# 3. Fit and save robot/live_calibration.json
python robot/live_position.py fit
# 4. Measure the robot marker and every piece (add --annotate out.jpg, --json)
python robot/live_position.py measure
```

`sample --home` prints the marker's position in the board frame and its
distance to each board marker. One pose cannot give the rotation; `fit` needs a
second pose, or one pose plus `--x-axis-deg` (the direction of robot +X in the
board frame). `fit` warns when samples disagree by more than 5 mm and refuses to
save above 15 mm unless `--force` is given. `clear` deletes the samples.
`robot/live_samples.json` and `robot/live_calibration.json` are git-ignored.

The Android app shows the same result under **Debug View -> menu -> Robot
Positions** (`GET /api/robot/live_positions`). It runs only when you tap
**Measure now**; it loads a second NCNN model (2 threads) on first use, so
expect a short slowdown of the live game during that one measurement.

**Limits (not verified on real hardware):** the lens is not calibrated, and all
points are treated as lying on the marker plane. Pieces and a marker above the
board shift sideways when the camera is not directly overhead, so mount the
gripper marker at roughly piece-centre height and check the accuracy yourself.
The home pose J1=0 / J2=0 is assumed to point along +X; the sample distances
and the reported fit error show whether that holds. Positions are not sent to
the robot automatically.
