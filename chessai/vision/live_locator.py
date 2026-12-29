"""Locate the robot marker and chess pieces on the RAW camera frame, in millimetres.

This is separate from the ARUCO-warped board used by the game. Nothing here is
called by the main process loop; it only runs when the script or the
/api/robot/live_positions endpoint asks for it.

Frames of reference
  * pixel      - raw camera image (u right, v down)
  * board mm   - flat plane of the printed ARUCO markers; origin is the top-left
                 corner of marker 0, x to the right, y UP (view from above)
  * robot mm   - the SCARA frame (base at 0,0; J1=0 and J2=0 points along +X)

The camera may ride on robot link 1: every frame is converted to board mm with
the board markers, and the board does not move relative to the robot base, so one
board->robot transform is valid wherever the camera is.

The gripper marker (ID 10) sticks out from the end effector, so it is NOT at the
gripper. Its displacement is solved during calibration.

Known limits (not verified on hardware): the camera lens is not calibrated, and
the camera is assumed to look straight down. Height above the board is corrected
only if camera/marker/piece heights are given.
"""
import json
import math
import os
import time
from pathlib import Path

import cv2
import numpy as np

MARKER_SIZE_MM = 25.2
BOARD_MARKER_IDS = (0, 1, 2, 3)
DEFAULT_ROBOT_MARKER_ID = 10
DEFAULT_L1 = 225.0
DEFAULT_L2 = 145.0
CALIBRATION_VERSION = 2
FIT_WARN_MM = 5.0
FIT_REFUSE_MM = 15.0
CALIBRATION_ENV = "CHESSAI_ROBOT_CALIBRATION"
DEFAULT_CALIBRATION_PATH = Path(__file__).resolve().parents[2] / "robot" / "live_calibration.json"


class LiveLocatorError(RuntimeError):
    pass


def calibration_path():
    return Path(os.environ.get(CALIBRATION_ENV) or DEFAULT_CALIBRATION_PATH)


# ---------------------------------------------------------------- markers
def make_detector():
    dictionary = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_250)
    params = cv2.aruco.DetectorParameters()
    params.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_SUBPIX
    return cv2.aruco.ArucoDetector(dictionary, params)


def detect_markers(image, detector=None):
    """Return {marker_id: (4, 2) float corners in pixels}."""
    detector = detector or make_detector()
    corners, ids, _ = detector.detectMarkers(image)
    if ids is None:
        return {}
    return {int(i): c.reshape(4, 2).astype(np.float64) for c, i in zip(corners, ids.ravel())}


def reference_layout_mm(reference_image, marker_size_mm=MARKER_SIZE_MM, detector=None):
    """Marker corner positions (mm, y up) taken from the board reference image.

    The reference image gives the layout; the physical marker side
    (marker_size_mm) gives the scale.
    """
    markers = detect_markers(reference_image, detector)
    found = {i: markers[i] for i in BOARD_MARKER_IDS if i in markers}
    if len(found) < 2:
        raise LiveLocatorError("Reference image needs at least 2 board markers.")
    sides = [np.linalg.norm(c[(k + 1) % 4] - c[k]) for c in found.values() for k in range(4)]
    px_per_mm = float(np.mean(sides)) / marker_size_mm
    origin = found[min(found)][0]
    layout = {}
    for marker_id, corners in found.items():
        mm = (corners - origin) / px_per_mm
        mm[:, 1] *= -1.0
        layout[marker_id] = mm
    return layout


# ------------------------------------------------------- plane homography
def fit_board_homography(markers, layout):
    """Homography raw pixel -> board mm using every board marker seen.

    Returns (H, info) where info has the markers used, the RMS error in mm and
    the measured marker side lengths (should be close to the marker size).
    """
    ids = [i for i in BOARD_MARKER_IDS if i in markers and i in layout]
    if len(ids) < 2:
        raise LiveLocatorError(
            f"Need at least 2 board markers in view, found {len(ids)} ({sorted(markers)}).")
    src = np.concatenate([markers[i] for i in ids]).astype(np.float64)
    dst = np.concatenate([layout[i] for i in ids]).astype(np.float64)
    H, _ = cv2.findHomography(src, dst, 0)
    if H is None:
        raise LiveLocatorError("Could not fit the board plane from the markers.")
    projected = apply_homography(H, src)
    rms = float(np.sqrt(np.mean(np.sum((projected - dst) ** 2, axis=1))))
    sides = []
    for i in ids:
        mm = apply_homography(H, markers[i])
        sides.extend(np.linalg.norm(mm[(k + 1) % 4] - mm[k]) for k in range(4))
    return H, {"markers_used": ids, "rms_mm": rms, "mean_marker_side_mm": float(np.mean(sides))}


def apply_homography(H, points):
    pts = np.asarray(points, dtype=np.float64).reshape(-1, 2)
    homogeneous = np.hstack([pts, np.ones((len(pts), 1))]) @ np.asarray(H).T
    return homogeneous[:, :2] / homogeneous[:, 2:3]


def marker_center_board_mm(H, corners):
    return apply_homography(H, np.asarray(corners).mean(axis=0))[0]


# ------------------------------------------------------------- robot maths
def forward_kinematics(j1_deg, j2_deg, l1=DEFAULT_L1, l2=DEFAULT_L2):
    """Tip position (mm) for joint angles in degrees. FK(0, 0) = (l1 + l2, 0)."""
    a = math.radians(j1_deg)
    b = math.radians(j1_deg + j2_deg)
    return l1 * math.cos(a) + l2 * math.cos(b), l1 * math.sin(a) + l2 * math.sin(b)


def is_reachable(x, y, l1=DEFAULT_L1, l2=DEFAULT_L2):
    d = math.hypot(x, y)
    return abs(l1 - l2) <= d <= l1 + l2


def _unit(deg):
    a = math.radians(deg)
    return np.array([math.cos(a), math.sin(a)])


def rotation(deg):
    c, s = _unit(deg)
    return np.array([[c, -s], [s, c]])


def correct_height(board_xy, nadir_xy, height_mm, camera_height_mm):
    """Move an apparent board point to the spot directly below an object of that height.

    nadir_xy is the board point under the lens (image centre, camera looking down).
    No correction if either height is missing.
    """
    board_xy = np.asarray(board_xy, dtype=np.float64)
    if not camera_height_mm or not height_mm:
        return board_xy
    if height_mm >= camera_height_mm:
        raise LiveLocatorError("Object height must be lower than the camera height.")
    nadir = np.asarray(nadir_xy, dtype=np.float64)
    return nadir + (board_xy - nadir) * (camera_height_mm - height_mm) / camera_height_mm


def nadir_board_mm(H, image_shape):
    height, width = image_shape[:2]
    return apply_homography(H, [width / 2.0, height / 2.0])[0]


def marker_axis_board(H, corners):
    """Direction of the marker's top edge in board mm (gives the marker's heading)."""
    mm = apply_homography(H, corners)
    return mm[1] - mm[0]


def _solve_arm(board, j1, j2, mirror, l1):
    """Least squares for  R @ board + t = l1*u(j1) + Rot(j1+j2) @ w.

    w is the vector from the elbow to the marker (link 2 frame), so it absorbs
    the marker displacement and any J2 zero error.
    """
    flip = np.diag([1.0, -1.0]) if mirror else np.eye(2)
    rows, rhs, turns = [], [], []
    for (bx, by), a, b in zip(board @ flip, j1, j2):
        q = rotation(a + b)
        turns.append(q)
        rows.append([bx, -by, 1, 0, -q[0, 0], -q[0, 1]])
        rows.append([by, bx, 0, 1, -q[1, 0], -q[1, 1]])
        rhs.extend(l1 * _unit(a))
    A, y = np.asarray(rows, dtype=np.float64), np.asarray(rhs, dtype=np.float64)
    norms = np.linalg.norm(A, axis=0)
    singular = np.linalg.svd(A / np.where(norms > 0, norms, 1.0), compute_uv=False)
    if len(singular) < 6 or singular[-1] < 0.02 * singular[0]:
        raise LiveLocatorError(
            "The poses are too similar to solve. Use clearly different J2 angles (20 degrees or "
            "more apart) as well as different J1 angles.")
    x = np.linalg.lstsq(A, y, rcond=None)[0]
    scale = math.hypot(x[0], x[1])
    c, s = x[0] / scale, x[1] / scale
    rot = np.array([[c, -s], [s, c]])
    # Re-solve shift and elbow->marker vector with a true (unit) rotation.
    y2 = y - A[:, :2] @ np.array([c, s])
    t_w = np.linalg.lstsq(A[:, 2:], y2, rcond=None)[0]
    residual = (A[:, 2:] @ t_w - y2).reshape(-1, 2)
    rms = float(np.sqrt(np.mean(np.sum(residual ** 2, axis=1))))
    return {"R": rot @ flip, "t": t_w[:2], "w": t_w[2:], "rms_mm": rms, "scale": scale, "mirrored": mirror}


def fit_arm_calibration(samples, l1=DEFAULT_L1, l2=DEFAULT_L2, marker_offset_mm=None,
                        camera_height_mm=None, marker_height_mm=None):
    """Board->robot transform from >= 3 poses of the displaced gripper marker.

    Each sample: j1_deg, j2_deg, board_mm, nadir_mm, axis_board.
    marker_offset_mm (dx, dy) is the optional ruler measurement gripper -> marker
    in the link 2 frame (dx outward along link 2, dy to its left seen from above).
    It is needed to detect a J2 zero error; without it J2 = 0 is assumed straight.
    """
    if len(samples) < 3:
        raise LiveLocatorError(f"Need at least 3 poses, have {len(samples)}.")
    board = np.array([correct_height(s["board_mm"], s["nadir_mm"], marker_height_mm, camera_height_mm)
                      for s in samples])
    j1 = [s["j1_deg"] for s in samples]
    j2 = [s["j2_deg"] for s in samples]
    fits = [_solve_arm(board, j1, j2, mirror, l1) for mirror in (False, True)]
    best = fits[0]
    warnings = []
    if len(samples) == 3:
        warnings.append("Only 3 poses: the fit cannot check itself. Add 1-2 more poses.")
    elif fits[1]["rms_mm"] < best["rms_mm"] * 0.5 and best["rms_mm"] > 2.0:
        best = fits[1]
        warnings.append("A mirrored fit matches better: positive joint angles turn clockwise.")
    if best["rms_mm"] > FIT_WARN_MM:
        warnings.append(f"Poses disagree by {best['rms_mm']:.1f} mm RMS: check the angles, marker and heights.")
        flipped = min((_solve_arm(board, j1, [-a for a in j2], m, l1) for m in (False, True)),
                      key=lambda f: f["rms_mm"])
        if flipped["rms_mm"] < best["rms_mm"] * 0.3:
            warnings.append("J2 appears to turn the opposite way to J1.")
    if abs(best["scale"] - 1.0) > 0.03:
        warnings.append(f"Distances are off by {100 * (best['scale'] - 1):+.0f}%: check --camera-height-mm, "
                        "--marker-height-mm, L1 and the 25.2 mm marker size.")

    w = best["w"]
    j2_zero_error = None
    if marker_offset_mm is None:
        offset = w - np.array([l2, 0.0])
        warnings.append("Marker offset not measured: J2=0 is assumed to be a straight arm (not checked).")
    else:
        offset = np.asarray(marker_offset_mm, dtype=np.float64)
        expected = np.array([l2, 0.0]) + offset
        angle = math.degrees(math.atan2(w[1], w[0]) - math.atan2(expected[1], expected[0]))
        j2_zero_error = (angle + 180.0) % 360.0 - 180.0
        if abs(j2_zero_error) > 2.0:
            warnings.append(f"J2=0 is not a straight arm: it is {j2_zero_error:+.1f} degrees off. "
                            "robot_controller.py's IK does not correct this yet.")
        if abs(np.linalg.norm(w) - np.linalg.norm(expected)) > 10.0:
            warnings.append(f"Elbow-to-marker length is {np.linalg.norm(w):.0f} mm from the camera but "
                            f"{np.linalg.norm(expected):.0f} mm from your ruler offset.")

    # Gripper -> marker vector in the marker's own frame, so later frames need no joint angles.
    psi, tip_to_marker = [], []
    for sample, q_deg in zip(samples, np.add(j1, j2)):
        axis = best["R"] @ np.asarray(sample["axis_board"], dtype=np.float64)
        heading = math.degrees(math.atan2(axis[1], axis[0]))
        psi.append(_unit(heading - q_deg))
        tip = l1 * _unit(j1[len(psi) - 1]) + l2 * _unit(q_deg + (j2_zero_error or 0.0))
        marker = l1 * _unit(j1[len(psi) - 1]) + rotation(q_deg) @ w
        tip_to_marker.append(rotation(-heading) @ (marker - tip))
    if np.linalg.norm(np.mean(psi, axis=0)) < 0.98:
        warnings.append("The marker turned relative to link 2 between poses (loose marker or wrong angles).")

    return {"R": best["R"], "t": best["t"], "rms_mm": best["rms_mm"], "mirrored": best["mirrored"],
            "scale": best["scale"], "j2_zero_error_deg": j2_zero_error,
            "marker_offset_mm": offset.tolist(), "marker_from_tip": np.mean(tip_to_marker, axis=0).tolist(),
            "warnings": warnings}


def board_to_robot(calibration, board_xy):
    rot = np.asarray(calibration["R"], dtype=np.float64)
    t = np.asarray(calibration["t"], dtype=np.float64)
    return np.asarray(board_xy, dtype=np.float64).reshape(-1, 2) @ rot.T + t


def robot_base_in_board(calibration):
    """Where the robot base (robot 0,0) sits in board mm."""
    rot = np.asarray(calibration["R"], dtype=np.float64)
    return np.linalg.solve(rot, -np.asarray(calibration["t"], dtype=np.float64))


# ------------------------------------------------------------ calibration IO
def build_calibration(fit, samples, robot_marker_id, l1, l2, marker_size_mm=MARKER_SIZE_MM,
                      camera_height_mm=None, marker_height_mm=None, piece_height_mm=None):
    calibration = {
        "version": CALIBRATION_VERSION,
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "marker_size_mm": marker_size_mm,
        "robot_marker_id": robot_marker_id,
        "L1": l1,
        "L2": l2,
        "camera_height_mm": camera_height_mm,
        "marker_height_mm": marker_height_mm,
        "piece_height_mm": piece_height_mm,
        "samples": samples,
    }
    calibration.update(fit)
    calibration["R"] = np.asarray(fit["R"]).tolist()
    calibration["t"] = np.asarray(fit["t"]).tolist()
    return calibration


def save_calibration(calibration, path=None):
    path = Path(path or calibration_path())
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(calibration, indent=2))
    os.replace(tmp, path)
    return path


def load_calibration(path=None):
    path = Path(path or calibration_path())
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text())
        np.asarray(data["R"], dtype=float).reshape(2, 2)
        np.asarray(data["t"], dtype=float).reshape(2)
        if data["version"] != CALIBRATION_VERSION:
            raise ValueError("made by an older version; run 'clear', 'sample' and 'fit' again")
        np.asarray(data["marker_from_tip"], dtype=float).reshape(2)
        return data
    except (OSError, ValueError, KeyError) as error:
        raise LiveLocatorError(f"Calibration file {path} is unreadable: {error}")


# ------------------------------------------------------------------ YOLO
REPO_ROOT = Path(__file__).resolve().parents[2]


def _repo_path(path):
    path = Path(path)
    return path if path.is_absolute() else REPO_ROOT / path


def load_reference_layout(marker_size_mm=MARKER_SIZE_MM):
    from chessai import config
    image = cv2.imread(str(_repo_path(config.REFERENCE_ARUCO_IMAGE_PATH)))
    if image is None:
        raise LiveLocatorError("Cannot read the reference board image.")
    return reference_layout_mm(image, marker_size_mm)


def make_yolo(num_threads=2):
    """Separate NCNN detector (the game keeps its own). Loaded only when asked for."""
    from chessai import config
    from chessai.dnn.yolo26s_ncnn import YOLO26sNCNNDetector
    yolo = YOLO26sNCNNDetector(
        model_dir=str(_repo_path(config.PIECE_DETECTION_MODEL_PATH)),
        class_names=config.PIECE_DETECTION_CLASS_NAMES,
        conf_threshold=config.PIECE_DETECTION_CONFIDENCE,
        num_threads=num_threads,
    )
    yolo.load()
    return yolo


def detect_pieces(image, yolo, class_names):
    """Run YOLO on a RAW frame. Uses the detected class directly (colour + type)."""
    boxes, scores, class_ids = yolo.detect(image)
    pieces = []
    for box, score, class_id in zip(boxes, scores, class_ids):
        x1, y1, x2, y2 = (float(v) for v in box)
        pieces.append({
            "label": class_names[int(class_id)],
            "score": float(score),
            "box_px": [x1, y1, x2, y2],
            "center_px": [(x1 + x2) / 2.0, (y1 + y2) / 2.0],
        })
    return pieces


# ---------------------------------------------------------------- measure
def measure(image, layout, calibration=None, yolo=None, class_names=(), marker_detector=None,
            robot_marker_id=None):
    """One snapshot -> board plane fit, robot marker, and every piece position.

    Raises LiveLocatorError if the board markers cannot give a plane fit.
    """
    markers = detect_markers(image, marker_detector)
    H, plane = fit_board_homography(markers, layout)
    result = {
        "calibrated": calibration is not None,
        "plane": plane,
        "marker_size_mm": MARKER_SIZE_MM,
        "robot_marker": None,
        "pieces": [],
        "warnings": [],
    }
    l1 = calibration["L1"] if calibration else DEFAULT_L1
    l2 = calibration["L2"] if calibration else DEFAULT_L2
    if robot_marker_id is None:
        robot_marker_id = calibration["robot_marker_id"] if calibration else DEFAULT_ROBOT_MARKER_ID

    cal = calibration or {}
    camera_height = cal.get("camera_height_mm")
    nadir = nadir_board_mm(H, image.shape)

    def locate(center_px, height_mm):
        board = correct_height(apply_homography(H, center_px)[0], nadir, height_mm, camera_height)
        entry = {"board_mm": [round(float(board[0]), 2), round(float(board[1]), 2)],
                 "robot_mm": None, "reachable": None}
        if calibration:
            rx, ry = board_to_robot(calibration, board)[0]
            entry["robot_mm"] = [round(float(rx), 2), round(float(ry), 2)]
            entry["reachable"] = is_reachable(rx, ry, l1, l2)
        return entry

    result["gripper"] = None
    if robot_marker_id in markers:
        corners = markers[robot_marker_id]
        info = locate(corners.mean(axis=0), cal.get("marker_height_mm"))
        info["id"] = robot_marker_id
        info["center_px"] = [round(float(v), 1) for v in corners.mean(axis=0)]
        info.pop("reachable")
        result["robot_marker"] = info
        if calibration:
            # The marker is displaced from the gripper: undo that using the marker's heading.
            axis = np.asarray(calibration["R"]) @ marker_axis_board(H, corners)
            heading = math.degrees(math.atan2(axis[1], axis[0]))
            tip = np.asarray(info["robot_mm"]) - rotation(heading) @ np.asarray(calibration["marker_from_tip"])
            result["gripper"] = {
                "robot_mm": [round(float(v), 2) for v in tip],
                "distance_from_base_mm": round(float(np.hypot(*tip)), 2),
            }
    else:
        result["warnings"].append(f"Robot marker {robot_marker_id} not visible (pieces are still located).")
    if len(plane["markers_used"]) < 3:
        result["warnings"].append("Only 2 board markers visible: positions far from them may be inaccurate.")

    if yolo is not None:
        for piece in detect_pieces(image, yolo, class_names):
            piece.update(locate(piece["center_px"], cal.get("piece_height_mm")))
            piece["center_px"] = [round(v, 1) for v in piece["center_px"]]
            piece["box_px"] = [round(v, 1) for v in piece["box_px"]]
            piece["score"] = round(piece["score"], 3)
            result["pieces"].append(piece)
        result["pieces"].sort(key=lambda p: (-p["board_mm"][1], p["board_mm"][0]))
    return result
