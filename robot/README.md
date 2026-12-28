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
