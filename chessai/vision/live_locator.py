"""Locate the robot marker and chess pieces on the RAW camera frame, in millimetres.

This is separate from the ARUCO-warped board used by the game. Nothing here is
called by the main process loop; it only runs when the script or the
/api/robot/live_positions endpoint asks for it.

Frames of reference
  * pixel      - raw camera image (u right, v down)
  * board mm   - flat plane of the printed ARUCO markers; origin is the top-left
                 corner of marker 0, x to the right, y UP (view from above)
  * robot mm   - the SCARA frame (base at 0,0; J1=0 and J2=0 points along +X)

Known limits (not verified on hardware): the camera lens is not calibrated, and
everything is assumed to lie on the marker plane. Objects above the plane (piece
centres, a marker on the gripper) shift sideways when the camera is not directly
overhead.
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


def _fit(board_xy, robot_xy, mirror):
    """Least-squares rotation (and optional mirror) + shift, board -> robot."""
    flip = np.diag([1.0, -1.0]) if mirror else np.eye(2)
    b = np.asarray(board_xy, dtype=np.float64) @ flip
    r = np.asarray(robot_xy, dtype=np.float64)
    bc, rc = b.mean(axis=0), r.mean(axis=0)
    u, _, vt = np.linalg.svd((b - bc).T @ (r - rc))
    d = np.sign(np.linalg.det(vt.T @ u.T)) or 1.0
    rot = (vt.T @ np.diag([1.0, d]) @ u.T) @ flip
    t = rc - rot @ np.asarray(board_xy, dtype=np.float64).mean(axis=0)
    return rot, t


def _rms(rot, t, board_xy, robot_xy):
    predicted = np.asarray(board_xy) @ rot.T + t
    return float(np.sqrt(np.mean(np.sum((predicted - np.asarray(robot_xy)) ** 2, axis=1))))


def fit_board_to_robot(board_xy, robot_xy):
    """Rigid transform board mm -> robot mm from >= 2 matching points.

    Returns {"R": 2x2, "t": 2, "rms_mm": float, "mirrored": bool, "warnings": [...]}.
    With 2 points a mirrored fit always exists, so a proper rotation is assumed;
    with 3 or more points a mirror is chosen only if it clearly fits better.
    """
    board_xy = np.asarray(board_xy, dtype=np.float64).reshape(-1, 2)
    robot_xy = np.asarray(robot_xy, dtype=np.float64).reshape(-1, 2)
    if len(board_xy) < 2 or len(board_xy) != len(robot_xy):
        raise LiveLocatorError("Need at least 2 matching board/robot points.")
    if np.ptp(board_xy, axis=0).max() < 1.0:
        raise LiveLocatorError("The samples are at the same place; move the robot between samples.")
    warnings = []
    rot, t = _fit(board_xy, robot_xy, mirror=False)
    rms = _rms(rot, t, board_xy, robot_xy)
    mirrored = False
    if len(board_xy) >= 3:
        rot_m, t_m = _fit(board_xy, robot_xy, mirror=True)
        rms_m = _rms(rot_m, t_m, board_xy, robot_xy)
        if rms_m < rms * 0.5 and rms > 2.0:
            rot, t, rms, mirrored = rot_m, t_m, rms_m, True
            warnings.append("A mirrored fit matches better: check the camera/board orientation.")
    else:
        warnings.append("Only 2 samples: orientation is assumed not mirrored. Add a third sample to check.")
    if rms > FIT_WARN_MM:
        warnings.append(f"Samples disagree by {rms:.1f} mm RMS: a pose or marker reading is probably wrong.")
    return {"R": rot, "t": t, "rms_mm": rms, "mirrored": mirrored, "warnings": warnings}


def transform_from_home_and_angle(home_board_xy, home_robot_xy, x_axis_deg):
    """Transform from ONE sample plus the known direction of robot +X in the board frame."""
    a = math.radians(x_axis_deg)
    # robot = rot @ board + t, where rot turns board directions into robot directions
    rot = np.array([[math.cos(a), math.sin(a)], [-math.sin(a), math.cos(a)]])
    t = np.asarray(home_robot_xy, dtype=np.float64) - rot @ np.asarray(home_board_xy, dtype=np.float64)
    return {"R": rot, "t": t, "rms_mm": None, "mirrored": False,
            "warnings": ["Built from one sample and a typed angle; it was not cross-checked."]}


def board_to_robot(calibration, board_xy):
    rot = np.asarray(calibration["R"], dtype=np.float64)
    t = np.asarray(calibration["t"], dtype=np.float64)
    return np.asarray(board_xy, dtype=np.float64).reshape(-1, 2) @ rot.T + t


def robot_base_in_board(calibration):
    """Where the robot base (robot 0,0) sits in board mm."""
    rot = np.asarray(calibration["R"], dtype=np.float64)
    return np.linalg.solve(rot, -np.asarray(calibration["t"], dtype=np.float64))


# ------------------------------------------------------------ calibration IO
def build_calibration(transform, samples, robot_marker_id, l1, l2, marker_size_mm=MARKER_SIZE_MM):
    return {
        "version": 1,
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "marker_size_mm": marker_size_mm,
        "robot_marker_id": robot_marker_id,
        "L1": l1,
        "L2": l2,
        "R": np.asarray(transform["R"]).tolist(),
        "t": np.asarray(transform["t"]).tolist(),
        "rms_mm": transform["rms_mm"],
        "mirrored": transform["mirrored"],
        "warnings": transform["warnings"],
        "samples": samples,
    }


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

    def locate(center_px):
        board = apply_homography(H, center_px)[0]
        entry = {"board_mm": [round(float(board[0]), 2), round(float(board[1]), 2)],
                 "robot_mm": None, "reachable": None}
        if calibration:
            rx, ry = board_to_robot(calibration, board)[0]
            entry["robot_mm"] = [round(float(rx), 2), round(float(ry), 2)]
            entry["reachable"] = is_reachable(rx, ry, l1, l2)
        return entry

    if robot_marker_id in markers:
        corners = markers[robot_marker_id]
        info = locate(corners.mean(axis=0))
        info["id"] = robot_marker_id
        info["center_px"] = [round(float(v), 1) for v in corners.mean(axis=0)]
        if calibration:
            base = robot_base_in_board(calibration)
            info["distance_from_base_mm"] = round(float(np.hypot(*(np.asarray(info["board_mm"]) - base))), 2)
        result["robot_marker"] = info
    else:
        result["warnings"].append(f"Robot marker {robot_marker_id} not visible.")

    if yolo is not None:
        for piece in detect_pieces(image, yolo, class_names):
            piece.update(locate(piece["center_px"]))
            piece["center_px"] = [round(v, 1) for v in piece["center_px"]]
            piece["box_px"] = [round(v, 1) for v in piece["box_px"]]
            piece["score"] = round(piece["score"], 3)
            result["pieces"].append(piece)
        result["pieces"].sort(key=lambda p: (-p["board_mm"][1], p["board_mm"][0]))
    return result
