#!/usr/bin/env python3
"""Measure the robot and chess pieces on the RAW camera view (standalone, no robot needed).

It never touches the game loop. By default it downloads ONE snapshot from a running
ChessAI (/api/vision/original_snapshot), so the camera is not opened twice.

Typical use (run from the chessai folder, virtual environment active):

  # 1. Park the robot at home (J1=0, J2=0) with the gripper marker in view. Record it:
  python robot/live_position.py sample --home
  # 2. Move the robot to a second known pose (e.g. J1=30, J2=40 degrees) and record it:
  python robot/live_position.py sample --j1 30 --j2 40
  # 3. Compute and save the camera-to-robot calibration:
  python robot/live_position.py fit
  # 4. Measure piece positions (YOLO on the raw frame):
  python robot/live_position.py measure

Nothing here has been verified on real hardware. Positions assume a flat board plane
and an uncalibrated lens, so pieces/markers above the plane can be a few mm off.
"""
import argparse
import json
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

import robot_controller as rc  # noqa: E402
from chessai.vision import live_locator as ll  # noqa: E402

DEFAULT_URL = "http://127.0.0.1:5678/api/vision/original_snapshot"
SAMPLES_PATH = HERE / "live_samples.json"


def grab_frame(args):
    if args.image:
        frame = cv2.imread(args.image)
        if frame is None:
            raise ll.LiveLocatorError(f"Cannot read image {args.image}")
        return frame
    if args.camera is not None:
        cap = cv2.VideoCapture(args.camera, cv2.CAP_V4L2 if sys.platform.startswith("linux") else cv2.CAP_ANY)
        try:
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
            for _ in range(5):  # let exposure settle, drop stale frames
                ok, frame = cap.read()
            if not ok or frame is None:
                raise ll.LiveLocatorError(
                    f"Camera {args.camera} gave no frame (is ChessAI using it? stop it first).")
            return frame
        finally:
            cap.release()
    try:
        with urllib.request.urlopen(args.url, timeout=10) as response:
            data = response.read()
    except OSError as error:
        raise ll.LiveLocatorError(f"Cannot download a snapshot from {args.url}: {error}")
    frame = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        raise ll.LiveLocatorError("The snapshot was not a valid image.")
    return frame


def robot_marker_board_xy(frame, layout, marker_id):
    markers = ll.detect_markers(frame)
    H, plane = ll.fit_board_homography(markers, layout)
    if marker_id not in markers:
        raise ll.LiveLocatorError(
            f"Robot marker {marker_id} not visible (saw {sorted(markers)}). "
            "Stick the marker on the gripper where the camera can see it.")
    return ll.marker_center_board_mm(H, markers[marker_id]), H, markers, plane


def load_samples():
    return json.loads(SAMPLES_PATH.read_text()) if SAMPLES_PATH.is_file() else []


def cmd_sample(args):
    frame = grab_frame(args)
    layout = ll.load_reference_layout(args.marker_mm)
    board_xy, H, markers, plane = robot_marker_board_xy(frame, layout, args.robot_marker_id)
    if args.home:
        j1, j2, label = 0.0, 0.0, "home"
    elif args.robot_xy:
        j1 = j2 = None
        label = args.label or "xy"
    elif args.j1 is not None and args.j2 is not None:
        j1, j2, label = args.j1, args.j2, args.label or f"j1={args.j1},j2={args.j2}"
    else:
        raise ll.LiveLocatorError("Give --home, or --j1 and --j2 (degrees), or --robot-xy X Y.")
    robot_xy = list(args.robot_xy) if args.robot_xy else list(ll.forward_kinematics(j1, j2, rc.L1, rc.L2))
    samples = load_samples()
    samples.append({"label": label, "j1_deg": j1, "j2_deg": j2,
                    "board_mm": [float(board_xy[0]), float(board_xy[1])], "robot_mm": robot_xy})
    SAMPLES_PATH.write_text(json.dumps(samples, indent=2))
    print(f"Sample '{label}' saved ({len(samples)} total).")
    print(f"  marker in board frame: x={board_xy[0]:.1f} mm, y={board_xy[1]:.1f} mm")
    print(f"  expected robot position: x={robot_xy[0]:.1f} mm, y={robot_xy[1]:.1f} mm "
          f"(distance from base {np.hypot(*robot_xy):.1f} mm)")
    print(f"  plane fit error {plane['rms_mm']:.2f} mm, measured marker side "
          f"{plane['mean_marker_side_mm']:.2f} mm (should be {args.marker_mm})")
    for marker_id in ll.BOARD_MARKER_IDS:
        if marker_id in layout:
            centre = layout[marker_id].mean(axis=0)
            print(f"  distance to board marker {marker_id}: {np.hypot(*(board_xy - centre)):.1f} mm")


def cmd_fit(args):
    samples = load_samples()
    if not samples:
        raise ll.LiveLocatorError("No samples yet. Run 'sample --home' first.")
    board = [s["board_mm"] for s in samples]
    robot = [s["robot_mm"] for s in samples]
    if len(samples) == 1:
        if args.x_axis_deg is None:
            raise ll.LiveLocatorError(
                "One sample is not enough to find the rotation. Add a second pose with "
                "'sample --j1 .. --j2 ..' or pass --x-axis-deg (direction of robot +X in the board frame).")
        transform = ll.transform_from_home_and_angle(board[0], robot[0], args.x_axis_deg)
    else:
        transform = ll.fit_board_to_robot(board, robot)
    if transform["rms_mm"] is not None and transform["rms_mm"] > ll.FIT_REFUSE_MM and not args.force:
        raise ll.LiveLocatorError(
            f"Samples disagree by {transform['rms_mm']:.1f} mm RMS, so nothing was saved. Check the poses "
            "(run 'clear' and redo them) or add --force to save anyway.")
    calibration = ll.build_calibration(transform, samples, args.robot_marker_id, rc.L1, rc.L2, args.marker_mm)
    path = ll.save_calibration(calibration, args.calibration)
    base = ll.robot_base_in_board(calibration)
    print(f"Calibration saved to {path}")
    print(f"  robot base in board frame: x={base[0]:.1f} mm, y={base[1]:.1f} mm")
    print(f"  fit error (RMS): {transform['rms_mm'] if transform['rms_mm'] is None else round(transform['rms_mm'], 2)} mm")
    for warning in transform["warnings"]:
        print(f"  WARNING: {warning}")
    for sample, predicted in zip(samples, ll.board_to_robot(calibration, board)):
        print(f"  {sample['label']}: expected {np.round(sample['robot_mm'], 1).tolist()}, "
              f"camera says {np.round(predicted, 1).tolist()}")


def annotate(frame, result):
    out = frame.copy()
    for piece in result["pieces"]:
        x1, y1, x2, y2 = (int(v) for v in piece["box_px"])
        cv2.rectangle(out, (x1, y1), (x2, y2), (0, 0, 255), 2)
        cx, cy = (int(v) for v in piece["center_px"])
        cv2.circle(out, (cx, cy), 4, (0, 255, 0), -1)
        position = piece["robot_mm"] or piece["board_mm"]
        cv2.putText(out, f"{piece['label']} {position[0]:.0f},{position[1]:.0f}", (x1, max(y1 - 4, 10)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 255, 0), 1, cv2.LINE_AA)
    marker = result["robot_marker"]
    if marker:
        cx, cy = (int(v) for v in marker["center_px"])
        cv2.drawMarker(out, (cx, cy), (255, 0, 0), cv2.MARKER_CROSS, 24, 2)
    return out


def cmd_measure(args):
    frame = grab_frame(args)
    layout = ll.load_reference_layout(args.marker_mm)
    calibration = ll.load_calibration(args.calibration)
    yolo = None if args.no_yolo else ll.make_yolo(num_threads=4)
    try:
        result = ll.measure(frame, layout, calibration, yolo, rc_class_names(), robot_marker_id=args.robot_marker_id)
    finally:
        if yolo is not None:
            yolo.close()
    if args.annotate:
        cv2.imwrite(args.annotate, annotate(frame, result))
    if args.json:
        print(json.dumps(result, indent=2))
        return
    plane = result["plane"]
    print(f"Board plane: markers {plane['markers_used']}, fit error {plane['rms_mm']:.2f} mm, "
          f"marker side {plane['mean_marker_side_mm']:.2f} mm (expected {args.marker_mm})")
    if not result["calibrated"]:
        print("NOT calibrated: robot coordinates unavailable (run 'sample' then 'fit').")
    marker = result["robot_marker"]
    if marker:
        print(f"Robot marker {marker['id']}: board {marker['board_mm']} mm, robot {marker['robot_mm']} mm, "
              f"distance from base {marker.get('distance_from_base_mm')} mm")
    for warning in result["warnings"]:
        print(f"WARNING: {warning}")
    print(f"{len(result['pieces'])} pieces:")
    for piece in result["pieces"]:
        print(f"  {piece['label']} score={piece['score']:.2f} board={piece['board_mm']} "
              f"robot={piece['robot_mm']} reachable={piece['reachable']}")


def rc_class_names():
    from chessai import config
    return config.PIECE_DETECTION_CLASS_NAMES


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--image", help="use a saved image instead of a snapshot")
    parser.add_argument("--url", default=DEFAULT_URL, help="snapshot URL of a running ChessAI")
    parser.add_argument("--camera", type=int, help="open this camera index directly (stop ChessAI first)")
    parser.add_argument("--marker-mm", type=float, default=ll.MARKER_SIZE_MM)
    parser.add_argument("--robot-marker-id", type=int, default=ll.DEFAULT_ROBOT_MARKER_ID)
    parser.add_argument("--calibration", help="calibration file (default robot/live_calibration.json)")
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("sample", help="record the robot marker at a known pose")
    s.add_argument("--home", action="store_true", help="robot is at J1=0, J2=0")
    s.add_argument("--j1", type=float, help="J1 angle in degrees")
    s.add_argument("--j2", type=float, help="J2 angle in degrees")
    s.add_argument("--robot-xy", type=float, nargs=2, metavar=("X", "Y"), help="known tip position in mm")
    s.add_argument("--label")
    s.set_defaults(func=cmd_sample)
    f = sub.add_parser("fit", help="compute the camera-to-robot calibration from the samples")
    f.add_argument("--x-axis-deg", type=float, help="with one sample: direction of robot +X in the board frame")
    f.add_argument("--force", action="store_true", help="save even if the samples disagree badly")
    f.set_defaults(func=cmd_fit)
    c = sub.add_parser("clear", help="delete the recorded samples")
    c.set_defaults(func=lambda a: SAMPLES_PATH.unlink(missing_ok=True) or print("Samples cleared."))
    m = sub.add_parser("measure", help="locate the robot marker and all pieces")
    m.add_argument("--no-yolo", action="store_true")
    m.add_argument("--json", action="store_true")
    m.add_argument("--annotate", help="write an annotated image here")
    m.set_defaults(func=cmd_measure)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        args.func(args)
    except ll.LiveLocatorError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
