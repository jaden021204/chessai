from __future__ import annotations

import cv2
import numpy as np

from chessai.config import (
    CELL_RECTANGLES,
    PIECE_DETECTION_CLASS_NAMES,
    PIECE_DETECTION_MODEL_PATH,
)
from chessai.dnn.yolo26s_ncnn import YOLO26sNCNNDetector
from chessai.profiling import span


class PieceDetector:
    def __init__(
        self,
        model_dir: str = PIECE_DETECTION_MODEL_PATH,
        class_names: list[str] = PIECE_DETECTION_CLASS_NAMES,
        score_thr: float = 0.35,
    ) -> None:
        self.class_names = list(class_names)
        if self.class_names != PIECE_DETECTION_CLASS_NAMES:
            raise ValueError(
                "Class names must match the 14 labels and order in config.py."
            )
        self.label_to_board_piece = {
            "B_A": "ba",
            "B_C": "bc",
            "B_E": "bb",
            "B_H": "bn",
            "B_K": "bk",
            "B_P": "bp",
            "B_R": "br",
            "R_A": "ra",
            "R_C": "rc",
            "R_E": "rb",
            "R_H": "rn",
            "R_K": "rk",
            "R_P": "rp",
            "R_R": "rr",
        }
        self.cell_boxes = np.asarray(CELL_RECTANGLES, dtype=np.float64).reshape(90, 4)
        cell_area = (self.cell_boxes[0, 2] - self.cell_boxes[0, 0]) * (
            self.cell_boxes[0, 3] - self.cell_boxes[0, 1]
        )
        self.min_overlap_area = 0.3 * cell_area  # 750.0 for 50x50 cells
        self.model = YOLO26sNCNNDetector(
            model_dir=model_dir,
            class_names=self.class_names,
            conf_threshold=score_thr,
        )
        self.model.load()

    @staticmethod
    def intersection_area(box1, box2):
        x1 = max(box1[0], box2[0])
        y1 = max(box1[1], box2[1])
        x2 = min(box1[2], box2[2])
        y2 = min(box1[3], box2[3])
        return max(0, x2 - x1) * max(0, y2 - y1)

    def detect(self, image, visualize=None, profile=None):
        boxes, scores, cls_inds = self.model.detect(image, visualize, profile=profile)

        with span(profile, "grid_snap_ms"):
            board = np.full(len(self.cell_boxes), "", dtype=object)
            detections = np.asarray(boxes, dtype=np.float64).reshape(-1, 4)
            if len(detections):
                cells = self.cell_boxes[:, None, :]
                dets = detections[None, :, :]
                overlap_w = np.clip(
                    np.minimum(cells[..., 2], dets[..., 2])
                    - np.maximum(cells[..., 0], dets[..., 0]),
                    0,
                    None,
                )
                overlap_h = np.clip(
                    np.minimum(cells[..., 3], dets[..., 3])
                    - np.maximum(cells[..., 1], dets[..., 1]),
                    0,
                    None,
                )
                valid = overlap_w * overlap_h > self.min_overlap_area
                masked_scores = np.where(
                    valid, np.asarray(scores, dtype=np.float64)[None, :], -np.inf
                )
                best = masked_scores.argmax(axis=1)
                for cell_index in np.flatnonzero(valid.any(axis=1)):
                    label = self.class_names[int(cls_inds[best[cell_index]])]
                    board[cell_index] = self.label_to_board_piece[label]
            board = board.reshape(10, 9)

        with span(profile, "grid_overlay_ms"):
            if visualize is not None:
                for rect in CELL_RECTANGLES:
                    cv2.rectangle(
                        visualize,
                        (rect[0], rect[1]),
                        (rect[2], rect[3]),
                        (0, 255, 0),
                        2,
                    )

        return board
