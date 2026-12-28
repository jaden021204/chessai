import logging
import queue
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import robot_controller as rc


def mock_robot():
    robot = rc.RobotController(mock=True)
    robot.connect()
    return robot


class ImportTests(unittest.TestCase):
    def test_import_has_no_side_effects(self):
        code = ("import sys, robot_controller as rc;"
                "assert 'xiangqi_detect' not in sys.modules;"
                "assert 'serial' not in sys.modules;"
                "assert rc._default_controller is None")
        subprocess.run([sys.executable, "-c", code], check=True,
                       cwd=Path(__file__).parent, timeout=30)


class MathTests(unittest.TestCase):
    def test_original_constants_and_mapping(self):
        self.assertEqual((rc.L1, rc.L2, rc.Z_UP, rc.Z_DOWN), (225.0, 145.0, 0, 6000))
        self.assertEqual(rc.grid_to_mm(2, 3), (150.0 + 80.0, -180.0 + 120.0))

    def test_row_axis_is_configurable(self):
        with patch.object(rc, "ROW_AXIS", "y"):
            self.assertEqual(rc.grid_to_mm(2, 3), (150.0 + 120.0, -180.0 + 80.0))
        with patch.object(rc, "COL_SIGN", -1.0):
            self.assertEqual(rc.grid_to_mm(0, 1), (150.0, -220.0))

    def test_ik_round_trip_and_limits(self):
        j1, j2 = rc.inverse_kinematics(250.0, -100.0)
        a, b = j1 / rc.STEPS_PER_DEG_J1, j2 / rc.STEPS_PER_DEG_J2
        import math
        x = rc.L1 * math.cos(math.radians(a)) + rc.L2 * math.cos(math.radians(a + b))
        y = rc.L1 * math.sin(math.radians(a)) + rc.L2 * math.sin(math.radians(a + b))
        self.assertAlmostEqual(x, 250.0, delta=1.0)
        self.assertAlmostEqual(y, -100.0, delta=1.0)
        self.assertEqual(rc.inverse_kinematics(400.0, 0.0), (None, None))
        self.assertEqual(rc.inverse_kinematics(10.0, 0.0), (None, None))


class ControllerTests(unittest.TestCase):
    def test_connect_and_session_uses_home(self):
        robot = mock_robot()
        robot.begin_match()
        self.assertTrue(robot.homed)
        self.assertEqual(robot._serial.log[0], "HOME")
        robot.close()
        self.assertFalse(robot.connected)

    def test_python_rejects_move_before_home(self):
        robot = mock_robot()
        with self.assertRaisesRegex(rc.RobotError, "not homed"):
            robot.send_move_cmd(0, 0, 0)
        self.assertEqual(robot._serial.log, [])

    def test_home_error_then_ok_is_failure_and_fully_drained(self):
        robot = mock_robot()
        robot._serial.home_errors = ["Z", "J2"]
        with self.assertRaisesRegex(rc.RobotError, "ERR HOME Z.*ERR HOME J2"):
            robot.begin_match()
        self.assertFalse(robot.homed)
        self.assertEqual(robot._serial.log, ["HOME"])
        self.assertEqual(robot._serial.in_waiting, 0)
        with self.assertRaisesRegex(rc.RobotError, "not homed"):
            robot.send_move_cmd(0, 0, 0)

    def test_home_error_without_final_ok_times_out(self):
        robot = mock_robot()
        def partial(command):
            robot._serial._say("Homing Z...")
            robot._serial._say("ERR HOME Z seek timeout")
        robot._serial._reply = partial
        with self.assertRaises(rc.RobotTimeout):
            robot.send("HOME", timeout=0.05)
        self.assertFalse(robot.connected)
        self.assertFalse(robot.homed)

    def test_incomplete_home_response_rejected(self):
        robot = mock_robot()
        robot._serial._reply = lambda command: robot._serial._say("ok")
        with self.assertRaisesRegex(rc.RobotError, "Incomplete HOME"):
            robot.home()
        self.assertFalse(robot.connected)

    def test_unexpected_reset_invalidates_position(self):
        robot = mock_robot()
        robot.home()
        robot._serial._say("SCARA_ROBOT_READY")
        with self.assertRaisesRegex(rc.RobotError, "Unexpected pending"):
            robot.send_move_cmd(0, 0, 0)
        self.assertFalse(robot.homed)
        self.assertFalse(robot.connected)

    def test_unsupported_and_invalid_commands_never_sent(self):
        robot = mock_robot()
        for command in ("PING", "STATUS", "SESSION", "ZERO", "MOVE 0", "MOVE 0 0 999999999999"):
            with self.subTest(command=command), self.assertRaises(rc.RobotError):
                robot.send(command)
        self.assertEqual(robot._serial.log, [])

    def test_timeout_closes_port(self):
        robot = mock_robot()
        robot._serial.silent = True
        started = time.monotonic()
        with self.assertRaises(rc.RobotTimeout):
            robot.send("OPEN", timeout=0.3)
        self.assertLess(time.monotonic() - started, 2)
        self.assertFalse(robot.connected)
        with self.assertRaisesRegex(rc.RobotError, "restart the controller"):
            robot.connect()

    def test_partial_write_closes_and_blocks_reconnect(self):
        robot = mock_robot()
        with patch.object(robot._serial, "write", return_value=1):
            with self.assertRaisesRegex(rc.RobotError, "Incomplete serial write"):
                robot.send("OPEN")
        self.assertFalse(robot.connected)
        with self.assertRaisesRegex(rc.RobotError, "restart the controller"):
            robot.connect()

    def test_send_when_disconnected(self):
        with self.assertRaises(rc.RobotError):
            rc.RobotController(mock=True).send("OPEN")

    def test_pick_and_place_sequence(self):
        robot = mock_robot()
        robot.begin_match(go_to_safe_zone=False)
        with patch.object(rc, "GRIP_SETTLE_S", 0):
            robot.pick_and_place((200.0, -100.0), (250.0, -50.0))
        commands = robot._serial.log[1:]
        kinds = [c.split()[0] if c.startswith("MOVE") else c for c in commands]
        self.assertEqual(kinds, ["MOVE", "OPEN", "MOVE", "CLOSE", "MOVE", "MOVE",
                                 "MOVE", "OPEN", "MOVE"])
        zs = [int(c.split()[3]) for c in commands if c.startswith("MOVE")]
        self.assertEqual(zs, [0, rc.Z_DOWN, 0, 0, rc.Z_DOWN, 0])

    def test_unreachable_target_moves_nothing(self):
        robot = mock_robot()
        robot.begin_match(go_to_safe_zone=False)
        before = list(robot._serial.log)
        with self.assertRaises(rc.RobotUnreachable):
            robot.pick_and_place((200.0, -100.0), (900.0, 0.0))
        self.assertEqual(robot._serial.log, before)

    def test_begin_match_drains_stale_moves(self):
        robot = mock_robot()
        pending = queue.Queue()
        pending.put("a0a1")
        robot.begin_match(drain_queue=pending)
        self.assertTrue(pending.empty())


class FakeVision:
    def __init__(self):
        self.move_queue = queue.Queue()

    @staticmethod
    def uci_to_coords(move):
        return (0, 0), (1, 0)


class WorkerTests(unittest.TestCase):
    def test_worker_executes_queue_and_stops(self):
        robot = mock_robot()
        robot.begin_match()
        vision = FakeVision()
        vision.move_queue.put("a0a1")
        with patch.object(rc, "GRIP_SETTLE_S", 0):
            worker = rc.start_robot_thread(vision, robot)
            deadline = time.monotonic() + 5
            while vision.move_queue.qsize() or robot._serial.log[-1] != "OPEN":
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            worker.stop(5)
        self.assertFalse(worker.thread.is_alive())
        self.assertIn("CLOSE", robot._serial.log)

    def test_failed_move_stops_worker_without_recovery_motion(self):
        robot = mock_robot()
        vision = FakeVision()
        vision.move_queue.put("a0a1")
        with self.assertLogs("robot", level="ERROR"):
            worker = rc.start_robot_thread(vision, robot)
            worker.thread.join(2)
            self.assertFalse(worker.thread.is_alive())
            worker.stop(5)
        self.assertEqual(robot._serial.log, [])


class CliTests(unittest.TestCase):
    def run_cli(self, *tokens):
        lines = []
        robot = rc.RobotController(mock=True)
        rc.execute_command(robot, list(tokens), out=lines.append)
        robot.close()
        return "\n".join(map(str, lines))

    def test_ik_and_board_need_no_hardware(self):
        self.assertIn("j1=", self.run_cli("ik", "250", "-100"))
        self.assertIn("points reachable", self.run_cli("board"))

    def test_mock_session_then_cellmove(self):
        lines = []
        robot = rc.RobotController(mock=True)
        with patch.object(rc, "GRIP_SETTLE_S", 0):
            for tokens in (["ready"], ["session"], ["cellmove", "0", "0", "0", "1"]):
                rc.execute_command(robot, tokens, out=lines.append)
        self.assertIn("Move complete.", lines)
        self.assertTrue(any("Startup banner" in str(line) for line in lines))
        robot.close()

    def test_move_before_home_is_reported_not_raised(self):
        self.assertIn("not homed", self.run_cli("move", "0", "0", "0"))

    def test_bad_arguments_are_reported(self):
        self.assertIn("Bad arguments", self.run_cli("ik", "1"))


if __name__ == "__main__":
    logging.disable(logging.INFO)
    unittest.main()
