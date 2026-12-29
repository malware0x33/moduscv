
from __future__ import annotations

from dataclasses import dataclass
import math

import cv2
import numpy as np


@dataclass(frozen=True)
class BoardRect:
    x: int
    y: int
    side: int
    white_at_bottom: bool

    def squareCenter(self, square: str, jitter_frac: float = 0.0) -> tuple[int, int]:
        """Map algebraic notation to image coordinates with deterministic offsets. Jitter must be finite and at least zero but less than 0.25."""
        if not math.isfinite(jitter_frac) or not 0 <= jitter_frac < 0.25:
            raise ValueError("jitter_frac must be between 0 and 0.25 (exclusive)")
        fi = ord(square[0]) - ord("a")
        ri = int(square[1]) - 1
        if not self.white_at_bottom:
            fi, ri = 7 - fi, 7 - ri
        tile = self.side / 8
        cx = self.x + tile * (fi + 0.5 + jitter_frac * (2 * ((fi * 7 + 3) % 3 - 1)))
        cy = self.y + tile * (7 - ri + 0.5 + jitter_frac * (2 * ((ri * 5 + 1) % 3 - 1)))
        return int(cx), int(cy)

    def crop(self, image_bgr: np.ndarray) -> np.ndarray:
        return image_bgr[self.y:self.y + self.side, self.x:self.x + self.side]


CHESSCOM_LIGHT_BGR = np.array([198, 228, 139], dtype=np.uint8)  # rgb(139,228,198)=#8bc2ee? measured
CHESSCOM_GREEN_BGR = np.array([100, 84, 140], dtype=np.uint8)   # placeholder; recalibrated below


_BORDER_TILES = np.array(
    [(row, col) for row in range(8) for col in range(8)
     if row in (0, 7) or col in (0, 7)],
    dtype=np.int32,
)
_BORDER_PARITY = (_BORDER_TILES[:, 0] + _BORDER_TILES[:, 1]) % 2
_SAMPLE_X = np.array([0.18, 0.18, 0.82, 0.82])
_SAMPLE_Y = np.array([0.18, 0.82, 0.18, 0.82])


def _checkerPatternScores(image_lab: np.ndarray, rects: np.ndarray) -> np.ndarray:
    scores = np.zeros(len(rects), dtype=float)
    rows, cols = _BORDER_TILES.T
    parity = _BORDER_PARITY
    for start in range(0, len(rects), 512):
        batch = rects[start:start + 512]
        x = batch[:, 0, None, None]
        y = batch[:, 1, None, None]
        side = batch[:, 2, None, None]
        sample_x = (x + side * (cols[None, :, None] + _SAMPLE_X) / 8).astype(int)
        sample_y = (y + side * (rows[None, :, None] + _SAMPLE_Y) / 8).astype(int)
        tiles = np.median(image_lab[sample_y, sample_x], axis=2)
        colours = np.stack(
            [np.median(tiles[:, parity == p, :], axis=1) for p in (0, 1)], axis=1
        )
        separation = np.linalg.norm(colours[:, 0, :] - colours[:, 1, :], axis=1)
        own = np.linalg.norm(tiles - colours[:, parity, :], axis=2)
        other = np.linalg.norm(tiles - colours[:, 1 - parity, :], axis=2)
        agreement = np.mean(own + 4 < other, axis=1)
        ratio = separation / (np.median(own, axis=1) + 4)
        valid = (separation >= 14) & (agreement >= 0.70) & (ratio >= 1.5)
        scores[start:start + len(batch)] = np.where(valid, ratio * agreement**4, 0)
    return scores


def _perimeterEdgeAlignment(edges: np.ndarray, rect: BoardRect) -> float:
    h, w = edges.shape
    x, y, side = rect.x, rect.y, rect.side
    if x < 0 or y < 0 or x + side > w or y + side > h:
        return 0.0
    inset = max(3, round(side * .04))
    radius = max(2, min(5, round(side * .004)))
    vertical = edges[y + inset:y + side - inset]
    horizontal = edges[:, x + inset:x + side - inset]

    def verticalStrength(near: int) -> float:
        return max(
            float(vertical[:, col].mean() / 255)
            for col in range(max(0, near - radius), min(w, near + radius + 1))
        )

    def horizontalStrength(near: int) -> float:
        return max(
            float(horizontal[row].mean() / 255)
            for row in range(max(0, near - radius), min(h, near + radius + 1))
        )

    return sum((
        verticalStrength(x), verticalStrength(x + side - 1),
        horizontalStrength(y), horizontalStrength(y + side - 1),
    )) / 4


def _refineBoardEdges(edges: np.ndarray, rect: BoardRect, radius: int) -> BoardRect:
    h, w = edges.shape
    x0, y0, side = rect.x, rect.y, rect.side
    x1 = min(w, x0 + side)
    y1 = min(h, y0 + side)

    def strongestVertical(near: int) -> tuple[int, float]:
        xs = np.arange(max(0, near - radius), min(w, near + radius + 1))
        strengths = edges[y0:y1, xs].mean(axis=0) / 255.0
        index = int(np.argmax(strengths))
        return int(xs[index]), float(strengths[index])

    def strongestHorizontal(near: int) -> tuple[int, float]:
        ys = np.arange(max(0, near - radius), min(h, near + radius + 1))
        strengths = edges[ys, x0:x1].mean(axis=1) / 255.0
        index = int(np.argmax(strengths))
        return int(ys[index]), float(strengths[index])

    left, left_strength = strongestVertical(x0)
    right, right_strength = strongestVertical(x0 + side - 1)
    top, top_strength = strongestHorizontal(y0)
    bottom, bottom_strength = strongestHorizontal(y0 + side - 1)
    width = right - left + 1
    height = bottom - top + 1
    if (
        min(left_strength, right_strength, top_strength, bottom_strength) < 0.15
        or width <= 0
        or height <= 0
        or abs(width - height) > 0.04 * max(width, height)
    ):
        return rect
    return BoardRect(left, top, min(width, height), rect.white_at_bottom)


def detectBoard(
    image_bgr: np.ndarray,
    white_at_bottom: bool = True,
    min_side_fraction: float = 0.30,
    verbose: bool = False,
    expect_side: int | None = None,
    expect_board: BoardRect | None = None,
) -> BoardRect | None:
    """Rank contour and previous rectangles by checkerboard colours and perimeter alignment. The returned rectangle preserves the supplied orientation without inferring piece colour."""
    h, w = image_bgr.shape[:2]
    gray = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY)
    blurred = cv2.GaussianBlur(gray, (5, 5), 0)
    thresh = cv2.adaptiveThreshold(
        blurred, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 35, 5
    )
    contours, _ = cv2.findContours(thresh, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    rects: list[BoardRect] = []
    candidates = 0
    for cnt in contours:
        approx = cv2.approxPolyDP(cnt, 0.02 * cv2.arcLength(cnt, True), True)
        if len(approx) != 4:
            continue
        candidates += 1
        x, y, bw, bh = cv2.boundingRect(approx)
        if bw < min_side_fraction * w or bh < min_side_fraction * h:
            continue
        if abs(bw - bh) > 0.08 * max(bw, bh):
            continue  # not square
        if expect_side is not None:
            ratio = max(bw, bh) / expect_side
            if ratio < 0.55 or ratio > 1.9:
                continue
        side = min(bw, bh)
        if x + side <= w and y + side <= h:
            rects.append(BoardRect(x, y, side, white_at_bottom))
    if expect_board is not None:
        previous = BoardRect(
            expect_board.x, expect_board.y, expect_board.side, white_at_bottom,
        )
        if (previous.x >= 0 and previous.y >= 0
                and previous.x + previous.side <= w
                and previous.y + previous.side <= h
                and previous not in rects):
            rects.append(previous)
    best = None
    if rects:
        lab = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2LAB)
        boxes = np.array([(r.x, r.y, r.side) for r in rects], dtype=np.int32)
        scores = _checkerPatternScores(lab, boxes)
        if np.any(scores > 0):
            edges = cv2.Canny(gray, 60, 180)
            alignment = np.array([
                _perimeterEdgeAlignment(edges, rect) for rect in rects
            ])
            index = int(np.argmax(scores * (1 + alignment)))
            if scores[index] > 0:
                best = rects[index]
    if verbose:
        print(f"[detect_board] contours with 4 corners: {candidates}; best: {best}")
    return best


def detectBoardByEdgeDensity(
    image_bgr: np.ndarray,
    white_at_bottom: bool = True,
    verbose: bool = False,
    expect_board: BoardRect | None = None,
) -> BoardRect | None:
    """Reuse previous bounds when checkerboard colours still match. Otherwise search edge projections, then refine candidate borders before choosing a rectangle."""
    h, w = image_bgr.shape[:2]
    gray = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(gray, 60, 180)

    hproj = edges.sum(axis=1) / 255.0
    vproj = edges.sum(axis=0) / 255.0

    lab = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2LAB)
    if expect_board is not None:
        x, y, side = expect_board.x, expect_board.y, expect_board.side
        if x >= 0 and y >= 0 and x + side <= w and y + side <= h:
            previous = np.array([(x, y, side)], dtype=np.int32)
            if _checkerPatternScores(lab, previous)[0] > 0:
                board = BoardRect(x, y, side, white_at_bottom)
                if verbose:
                    print(f"[detect_board_by_edge_density] validated previous board: {board}")
                return board

    candidates: list[tuple[int, int, int]] = []
    step = max(20, min(h, w) // 40)
    for size in range(int(0.35 * min(h, w)), int(0.95 * min(h, w)), step):
        for y in range(0, h - size, step):
            for x in range(0, w - size, step):
                hp = hproj[y:y + size].mean()
                vp = vproj[x:x + size].mean()
                if hp < 8 or vp < 8:
                    continue
                candidates.append((x, y, size))
    best = None
    if candidates:
        boxes = np.asarray(candidates, dtype=np.int32)
        scores = _checkerPatternScores(lab, boxes)
        if np.any(scores > 0):
            for index in np.argsort(scores)[-12:][::-1]:
                if scores[index] <= 0:
                    break
                x, y, size = boxes[index]
                coarse = BoardRect(int(x), int(y), int(size), white_at_bottom)
                refined = _refineBoardEdges(edges, coarse, step)
                refined_box = np.array([(refined.x, refined.y, refined.side)], dtype=np.int32)
                refined_score = _checkerPatternScores(lab, refined_box)[0]
                if refined_score > 0 and (best is None or refined_score > best[0]):
                    best = (refined_score, refined)
    if verbose:
        print(f"[detect_board_by_edge_density] best: {best[1] if best else None}")
    return None if best is None else best[1]
