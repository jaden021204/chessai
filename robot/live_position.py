#!/usr/bin/env python3
"""Measure the robot and chess pieces on the RAW camera view (standalone, no robot needed).

It never touches the game loop. By default it downloads ONE snapshot from a running
ChessAI (/api/vision/original_snapshot), so the camera is not opened twice.

The gripper marker sticks out from the end effector; its displacement is solved by
'fit', so the home pose does not need to be visible.

Typical use (run from the chessai folder, virtual environment active):

  # 1. Move the arm (robot_controller.py: home, then 'move J1 J2 0') to a pose where the
  #    camera sees marker 10 and at least 2 board markers. Record the same J1 J2 steps:
  python robot/live_position.py sample --steps 0 500
  # 2. Repeat for at least 3 (better 5) poses with clearly different J2 and J1.
  python robot/live_position.py fit --camera-height-mm 400 --marker-height-mm 60 --piece-height-mm 15
  # 3. Measure piece positions (YOLO on the raw frame):
  python robot/live_position.py measure

The heights above are examples: measure your own with a ruler, from the board surface.
Nothing here has been verified on real hardware.
"""
import argparse
import json
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
TOUCH_PATH = HERE / "live_touch.json"
PENDING_PATH = HERE / "live_pending.json"


def open_camera(index):
    cap = cv2.VideoCapture(index, cv2.CAP_V4L2 if sys.platform.startswith("linux") else cv2.CAP_ANY)
    cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    return cap


def grab_frame(args):
    if args.image:
        frame = cv2.imread(args.image)
        if frame is None:
            raise ll.LiveLocatorError(f"Cannot read image {args.image}")
        return frame
    if args.camera is not None:
        cap = open_camera(args.camera)
        try:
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


def load_samples():
    samples = json.loads(SAMPLES_PATH.read_text()) if SAMPLES_PATH.is_file() else []
    if any("axis_board" not in s for s in samples):
        raise ll.LiveLocatorError("Old samples found. Run 'clear' and record them again.")
    return samples


def cmd_sample(args):
    if args.steps:
        j1, j2 = args.steps[0] / rc.STEPS_PER_DEG_J1, args.steps[1] / rc.STEPS_PER_DEG_J2
    elif args.j1 is not None and args.j2 is not None:
        j1, j2 = args.j1, args.j2
    else:
        raise ll.LiveLocatorError("Give --steps J1 J2 (as sent with MOVE), or --j1 and --j2 in degrees.")
    samples = load_samples()
    frame = grab_frame(args)
    layout = ll.load_reference_layout(args.marker_mm)
    markers = ll.detect_markers(frame)
    H, plane = ll.fit_board_homography(markers, layout)
    marker_id = args.robot_marker_id
    if marker_id not in markers:
        raise ll.LiveLocatorError(
            f"Robot marker {marker_id} not visible (saw {sorted(markers)}). Try another J2 angle.")
    board_xy = ll.marker_center_board_mm(H, markers[marker_id])
    samples.append({"label": args.label or f"j1={j1:.1f},j2={j2:.1f}", "j1_deg": j1, "j2_deg": j2,
                    "board_mm": [float(v) for v in board_xy],
                    "nadir_mm": [float(v) for v in ll.nadir_board_mm(H, frame.shape)],
                    "axis_board": [float(v) for v in ll.marker_axis_board(H, markers[marker_id])]})
    SAMPLES_PATH.write_text(json.dumps(samples, indent=2))
    print(f"Sample {len(samples)} saved (J1={j1:.1f}, J2={j2:.1f} degrees).")
    print(f"  marker in board frame: x={board_xy[0]:.1f} mm, y={board_xy[1]:.1f} mm")
    print(f"  plane fit error {plane['rms_mm']:.2f} mm using board markers {plane['markers_used']}")


def cmd_fit(args):
    samples = load_samples()
    heights = (args.camera_height_mm, args.marker_height_mm, args.piece_height_mm)
    if any(h is not None for h in heights) and args.camera_height_mm is None:
        raise ll.LiveLocatorError("--camera-height-mm is needed to use the other heights.")
    fit = ll.fit_arm_calibration(samples, rc.L1, rc.L2, args.marker_offset_mm,
                                 args.camera_height_mm, args.marker_height_mm)
    if fit["rms_mm"] > ll.FIT_REFUSE_MM and not args.force:
        for warning in fit["warnings"]:
            print(f"  WARNING: {warning}")
        raise ll.LiveLocatorError(
            f"Poses disagree by {fit['rms_mm']:.1f} mm RMS, so nothing was saved. Check them "
            "(run 'clear' and redo them) or add --force to save anyway.")
    calibration = ll.build_calibration(fit, samples, args.robot_marker_id, rc.L1, rc.L2, args.marker_mm,
                                       args.camera_height_mm, args.marker_height_mm, args.piece_height_mm)
    path = ll.save_calibration(calibration, args.calibration)
    base = ll.robot_base_in_board(calibration)
    print(f"Calibration saved to {path}")
    print(f"  robot base in board frame: x={base[0]:.1f} mm, y={base[1]:.1f} mm")
    print(f"  fit error (RMS): {fit['rms_mm']:.2f} mm")
    print(f"  marker offset from gripper (dx, dy): {np.round(fit['marker_offset_mm'], 1).tolist()} mm")
    if args.camera_height_mm is None:
        print("  WARNING: no heights given, so height parallax is NOT corrected.")
    for warning in fit["warnings"]:
        print(f"  WARNING: {warning}")


def load_json(path, default):
    return json.loads(path.read_text()) if path.is_file() else default


def cmd_see(args):
    """Remember where the camera sees ONE piece; 'touch' then pairs it with the joint steps."""
    frame = grab_frame(args)
    layout = ll.load_reference_layout(args.marker_mm)
    yolo = ll.make_yolo(num_threads=4)
    try:
        result = ll.measure(frame, layout, None, yolo, rc_class_names(), robot_marker_id=args.robot_marker_id)
    finally:
        yolo.close()
    if len(result["pieces"]) != 1:
        raise ll.LiveLocatorError(f"Need exactly 1 piece in view, found {len(result['pieces'])}. Nothing saved.")
    piece = result["pieces"][0]
    H, _ = ll.fit_board_homography(ll.detect_markers(frame), layout)
    PENDING_PATH.write_text(json.dumps({"board_mm": piece["board_mm"],
                                        "nadir_mm": [float(v) for v in ll.nadir_board_mm(H, frame.shape)]}))
    print(f"Saw {piece['label']} at board {piece['board_mm']}. Do NOT move the piece.")
    print("Jog the gripper centre onto it, then run: touch --steps J1 J2")


def cmd_touch(args):
    pending = load_json(PENDING_PATH, None)
    if pending is None:
        raise ll.LiveLocatorError("Run 'see' first.")
    points = load_json(TOUCH_PATH, [])
    points.append(dict(pending, j1_deg=args.steps[0] / rc.STEPS_PER_DEG_J1,
                       j2_deg=args.steps[1] / rc.STEPS_PER_DEG_J2))
    TOUCH_PATH.write_text(json.dumps(points, indent=2))
    PENDING_PATH.unlink()
    print(f"Touch point {len(points)} saved.")


def cmd_fit_touch(args):
    if args.piece_height_mm is not None and args.camera_height_mm is None:
        raise ll.LiveLocatorError("--camera-height-mm is needed to use --piece-height-mm.")
    points = load_json(TOUCH_PATH, [])
    fit = ll.fit_touch_calibration(points, rc.L1, rc.L2, args.camera_height_mm, args.piece_height_mm)
    if fit["rms_mm"] > ll.FIT_REFUSE_MM and not args.force:
        raise ll.LiveLocatorError(
            f"Points disagree by {fit['rms_mm']:.1f} mm RMS, so nothing was saved. See robot/README.md.")
    calibration = ll.build_calibration(fit, points, args.robot_marker_id, rc.L1, rc.L2, args.marker_mm,
                                       args.camera_height_mm, None, args.piece_height_mm)
    path = ll.save_calibration(calibration, args.calibration)
    print(f"Calibration saved to {path}")
    print(f"  fit error (RMS): {fit['rms_mm']:.2f} mm")
    print(f"  J2 angle at 0 steps: {fit['joints']['j2_zero_deg']:.1f} degrees, direction {fit['joints']['j2_sign']:+d}")
    for warning in fit["warnings"]:
        print(f"  WARNING: {warning}")


def read_heading(args, layout, detector):
    """Average a few frames. J1 turns the camera; J2 turns only the gripper marker."""
    headings = []
    for _ in range(5):
        markers = ll.detect_markers(grab_frame(args), detector)
        headings.append(ll.camera_heading_deg(markers, layout) if args.joint == "j1"
                        else ll.marker_heading_deg(markers, args.robot_marker_id))
        time.sleep(0.2)
    return ll.mean_angle_deg(np.radians(headings))


def cmd_turn(args):
    """Measure how many degrees a joint really turned, using the camera."""
    if args.steps == 0:
        raise ll.LiveLocatorError("--steps must not be 0.")
    layout = ll.load_reference_layout(args.marker_mm)
    detector = ll.make_detector()
    input("Stop the arm at the START position, then press Enter...")
    start = read_heading(args, layout, detector)
    input(f"Move ONLY {args.joint.upper()} by {args.steps} steps, wait until it stops, then press Enter...")
    turned = abs(ll.angle_difference_deg(start, read_heading(args, layout, detector)))
    print(f"{args.joint.upper()} turned {turned:.2f} degrees for {abs(args.steps)} steps.")
    if turned < 1.0:
        print("Too small to measure. Use a bigger move.")
        return
    print(f"  = {abs(args.steps) / turned:.2f} steps per degree (code currently uses "
          f"{rc.STEPS_PER_DEG_J1 if args.joint == 'j1' else rc.STEPS_PER_DEG_J2:.2f})")


def marker_status(markers, robot_marker_id):
    board = sorted(i for i in markers if i in ll.BOARD_MARKER_IDS)
    seen = robot_marker_id in markers
    ready = "OK to sample" if seen and len(board) >= 2 else "NOT ready"
    return f"gripper marker {robot_marker_id}: {'YES' if seen else 'no '} | board markers {board} | {ready}"


class Feed:
    """Newest camera frame, shared between the watch loop and the web page."""

    def __init__(self):
        self.lock = threading.Lock()
        self.raw = None   # untouched JPEG, safe to use for 'sample'
        self.view = None  # JPEG with markers and status drawn on it

    def update(self, frame, markers, status):
        view = frame.copy()
        if markers:
            cv2.aruco.drawDetectedMarkers(
                view, [c.reshape(1, 4, 2).astype(np.float32) for c in markers.values()],
                np.array(list(markers), dtype=np.int32).reshape(-1, 1))
        for colour, width in (((0, 0, 0), 4), ((0, 255, 255), 1)):
            cv2.putText(view, status, (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.7, colour, width, cv2.LINE_AA)
        raw, view = cv2.imencode(".jpg", frame)[1].tobytes(), cv2.imencode(".jpg", view)[1].tobytes()
        with self.lock:
            self.raw, self.view = raw, view

    def clear(self):
        with self.lock:
            self.raw = self.view = None

    def get(self, name):
        with self.lock:
            return getattr(self, name)


def start_feed_server(feed, host, port):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send_body(self, content_type, body):
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/":
                self.send_body("text/html", b'<meta name="viewport" content="width=device-width">'
                               b'<body style="margin:0;background:#000;overflow:hidden">'
                               b'<img src="/stream" style="display:block;width:100vw;height:100vh;'
                               b'height:100dvh;object-fit:contain">')
            elif path == "/snapshot.jpg":
                raw = feed.get("raw")
                if raw is None:
                    self.send_error(503, "No camera frame yet")
                else:
                    self.send_body("image/jpeg", raw)
            elif path == "/stream":
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.end_headers()
                try:
                    while True:
                        view = feed.get("view")
                        if view is not None:
                            self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + view + b"\r\n")
                        time.sleep(0.1)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            else:
                self.send_error(404)

    try:
        server = ThreadingHTTPServer((host, port), Handler)
    except OSError as error:
        raise ll.LiveLocatorError(f"Cannot use port {port} ({error}). Is another 'watch' running? Try --port.")
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def cmd_watch(args):
    """Show the live feed and which markers are visible until Ctrl+C. Moves nothing and saves nothing."""
    feed = Feed()
    server = start_feed_server(feed, args.host, args.port)
    port = server.server_address[1]
    cap = None
    print(f"Live feed: http://127.0.0.1:{port}  (from another device: http://<pi-ip>:{port})", flush=True)
    print("Press Ctrl+C to stop.", flush=True)
    try:
        cap = open_camera(args.camera) if args.camera is not None else None
        detector = ll.make_detector()
        next_print = 0.0
        while True:
            try:
                if cap is None:
                    frame = grab_frame(args)
                else:
                    ok, frame = cap.read()
                    if not ok:
                        raise ll.LiveLocatorError("Camera gave no frame (is ChessAI using it?).")
                markers = ll.detect_markers(frame, detector)
                status = marker_status(markers, args.robot_marker_id)
                feed.update(frame, markers, status)
            except ll.LiveLocatorError as error:
                feed.clear()
                status = f"ERROR: {error}"
            if time.monotonic() >= next_print:
                print(status, flush=True)
                next_print = time.monotonic() + args.interval
            time.sleep(0.1)
    except KeyboardInterrupt:
        print("Stopped.")
    finally:
        server.shutdown()
        server.server_close()
        if cap is not None:
            cap.release()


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
    joints = calibration if calibration and calibration.get("joints") else None
    yolo = None if args.no_yolo else ll.make_yolo(num_threads=4)
    try:
        result = ll.measure(frame, layout, calibration, yolo, rc_class_names(), robot_marker_id=args.robot_marker_id)
    finally:
        if yolo is not None:
            yolo.close()
    for piece in result["pieces"] if joints else []:
        angles = ll.joint_angles(joints, piece["robot_mm"])
        if angles:
            piece["steps"] = [round(angles[0] * rc.STEPS_PER_DEG_J1), round(angles[1] * rc.STEPS_PER_DEG_J2)]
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
        print(f"Robot marker {marker['id']}: board {marker['board_mm']} mm, robot {marker['robot_mm']} mm")
    gripper = result["gripper"]
    if gripper:
        print(f"Gripper (marker offset removed): robot {gripper['robot_mm']} mm, "
              f"distance from base {gripper['distance_from_base_mm']} mm")
    for warning in result["warnings"]:
        print(f"WARNING: {warning}")
    print(f"{len(result['pieces'])} pieces:")
    for piece in result["pieces"]:
        print(f"  {piece['label']} score={piece['score']:.2f} board={piece['board_mm']} "
              f"robot={piece['robot_mm']} reachable={piece['reachable']}")
        if "steps" in piece:
            print(f"      to go there: move {piece['steps'][0]} {piece['steps'][1]} 0")


def rc_class_names():
    from chessai import config
    return config.PIECE_DETECTION_CLASS_NAMES


def cmd_clear(args):
    for path in (SAMPLES_PATH, TOUCH_PATH, PENDING_PATH):
        path.unlink(missing_ok=True)
    print("Samples and touch points cleared.")


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--image", help="use a saved image instead of a snapshot")
    parser.add_argument("--url", default=DEFAULT_URL, help="snapshot URL of a running ChessAI")
    parser.add_argument("--camera", type=int, help="open this camera index directly (stop ChessAI first)")
    parser.add_argument("--marker-mm", type=float, default=ll.MARKER_SIZE_MM)
    parser.add_argument("--robot-marker-id", type=int, default=ll.DEFAULT_ROBOT_MARKER_ID)
    parser.add_argument("--calibration", help="calibration file (default robot/live_calibration.json)")
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("sample", help="record the gripper marker at a known pose")
    s.add_argument("--steps", type=float, nargs=2, metavar=("J1", "J2"), help="joint steps, as sent with MOVE")
    s.add_argument("--j1", type=float, help="J1 angle in degrees")
    s.add_argument("--j2", type=float, help="J2 angle in degrees")
    s.add_argument("--label")
    s.set_defaults(func=cmd_sample)
    f = sub.add_parser("fit", help="compute the camera-to-robot calibration from the samples")
    f.add_argument("--marker-offset-mm", type=float, nargs=2, metavar=("DX", "DY"),
                   help="ruler offset gripper->marker: DX outward along link 2, DY to its left")
    f.add_argument("--camera-height-mm", type=float, help="lens above the board surface")
    f.add_argument("--marker-height-mm", type=float, help="gripper marker above the board (at Z up)")
    f.add_argument("--piece-height-mm", type=float, help="top of a piece above the board")
    f.add_argument("--force", action="store_true", help="save even if the poses disagree badly")
    f.set_defaults(func=cmd_fit)
    w = sub.add_parser("watch", help="live camera web page plus marker status")
    w.add_argument("--interval", type=float, default=0.5, help="seconds between printed status lines")
    w.add_argument("--port", type=int, default=8090, help="web page port for the live feed")
    w.add_argument("--host", default="0.0.0.0", help="use 127.0.0.1 to allow only the Pi itself")
    w.set_defaults(func=cmd_watch)
    sub.add_parser("see", help="touch method step 1: note where one piece is").set_defaults(func=cmd_see)
    t = sub.add_parser("touch", help="touch method step 2: gripper is now on that piece")
    t.add_argument("--steps", type=float, nargs=2, metavar=("J1", "J2"), required=True)
    t.set_defaults(func=cmd_touch)
    ft = sub.add_parser("fit-touch", help="touch method step 3: compute the calibration")
    ft.add_argument("--camera-height-mm", type=float)
    ft.add_argument("--piece-height-mm", type=float)
    ft.add_argument("--force", action="store_true")
    ft.set_defaults(func=cmd_fit_touch)
    turn = sub.add_parser("turn", help="measure a joint's real rotation with the camera")
    turn.add_argument("joint", choices=("j1", "j2"))
    turn.add_argument("--steps", type=int, required=True, help="how many steps you will move it")
    turn.set_defaults(func=cmd_turn)
    c = sub.add_parser("clear", help="delete the recorded samples")
    c.set_defaults(func=cmd_clear)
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
