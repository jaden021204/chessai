"""On-demand robot/piece positions from the RAW camera frame (opt-in, never polled by the game)."""
import threading

from fastapi import APIRouter, HTTPException

from chessai import config, global_data
from chessai.vision import live_locator

router = APIRouter(prefix="/api/robot", tags=["Robot APIs"])

_lock = threading.Lock()
_yolo = None
_layout = None


def _resources():
    global _yolo, _layout
    if _layout is None:
        _layout = live_locator.load_reference_layout()
    if _yolo is None:
        _yolo = live_locator.make_yolo(num_threads=2)
    return _layout, _yolo


@router.get("/live_positions")
def live_positions():
    """Run one marker + YOLO pass on the newest raw frame. Called only when a client asks."""
    with global_data.frame_lock:
        frame = None if global_data.original_frame is None else global_data.original_frame.copy()
    if frame is None:
        raise HTTPException(status_code=409, detail="No camera frame is available yet.")
    if not _lock.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="A measurement is already running.")
    try:
        layout, yolo = _resources()
        calibration = live_locator.load_calibration()
        return live_locator.measure(frame, layout, calibration, yolo,
                                    config.PIECE_DETECTION_CLASS_NAMES)
    except live_locator.LiveLocatorError as error:
        raise HTTPException(status_code=409, detail=str(error))
    finally:
        _lock.release()
