# SCARA robot (Arduino firmware + Python controller)

| File | Purpose |
| --- | --- |
| `SCARA_GRBL_TEST_V01/SCARA_GRBL_TEST_V01.ino` | Arduino Uno firmware (stays in flash; no re-flash between matches) |
| `robot_controller.py` | Safe-to-import controller + standalone test tool |
| `test_robot_controller.py` | Tests that run without hardware (`python test_robot_controller.py`) |

## Use from the match script

```python
import robot_controller as rc

robot = rc.get_controller()          # does not open anything yet
robot.connect()                      # opens the port, checks firmware version
...
# when a "vs ROBOT" match starts:
robot.begin_match(drain_queue=vs.move_queue)   # SESSION: homes, resets tracked coordinates
worker = rc.start_robot_thread(vision=vs)      # executes vs.move_queue
...
# when the match ends / program exits:
worker.stop(); robot.close()
```

Firmware reply protocol: every command ends with one `ok ...` or `ERR ...` line.
Python raises `RobotError` for `ERR`, `RobotTimeout` for no reply (the port is
then closed, which also resets the Arduino, so reconnect and call `begin_match()`).

## Standalone testing

Options go **before** the command.

```bash
python robot_controller.py                          # interactive menu
python robot_controller.py --mock board             # which cells are reachable (no hardware)
python robot_controller.py ik 250 -100              # joint steps for X,Y (no hardware)
python robot_controller.py --mock cellmove 0 0 1 0  # full pick-and-place on a simulated Arduino
python robot_controller.py --port /dev/ttyACM0 ping
python robot_controller.py --port /dev/ttyACM0 session
python robot_controller.py --port /dev/ttyACM0 cell 4 4          # hover over a cell
```

First real-hardware run: `ping` -> `status` -> `session` (watch the arm) -> `cell` moves
with Z up -> only then `cellmove`.

## Flashing (only when you ask for it)

Needs `arduino-cli` and `arduino-cli core install arduino:avr`.

```bash
python robot_controller.py --port /dev/ttyACM0 flash
```

`--auto-flash` flashes only if the Arduino reports a firmware version different from
`EXPECTED_FIRMWARE`. Keep that constant and `FIRMWARE_VERSION` in the `.ino` in sync.

## Behaviour changes from the original (intentional)

* `MOVE` is refused until `HOME`/`SESSION`/`ZERO` ran (`REQUIRE_HOMED_FOR_MOVE`, firmware top).
* Bad `MOVE` arguments return `ERR` instead of silently moving to 0,0,0.
* A failed `HOME` returns `ERR` (not `ok`) and stops at the failing axis.
* `OPEN`/`CLOSE` sweep from the servo's current angle (same speed and end angles).
* Unreachable points raise an error before any motion (they used to be skipped, which
  could lower Z at the wrong place).
* New commands: `PING`, `STATUS`, `SESSION`, `ZERO`.

## Things to verify on the real robot

* With the current constants only about 51 of 90 board cells are reachable
  (`python robot_controller.py board`): the arm reaches 80-370 mm from its base, but the
  board spans 360 x 320 mm starting 150 mm out. Adjust `BOARD_ORIGIN_*`, `CELL_SIZE_MM`
  or `ROW_AXIS`/`ROW_SIGN`/`COL_SIGN` after measuring.
* The IK treats 0 steps as "both joints pointing along +X". That must match the pose at
  the limit switches, or every position will be offset.
* `GRAVEYARD_POS` is kept but nothing moves captured pieces yet.
* Motors are switched off after each move (as before); a heavy Z axis may sag.
* The firmware was not compiled or run here (no `arduino-cli`/hardware); only the Python
  side was tested against a simulated Arduino.
