"""SCARA XiangQi robot controller.

Two ways to use this file:

* Imported by the match/vision script: importing has NO side effects (no serial
  port is opened, the vision script is not imported, no thread is started).
      import robot_controller as rc
      robot = rc.get_controller(); robot.connect()
      robot.begin_match()                      # when a "vs ROBOT" match starts
      worker = rc.start_robot_thread(vision=vs)  # executes vs.move_queue
      ...
      worker.stop(); robot.close()

* Run directly for standalone testing (no camera or match needed):
      python robot_controller.py                    # interactive menu
      python robot_controller.py --mock board       # reachability of all cells
      python robot_controller.py --mock             # session, then cellmove
      python robot_controller.py --port /dev/ttyACM0 ready
  Run `python robot_controller.py help` for all commands.
"""
from __future__ import annotations

import argparse
import atexit
import importlib
import logging
import math
import queue
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

log = logging.getLogger("robot")

# =============================================================================
# 1. HARDWARE / GEOMETRY SETTINGS (values unchanged from the original script)
# =============================================================================
SERIAL_PORT = "/dev/ttyACM1"  # e.g. "COM3" on Windows
BAUD_RATE = 115200

# Arm lengths (mm)
L1 = 225.0
L2 = 145.0

# Degrees -> motor steps (1/16 microstepping)
STEPS_PER_DEG_J1 = 10.7  # measured with the camera: 400 steps = 37.35 degrees
STEPS_PER_DEG_J2 = 3200.0 / 360.0

# Z axis positions (steps)
Z_UP = 0        # safe, raised
Z_DOWN = 6000   # lowered to grip a piece

# Real board position (mm) relative to the robot home origin (0, 0)
BOARD_ORIGIN_X = 150.0   # X of the a0 corner cell
BOARD_ORIGIN_Y = -180.0  # Y of the a0 corner cell
CELL_SIZE_MM = 40.0      # real size of one board cell
GRAVEYARD_POS = (100.0, -250.0)  # where captured pieces go (not used automatically)

SAFE_ZONE_POS = (150.0, 0.0)  # parked here after a move so the camera sees the board

# --- How board (row, col) maps to robot (X, Y). Defaults = original behaviour.
# ROW_AXIS "x": row -> X, col -> Y.   "y": row -> Y, col -> X.
# ROW_SIGN / COL_SIGN: use -1.0 to count a direction the other way.
ROW_AXIS = "x"
ROW_SIGN = 1.0
COL_SIGN = 1.0

# =============================================================================
# 2. SERIAL / TIMING SETTINGS
# =============================================================================
SERIAL_READ_POLL_S = 0.25      # one readline() waits at most this long
BOOT_TIMEOUT_S = 6.0           # wait for SCARA_ROBOT_READY after opening the port
DEFAULT_COMMAND_TIMEOUT_S = 5.0
SERVO_TIMEOUT_S = 10.0         # firmware sweep takes about 2.7 s
MOVE_TIMEOUT_S = 60.0          # Z_DOWN alone is ~8.4 s at the default step speed
HOME_TIMEOUT_S = 180.0         # worst case is roughly 45 s
GRIP_SETTLE_S = 0.2            # pause after closing/opening the gripper

DEFAULT_INO_PATH = Path(__file__).with_name("SCARA_GRBL_TEST_V01") / "SCARA_GRBL_TEST_V01.ino"
DEFAULT_FQBN = "arduino:avr:uno"
VISION_MODULE = "xiangqi_detect"  # imported lazily, only when it is really needed


class RobotError(RuntimeError):
    """Any robot/serial failure."""


class RobotTimeout(RobotError):
    """The Arduino did not answer in time."""


class RobotUnreachable(RobotError):
    """A target is outside the SCARA reach."""


# =============================================================================
# 3. KINEMATICS AND BOARD MAPPING (pure maths, no hardware)
# =============================================================================
def inverse_kinematics(x, y, warn=True):
    """Return (j1_steps, j2_steps), or (None, None) if (x, y) is unreachable."""
    d = math.sqrt(x ** 2 + y ** 2)
    if d > (L1 + L2) or d < abs(L1 - L2):
        if warn:
            log.warning("Target (%.1f, %.1f) is outside the SCARA reach.", x, y)
        return None, None

    cos_j2 = (x ** 2 + y ** 2 - L1 ** 2 - L2 ** 2) / (2 * L1 * L2)
    cos_j2 = max(-1.0, min(1.0, cos_j2))

    j2_rad = math.acos(cos_j2)
    alpha = math.atan2(y, x)
    beta = math.atan2(L2 * math.sin(j2_rad), L1 + L2 * math.cos(j2_rad))
    j1_rad = alpha - beta

    j1_st = int(math.degrees(j1_rad) * STEPS_PER_DEG_J1)
    j2_st = int(math.degrees(j2_rad) * STEPS_PER_DEG_J2)
    return j1_st, j2_st


def grid_to_mm(row, col):
    """Board indices (row 0..9, col 0..8) -> robot coordinates (mm).

    Default: row moves along X and col along Y (original behaviour). Change
    ROW_AXIS / ROW_SIGN / COL_SIGN at the top of the file if the board is
    mounted differently.
    """
    along_row = ROW_SIGN * row * CELL_SIZE_MM
    along_col = COL_SIGN * col * CELL_SIZE_MM
    if ROW_AXIS == "x":
        return BOARD_ORIGIN_X + along_row, BOARD_ORIGIN_Y + along_col
    if ROW_AXIS == "y":
        return BOARD_ORIGIN_X + along_col, BOARD_ORIGIN_Y + along_row
    raise ValueError("ROW_AXIS must be 'x' or 'y'")


def reachability_report():
    """List which of the 90 board points (plus graveyard/safe zone) the arm can reach."""
    rows = []
    for r in range(10):
        for c in range(9):
            x, y = grid_to_mm(r, c)
            rows.append((f"cell r{r} c{c}", x, y, inverse_kinematics(x, y, warn=False)[0] is not None))
    for name, (x, y) in (("graveyard", GRAVEYARD_POS), ("safe zone", SAFE_ZONE_POS)):
        rows.append((name, x, y, inverse_kinematics(x, y, warn=False)[0] is not None))
    return rows


# =============================================================================
# 4. SIMULATED ARDUINO (for --mock and tests; mirrors the firmware protocol)
# =============================================================================
class MockSerial:
    """Minimal stand-in for serial.Serial that behaves like the firmware."""

    def __init__(self, silent=False):
        self.is_open = True
        self.silent = silent  # True = never answer (to test timeouts)
        self.timeout = SERIAL_READ_POLL_S
        self.j1 = self.j2 = self.z = 0
        self.servo = 0
        self.home_errors = []
        self.log = []  # every command received
        self._out = [b"SCARA_ROBOT_READY\n"]

    def flush(self):
        pass

    def close(self):
        self.is_open = False

    def write(self, data):
        for line in data.decode().splitlines():
            cmd = line.strip().upper()
            if not cmd:
                continue
            self.log.append(cmd)
            if not self.silent:
                self._reply(cmd)
        return len(data)

    def readline(self):
        if self._out:
            return self._out.pop(0)
        time.sleep(min(self.timeout, 0.01))
        return b""

    @property
    def in_waiting(self):
        return len(self._out)

    def _say(self, text):
        self._out.append(text.encode() + b"\n")

    def _reply(self, cmd):
        if cmd in ("HOME", "$H"):
            for name in ("Z", "J1", "J2"):
                self._say(f"Homing {name}...")
                if name in self.home_errors:
                    self._say(f"ERR HOME {name} seek timeout")
                elif name == "Z":
                    self.z = 0
                elif name == "J1":
                    self.j1 = 0
                else:
                    self.j2 = 0
            self._say("Homing Complete")
            self._say("ok")
        elif cmd in ("E1", "E0"):
            self._say("ok ENABLE" if cmd == "E1" else "ok DISABLE")
        elif cmd in ("OPEN", "CLOSE"):
            self.servo = 180 if cmd == "OPEN" else 0
            self._say(f"ok {cmd}")
        elif cmd.startswith("MOVE"):
            try:
                j1, j2, z = (int(v) for v in cmd.split()[1:])
            except ValueError:
                self._say("ERR MOVE usage: MOVE <j1> <j2> <z>")
                return
            self.j1, self.j2, self.z = j1, j2, z
            self._say("ok")
        # The original firmware does not reply to unknown commands.


# =============================================================================
# 5. ROBOT CONTROLLER
# =============================================================================
class RobotController:
    """Owns the serial port. Thread-safe: one command at a time."""

    def __init__(self, port=SERIAL_PORT, baud=BAUD_RATE, mock=False):
        self.port = port
        self.baud = baud
        self.mock = mock
        self._serial = None
        self._lock = threading.RLock()
        self.homed = False
        self._faulted = False

    # ---- connection ---------------------------------------------------------
    @property
    def connected(self):
        return self._serial is not None and self._serial.is_open

    def connect(self):
        """Open the port and wait for the startup banner; no firmware is flashed."""
        with self._lock:
            if self._faulted:
                raise RobotError("Serial state is uncertain. Inspect the robot and "
                                 "restart the controller before reconnecting.")
            if self.connected:
                return
            self._open_port()
            try:
                self._wait_for_boot()
            except (RobotError, OSError):
                self.close()
                raise
            log.info("Startup banner received on %s; home before moving.", self.port)

    def close(self):
        with self._lock:
            ser, self._serial = self._serial, None
            self.homed = False
            if ser is not None:
                try:
                    ser.close()
                except OSError as exc:
                    log.warning("Error closing serial port: %s", exc)
                else:
                    log.info("Serial port closed.")

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc_info):
        self.close()

    def _abort_connection(self):
        self._faulted = True
        self.close()

    def _open_port(self):
        if self.mock:
            self._serial = MockSerial()
            return
        try:
            import serial  # pyserial; imported here so the module works without it
        except ImportError as exc:
            raise RobotError("pyserial is not installed (pip install pyserial).") from exc
        try:
            # Opening the port resets an Arduino Uno, so we wait for READY below.
            self._serial = serial.Serial(self.port, self.baud, timeout=SERIAL_READ_POLL_S,
                                         write_timeout=2)
        except (OSError, ValueError) as exc:
            raise RobotError(f"Cannot open serial port {self.port}: {exc}") from exc

    def _wait_for_boot(self):
        """Require the startup banner; it does not identify a firmware version."""
        deadline = time.monotonic() + BOOT_TIMEOUT_S
        while time.monotonic() < deadline:
            line = self._serial.readline().decode("ascii", "replace").strip()
            if "SCARA_ROBOT_READY" in line:
                return
        raise RobotTimeout("Arduino startup banner not received; check the port, "
                           "firmware and connection. No commands were sent.")

    # ---- low-level commands -------------------------------------------------
    @staticmethod
    def _timeout_for(command):
        name = command.split(None, 1)[0].upper()
        if name in ("HOME", "$H"):
            return HOME_TIMEOUT_S
        if name == "MOVE":
            return MOVE_TIMEOUT_S
        if name in ("OPEN", "CLOSE"):
            return SERVO_TIMEOUT_S
        return DEFAULT_COMMAND_TIMEOUT_S

    def send(self, command, timeout=None):
        """Send a supported command and check its entire response."""
        with self._lock:
            if not self.connected:
                raise RobotError("Robot is not connected (call connect() first).")
            command = command.strip().upper()
            parts = command.split()
            name = parts[0] if parts else ""
            if name == "MOVE":
                if (len(parts) != 4 or
                        any(not re.fullmatch(r"[+-]?[0-9]+", p) for p in parts[1:]) or
                        any(not -(2**31) <= int(p) < 2**31 for p in parts[1:])):
                    raise RobotError("MOVE requires exactly three signed 32-bit step values.")
                if not self.homed:
                    raise RobotError("Robot is not homed; send HOME before MOVE.")
                command = " ".join(parts)
            elif name not in ("HOME", "$H", "OPEN", "CLOSE", "E1", "E0") or len(parts) != 1:
                raise RobotError(f"Unsupported firmware command: {command}")
            is_home = name in ("HOME", "$H")
            if is_home:
                self.homed = False
            timeout = self._timeout_for(command) if timeout is None else timeout
            ser = self._serial
            try:
                if ser.in_waiting:
                    pending = ser.readline().decode("ascii", "replace").strip()
                    self._abort_connection()
                    raise RobotError(f"Unexpected pending serial output: {pending!r}. "
                                     "Position is unknown; inspect the robot before reconnecting.")
                log.debug("-> %s", command)
                data = (command + "\n").encode("ascii")
                if ser.write(data) != len(data):
                    self._abort_connection()
                    raise RobotError("Incomplete serial write; position is unknown.")
            except OSError as exc:
                self._abort_connection()
                raise RobotError(f"Serial write failed: {exc}") from exc

            deadline = time.monotonic() + timeout
            errors = []
            home_progress = []
            while True:
                if time.monotonic() > deadline:
                    self._abort_connection()
                    details = f" Reported errors: {'; '.join(errors)}." if errors else ""
                    raise RobotTimeout(f"No reply to '{command}' within {timeout:.0f} s; "
                                       "port closed. The robot may still be moving; "
                                       f"inspect it before reconnecting and re-homing.{details}")
                try:
                    raw = ser.readline()
                except OSError as exc:
                    self._abort_connection()
                    raise RobotError(f"Serial read failed: {exc}") from exc
                line = raw.decode("ascii", "replace").strip()
                if not line:
                    continue
                lowered = line.lower()
                log.debug("<- %s", line)
                if line == "SCARA_ROBOT_READY":
                    self._abort_connection()
                    raise RobotError("Arduino reset during a command; position is unknown.")
                if lowered == "ok" or lowered.startswith("ok "):
                    if errors:
                        self.homed = False
                        raise RobotError(f"Arduino reported: {'; '.join(errors)}")
                    if is_home:
                        expected = ["Homing Z...", "Homing J1...", "Homing J2...", "Homing Complete"]
                        if home_progress != expected:
                            self._abort_connection()
                            raise RobotError("Incomplete HOME response; position is unknown.")
                        self.homed = True
                    return line
                if lowered.startswith("err"):
                    errors.append(line)
                    self.homed = False
                    log.error("Arduino reported %s; waiting for the command to finish.", line)
                    continue
                if is_home and line.startswith("Homing "):
                    home_progress.append(line)
                log.info("[arduino] %s", line)

    def status(self):
        """Return local controller state, not measured firmware or physical state."""
        return {"connected": self.connected, "homed_in_this_connection": self.homed}

    def home(self):
        self.send("HOME")

    def servo_open(self):
        """Sweep the servo 0 -> 180 (release the piece)."""
        self.send("OPEN")

    def servo_close(self):
        """Sweep the servo 180 -> 0 (grip the piece)."""
        self.send("CLOSE")

    def send_move_cmd(self, j1_st, j2_st, z_st):
        self.send(f"MOVE {int(j1_st)} {int(j2_st)} {int(z_st)}")

    def move_to_xy(self, x, y, z_st=Z_UP):
        j1_st, j2_st = inverse_kinematics(x, y)
        if j1_st is None or j2_st is None:
            raise RobotUnreachable(f"Target ({x:.1f}, {y:.1f}) is outside the SCARA reach.")
        self.send_move_cmd(j1_st, j2_st, z_st)

    # ---- match / session ----------------------------------------------------
    def begin_match(self, go_to_safe_zone=True, drain_queue=None):
        """Call when a "vs ROBOT" match starts: re-home and reset tracked coordinates.

        drain_queue: optional queue (e.g. vs.move_queue) whose stale moves from
        an earlier game are discarded.
        """
        if drain_queue is not None:
            while True:
                try:
                    drain_queue.get_nowait()
                except queue.Empty:
                    break
        log.info("Starting robot session (homing)...")
        self.home()
        if go_to_safe_zone:
            self.go_to_safe_zone()
        log.info("Robot session ready.")

    def go_to_safe_zone(self):
        self.move_to_xy(SAFE_ZONE_POS[0], SAFE_ZONE_POS[1], Z_UP)
        self.servo_open()

    # ---- pick and place -----------------------------------------------------
    def pick_and_place(self, start_xy, end_xy):
        """Grip at start_xy, carry, release at end_xy (all reachability checked first)."""
        for name, point in (("start", start_xy), ("end", end_xy)):
            if inverse_kinematics(*point, warn=False)[0] is None:
                raise RobotUnreachable(f"The {name} point {point} is outside the SCARA reach; "
                                       "nothing was moved.")
        self.move_to_xy(start_xy[0], start_xy[1], Z_UP)
        self.servo_open()

        self.move_to_xy(start_xy[0], start_xy[1], Z_DOWN)
        self.servo_close()
        time.sleep(GRIP_SETTLE_S)

        self.move_to_xy(start_xy[0], start_xy[1], Z_UP)
        self.move_to_xy(end_xy[0], end_xy[1], Z_UP)

        self.move_to_xy(end_xy[0], end_xy[1], Z_DOWN)
        self.servo_open()
        time.sleep(GRIP_SETTLE_S)

        self.move_to_xy(end_xy[0], end_xy[1], Z_UP)

    def move_piece_cells(self, r1, c1, r2, c2):
        """Pick the piece on board cell (r1, c1) and place it on (r2, c2)."""
        self.pick_and_place(grid_to_mm(r1, c1), grid_to_mm(r2, c2))
        self.go_to_safe_zone()

# =============================================================================
# 6. FIRMWARE FLASHING (only when explicitly requested)
# =============================================================================
def flash_firmware(ino_path=DEFAULT_INO_PATH, port=SERIAL_PORT, fqbn=DEFAULT_FQBN,
                   cli="arduino-cli", timeout=600):
    """Compile and upload the sketch with arduino-cli. Never called automatically.

    Needs: arduino-cli installed, `arduino-cli core install arduino:avr`, and the
    serial port closed. Normal matches do not need this: the firmware stays in
    the Arduino's flash across power cycles.
    """
    exe = shutil.which(cli)
    if exe is None:
        raise RobotError("arduino-cli was not found on PATH.")
    ino = Path(ino_path).resolve()
    if not ino.is_file():
        raise RobotError(f"Sketch not found: {ino}")
    with tempfile.TemporaryDirectory() as tmp:
        sketch_dir = Path(tmp) / ino.stem  # arduino-cli needs folder name == sketch name
        sketch_dir.mkdir()
        shutil.copy(ino, sketch_dir / ino.name)
        command = [exe, "compile", "--upload", "-p", port, "--fqbn", fqbn, str(sketch_dir)]
        log.info("Running: %s", " ".join(command))
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise RobotError("arduino-cli timed out.") from exc
    if result.returncode != 0:
        raise RobotError(f"arduino-cli failed:\n{result.stdout}\n{result.stderr}")
    log.info("Firmware uploaded.")


# =============================================================================
# 7. EXECUTION LOOP / BACKGROUND THREAD (used by the match script)
# =============================================================================
def _import_vision():
    return importlib.import_module(VISION_MODULE)


def execute_move(controller, vision, uci_move):
    """Convert a UCI move with vision.uci_to_coords and move the piece."""
    coords = vision.uci_to_coords(uci_move)
    if not coords or coords[0] is None or coords[1] is None:
        raise RobotError(f"Cannot convert move '{uci_move}' to board cells.")
    (r1, c1), (r2, c2) = coords
    controller.move_piece_cells(r1, c1, r2, c2)


def run_execution_loop(vision=None, controller=None, stop_event=None, poll_s=0.1):
    """Take moves from vision.move_queue and perform them until stop_event is set."""
    vision = vision or _import_vision()
    controller = controller or get_controller()
    stop_event = stop_event or threading.Event()
    last_executed_move = None

    while not stop_event.is_set():
        try:
            best_move = vision.move_queue.get(timeout=poll_s)
        except queue.Empty:
            continue
        if best_move == last_executed_move:
            continue
        log.info("[ROBOT EXECUTOR] Moving for: %s", best_move)
        try:
            execute_move(controller, vision, best_move)
        except RobotError as exc:
            log.error("[ROBOT EXECUTOR] Move %s failed: %s", best_move, exc)
            stop_event.set()
            break
        except Exception:
            log.exception("[ROBOT EXECUTOR] Unexpected error during %s", best_move)
            stop_event.set()
            break
        else:
            last_executed_move = best_move
            log.info("[ROBOT EXECUTOR] Move complete.")


class RobotWorker:
    """Runs run_execution_loop in a background thread with a clean stop()."""

    def __init__(self, vision=None, controller=None):
        self.vision = vision
        self.controller = controller
        self.stop_event = threading.Event()
        self.thread = None

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = threading.Thread(
            target=run_execution_loop, name="robot-executor", daemon=True,
            kwargs=dict(vision=self.vision, controller=self.controller,
                        stop_event=self.stop_event))
        self.thread.start()

    def stop(self, timeout=MOVE_TIMEOUT_S * 2):
        """Ask the loop to stop; the move in progress (if any) is finished first."""
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout)
            if self.thread.is_alive():
                log.warning("Robot thread did not stop within %.0f s.", timeout)


def start_robot_thread(vision=None, controller=None):
    worker = RobotWorker(vision, controller)
    worker.start()
    return worker


# =============================================================================
# 8. BACKWARD-COMPATIBLE MODULE-LEVEL FUNCTIONS
# =============================================================================
_default_controller: Optional[RobotController] = None


def get_controller(port=SERIAL_PORT, baud=BAUD_RATE, mock=False):
    """Shared controller. It is created here but NOT connected."""
    global _default_controller
    if _default_controller is None:
        _default_controller = RobotController(port, baud, mock)
        atexit.register(_default_controller.close)
    return _default_controller


def send_raw_cmd(cmd_str):
    return get_controller().send(cmd_str)


def servo_open():
    get_controller().servo_open()


def servo_close():
    get_controller().servo_close()


def send_move_cmd(j1_st, j2_st, z_st):
    get_controller().send_move_cmd(j1_st, j2_st, z_st)


def move_to_xy(x, y, z_st=Z_UP):
    get_controller().move_to_xy(x, y, z_st)


def pick_and_place(start_xy, end_xy):
    get_controller().pick_and_place(start_xy, end_xy)


def robot_execution_loop():
    """Original entry point: connect (if needed) and run until interrupted."""
    controller = get_controller()
    controller.connect()
    run_execution_loop(controller=controller)


# =============================================================================
# 9. STANDALONE TEST MODE
# =============================================================================
HELP_TEXT = """Commands (no hardware needed for: ik, board, help):
  ready                     show that the startup banner was received
  status                    show local connection and homing state (not physical position)
  home                      HOME (home all axes)
  session                   match start: home, reset state, go to safe zone
  open | close              servo sweep
  enable | disable          motor drivers on / off (E1 / E0)
  move J1 J2 Z              raw MOVE in steps
  xy X Y [down]             move to X,Y mm (Z up unless 'down')
  cell R C [down]           move above board cell (row 0..9, col 0..8)
  cellmove R1 C1 R2 C2      full pick-and-place between two board cells
  testmove UCI              like cellmove but uses the vision script's uci_to_coords
  safe                      go to the safe zone
  raw TEXT...               send a supported firmware command
  ik X Y                    show joint steps for X,Y mm
  board                     show which board cells the arm can reach
  run                       execute vs.move_queue until Ctrl+C
  flash                     compile+upload firmware with arduino-cli
  help | quit
"""

_NO_HARDWARE = {"ik", "board", "help", "flash", "quit", "exit"}


def execute_command(controller, tokens, out=print):
    """Run one standalone-test command. Returns False when the user asked to quit."""
    if not tokens:
        return True
    name, args = tokens[0].lower(), tokens[1:]
    try:
        if name in ("quit", "exit"):
            return False
        if name == "help":
            out(HELP_TEXT)
        elif name == "ik":
            x, y = float(args[0]), float(args[1])
            j1, j2 = inverse_kinematics(x, y)
            if j1 is None:
                out(f"({x}, {y}) is NOT reachable (reach {abs(L1 - L2):.0f}..{L1 + L2:.0f} mm).")
            else:
                out(f"({x}, {y}) -> j1={j1} steps ({j1 / STEPS_PER_DEG_J1:.1f} deg), "
                    f"j2={j2} steps ({j2 / STEPS_PER_DEG_J2:.1f} deg)")
        elif name == "board":
            rows = reachability_report()
            bad = [r for r in rows if not r[3]]
            for label, x, y, ok in rows:
                if not ok or label.startswith(("graveyard", "safe")):
                    out(f"{label:<14} ({x:7.1f}, {y:7.1f}) {'reachable' if ok else 'UNREACHABLE'}")
            out(f"{len(rows) - len(bad)} of {len(rows)} points reachable "
                f"(row axis={ROW_AXIS}, cell={CELL_SIZE_MM} mm, origin=({BOARD_ORIGIN_X}, {BOARD_ORIGIN_Y})).")
        elif name == "flash":
            controller.close()
            flash_firmware(port=controller.port)
            out("Firmware uploaded.")
        else:
            if not controller.connected:
                controller.connect()
            _hardware_command(controller, name, args, out)
    except (IndexError, ValueError) as exc:
        out(f"Bad arguments ({exc}). Type 'help'.")
    except RobotError as exc:
        out(f"ERROR: {exc}")
    return True


def _hardware_command(controller, name, args, out):
    z_of = lambda a: Z_DOWN if a and a[-1].lower() == "down" else Z_UP
    if name == "ready":
        out("Startup banner received; firmware version and current readiness are not verified.")
    elif name == "status":
        out(controller.status())
    elif name == "home":
        controller.home(); out("Homed.")
    elif name == "session":
        controller.begin_match(); out("Session ready.")
    elif name in ("open", "close"):
        getattr(controller, f"servo_{name}")(); out(f"{name} done.")
    elif name in ("enable", "disable"):
        out(controller.send("E1" if name == "enable" else "E0"))
    elif name == "move":
        controller.send_move_cmd(int(args[0]), int(args[1]), int(args[2])); out("Moved.")
    elif name == "xy":
        controller.move_to_xy(float(args[0]), float(args[1]), z_of(args[2:])); out("Moved.")
    elif name == "cell":
        x, y = grid_to_mm(int(args[0]), int(args[1]))
        out(f"cell -> ({x:.1f}, {y:.1f}) mm")
        controller.move_to_xy(x, y, z_of(args[2:])); out("Moved.")
    elif name == "cellmove":
        controller.move_piece_cells(*(int(a) for a in args[:4])); out("Move complete.")
    elif name == "testmove":
        execute_move(controller, _import_vision(), args[0]); out("Move complete.")
    elif name == "safe":
        controller.go_to_safe_zone(); out("At safe zone.")
    elif name == "raw":
        out(controller.send(" ".join(args)))
    elif name == "run":
        out("Executing move queue; press Ctrl+C to stop.")
        try:
            run_execution_loop(controller=controller)
        except KeyboardInterrupt:
            out("Stopped.")
    else:
        out(f"Unknown command '{name}'. Type 'help'.")


def repl(controller):
    print(HELP_TEXT)
    while True:
        try:
            line = input("robot> ")
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not execute_command(controller, shlex.split(line)):
            break


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Standalone SCARA robot tester. With no command, opens an interactive menu.",
        epilog="Put options BEFORE the command, e.g.: --mock cellmove 0 0 1 0")
    parser.add_argument("--port", default=SERIAL_PORT)
    parser.add_argument("--baud", type=int, default=BAUD_RATE)
    parser.add_argument("--mock", action="store_true",
                        help="use a simulated Arduino (no hardware)")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="see 'help'")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    controller = RobotController(args.port, args.baud, mock=args.mock)
    try:
        if args.command:
            execute_command(controller, args.command)
        else:
            repl(controller)
    finally:
        controller.close()


if __name__ == "__main__":
    main()
