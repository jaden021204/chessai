import json
import math
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
from fastapi import HTTPException

from chessai import config, global_data
from chessai.routers import robot_position
from chessai.vision import live_locator as ll

REF = cv2.imread(str(ll.REPO_ROOT / config.REFERENCE_ARUCO_IMAGE_PATH))
_REF_MARKERS = ll.detect_markers(REF)
# Reference image scale for 25.2 mm markers, measured the same way as the code under test.
PX_PER_MM = np.mean([np.linalg.norm(c[(k + 1) % 4] - c[k])
                     for i, c in _REF_MARKERS.items() if i in ll.BOARD_MARKER_IDS
                     for k in range(4)]) / ll.MARKER_SIZE_MM
# Warp the 1250x1170 reference into a 1280x720 "camera" view (shrink + mild perspective).
CAMERA_H = np.array([[0.55, 0.05, 20.0], [0.0, 0.5, 10.0], [0.00002, 0.00001, 1.0]])


def scene(robot_center_ref_px=None):
    image = REF.copy()
    if robot_center_ref_px is not None:
        marker = cv2.aruco.generateImageMarker(
            cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_250), ll.DEFAULT_ROBOT_MARKER_ID, 99)
        x, y = (int(v) for v in robot_center_ref_px)
        image[y - 49:y + 50, x - 49:x + 50] = cv2.cvtColor(marker, cv2.COLOR_GRAY2BGR)
    return cv2.warpPerspective(image, CAMERA_H, (1280, 720), borderValue=(255, 255, 255))


def ref_px_to_board_mm(u, v):
    return (u - 25.0) / PX_PER_MM, -(v - 25.0) / PX_PER_MM


class FakeYolo:
    def __init__(self, ref_centers):
        self.ref_centers = ref_centers

    def detect(self, image):
        boxes, scores, classes = [], [], []
        for (u, v), cls in self.ref_centers:
            cx, cy, _ = CAMERA_H @ np.array([u, v, 1.0])
            w = CAMERA_H[2] @ np.array([u, v, 1.0])
            cx, cy = cx / w, cy / w
            boxes.append([cx - 20, cy - 20, cx + 20, cy + 20])
            scores.append(0.9)
            classes.append(cls)
        return np.array(boxes), np.array(scores), np.array(classes)


BASE = np.array([40.0, -360.0])  # robot base in board mm
TRUE_R = ll.rotation(25.0)
OFFSET = np.array([30.0, 45.0])  # gripper -> marker, link 2 frame
POSES = [(10, 40), (-20, 90), (35, 120), (60, 60), (0, 75)]


def arm_samples(poses=POSES, j2_error=0.0, mirror=False):
    flip = np.diag([1.0, -1.0]) if mirror else np.eye(2)
    rot = TRUE_R @ flip
    samples = []
    for j1, j2 in poses:
        link2 = ll.rotation(j1 + j2 + j2_error)
        marker = 225.0 * ll.rotation(j1)[:, 0] + link2 @ (np.array([145.0, 0.0]) + OFFSET)
        samples.append({"j1_deg": j1, "j2_deg": j2, "board_mm": np.linalg.solve(rot, marker) + BASE,
                        "nadir_mm": [0.0, 0.0], "axis_board": np.linalg.solve(rot, link2[:, 0])})
    return samples


class LayoutAndPlaneTests(unittest.TestCase):
    def test_layout_uses_marker_size_for_scale(self):
        layout = ll.reference_layout_mm(REF)
        side = np.linalg.norm(layout[0][1] - layout[0][0])
        self.assertAlmostEqual(side, 25.2, delta=0.3)
        self.assertGreater(layout[1][0][0], 250)  # marker 1 is far to the right

    def test_plane_fit_recovers_marker_size_and_positions(self):
        layout = ll.reference_layout_mm(REF)
        frame = scene((600, 500))
        markers = ll.detect_markers(frame)
        H, info = ll.fit_board_homography(markers, layout)
        self.assertEqual(info["markers_used"], [0, 1, 2, 3])
        self.assertLess(info["rms_mm"], 0.5)
        self.assertAlmostEqual(info["mean_marker_side_mm"], 25.2, delta=0.4)
        centre = ll.marker_center_board_mm(H, markers[ll.DEFAULT_ROBOT_MARKER_ID])
        expected = ref_px_to_board_mm(600, 500)
        np.testing.assert_allclose(centre, expected, atol=0.7)

    def test_too_few_markers_is_an_error(self):
        with self.assertRaises(ll.LiveLocatorError):
            ll.fit_board_homography({0: np.zeros((4, 2))}, ll.reference_layout_mm(REF))


class RobotMathTests(unittest.TestCase):
    def test_home_forward_kinematics(self):
        x, y = ll.forward_kinematics(0, 0)
        self.assertAlmostEqual(x, 370.0)
        self.assertAlmostEqual(y, 0.0)

    def test_fk_matches_robot_controller_ik(self):
        import sys
        sys.path.insert(0, str(ll.REPO_ROOT / "robot"))
        import robot_controller as rc
        self.assertEqual((rc.L1, rc.L2), (ll.DEFAULT_L1, ll.DEFAULT_L2))
        j1, j2 = rc.inverse_kinematics(250.0, 90.0)
        x, y = ll.forward_kinematics(j1 / rc.STEPS_PER_DEG_J1, j2 / rc.STEPS_PER_DEG_J2)
        self.assertAlmostEqual(x, 250.0, delta=1.0)
        self.assertAlmostEqual(y, 90.0, delta=1.0)

    def test_fit_solves_displaced_marker_and_base(self):
        fit = ll.fit_arm_calibration(arm_samples())
        self.assertLess(fit["rms_mm"], 1e-6)
        self.assertFalse(fit["mirrored"])
        np.testing.assert_allclose(fit["marker_offset_mm"], OFFSET, atol=1e-6)
        np.testing.assert_allclose(ll.robot_base_in_board(fit), BASE, atol=1e-6)

    def test_fit_finds_j2_zero_error_with_ruler_offset(self):
        fit = ll.fit_arm_calibration(arm_samples(j2_error=12.0), marker_offset_mm=OFFSET)
        self.assertAlmostEqual(fit["j2_zero_error_deg"], 12.0, places=5)
        np.testing.assert_allclose(ll.robot_base_in_board(fit), BASE, atol=1e-6)
        self.assertTrue(any("straight arm" in w for w in fit["warnings"]))

    def test_fit_handles_mirror(self):
        fit = ll.fit_arm_calibration(arm_samples(mirror=True))
        self.assertTrue(fit["mirrored"])
        self.assertLess(fit["rms_mm"], 1e-6)

    def test_fit_needs_three_different_poses(self):
        with self.assertRaises(ll.LiveLocatorError):
            ll.fit_arm_calibration(arm_samples()[:2])
        with self.assertRaises(ll.LiveLocatorError):
            ll.fit_arm_calibration(arm_samples(poses=[(0, 30), (20, 30), (40, 30), (60, 30)]))

    def test_wrong_angles_warn(self):
        samples = arm_samples()
        samples[0]["j1_deg"] += 15
        self.assertTrue(any("disagree" in w for w in ll.fit_arm_calibration(samples)["warnings"]))

    def test_height_correction(self):
        np.testing.assert_allclose(ll.correct_height([110, 0], [10, 0], 40, 400), [100, 0])
        np.testing.assert_allclose(ll.correct_height([110, 0], [10, 0], None, 400), [110, 0])
        with self.assertRaises(ll.LiveLocatorError):
            ll.correct_height([1, 1], [0, 0], 500, 400)

    def test_reachability(self):
        self.assertTrue(ll.is_reachable(370, 0))
        self.assertFalse(ll.is_reachable(371, 0))
        self.assertFalse(ll.is_reachable(50, 0))


class MeasureTests(unittest.TestCase):
    def setUp(self):
        self.layout = ll.reference_layout_mm(REF)
        self.frame = scene((600, 500))
        self.calibration = ll.build_calibration(
            {"R": np.eye(2), "t": [0.0, 0.0], "rms_mm": 0.0, "mirrored": False, "warnings": [],
             "marker_from_tip": [30.0, 0.0]},
            [], ll.DEFAULT_ROBOT_MARKER_ID, ll.DEFAULT_L1, ll.DEFAULT_L2)

    def test_pieces_use_class_directly_and_box_centre(self):
        yolo = FakeYolo([((400, 700), 11), ((800, 300), 4)])
        result = ll.measure(self.frame, self.layout, self.calibration, yolo, config.PIECE_DETECTION_CLASS_NAMES)
        labels = {p["label"] for p in result["pieces"]}
        self.assertEqual(labels, {"R_K", "B_K"})
        red = next(p for p in result["pieces"] if p["label"] == "R_K")
        np.testing.assert_allclose(red["board_mm"], ref_px_to_board_mm(400, 700), atol=1.0)
        self.assertEqual(red["robot_mm"], red["board_mm"])  # identity calibration
        self.assertIsNotNone(result["robot_marker"])
        np.testing.assert_allclose(result["robot_marker"]["board_mm"], ref_px_to_board_mm(600, 500), atol=1.0)
        # The marker's top edge points along +x here, so the gripper is 30 mm behind it.
        expected = np.array(ref_px_to_board_mm(600, 500)) - [30.0, 0.0]
        np.testing.assert_allclose(result["gripper"]["robot_mm"], expected, atol=1.0)

    def test_uncalibrated_returns_board_mm_only(self):
        result = ll.measure(self.frame, self.layout, None, FakeYolo([((400, 700), 0)]),
                            config.PIECE_DETECTION_CLASS_NAMES)
        self.assertFalse(result["calibrated"])
        self.assertIsNone(result["pieces"][0]["robot_mm"])

    def test_missing_robot_marker_is_a_warning(self):
        result = ll.measure(scene(), self.layout, None, None, ())
        self.assertIsNone(result["robot_marker"])
        self.assertTrue(result["warnings"])


class CalibrationFileTests(unittest.TestCase):
    def test_round_trip_and_bad_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "cal.json"
            self.assertIsNone(ll.load_calibration(path))
            cal = ll.build_calibration({"R": np.eye(2), "t": [1.0, 2.0], "marker_from_tip": [0, 0]},
                                       [], 10, 225.0, 145.0)
            ll.save_calibration(cal, path)
            self.assertEqual(ll.load_calibration(path)["t"], [1.0, 2.0])
            path.write_text("{not json")
            with self.assertRaises(ll.LiveLocatorError):
                ll.load_calibration(path)
            path.write_text(json.dumps({"R": [[1, 0], [0, 1]]}))
            with self.assertRaises(ll.LiveLocatorError):
                ll.load_calibration(path)


def touch_samples(j2_sign=1, j2_zero=-37.0, mirror=False):
    rot = ll.rotation(25.0) @ (np.diag([1.0, -1.0]) if mirror else np.eye(2))
    samples = []
    for j1, j2 in [(-30, 100), (0, 140), (20, 80), (45, 170), (10, 60), (-15, 125)]:
        a, b = j1, j2_sign * j2 + j2_zero
        robot = 225 * ll.rotation(a)[:, 0] + 145 * ll.rotation(a + b)[:, 0]
        samples.append({"j1_deg": j1, "j2_deg": j2, "nadir_mm": [0.0, 0.0],
                        "board_mm": np.linalg.solve(rot, robot - np.array([50.0, 20.0]))})
    return samples


class TouchCalibrationTests(unittest.TestCase):
    def test_solves_j2_zero_direction_and_mirror_and_reverses_to_steps(self):
        for sign, mirror in ((1, False), (-1, False), (1, True)):
            samples = touch_samples(sign, mirror=mirror)
            fit = ll.fit_touch_calibration(samples)
            self.assertLess(fit["rms_mm"], 0.1)
            self.assertEqual(fit["joints"]["j2_sign"], sign)
            self.assertEqual(fit["mirrored"], mirror)
            self.assertAlmostEqual(fit["joints"]["j2_zero_deg"], -37.0, places=1)
            cal = ll.build_calibration(fit, [], 10, 225.0, 145.0)
            for s in samples:
                target = ll.board_to_robot(cal, s["board_mm"])[0]
                j1, j2 = ll.joint_angles(cal, target)
                forearm = sign * j2 + fit["joints"]["j2_zero_deg"]
                np.testing.assert_allclose(ll.forward_kinematics(j1, forearm), target, atol=0.2)

    def test_needs_enough_spread_points(self):
        with self.assertRaises(ll.LiveLocatorError):
            ll.fit_touch_calibration(touch_samples()[:3])
        with self.assertRaises(ll.LiveLocatorError):
            ll.fit_touch_calibration(touch_samples()[:1] * 5)


class TurnTests(unittest.TestCase):
    def test_camera_rotation_is_measured_from_one_or_more_board_markers(self):
        layout = ll.reference_layout_mm(REF)
        frame = scene((600, 500))
        turn = cv2.getRotationMatrix2D((640, 360), 7.0, 1.0)
        turned = cv2.warpAffine(frame, turn, (1280, 720), borderValue=(255, 255, 255))
        before, after = ll.detect_markers(frame), ll.detect_markers(turned)
        for read in (lambda m: ll.camera_heading_deg(m, layout),
                     lambda m: ll.marker_heading_deg(m, ll.DEFAULT_ROBOT_MARKER_ID)):
            self.assertAlmostEqual(abs(ll.angle_difference_deg(read(before), read(after))), 7.0, delta=0.4)
        first = min(i for i in after if i in ll.BOARD_MARKER_IDS)
        one = {first: after[first]}
        self.assertAlmostEqual(abs(ll.angle_difference_deg(
            ll.camera_heading_deg(before, layout), ll.camera_heading_deg(one, layout))), 7.0, delta=1.0)
        with self.assertRaises(ll.LiveLocatorError):
            ll.camera_heading_deg({}, layout)

    def test_difference_wraps(self):
        self.assertAlmostEqual(ll.angle_difference_deg(175, -175), 10)


class WatchTests(unittest.TestCase):
    def test_marker_status(self):
        import sys
        sys.path.insert(0, str(ll.REPO_ROOT / "robot"))
        import live_position as lp
        self.assertIn("OK to sample", lp.marker_status({10: 0, 2: 0, 3: 0}, 10))
        self.assertIn("NOT ready", lp.marker_status({10: 0, 2: 0}, 10))


class EndpointTests(unittest.TestCase):
    def test_no_frame_is_409_and_game_state_untouched(self):
        saved = global_data.original_frame
        global_data.original_frame = None
        try:
            with self.assertRaises(HTTPException) as caught:
                robot_position.live_positions()
            self.assertEqual(caught.exception.status_code, 409)
        finally:
            global_data.original_frame = saved

    def test_endpoint_runs_measure_on_a_copy(self):
        saved = global_data.original_frame
        global_data.original_frame = scene((600, 500))
        fake = FakeYolo([((400, 700), 11)])
        try:
            with patch.object(robot_position, "_resources",
                              return_value=(ll.reference_layout_mm(REF), fake)), \
                 patch.object(ll, "load_calibration", return_value=None):
                result = robot_position.live_positions()
            self.assertEqual(result["pieces"][0]["label"], "R_K")
        finally:
            global_data.original_frame = saved

    def test_busy_returns_429(self):
        saved = global_data.original_frame
        global_data.original_frame = scene()
        robot_position._lock.acquire()
        try:
            with self.assertRaises(HTTPException) as caught:
                robot_position.live_positions()
            self.assertEqual(caught.exception.status_code, 429)
        finally:
            robot_position._lock.release()
            global_data.original_frame = saved


if __name__ == "__main__":
    unittest.main()
