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

## Homing fails: check the limit switches

`ERR HOME J1 release timeout` means the firmware still read the J1 switch as
pressed after backing off 500 steps. `SWITCH_TEST` shows the switch levels
without moving anything. Close other programs using the port, then (from the
`chessai` folder; replace the port with yours, see `ls /dev/ttyACM*`):

```bash
arduino-cli compile --fqbn arduino:avr:uno robot/SWITCH_TEST
arduino-cli upload -p /dev/ttyACM0 --fqbn arduino:avr:uno robot/SWITCH_TEST
python -m serial.tools.miniterm /dev/ttyACM0 115200    # Ctrl+] to quit
```

A healthy normally-closed switch reads `released` when untouched and `PRESSED`
when held. Afterwards, restore the robot firmware:

```bash
arduino-cli compile --fqbn arduino:avr:uno robot/SCARA_GRBL_TEST_V01
arduino-cli upload -p /dev/ttyACM0 --fqbn arduino:avr:uno robot/SCARA_GRBL_TEST_V01
```

## Geometry checks

The original mapping is preserved: row increases X and column increases Y.
`ROW_AXIS`, `ROW_SIGN` and `COL_SIGN` make that mapping inspectable and
adjustable in `robot_controller.py`. The mathematical reach check currently
finds only 51 of 90 board points reachable using the supplied constants; it
does not check collisions, joint limits, calibration, or actual hardware.
Verify the board position and home pose before attempting physical moves.
`GRAVEYARD_POS` is retained but not used automatically.

## Live-camera position measurement (`live_position.py`)

A standalone helper. It is **not** imported by ChessAI's game loop. It reads the
**raw** camera view, uses the board's 25.2 mm ARUCO markers (IDs 0-3) as the
ruler, and turns each YOLO box centre into robot millimetres.

### Touch calibration (no gripper marker; recommended)

Use this if the camera cannot see a gripper marker over a wide range of poses.
With `watch` running (see below), in a second terminal:

```bash
U="--url http://127.0.0.1:8090/snapshot.jpg"
# 1. Put ONE piece on the board; aim the camera so it sees it and 2+ board markers
python robot/live_position.py $U see
# 2. WITHOUT moving the piece, jog so the gripper centre is exactly over it
#    (robot_controller.py: move J1 J2 0; lower Z to check), then record J1 J2
python robot/live_position.py touch --steps J1 J2
# 3. Repeat for 6 piece positions spread across the reachable board, then
python robot/live_position.py fit-touch --camera-height-mm 378 --piece-height-mm 9
python robot/live_position.py $U measure
```

`measure` then prints a `move J1 J2 0` line for each piece. Use it instead of
`xy`, because `robot_controller.py`'s `xy` assumes J2 = 0 steps is a straight arm.

Points are saved in `robot/live_touch.json`, so you can stop and continue later;
only `clear` deletes them. Home the robot at the start of every session, keep
the board fixed, and never push the arm by hand (steps are only counted).
If the fit error is large, check the arm's steps-per-degree with `turn` below.
J1 is set to the measured 10.7; J2 is still 3200/360 (about 2% below its
short-move measurement). After changing either value, run `clear` and redo the
calibration.

### Check steps per degree with the camera

Keep `watch` running and the board still. For J1 at least one board marker must
be visible at both ends (the camera turns with J1). For J2 the gripper marker
must be visible at both ends. Move only the joint being tested, and finish both
positions moving in the same direction to avoid gear/belt slack.

```bash
python robot/live_position.py --url http://127.0.0.1:8090/snapshot.jpg turn j1 --steps 200
python robot/live_position.py --url http://127.0.0.1:8090/snapshot.jpg turn j2 --steps 100
```

Repeat each three times; the results should agree closely.

### Gripper marker calibration

**Setup.** The camera is on robot link 1. Stick marker ID 10 on a stiff arm
sticking out from the end effector so the camera can see it. It must not turn or
bend relative to link 2. It does not need to be visible at home. Whether the
camera sees it depends on J2 only; J1 changes which part of the board is seen.

```bash
# Terminal A: ChessAI running (it provides the camera snapshot).
# Terminal B: python robot/robot_controller.py --port /dev/ttyACM0   (your port)
#             then: home, then: move 0 500 0      (J1 J2 Z in steps; keep Z at 0)
# Terminal C, once the arm has stopped:
python robot/live_position.py sample --steps 0 500
```

To watch the camera live while jogging the arm, run this in another terminal
(Ctrl+C stops it):

```bash
python robot/live_position.py --camera 0 watch     # omit --camera 0 if ChessAI is running
```

Open `http://127.0.0.1:8090` on the Pi, or `http://<pi-ip>:8090` from a phone or
laptop on the same trusted network (no password). Detected markers are outlined,
and the status is printed in the terminal too. While `watch` holds the camera,
record samples from its untouched snapshot instead of opening the camera again:

```bash
python robot/live_position.py --url http://127.0.0.1:8090/snapshot.jpg sample --steps 0 500
```

The same `--url` works with `measure`.

Repeat for 5 poses (minimum 3) where the camera sees marker 10 and at least 2
(better 3+) board markers. Make the J2 values clearly different (20 degrees,
about 180 steps, or more) and vary J1 too. Check each move cannot hit anything.
Then, with your own ruler measurements:

```bash
python robot/live_position.py fit --camera-height-mm 400 --marker-height-mm 60 \
    --piece-height-mm 15 --marker-offset-mm 30 45
python robot/live_position.py measure --annotate measured.jpg
```

- `--camera-height-mm`: lens to board surface. `--marker-height-mm` and
  `--piece-height-mm`: marker and piece top above the board. These correct the
  sideways shift of raised objects. Example values only.
- `--marker-offset-mm DX DY` (optional): gripper centre to marker centre. DX is
  outward along link 2, DY is to its left seen from above. Without it, `fit`
  solves the offset but assumes J2=0 means a perfectly straight arm. With it,
  `fit` also reports how far off J2 zero is. `robot_controller.py` does **not**
  correct that error yet.
- `fit` warns above 5 mm error and refuses to save above 15 mm (unless `--force`).
  `clear` deletes samples. Recalibrate if the board, camera or marker moves.

Pieces do not need marker 10: once calibrated, `measure` only needs board
markers. When marker 10 is visible it also reports the gripper position with the
displacement removed. Only pieces inside the current view are reported.

The Android app shows the result under **Debug View -> menu -> Robot Positions**
(**Measure now** only; it loads a second NCNN model on first use).

**Limits (not verified on real hardware):** the lens is not calibrated, the
camera is assumed to look straight down, and Z is assumed to stay at 0.
Positions are not sent to the robot automatically.
