import time
import unittest
from unittest.mock import patch

import numpy as np

from chessai import config, global_data
from chessai.routers import vision
from chessai.vision.board_stabilizer import BoardStabilizer
from chessai.vision.piece_detector import PieceDetector


def old_snap(detector, boxes, scores, cls_inds):
    board = ["" for _ in config.CELL_RECTANGLES]
    for index, rect in enumerate(config.CELL_RECTANGLES):
        area = (rect[2] - rect[0]) * (rect[3] - rect[1])
        found = [i for i, b in enumerate(boxes)
                 if PieceDetector.intersection_area(rect, b) > 0.3 * area]
        if found:
            best = max(found, key=lambda i: scores[i])
            board[index] = detector.label_to_board_piece[
                detector.class_names[int(cls_inds[best])]]
    return np.asarray(board, dtype=object).reshape(10, 9)


class FakeModel:
    def __init__(self):
        self.result = None

    def detect(self, image, visualize, profile=None):
        return self.result


class VectorizedSnapTests(unittest.TestCase):
    def make_detector(self):
        detector = PieceDetector.__new__(PieceDetector)
        detector.class_names = list(config.PIECE_DETECTION_CLASS_NAMES)
        detector.label_to_board_piece = {
            "B_A": "ba", "B_C": "bc", "B_E": "bb", "B_H": "bn", "B_K": "bk",
            "B_P": "bp", "B_R": "br", "R_A": "ra", "R_C": "rc", "R_E": "rb",
            "R_H": "rn", "R_K": "rk", "R_P": "rp", "R_R": "rr",
        }
        detector.cell_boxes = np.asarray(config.CELL_RECTANGLES, dtype=np.float64)
        detector.min_overlap_area = 750.0
        detector.model = FakeModel()
        return detector

    def test_cell_boxes_precomputed(self):
        with patch("chessai.vision.piece_detector.YOLO26sNCNNDetector"):
            detector = PieceDetector()
        self.assertEqual(detector.cell_boxes.shape, (90, 4))
        x, y = config.CELL_CENTER_POSITIONS[0][0]
        self.assertEqual(detector.cell_boxes[0].tolist(), [x - 25, y - 25, x + 25, y + 25])

    def test_matches_original_loop_on_random_detections(self):
        detector = self.make_detector()
        rng = np.random.default_rng(1)
        for _ in range(50):
            n = int(rng.integers(0, 40))
            xy = rng.uniform([100, 0], [1100, 1150], size=(n, 2))
            wh = rng.uniform(20, 120, size=(n, 2))
            boxes = np.hstack([xy, xy + wh])
            scores = np.round(rng.uniform(0.3, 1, n), 1)  # ties on purpose
            cls = rng.integers(0, 14, n)
            detector.model.result = (boxes, scores, cls)
            np.testing.assert_array_equal(
                detector.detect(None), old_snap(detector, boxes, scores, cls))

    def test_no_detections(self):
        detector = self.make_detector()
        detector.model.result = (np.empty((0, 4)), np.empty(0), np.empty(0))
        self.assertTrue((detector.detect(None) == "").all())


class StabilizerTests(unittest.TestCase):
    def board(self, piece):
        board = np.full((10, 9), "", dtype=object)
        board[0, 0] = piece
        return board

    def test_needs_two_of_last_three(self):
        stabilizer = BoardStabilizer()
        self.assertIsNone(stabilizer.update(self.board("br"), 1))
        self.assertIsNone(stabilizer.update(self.board("rr"), 2))
        accepted = stabilizer.update(self.board("br"), 3)
        self.assertEqual(accepted[0][0, 0], "br")
        self.assertEqual(accepted[1], 3)
        # An unstable frame yields nothing, so the published board is left unchanged.
        self.assertIsNone(stabilizer.update(self.board("rk"), 4))
        self.assertEqual(len(stabilizer.history), 3)

    def test_switches_after_two_new_frames(self):
        stabilizer = BoardStabilizer()
        for i, p in enumerate(["br", "br", "rr"]):
            stabilizer.update(self.board(p), i)
        self.assertEqual(stabilizer.update(self.board("rr"), 9)[0][0, 0], "rr")


class DebugRequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_debug_requests_are_timestamped(self):
        global_data.last_debug_request = None
        await vision.debug_frame()
        first = global_data.last_debug_request
        self.assertIsNotNone(first)
        global_data.last_debug_request = None
        await vision.debug_aligned_frame()
        self.assertIsNotNone(global_data.last_debug_request)
        global_data.last_debug_request = None
        await vision.original_snapshot()
        self.assertIsNone(global_data.last_debug_request)


if __name__ == "__main__":
    unittest.main()
