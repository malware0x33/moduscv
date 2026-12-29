
from __future__ import annotations

import cv2
import numpy as np

from .board_geometry import BoardRect


_WEB_GLYPH_HEX = {
    # mormalised white numeral masks from the supplied 3 and 10 minute
    # chess.com selector captures.
    "1": (
        "0001ff0001ff003fff0fffff3fffff3fffff3fffff3fffff3fffff3fffff3fff"
        "ff3f07fff007fff007ff0007ff0007ff0007ff0007ff0007ff0007ff0007ff00"
        "07ff0007ff0007ff0007ff0007ff0007ff0007ff0007ff0007ff0007ff0007ff"
    ),
    "0": (
        "01ffc001ffc007ffe00ffff01ffff81ffff81ffffc3ffffc3fc1feff01fe"
        "ff01feff00feff00feff00ffff00ffff00ffff00ffff00ffff00feff00fe"
        "ff00feff01fe3fc1fe3fc1fe3fe7fc1ffffc1ffff80ffff00ffff007ffe"
        "003ffc0003c00"
    ),
    "3": (
        "fffffefffffefffffefffffefffffefffffefffffefffffc001ff0003fe0"
        "003fe000ffc001ff0001ffe001ffe001fffc01fffe01fffe000fff000fff0"
        "001ff0001ffe001ffe001fffe0ffffffffefffffefffffcfffffcfffff01ff"
        "fe000fc00"
    ),
}


def _maskFromHex(value: str) -> np.ndarray:
    bits = np.unpackbits(np.frombuffer(bytes.fromhex(value), dtype=np.uint8))
    return bits.reshape(32, 24).astype(bool)


def _hersheyDigitMask(digit: str) -> np.ndarray:
    canvas = np.zeros((50, 50, 3), dtype=np.uint8)
    cv2.putText(canvas, digit, (5, 32), cv2.FONT_HERSHEY_SIMPLEX,
                .7, (240, 240, 240), 2, cv2.LINE_AA)
    hsv = cv2.cvtColor(canvas, cv2.COLOR_BGR2HSV)
    white = cv2.inRange(hsv, (0, 0, 160), (179, 90, 255))
    x, y, width, height = cv2.boundingRect(white)
    return cv2.resize(white[y:y + height, x:x + width],
                      (24, 32), interpolation=cv2.INTER_NEAREST) > 0


_DIGIT_TEMPLATES = {
    digit: (_maskFromHex(encoded), _hersheyDigitMask(digit))
    for digit, encoded in _WEB_GLYPH_HEX.items()
}


def _panelVisible(frame: np.ndarray, board: BoardRect) -> bool:
    height, width = frame.shape[:2]
    return (
        board.side >= 300
        and board.x >= 0
        and board.y >= 0
        and board.x + round(1.64 * board.side) < width
        and board.y + board.side <= height
    )


def _goldIcons(frame: np.ndarray, board: BoardRect) -> list[tuple[int, int, int, int, int]]:
    side = board.side
    left = board.x + round(1.08 * side)
    right = board.x + round(1.34 * side)
    top = board.y + round(.04 * side)
    bottom = board.y + round(.26 * side)
    hsv = cv2.cvtColor(frame[top:bottom, left:right], cv2.COLOR_BGR2HSV)
    gold = cv2.inRange(hsv, (17, 100, 140), (30, 255, 255))
    count, _labels, stats, _centroids = cv2.connectedComponentsWithStats(gold)
    return [
        (left + int(x), top + int(y), int(w), int(h), int(area))
        for x, y, w, h, area in stats[1:count]
        if area >= 40
    ]


def _whiteFraction(frame: np.ndarray, x0: int, y0: int, x1: int, y1: int) -> float:
    if x1 <= x0 or y1 <= y0:
        return 0.0
    hsv = cv2.cvtColor(frame[y0:y1, x0:x1], cv2.COLOR_BGR2HSV)
    return float(np.mean((hsv[:, :, 1] < 90) & (hsv[:, :, 2] > 160)))


def findPlayOnlineButton(frame: np.ndarray, board: BoardRect) -> tuple[int, int] | None:
    if not _panelVisible(frame, board):
        return None
    side = board.side
    for x, y, w, h, area in _goldIcons(frame, board):
        center_x, center_y = x + w / 2, y + h / 2
        if not (
            .045 <= w / side <= .09
            and .05 <= h / side <= .10
            and area / (side * side) >= .0013
            and .12 <= (center_x - board.x - side) / side <= .23
            and .10 <= (center_y - board.y) / side <= .22
        ):
            continue
        # The Play Online label is white on a broad, dark card.  The smaller
        # lightning icon in a time control selector cannot pass the size test.
        text_x0 = board.x + round(1.22 * side)
        text_x1 = board.x + round(1.58 * side)
        text_y0 = board.y + round(.10 * side)
        text_y1 = board.y + round(.19 * side)
        if _whiteFraction(frame, text_x0, text_y0, text_x1, text_y1) < .025:
            continue
        return board.x + round(1.36 * side), board.y + round(.155 * side)
    return None


def _selectorGlyphs(frame: np.ndarray, board: BoardRect):
    side = board.side
    x0 = board.x + round(1.22 * side)
    x1 = board.x + round(1.55 * side)
    y0 = board.y + round(.055 * side)
    y1 = board.y + round(.125 * side)
    hsv = cv2.cvtColor(frame[y0:y1, x0:x1], cv2.COLOR_BGR2HSV)
    white = cv2.inRange(hsv, (0, 0, 160), (179, 90, 255))
    count, _labels, stats, _centroids = cv2.connectedComponentsWithStats(white)
    glyphs = sorted(
        (
            (x0 + int(gx), y0 + int(gy), int(gw), int(gh))
            for gx, gy, gw, gh, area in stats[1:count]
            if gh >= .010 * side and area >= .000018 * side * side
        ),
        key=lambda glyph: glyph[0],
    )
    return white, (x0, y0), glyphs


def _digitShape(white: np.ndarray, origin: tuple[int, int], glyph) -> str | None:
    x, y, width, height = glyph
    x0, y0 = origin
    mask = white[y - y0:y - y0 + height, x - x0:x - x0 + width]
    if mask.size == 0:
        return None
    norm = cv2.resize(mask, (24, 32), interpolation=cv2.INTER_NEAREST) > 0
    scores = sorted(
        (
            min(float(np.mean(norm != template)) for template in templates),
            digit,
        )
        for digit, templates in _DIGIT_TEMPLATES.items()
    )
    if scores[0][0] > .16 or scores[1][0] - scores[0][0] < .07:
        return None
    return scores[0][1]


def _selectedMinutes(frame: np.ndarray, board: BoardRect) -> int | None:
    """Resolve only 1, 3 or 10 minute selector labels, requiring numeral and min glyph geometry. Unresolved text returns None."""
    white, origin, glyphs = _selectorGlyphs(frame, board)
    if len(glyphs) < 4:
        return None
    first = _digitShape(white, origin, glyphs[0])
    if first not in ("1", "3"):
        return None
    index = 1
    if first == "1" and len(glyphs) >= 5:
        next_glyph = glyphs[1]
        gap = next_glyph[0] - (glyphs[0][0] + glyphs[0][2])
        if gap <= .012 * board.side and next_glyph[3] >= .9 * glyphs[0][3]:
            if _digitShape(white, origin, next_glyph) != "0":
                return None
            index = 2
    if len(glyphs) < index + 3:
        return None
    m, i, n = glyphs[index:index + 3]
    digit_height = glyphs[0][3]
    if not (
        .60 <= m[3] / digit_height <= .90
        and .60 <= i[3] / digit_height <= .90
        and .60 <= n[3] / digit_height <= .90
        and 1.15 <= m[2] / m[3] <= 1.9
        and .15 <= i[2] / i[3] <= .5
        and .65 <= n[2] / n[3] <= 1.3
        and 0 <= m[0] - (glyphs[index - 1][0] + glyphs[index - 1][2]) <= .02 * board.side
    ):
        return None
    return 10 if index == 2 else int(first)


def findTimeControlSelector(
    frame: np.ndarray, board: BoardRect
) -> tuple[int, int, int | None] | None:
    """Return the selector centre in frame coordinates with the recognised duration. An unresolved duration is None inside the tuple; an absent selector returns None."""
    if not _panelVisible(frame, board):
        return None
    side = board.side
    if findPlayOnlineButton(frame, board) is not None:
        return None
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)

    def medianAt(fx: float, fy: float) -> float:
        x = board.x + round(fx * side)
        y = board.y + round(fy * side)
        return float(np.median(gray[y - 5:y + 5, x - 5:x + 5]))

    card = medianAt(1.52, .09)
    above = medianAt(1.52, .02)
    if not (45 <= card <= 80 and card - above >= 8):
        return None
    x0 = board.x + round(1.22 * side)
    x1 = board.x + round(1.55 * side)
    y0 = board.y + round(.055 * side)
    y1 = board.y + round(.125 * side)
    if _whiteFraction(frame, x0, y0, x1, y1) < .015:
        return None
    return board.x + round(1.34 * side), board.y + round(.09 * side), _selectedMinutes(frame, board)


def _timeControlBands(frame: np.ndarray, board: BoardRect) -> list[tuple[int, int]]:
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    side = board.side
    x = board.x + round(1.12 * side)
    top = board.y + round(.25 * side)
    bottom = min(frame.shape[0], board.y + round(.78 * side))
    strip = gray[top:bottom, x - 4:x + 4]
    if strip.size == 0:
        return []
    values = np.median(strip, axis=1)
    card = (44 <= values) & (values <= 85)
    bands = []
    start = None
    for offset, visible in enumerate(card):
        if visible and start is None:
            start = offset
        elif not visible and start is not None:
            if offset - start >= .025 * side:
                bands.append((top + start, top + offset - 1))
            start = None
    if start is not None and len(card) - start >= .025 * side:
        bands.append((top + start, bottom - 1))
    return bands


def _expandedTimeControlRows(
    frame: np.ndarray, board: BoardRect
) -> tuple[int, int, int] | None:
    if findTimeControlSelector(frame, board) is None:
        return None
    side = board.side
    bands = _timeControlBands(frame, board)
    if len(bands) < 3:
        return None

    # The Recent group is optional. Anchor the three required rows to the
    # green Rapid stopwatch instead of assuming fixed offsets from the board.
    left = board.x + round(1.08 * side)
    right = board.x + round(1.16 * side)
    top = board.y + round(.35 * side)
    bottom = min(frame.shape[0], board.y + round(.78 * side))
    hsv = cv2.cvtColor(frame[top:bottom, left:right], cv2.COLOR_BGR2HSV)
    green = cv2.inRange(hsv, (30, 45, 45), (95, 255, 255))
    count, _labels, stats, _centroids = cv2.connectedComponentsWithStats(green)
    for x, y, width, height, area in stats[1:count]:
        if not (
            .01 * side <= width <= .04 * side
            and .01 * side <= height <= .04 * side
            and area >= .0001 * side * side
        ):
            continue
        icon_bottom = top + int(y) + int(height)
        for index in range(2, len(bands)):
            gap = bands[index][0] - icon_bottom
            if not (.004 * side <= gap <= .06 * side):
                continue
            rows = bands[index - 2:index + 1]
            centers = tuple((start + end) // 2 for start, end in rows)
            spacing = (centers[1] - centers[0], centers[2] - centers[1])
            if all(.08 * side <= delta <= .16 * side for delta in spacing):
                return centers
    return None


def timeControlMenuExpanded(frame: np.ndarray, board: BoardRect) -> bool:
    if not _panelVisible(frame, board):
        return False
    return _expandedTimeControlRows(frame, board) is not None


def findTimeControlChoice(
    frame: np.ndarray, board: BoardRect, minutes: int
) -> tuple[int, int] | None:
    """Return frame coordinates for the requested 1, 3 or 10 minute row after menu geometry and label contrast checks pass."""
    if minutes not in (1, 3, 10) or not _panelVisible(frame, board):
        return None
    rows = _expandedTimeControlRows(frame, board)
    if rows is None:
        return None
    side = board.side
    x = board.x + round(1.176 * side)
    y = rows[(1, 3, 10).index(minutes)]
    radius = max(8, round(.025 * side))
    if _whiteFraction(frame, x - radius, y - radius, x + radius, y + radius) < .015:
        return None
    return x, y
