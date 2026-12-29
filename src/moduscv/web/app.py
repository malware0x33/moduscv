
from __future__ import annotations

import argparse
import ctypes
import math
import random
import threading
import time
from collections import deque
from contextlib import ExitStack
from dataclasses import replace

import chess

from ..engine import UciEngine
from ..maia3_engine import Maia3OnnxEngine
from ..humanize import gaussClamped, sampleRange
from ..state_tracker import StateTracker
from .board_geometry import BoardRect, detectBoard, detectBoardByEdgeDensity
from .chrome_runner import launchChrome
from .config import DEFAULT_CONFIG_PATH, loadEngineConfig
from .move_selection import (
    GOOD_FALLBACK_CHANCE, chooseClassifiedMove, chooseWeightedClassifiedMove,
    sampleGradeWeights,
)
from .promotion_vision import (
    PromotionTemplates,
    capturePromotionTemplates,
    enrichPromotionTemplates,
    findQueenPromotionChoice,
    identifyPromotedPiece,
    promotionPickerVisible,
)
from .screen_capture import ChromeScreenCapture, WindowOccludedError
from .startup_vision import (
    findPlayOnlineButton,
    findTimeControlChoice,
    findTimeControlSelector,
)


GAME_URL = "https://www.chess.com/play/"
RESULT_CLICK_RETRY_S = 8.0
START_CLICK_RETRY_S = 10.0
PLAY_ONLINE_RETRY_S = 5.0
TIME_CONTROL_RETRY_S = 2.0
TEMPO_LEAD_MS = 10_000
PROMOTION_RETRY_S = 5.0
PROMOTION_CONFIRM_TIMEOUT_S = 15.0
UNCLASSIFIED_MOVE_RETRY_S = 1.0
EXTRA_GRADE_CANDIDATES = 8
EXTRA_GRADE_TIMEOUT_S = 4.0
PENDING_REPLY_WINDOW_S = 5.0
PENDING_REPLY_MIN_SPAN_S = 0.6
PENDING_CONFIRM_TIMEOUT_S = 10.0
UNMATCHED_BOARD_TIMEOUT_S = 10.0
INVALID_BOARD_TIMEOUT_S = 10.0
EMPTY_ENGINE_CANDIDATE_RETRIES = 2


def _pKeyState() -> int:
    if not hasattr(ctypes, "windll"):
        return 0
    return ctypes.windll.user32.GetAsyncKeyState(ord("P"))


class PauseController:

    def __init__(self, key_state=None, clock=None) -> None:
        self._key_state = key_state or _pKeyState
        self._clock = clock or time.monotonic
        self._held = False
        self._paused = False
        self._paused_at: float | None = None
        self._paused_total = 0.0
        self._generation = 0
        self._last_wait_generation = 0
        self._lock = threading.Lock()
        self._running = threading.Event()
        self._running.set()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def poll(self) -> bool:
        state = self._key_state()
        held = bool(state & 0x8000)
        # The high bit catches a held key. The low bit catches a brief press
        # and release between polls when Windows still reports that event.
        message = None
        with self._lock:
            # The low bit can report a short press between polls. While P is
            # held, ignore it so key repeat cannot toggle pause a second time.
            pressed = not self._held and (held or bool(state & 1))
            self._held = held
            if pressed:
                now = self._clock()
                self._generation += 1
                if self._paused:
                    assert self._paused_at is not None
                    self._paused_total += now - self._paused_at
                    self._paused_at = None
                    self._paused = False
                    self._running.set()
                    message = "[web] resumed"
                else:
                    self._paused_at = now
                    self._paused = True
                    self._running.clear()
                    message = "[web] paused; press P to resume"
            paused = self._paused
        if message is not None:
            print(message, flush=True)
        return paused

    def __enter__(self):
        # GetAsyncKeyState's low bit can describe a press made before this
        # controller existed. Consume that history and baseline a held key
        # before the poller starts; the next press must be new.
        self._held = bool(self._key_state() & 0x8000)
        self._stop.clear()
        self._thread = threading.Thread(target=self._pollKeys, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self._stop.set()
        assert self._thread is not None
        self._thread.join(timeout=0.2)

    def _pollKeys(self) -> None:
        while not self._stop.is_set():
            self.poll()
            self._stop.wait(0.03)

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._paused

    def now(self) -> float:
        """Read the configured clock with completed and ongoing pauses subtracted, so confirmation deadlines advance only while execution remains active."""
        physical = self._clock()
        with self._lock:
            paused = self._paused_total
            if self._paused_at is not None:
                paused += physical - self._paused_at
        return physical - paused

    def wait(self) -> bool:
        """Block until execution resumes and report pause transitions since the previous wait, including a pause already completed between calls."""
        if self._thread is None:
            self.poll()
        while True:
            with self._lock:
                if not self._paused:
                    interrupted = self._generation != self._last_wait_generation
                    self._last_wait_generation = self._generation
                    return interrupted
            if self._thread is None:
                time.sleep(0.05)
                self.poll()
            else:
                self._running.wait(0.05)

def _sleepWithPause(seconds: float, pause: PauseController) -> bool:
    """Wait for active time to elapse, treating negative delays as zero. Return whether a pause transition interrupted the wait."""
    remaining = max(0.0, seconds)
    interrupted = False
    while remaining > 0:
        interrupted = pause.wait() or interrupted
        step = min(0.05, remaining)
        time.sleep(step)
        remaining -= step
    return pause.wait() or interrupted


class SpeedMatcher:

    def __init__(self, window: int = 6) -> None:
        if window < 1:
            raise ValueError("speed window must be at least 1")
        self.samples: deque[float] = deque(maxlen=window)

    def observe(self, seconds_since_last_seen_change: float) -> None:
        if 0.0 < seconds_since_last_seen_change < 120.0:
            self.samples.append(seconds_since_last_seen_change * 1000.0)

    @property
    def ms(self) -> int:
        if not self.samples:
            return 0
        mean = sum(self.samples) / len(self.samples)
        return int(min(mean, self.samples[-1]))


def classifyTiles(board_img, side: int, white_at_bottom: bool):
    """Read occupancy and colour, without identifying piece types, from an oriented BGR board crop. Dimensions inconsistent with the supplied side produce an empty mapping."""
    import cv2
    import numpy as np

    if board_img.shape[0] != side or board_img.shape[1] != side:
        return {}
    out = {}
    for ri in range(8):
        for fi in range(8):
            if white_at_bottom:
                rank = 8 - ri
                file_ = chr(ord("a") + fi)
            else:
                rank = ri + 1
                file_ = chr(ord("a") + (7 - fi))
            name = f"{file_}{rank}"
            y0, y1 = round(ri * side / 8), round((ri + 1) * side / 8)
            x0, x1 = round(fi * side / 8), round((fi + 1) * side / 8)
            patch = board_img[y0:y1, x0:x1]
            h, w = patch.shape[:2]
            lab = cv2.cvtColor(patch, cv2.COLOR_BGR2LAB)

            # Piece silhouettes stay near the centre. Corners normally retain
            # the square's colour even when the square is highlighted.
            ya, yb = max(1, int(h * .05)), max(2, int(h * .16))
            xa, xb = max(1, int(w * .05)), max(2, int(w * .16))
            corners = np.concatenate([
                lab[ya:yb, xa:xb].reshape(-1, 3),
                lab[ya:yb, w-xb:w-xa].reshape(-1, 3),
                lab[h-yb:h-ya, xa:xb].reshape(-1, 3),
                lab[h-yb:h-ya, w-xb:w-xa].reshape(-1, 3),
            ])
            background = np.median(corners, axis=0)
            delta = lab.astype(np.float32) - background
            distance = np.sqrt(np.sum(delta * delta, axis=2))
            mask = (distance > 13).astype(np.uint8)
            mask[:int(h * .12)] = 0
            mask[int(h * .92):] = 0
            mask[:, :int(w * .12)] = 0
            mask[:, int(w * .88):] = 0
            mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
            n, labels, stats, centroids = cv2.connectedComponentsWithStats(mask)
            candidates = [i for i in range(1, n)
                          if stats[i, cv2.CC_STAT_AREA] >= .015 * h * w
                          and stats[i, cv2.CC_STAT_WIDTH] >= .16 * w
                          # Real pieces extend into the upper part of a tile.
                          # A cursor or its hover glow near the tile below can
                          # otherwise look like a small dark piece.
                          and stats[i, cv2.CC_STAT_TOP] < .4 * h
                          and stats[i, cv2.CC_STAT_HEIGHT] >= .4 * h
                          and .2 * w <= centroids[i, 0] <= .8 * w]
            occupant = bool(candidates)
            is_white = False
            if occupant:
                component = max(candidates, key=lambda i: stats[i, cv2.CC_STAT_AREA])
                is_white = bool(np.median(lab[:, :, 0][labels == component]) > background[0])
            out[name] = (occupant, is_white)
    return out


def _boardObservationMismatches(
    board: chess.Board, obs: dict[str, tuple[bool, bool]],
) -> list[str]:
    mismatches = []
    for square in chess.SQUARES:
        name = chess.square_name(square)
        piece = board.piece_at(square)
        occupied, white = obs[name]
        if occupied != (piece is not None) or (piece is not None and white != piece.color):
            mismatches.append(name)
    return mismatches


def _raiseIfPendingTimedOut(
    tracker: StateTracker,
    pending: chess.Move,
    pending_at: float,
    observed_at: float,
    obs: dict[str, tuple[bool, bool]],
) -> None:
    """Raise RuntimeError with tracked FEN and square mismatches after an ordinary move misses confirmation. Promotion deadlines are handled separately."""
    if pending.promotion or observed_at - pending_at < PENDING_CONFIRM_TIMEOUT_S:
        return
    expected = tracker.board.copy(stack=False)
    expected.push(pending)
    mismatches = _boardObservationMismatches(expected, obs)
    raise RuntimeError(
        f"pending move {pending.uci()} could not be confirmed after "
        f"{PENDING_CONFIRM_TIMEOUT_S:g}s; tracked FEN {tracker.board.fen()}; "
        f"mismatched squares {mismatches[:12]}. Inspect the live board and "
        "OpenCV tile detection before restarting automation."
    )


def _raiseIfUnmatchedBoardTimedOut(
    tracker: StateTracker,
    obs: dict[str, tuple[bool, bool]],
    unresolved_since: float | None,
    observed_at: float,
) -> None:
    if (unresolved_since is None or
            observed_at - unresolved_since < UNMATCHED_BOARD_TIMEOUT_S):
        return
    mismatches = _boardObservationMismatches(tracker.board, obs)
    raise RuntimeError(
        f"unmatched board observation after {UNMATCHED_BOARD_TIMEOUT_S:g}s; "
        f"tracked FEN {tracker.board.fen()}; changed squares {mismatches[:12]}. "
        "Inspect the live board and OpenCV tile detection, including any "
        "promoted piece, before restarting automation."
    )


def inferWhiteAtBottom(obs: dict[str, tuple[bool, bool]]) -> bool | None:
    if len(obs) != 64:
        return None
    bottom = [obs[f"{file_}{rank}"] for rank in (1, 2) for file_ in "abcdefgh"]
    top = [obs[f"{file_}{rank}"] for rank in (7, 8) for file_ in "abcdefgh"]
    bottom_white = sum(occupied and white for occupied, white in bottom)
    bottom_black = sum(occupied and not white for occupied, white in bottom)
    top_white = sum(occupied and white for occupied, white in top)
    top_black = sum(occupied and not white for occupied, white in top)
    if bottom_white >= 10 and top_black >= 10 and bottom_black <= 2 and top_white <= 2:
        return True
    if bottom_black >= 10 and top_white >= 10 and bottom_white <= 2 and top_black <= 2:
        return False
    return None


def readOpening(board_img, side: int):
    """Bootstrap orientation and a position tracker from opening tile observations. Return the orientation, observations and tracker together, or None when synchronisation fails."""
    provisional = classifyTiles(board_img, side, white_at_bottom=True)
    orientation = inferWhiteAtBottom(provisional)
    if orientation is None:
        return None
    obs = provisional if orientation else classifyTiles(board_img, side, False)
    tracker = StateTracker()
    if not tracker.bootstrapFromTileObservations(obs, orientation):
        return None
    return orientation, obs, tracker


def legalQueenMove(position: chess.Board, uci: str) -> chess.Move | None:
    """Replace any pawn promotion candidate with queen promotion before checking legality. Malformed UCI strings and illegal moves return None."""
    try:
        move = chess.Move.from_uci(uci)
    except ValueError:
        return None
    piece = position.piece_at(move.from_square)
    if (piece is not None and piece.piece_type == chess.PAWN
            and chess.square_rank(move.to_square) in (0, 7)):
        move = chess.Move(move.from_square, move.to_square, promotion=chess.QUEEN)
    return move if move in position.legal_moves else None


def _hasWonHeading(gray, y0: int, y1: int) -> bool:
    import cv2
    import numpy as np

    heading = (gray[y0:y1, 190:450] > 185).astype(np.uint8)
    n, _labels, stats, _centroids = cv2.connectedComponentsWithStats(heading)
    glyphs = sorted(
        (190 + int(s[cv2.CC_STAT_LEFT]), y0 + int(s[cv2.CC_STAT_TOP]),
         int(s[cv2.CC_STAT_WIDTH]), int(s[cv2.CC_STAT_HEIGHT]))
        for s in stats[1:n]
        if s[cv2.CC_STAT_AREA] >= 20 and s[cv2.CC_STAT_HEIGHT] >= 12
    )
    for w_glyph, o_glyph, n_glyph in zip(glyphs, glyphs[1:], glyphs[2:]):
        wx, wy, ww, wh = w_glyph
        ox, oy, ow, oh = o_glyph
        nx, ny, nw, nh = n_glyph
        # Adjacent letters such as the joined "ff" in "Draw Offer" can have
        # the same bounding-box geometry as a W. A W has at least three
        # separate bright strokes across several rows of its middle section.
        wide = heading[wy - y0:wy - y0 + wh, wx - 190:wx - 190 + ww].astype(bool)
        w_middle = wide[wh // 4:3 * wh // 5]
        w_stroke_rows = sum(
            np.count_nonzero(row & ~np.pad(row[:-1], (1, 0))) >= 3
            for row in w_middle
        )
        if (w_stroke_rows >= 2
                and 300 <= wx <= 370
                and oy - wy >= 3 and ny - wy >= 3
                and 1.3 <= ww / ow <= 2.2
                and 1.3 <= ww / nw <= 2.3
                and .6 <= ow / nw <= 1.6
                and -3 <= ox - (wx + ww) <= 8
                and -3 <= nx - (ox + ow) <= 8
                and max(wy + wh, oy + oh, ny + nh)
                - min(wy + wh, oy + oh, ny + nh) <= 5):
            return True
    return False


def _hasDrawHeading(gray, y0: int, y1: int) -> bool:
    import cv2
    import numpy as np

    bright = (gray[y0:y1, 190:450] > 185).astype(np.uint8)
    count, _labels, stats, _centroids = cv2.connectedComponentsWithStats(bright)
    glyphs = sorted(
        (190 + int(row[cv2.CC_STAT_LEFT]), int(row[cv2.CC_STAT_TOP]),
         int(row[cv2.CC_STAT_WIDTH]), int(row[cv2.CC_STAT_HEIGHT]))
        for row in stats[1:count]
        if row[cv2.CC_STAT_AREA] >= 20 and row[cv2.CC_STAT_HEIGHT] >= 12
    )
    for index, (x, y, width, height) in enumerate(glyphs):
        if x < 300 or not 18 <= width <= 50 or len(glyphs) - index - 1 > 2:
            continue
        component = bright[y:y + height, x - 190:x - 190 + width].astype(bool)
        middle = component[height // 4:3 * height // 5]
        stroke_rows = sum(
            np.count_nonzero(row & ~np.pad(row[:-1], (1, 0))) >= 3
            for row in middle
        )
        if stroke_rows >= 2:
            return True
    return False


def findNewGameButton(board_img) -> tuple[int, int] | None:
    """Return button coordinates relative to the board crop only after result heading and panel checks pass for a supported layout."""
    import cv2
    import numpy as np

    h, w = board_img.shape[:2]
    if min(h, w) < 300 or abs(h - w) > .03 * max(h, w):
        return None
    normalized = cv2.resize(board_img, (640, 640), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(normalized, cv2.COLOR_BGR2GRAY)

    # The shorter White/Black Won panels and taller You Won! coach panel have
    # different heading and button rows, but share the same centered width.
    layouts = []
    if _hasWonHeading(gray, 75, 140) or _hasDrawHeading(gray, 75, 140):
        layouts.append((True, 100, 130, gray[130:165, 130:510], range(475, 555)))
    if _hasWonHeading(gray, 180, 270) or _hasDrawHeading(gray, 180, 270):
        layouts.append((False, 235, 285, gray[270:335, 130:510], range(360, 455)))

    # Check both panel layouts independently. Board pieces can resemble a
    # heading outside the real panel; its dark shoulders reject that layout.
    hsv = cv2.cvtColor(normalized, cv2.COLOR_BGR2HSV)
    for tall, shoulder_y0, shoulder_y1, interior, button_search in layouts:
        # These strips remain inside both the narrow and wide result panels.
        left = gray[shoulder_y0:shoulder_y1, 160:185]
        right = gray[shoulder_y0:shoulder_y1, 455:480]
        if min(np.mean(left < 75), np.mean(right < 75)) < .85:
            continue
        panel_gray = float(np.median(np.concatenate((left.ravel(), right.ravel()))))
        if panel_gray > 65 or np.mean(interior < 85) < (.80 if tall else .74):
            continue

        # The time label can change without affecting these button corners.
        button_rows = []
        for y in button_search:
            button_left = float(np.median(gray[y-3:y+4, 170:180]))
            button_right = float(np.median(gray[y-3:y+4, 460:470]))
            left_saturation = float(np.median(hsv[y-3:y+4, 170:180, 1]))
            right_saturation = float(np.median(hsv[y-3:y+4, 460:470, 1]))
            if (panel_gray + 10 <= button_left <= 120
                    and panel_gray + 10 <= button_right <= 120
                    and abs(button_left - button_right) <= 25
                    and max(left_saturation, right_saturation) <= 40):
                button_rows.append(y)
        runs = np.split(np.asarray(button_rows), np.where(np.diff(button_rows) > 1)[0] + 1)
        longest = max(runs, key=len)
        if len(longest) >= 18:
            return round(225 * w / 640), round(float(np.median(longest)) * h / 640)
    return None


def findStartGameButton(image_bgr, board: BoardRect) -> tuple[int, int] | None:
    """Return frame coordinates for a green button beside the board when button proportions and nearby selector contrast match the expected layout."""
    import cv2
    import numpy as np

    height, width = image_bgr.shape[:2]
    side = board.side
    if (side < 300 or board.x < 0 or board.y < 0
            or board.x + side > width or board.y + side > height):
        return None
    x0 = max(0, round(board.x + side * 1.04))
    x1 = min(width, round(board.x + side * 1.67))
    y0 = max(0, round(board.y + side * .10))
    y1 = min(height, round(board.y + side * .30))
    if x1 <= x0 or y1 <= y0:
        return None

    hsv = cv2.cvtColor(image_bgr[y0:y1, x0:x1], cv2.COLOR_BGR2HSV)
    green = cv2.inRange(hsv, (30, 55, 65), (95, 255, 240))
    count, _labels, stats, _centroids = cv2.connectedComponentsWithStats(green)
    for component in sorted(stats[1:count], key=lambda row: row[cv2.CC_STAT_AREA], reverse=True):
        x = x0 + int(component[cv2.CC_STAT_LEFT])
        y = y0 + int(component[cv2.CC_STAT_TOP])
        w = int(component[cv2.CC_STAT_WIDTH])
        h = int(component[cv2.CC_STAT_HEIGHT])
        area = int(component[cv2.CC_STAT_AREA])
        cx, cy = x + w // 2, y + h // 2
        if not (
            .35 <= w / side <= .58
            and .06 <= h / side <= .13
            and 3.6 <= w / h <= 7.0
            and area / (w * h) >= .70
            and .23 <= (cx - board.x - side) / side <= .46
            and .14 <= (cy - board.y) / side <= .26
        ):
            continue

        selector_y0 = max(0, y - round(.10 * side))
        selector_y1 = max(selector_y0 + 1, y - round(.015 * side))
        selector = image_bgr[selector_y0:selector_y1, x + w // 10:x + 9 * w // 10]
        if selector.size == 0 or np.mean(cv2.cvtColor(selector, cv2.COLOR_BGR2GRAY) < 100) < .75:
            continue
        label = image_bgr[y + h // 6:y + 5 * h // 6, x + w // 6:x + 5 * w // 6]
        if label.size == 0:
            continue
        label_hsv = cv2.cvtColor(label, cv2.COLOR_BGR2HSV)
        white_text = (label_hsv[:, :, 1] < 45) & (label_hsv[:, :, 2] > 190)
        if np.mean(white_text) < .025:
            continue
        return cx, cy
    return None


def activeGameVisible(image_bgr, board: BoardRect) -> bool:
    """Require clock contrast and the Moves tab underline without a recognised result panel. These visual cues do not establish the current chess position."""
    import cv2
    import numpy as np

    height, width = image_bgr.shape[:2]
    side = board.side
    if (side < 300 or board.x < 0 or board.y < 0
            or board.x + side > width or board.y + side > height):
        return False

    def grayRegion(x0, y0, x1, y1):
        if (x0 < 0 or y0 < 0 or x1 > width or y1 > height
                or x1 <= x0 or y1 <= y0):
            return None
        return cv2.cvtColor(image_bgr[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY)

    underlines = (
        grayRegion(
            board.x + round(1.05 * side), board.y + round(lo * side),
            board.x + round(1.24 * side), board.y + round(hi * side),
        )
        for lo, hi in ((.083, .090), (.094, .101))
    )
    if not any(
        underline is not None and np.mean(underline > 180) >= .45
        for underline in underlines
    ):
        return False

    clock_x0 = board.x + round(.87 * side)
    clock_x1 = board.x + round(.995 * side)
    clocks = (
        grayRegion(clock_x0, board.y - round(.070 * side),
                    clock_x1, board.y - round(.020 * side)),
        grayRegion(clock_x0, board.y + side + round(.020 * side),
                    clock_x1, board.y + side + round(.070 * side)),
    )
    clock_active = any(
        clock is not None and (
            np.median(clock) > 210 or
            (np.median(clock) < 90 and np.mean(clock > 210) > .04)
        )
        for clock in clocks
    )
    if not clock_active:
        return False
    return findNewGameButton(board.crop(image_bgr)) is None


def detectGameOverDialog(board_img) -> bool:
    return findNewGameButton(board_img) is not None


def _newGameButtonOnFrame(frame, *boards: BoardRect | None) -> tuple[int, int] | None:
    for candidate in boards:
        if (candidate is not None
                and candidate.x >= 0 and candidate.y >= 0
                and candidate.x + candidate.side <= frame.shape[1]
                and candidate.y + candidate.side <= frame.shape[0]):
            center = findNewGameButton(candidate.crop(frame))
            if center is not None:
                return candidate.x + center[0], candidate.y + center[1]
    return None


def _winDialogVisible(frame, *boards: BoardRect | None) -> bool:
    return _newGameButtonOnFrame(frame, *boards) is not None


def _grabBeforeMove(driver):
    if getattr(driver, "_capture_mode", None) == "stream":
        return driver.grab(max_age_s=0.5)
    return driver.grab()


def run(args) -> int:
    engine_config = getattr(args, "engine_config", None)
    if engine_config is None:
        engine_config = loadEngineConfig(getattr(args, "config", DEFAULT_CONFIG_PATH))
    with ExitStack() as cleanup:
        capture_options = {"capture_mode": engine_config.capture}
        if args.launch:
            existing_windows = ChromeScreenCapture.matchingHandles(args.title)
            launchChrome(GAME_URL)
            window_id = ChromeScreenCapture.waitForNewWindow(args.title, existing_windows)
            driver = ChromeScreenCapture(
                title_substr=args.title, window_id=window_id, **capture_options,
            )
        else:
            driver = ChromeScreenCapture(title_substr=args.title, **capture_options)
        if callable(close_driver := getattr(driver, "close", None)):
            cleanup.callback(close_driver)
        if engine_config.name == "cee":
            cee_options = {"elo": args.elo}
            if (depth_limit := getattr(args, "depth_limit", None)) is not None:
                cee_options["cee_depth_limit"] = depth_limit
            if (strength := getattr(args, "strength", None)) is not None:
                cee_options["cee_strength"] = strength
            engine = UciEngine(**cee_options)
        elif engine_config.name == "maia3":
            engine = Maia3OnnxEngine(
                engine_config.model_dir,
                self_elo=engine_config.self_elo,
                opponent_elo=engine_config.opponent_elo,
            )
        else:
            engine = UciEngine(engine_config.executable, elo=args.elo, backend="komodo")
        cleanup.callback(engine.close)
        try:
            grade_ranges = (
                engine_config.cee_grade_probabilities
                if engine_config.name == "cee" and getattr(args, "good_chance", None) is None
                else None
            )
            return _runLoop(args, driver, engine, grade_ranges=grade_ranges)
        except KeyboardInterrupt:
            print("[web] stopped")
            return 0
        except OSError as exc:
            if exc.errno == 1400:  # ERROR_INVALID_WINDOW_HANDLE
                print("[web] Chess.com window closed; stopped")
                return 0
            raise


def _runLoop(args, driver, engine, *, grade_ranges=None) -> int:
    with PauseController() as pause:
        return _runLoopActive(args, driver, engine, pause, grade_ranges=grade_ranges)


def _runLoopActive(args, driver, engine, pause: PauseController, *,
                   grade_ranges=None) -> int:
    tracker = StateTracker()
    legacy_good_chance = getattr(args, "good_chance", None)
    if legacy_good_chance is None:
        legacy_good_chance = GOOD_FALLBACK_CHANCE

    last_obs = None
    orientation: bool | None = None
    promotion_templates = None
    pending: chess.Move | None = None
    pending_at = 0.0
    promotion_started_at = 0.0
    promotion_before_board = None
    promotion_choice_count = 0
    promotion_last_click_at = 0.0
    promotion_stall_warned = False
    pending_other: chess.Move | None = None
    pending_other_frames = 0
    pending_other_sequence: int | None = None
    pending_other_since = 0.0
    pending_other_latest_at = 0.0
    pending_reply: chess.Move | None = None
    pending_reply_hits: deque[float] = deque()
    pending_reply_sequence: int | None = None
    pending_stall_warned = False
    provisional_move: chess.Move | None = None
    provisional_frames = 0
    provisional_since = 0.0
    provisional_sequence: int | None = None
    provisional_latest_at = 0.0
    fallback_frame_sequence = 0
    waiting_new_game = False
    saw_intermission = False
    opening_key: tuple[bool, str] | None = None
    opening_frames = 0
    win_dialog_frames = 0
    new_game_click_sent = False
    new_game_clicked_at = 0.0
    start_game_frames = 0
    start_game_click_sent = False
    start_game_clicked_at = 0.0
    awaiting_active_game = False
    active_game_frames = 0
    active_game_wait_logged = False
    play_online_frames = 0
    play_online_clicked_at = 0.0
    time_selector_frames = 0
    time_selector_clicked_at = 0.0
    time_choice_frames = 0
    time_choice_clicked_at = 0.0
    time_confirmed_frames = 0
    speed_matcher = SpeedMatcher(window=args.speed_window)
    opponent_turn_started_at: float | None = None
    our_turn_started_at: float | None = None
    click_overhead_ms = 0.0
    ply_count = 0
    first_move_done = False
    last_good_board: BoardRect | None = None
    selection_fen: str | None = None
    selection_candidates: tuple[str, ...] = ()
    selection_labels: dict[str, str] | None = None
    selection_weights: dict[str, int] | None = None
    selection_choice: str | None = None
    selection_none_logged = False
    selection_none_since: float | None = None
    selection_expanded = False
    occlusion_warned = False
    mismatch_key: tuple[tuple[str, tuple[bool, bool]], ...] | None = None
    mismatch_since = 0.0
    mismatch_logged = False
    mismatch_frames = 0
    mismatch_sequence: int | None = None
    mismatch_latest_at = 0.0
    mismatch_unresolved_since: float | None = None
    mismatch_two_ply_checked = False
    empty_candidates_fen: str | None = None
    empty_candidates_attempts = 0
    bad_observation_since: float | None = None
    template_stable_frames = 0
    template_stable_sequence: int | None = None
    template_enriched_fen: str | None = None
    while True:
        pause.wait()
        if (pending is not None and pending.promotion
                and pause.now() - promotion_started_at >= PROMOTION_CONFIRM_TIMEOUT_S):
            raise RuntimeError(
                f"queen promotion {pending.uci()} could not be confirmed after "
                f"{PROMOTION_CONFIRM_TIMEOUT_S:g}s"
            )
        if (pending is not None and pending.promotion
                and pause.now() - pending_at > PROMOTION_RETRY_S
                and not promotion_stall_warned):
            print(f"[promotion] still awaiting queen selection for {pending.uci()}; checking picker")
            promotion_stall_warned = True
        try:
            if callable(grab_with_sequence := getattr(driver, "grabWithSequence", None)):
                img, frame_sequence = grab_with_sequence()
            else:
                img = driver.grab()
                fallback_frame_sequence += 1
                frame_sequence = fallback_frame_sequence
        except WindowOccludedError as exc:
            if not occlusion_warned:
                print(f"[web] {exc}; waiting for Chrome to be visible")
            occlusion_warned = True
            time.sleep(0.2)
            continue
        if occlusion_warned:
            print("[web] Chrome visible; resuming capture")
            occlusion_warned = False
        board = detectBoard(
            img,
            white_at_bottom=orientation if orientation is not None else True,
            verbose=args.verbose,
            expect_side=last_good_board.side if last_good_board else None,
            expect_board=last_good_board,
        )
        if board is None:
            board = detectBoardByEdgeDensity(
                img,
                white_at_bottom=orientation if orientation is not None else True,
                verbose=args.verbose,
                expect_board=last_good_board,
            )
        new_game_button = _newGameButtonOnFrame(img, last_good_board, board)
        if new_game_button is not None:
            win_dialog_frames += 1
            if win_dialog_frames == 2:
                print("[web] game result dialog detected; waiting for a new game")
                waiting_new_game = True
                saw_intermission = True
                pending = None
                promotion_before_board = None
                promotion_choice_count = 0
                promotion_stall_warned = False
                pending_other = None
                pending_other_frames = 0
                pending_other_sequence = None
                pending_reply = None
                pending_reply_hits.clear()
                pending_reply_sequence = None
                provisional_move = None
                provisional_frames = 0
                provisional_sequence = None
                opening_key = None
                opening_frames = 0
            if (win_dialog_frames >= 2 and getattr(args, "click_new_game", False)
                    and (not new_game_click_sent
                         or pause.now() - new_game_clicked_at >= RESULT_CLICK_RETRY_S)):
                if pause.wait():
                    continue
                driver.click(*new_game_button)
                retry = new_game_click_sent
                new_game_click_sent = True
                new_game_clicked_at = pause.now()
                print(f"[web] {'retried' if retry else 'clicked'} New X min at {new_game_button}")
            time.sleep(0.2)
            continue
        win_dialog_frames = 0
        play_online_button = (
            findPlayOnlineButton(img, board) if board is not None else None
        )
        if play_online_button is not None:
            play_online_frames += 1
            if (play_online_frames >= 2
                    and pause.now() - play_online_clicked_at >= PLAY_ONLINE_RETRY_S):
                if pause.wait():
                    continue
                driver.click(*play_online_button)
                play_online_clicked_at = pause.now()
                print(f"[web] clicked Play Online at {play_online_button}")
            saw_intermission = True
            last_obs = None
            time_confirmed_frames = 0
            time_selector_frames = 0
            time_choice_frames = 0
            time.sleep(0.2)
            continue
        play_online_frames = 0

        initial_minutes = getattr(args, "initial_minutes", None)
        start_game_button = findStartGameButton(img, board) if board is not None else None
        if initial_minutes is not None and board is not None:
            choice = findTimeControlChoice(img, board, initial_minutes)
            if choice is not None:
                time_choice_frames += 1
                time_selector_frames = 0
                time_confirmed_frames = 0
                if (time_choice_frames >= 2
                        and pause.now() - time_choice_clicked_at >= TIME_CONTROL_RETRY_S):
                    if pause.wait():
                        continue
                    driver.click(*choice)
                    time_choice_clicked_at = pause.now()
                    print(f"[web] selected {initial_minutes} min at {choice}")
                time.sleep(0.2)
                continue
            time_choice_frames = 0
            selector = findTimeControlSelector(img, board)
            if selector is not None:
                sx, sy, selected_minutes = selector
                if selected_minutes != initial_minutes:
                    time_confirmed_frames = 0
                    # A closed setup panel shows Start Game immediately below
                    # the selector. In the expanded menu it is much lower;
                    # clicking the selector there would close the menu again.
                    if start_game_button is None:
                        time_selector_frames = 0
                        time.sleep(0.2)
                        continue
                    time_selector_frames += 1
                    if (time_selector_frames >= 2
                            and pause.now() - time_selector_clicked_at >= TIME_CONTROL_RETRY_S
                            and pause.now() - time_choice_clicked_at >= TIME_CONTROL_RETRY_S):
                        if pause.wait():
                            continue
                        driver.click(sx, sy)
                        time_selector_clicked_at = pause.now()
                        print(f"[web] opened time control for {initial_minutes} min")
                    time.sleep(0.2)
                    continue
                time_selector_frames = 0
                time_confirmed_frames += 1
            else:
                time_selector_frames = 0
                time_confirmed_frames = 0
        else:
            time_confirmed_frames = 0
        if start_game_button is not None:
            if initial_minutes is not None and time_confirmed_frames < 2:
                time.sleep(0.2)
                continue
            start_game_frames += 1
            if (start_game_frames >= 2
                    and (not start_game_click_sent
                         or pause.now() - start_game_clicked_at >= START_CLICK_RETRY_S)):
                if pause.wait():
                    continue
                driver.click(*start_game_button)
                retry = start_game_click_sent
                start_game_click_sent = True
                start_game_clicked_at = pause.now()
                awaiting_active_game = True
                active_game_frames = 0
                active_game_wait_logged = False
                last_obs = None
                orientation = None
                tracker = StateTracker()
                last_good_board = None
                pending = None
                selection_fen = None
                first_move_done = False
                print(f"[web] {'retried' if retry else 'clicked'} Start Game at {start_game_button}")
            elif (start_game_click_sent and not active_game_wait_logged
                  and pause.now() - start_game_clicked_at >= 3.0):
                print("[web] waiting for an opponent and active game")
                active_game_wait_logged = True
            time.sleep(0.2)
            continue
        start_game_frames = 0
        if awaiting_active_game:
            if board is not None and activeGameVisible(img, board):
                active_game_frames += 1
                if active_game_frames >= 2:
                    print("[web] active game confirmed")
                    awaiting_active_game = False
                    start_game_click_sent = False
                    active_game_wait_logged = False
                else:
                    time.sleep(0.2)
                    continue
            else:
                active_game_frames = 0
                if (not active_game_wait_logged
                        and pause.now() - start_game_clicked_at >= 3.0):
                    print("[web] waiting for an opponent and active game")
                    active_game_wait_logged = True
                time.sleep(0.2)
                continue

        if pending is not None and pending.promotion and promotion_before_board is not None:
            promotion_rect = last_good_board or board
            if (promotion_rect is not None
                    and promotion_rect.x >= 0 and promotion_rect.y >= 0
                    and promotion_rect.x + promotion_rect.side <= img.shape[1]
                    and promotion_rect.y + promotion_rect.side <= img.shape[0]):
                destination_file = chess.square_file(pending.to_square)
                destination_col = (
                    destination_file if promotion_rect.white_at_bottom
                    else 7 - destination_file
                )
                current_promotion_board = promotion_rect.crop(img)
                if promotionPickerVisible(
                    promotion_before_board, current_promotion_board, destination_col,
                ):
                    choice = findQueenPromotionChoice(
                        promotion_before_board, current_promotion_board, destination_col,
                    )
                    if (choice is not None
                            and (promotion_choice_count == 0
                                 or pause.now() - promotion_last_click_at >=
                                 (2.0 if promotion_choice_count >= 2 else .75))):
                        cx, cy = promotion_rect.x + choice[0], promotion_rect.y + choice[1]
                        if pause.wait():
                            continue
                        driver.click(cx, cy)
                        promotion_choice_count += 1
                        promotion_last_click_at = pause.now()
                        pending_at = promotion_last_click_at
                        print(f"[promotion] selected queen at ({cx},{cy})")
                    time.sleep(.15)
                    continue
        if board is None:
            saw_intermission = True
            opening_key = None
            opening_frames = 0
            if args.verbose:
                print(f"[loop] no board, img shape={img.shape}")
            time.sleep(0.4)
            continue

        if args.verbose:
            print(f"[loop] board at ({board.x},{board.y}) side={board.side}")
        if (last_obs is None
                and (getattr(args, "launch", False)
                     or getattr(args, "initial_minutes", None) is not None)
                and not activeGameVisible(img, board)):
            time.sleep(0.2)
            continue
        obs = classifyTiles(board.crop(img), board.side, board.white_at_bottom)
        if len(obs) != 64:
            if last_obs is not None and not waiting_new_game:
                if bad_observation_since is None:
                    bad_observation_since = pause.now()
                if pause.now() - bad_observation_since >= INVALID_BOARD_TIMEOUT_S:
                    raise RuntimeError(
                        f"OpenCV returned {len(obs)} board squares for "
                        f"{INVALID_BOARD_TIMEOUT_S:g}s; "
                        f"tracked FEN {tracker.board.fen()}. Inspect the live board."
                    )
            template_stable_frames = 0
            template_stable_sequence = None
            opening_key = None
            opening_frames = 0
            time.sleep(0.2)
            continue
        occupied_count = sum(occupied for occupied, _ in obs.values())
        if occupied_count > 32:
            if last_obs is not None and not waiting_new_game:
                if bad_observation_since is None:
                    bad_observation_since = pause.now()
                if pause.now() - bad_observation_since >= INVALID_BOARD_TIMEOUT_S:
                    raise RuntimeError(
                        f"OpenCV read {occupied_count} occupied squares for "
                        f"{INVALID_BOARD_TIMEOUT_S:g}s; "
                        f"tracked FEN {tracker.board.fen()}. Inspect the live board."
                    )
            template_stable_frames = 0
            template_stable_sequence = None
            if args.verbose:
                print("[vision] rejected frame with more than 32 occupied squares")
            time.sleep(0.2)
            continue
        bad_observation_since = None
        if args.verbose:
            occupied = [s for s, (o, _) in obs.items() if o]
            print(f"[loop] occupied tiles: {len(occupied)}")

        if (last_obs is not None and not waiting_new_game and pending is None
                and new_game_button is None and obs == last_obs
                and isinstance(promotion_templates, PromotionTemplates)
                and len(promotion_templates.edges) < 8):
            if frame_sequence != template_stable_sequence:
                template_stable_frames += 1
                template_stable_sequence = frame_sequence
            current_fen = tracker.board.fen()
            if template_stable_frames >= 3 and template_enriched_fen != current_fen:
                promotion_templates = enrichPromotionTemplates(
                    board.crop(img), tracker.board, board.white_at_bottom,
                    promotion_templates,
                )
                template_enriched_fen = current_fen
        else:
            template_stable_frames = 0
            template_stable_sequence = None

        if last_obs is None:
            opening = readOpening(board.crop(img), board.side)
            if opening is None:
                if args.verbose:
                    print("[vision] waiting for a clear opening position")
                time.sleep(0.2)
                continue
            orientation, last_obs, tracker = opening
            board = replace(board, white_at_bottom=orientation)
            last_good_board = board
            promotion_templates = capturePromotionTemplates(
                board.crop(img), tracker.board, orientation,
            )
            template_stable_frames = 0
            template_stable_sequence = None
            template_enriched_fen = None
            waiting_new_game = False
            saw_intermission = False
            new_game_click_sent = False
            ply_count = tracker.board.ply()
            provisional_move = None
            provisional_frames = 0
            our_turn_started_at = pause.now() if tracker.board.turn == orientation else None
            print(f"[vision] synchronised: {tracker.board.fen()}")
            continue

        move = None
        ply_increment = 1
        if not waiting_new_game:
            candidate = tracker.matchTileDelta(last_obs, obs, board.white_at_bottom)
            if candidate is None and pending is None:
                promotion_moves = tracker.matchingPromotionMoves(last_obs, obs)
                if promotion_moves:
                    piece_type = identifyPromotedPiece(
                        board.crop(img), promotion_moves[0].to_square,
                        tracker.board.turn, board.white_at_bottom,
                        promotion_templates,
                    )
                    candidate = next(
                        (move for move in promotion_moves if move.promotion == piece_type),
                        None,
                    )
            if (pending is not None and pending.promotion
                    and tracker.matchesExpectedMove(last_obs, obs, pending)):
                observed_type = identifyPromotedPiece(
                    board.crop(img), pending.to_square, tracker.board.turn,
                    board.white_at_bottom, promotion_templates,
                )
                candidate = (
                    chess.Move(pending.from_square, pending.to_square,
                               promotion=observed_type)
                    if observed_type is not None else pending
                )
            if pending is not None:
                reply = (
                    None if candidate == pending else
                    tracker.matchPendingReply(last_obs, obs, pending)
                )
                if candidate == pending:
                    move = pending
                    tracker.board.push(move)
                    print(f"[played] confirmed {move.uci()}")
                elif reply is not None:
                    observed_at = pause.now()
                    if reply != pending_reply:
                        pending_reply = reply
                        pending_reply_hits.clear()
                        pending_reply_sequence = None
                        if args.verbose:
                            print(f"[vision] provisional {pending.uci()} + {reply.uci()} (awaiting stable board)")
                    if frame_sequence != pending_reply_sequence:
                        pending_reply_hits.append(observed_at)
                        pending_reply_sequence = frame_sequence
                    while (pending_reply_hits
                           and pending_reply_hits[0] < observed_at - PENDING_REPLY_WINDOW_S):
                        pending_reply_hits.popleft()
                    pending_other = None
                    pending_other_frames = 0
                    pending_other_sequence = None
                    if (len(pending_reply_hits) < 3
                            or pending_reply_hits[-1] - pending_reply_hits[0]
                            < PENDING_REPLY_MIN_SPAN_S):
                        _raiseIfPendingTimedOut(
                            tracker, pending, pending_at, observed_at, obs,
                        )
                        time.sleep(0.15)
                        continue
                    observed_at = pending_reply_hits[0]
                    tracker.board.push(pending)
                    tracker.board.push(reply)
                    move = reply
                    ply_increment = 2
                    print(f"[played] confirmed {pending.uci()} with the opponent reply")
                    print(f"[seen] opponent played {reply.uci()} (recovered together)")
                    if args.auto_speed:
                        response_seconds = observed_at - pending_at
                        before = len(speed_matcher.samples)
                        speed_matcher.observe(response_seconds)
                        if args.verbose and len(speed_matcher.samples) > before:
                            print(f"[tempo] opponent response ~{int(response_seconds * 1000)}ms")
                    opponent_turn_started_at = None
                    our_turn_started_at = observed_at
                elif candidate is not None:
                    pending_reply = None
                    pending_reply_hits.clear()
                    pending_reply_sequence = None
                    # A two-square pawn animation can briefly look like a
                    # completed one-square move. Let the intended destination
                    # appear before accepting a persistent different move.
                    if args.verbose and candidate != pending_other:
                        print(f"[vision] provisional {candidate.uci()} while awaiting {pending.uci()}")
                    observed_at = pause.now()
                    if candidate != pending_other:
                        pending_other = candidate
                        pending_other_frames = 0
                        pending_other_sequence = None
                        pending_other_since = observed_at
                    if frame_sequence != pending_other_sequence:
                        pending_other_frames += 1
                        pending_other_sequence = frame_sequence
                        pending_other_latest_at = observed_at
                    if (pending_other_frames >= 3
                            and pending_other_latest_at - pending_other_since >= 0.6
                            and pending_other_latest_at - pending_at >= 1.0):
                        move = candidate
                        tracker.board.push(move)
                        print(f"[vision] expected {pending.uci()}, observed {move.uci()}; following the board")
                    else:
                        _raiseIfPendingTimedOut(
                            tracker, pending, pending_at, observed_at, obs,
                        )
                        time.sleep(0.15)
                        continue
                else:
                    observed_at = pause.now()
                    while (pending_reply_hits
                           and pending_reply_hits[0] < observed_at - PENDING_REPLY_WINDOW_S):
                        pending_reply_hits.popleft()
                    pending_other = None
                    pending_other_frames = 0
                    pending_other_sequence = None
                    if (pending.promotion and obs == last_obs
                            and pause.now() - pending_at >= PROMOTION_RETRY_S):
                        print(f"[promotion] {pending.uci()} did not move; retrying source and destination")
                        pending = None
                        promotion_before_board = None
                        promotion_choice_count = 0
                        promotion_stall_warned = False
                        if selection_weights is None:
                            selection_fen = None
                        selection_none_since = None
                    elif (not pending.promotion
                          and pause.now() - pending_at >= 5.0):
                        if obs == last_obs:
                            print(f"[vision] {pending.uci()} was not confirmed; retrying this position")
                            pending = None
                            if selection_weights is None:
                                selection_fen = None
                            selection_none_since = None
                        elif not pending_stall_warned:
                            expected = tracker.board.copy(stack=False)
                            expected.push(pending)
                            if pending_reply is not None:
                                expected.push(pending_reply)
                            mismatches = _boardObservationMismatches(expected, obs)
                            print(
                                f"[vision] {pending.uci()} unconfirmed; "
                                f"provisional reply {pending_reply.uci() if pending_reply else '-'}; "
                                f"mismatched squares {mismatches[:12]}"
                            )
                            pending_stall_warned = True
                    if pending is not None:
                        _raiseIfPendingTimedOut(
                            tracker, pending, pending_at, observed_at, obs,
                        )
                    time.sleep(0.15)
                    continue
                if ply_increment == 1:
                    opponent_turn_started_at = pending_at
                    our_turn_started_at = None
                pending = None
                promotion_before_board = None
                promotion_choice_count = 0
                promotion_stall_warned = False
                pending_other = None
                pending_other_frames = 0
                pending_other_sequence = None
                pending_reply = None
                pending_reply_hits.clear()
                pending_reply_sequence = None
                pending_stall_warned = False
            elif candidate is not None:
                observed_at = pause.now()
                if mismatch_unresolved_since is None:
                    mismatch_unresolved_since = observed_at
                # A sliding piece can briefly occupy an intervening square
                # during the site's animation. That frame may itself match a
                # legal move (for example Bb4-d2 passing through c3). Require
                # every unprompted move to remain visible before committing it.
                if candidate == provisional_move:
                    if frame_sequence != provisional_sequence:
                        provisional_frames += 1
                        provisional_sequence = frame_sequence
                        provisional_latest_at = observed_at
                else:
                    provisional_move = candidate
                    provisional_frames = 1
                    provisional_since = observed_at
                    provisional_sequence = frame_sequence
                    provisional_latest_at = observed_at
                    if args.verbose:
                        print(f"[vision] provisional {candidate.uci()} (awaiting stable board)")
                if provisional_frames < 3 or provisional_latest_at - provisional_since < 0.6:
                    _raiseIfUnmatchedBoardTimedOut(
                        tracker, obs, mismatch_unresolved_since, observed_at,
                    )
                    time.sleep(0.15)
                    continue
                observed_at = provisional_since
                provisional_move = None
                provisional_frames = 0
                provisional_sequence = None
                moving_color = tracker.board.turn
                tracker.board.push(candidate)
                move = candidate
                now = observed_at
                if moving_color != orientation:
                    print(f"[seen] opponent played {move.uci()}")
                    if opponent_turn_started_at is not None and args.auto_speed:
                        response_seconds = now - opponent_turn_started_at
                        before = len(speed_matcher.samples)
                        speed_matcher.observe(response_seconds)
                        if args.verbose and len(speed_matcher.samples) > before:
                            print(f"[tempo] opponent response {int(response_seconds * 1000)}ms")
                    opponent_turn_started_at = None
                    our_turn_started_at = now
                else:
                    print(f"[seen] our piece moved {move.uci()}")
                    opponent_turn_started_at = now
                    our_turn_started_at = None
            else:
                provisional_move = None
                provisional_frames = 0
                provisional_sequence = None
            if move is not None:
                ply_count += ply_increment
                last_obs = obs
                last_good_board = board
                opening_key = None
                opening_frames = 0
                mismatch_key = None
                mismatch_logged = False
                mismatch_frames = 0
                mismatch_sequence = None
                mismatch_unresolved_since = None
                mismatch_two_ply_checked = False

        if waiting_new_game or (move is None and obs != last_obs):
            if not waiting_new_game and pending is None:
                if mismatch_unresolved_since is None:
                    mismatch_unresolved_since = pause.now()
                changed = tuple(sorted(
                    name for name in obs if obs[name] != last_obs[name]
                ))
                mismatch_signature = tuple((name, obs[name]) for name in changed)
                if mismatch_signature != mismatch_key:
                    mismatch_key = mismatch_signature
                    mismatch_since = pause.now()
                    mismatch_logged = False
                    mismatch_frames = 0
                    mismatch_sequence = None
                    mismatch_two_ply_checked = False
                if frame_sequence != mismatch_sequence:
                    mismatch_frames += 1
                    mismatch_sequence = frame_sequence
                    mismatch_latest_at = pause.now()
                if (not mismatch_two_ply_checked and mismatch_frames >= 3
                        and mismatch_latest_at - mismatch_since >= 0.6):
                    mismatch_two_ply_checked = True
                    recovered = tracker.matchTwoPlyDelta(last_obs, obs)
                    if recovered is not None:
                        first, second = recovered
                        moving_color = tracker.board.turn
                        tracker.board.push(first)
                        tracker.board.push(second)
                        ply_count += 2
                        last_obs = obs
                        last_good_board = board
                        selection_fen = None
                        opening_key = None
                        opening_frames = 0
                        mismatch_key = None
                        mismatch_logged = False
                        mismatch_frames = 0
                        mismatch_sequence = None
                        mismatch_unresolved_since = None
                        mismatch_two_ply_checked = False
                        if moving_color == orientation:
                            print(f"[seen] our piece moved {first.uci()} (recovered together)")
                            print(f"[seen] opponent played {second.uci()} (recovered together)")
                            opponent_turn_started_at = None
                            our_turn_started_at = pause.now()
                        else:
                            print(f"[seen] opponent played {first.uci()} (recovered together)")
                            print(f"[seen] our piece moved {second.uci()} (recovered together)")
                            opponent_turn_started_at = pause.now()
                            our_turn_started_at = None
                        continue
                if not mismatch_logged and pause.now() - mismatch_since >= 1.0:
                    def symbol(value):
                        occupied, white = value
                        return "W" if occupied and white else "B" if occupied else "."

                    detail = ", ".join(
                        f"{name}:{symbol(last_obs[name])}>{symbol(obs[name])}"
                        for name in changed[:12]
                    )
                    if len(changed) > 12:
                        detail += f", +{len(changed) - 12} more"
                    print(f"[vision] no legal board transition: {detail}; tracked {tracker.board.fen()}")
                    mismatch_logged = True
            opening = readOpening(board.crop(img), board.side)
            if opening is not None:
                new_orientation, new_obs, new_tracker = opening
                key = (new_orientation, new_tracker.board.fen())
                old_key = (orientation, tracker.board.fen())
                if saw_intermission or key != old_key:
                    opening_frames = opening_frames + 1 if key == opening_key else 1
                    opening_key = key
                    if opening_frames >= 2:
                        orientation, last_obs, tracker = opening
                        last_good_board = replace(board, white_at_bottom=orientation)
                        promotion_templates = capturePromotionTemplates(
                            board.crop(img), tracker.board, orientation,
                        )
                        template_stable_frames = 0
                        template_stable_sequence = None
                        template_enriched_fen = None
                        pending = None
                        promotion_before_board = None
                        promotion_choice_count = 0
                        promotion_stall_warned = False
                        pending_other = None
                        pending_other_frames = 0
                        pending_reply = None
                        pending_reply_hits.clear()
                        provisional_move = None
                        provisional_frames = 0
                        waiting_new_game = False
                        saw_intermission = False
                        new_game_click_sent = False
                        selection_fen = None
                        opening_key = None
                        opening_frames = 0
                        mismatch_unresolved_since = None
                        mismatch_two_ply_checked = False
                        ply_count = tracker.board.ply()
                        first_move_done = False
                        speed_matcher = SpeedMatcher(window=args.speed_window)
                        opponent_turn_started_at = None
                        our_turn_started_at = (
                            pause.now() if tracker.board.turn == orientation else None
                        )
                        click_overhead_ms = 0.0
                        print(f"[vision] new game: {'white' if orientation else 'black'} at bottom; {tracker.board.fen()}")
                        continue
                else:
                    opening_key = None
                    opening_frames = 0
            else:
                opening_key = None
                opening_frames = 0
            if not waiting_new_game and pending is None:
                _raiseIfUnmatchedBoardTimedOut(
                    tracker, obs, mismatch_unresolved_since, pause.now(),
                )
            time.sleep(0.2)
            continue
        mismatch_key = None
        mismatch_logged = False
        mismatch_frames = 0
        mismatch_sequence = None
        mismatch_unresolved_since = None
        mismatch_two_ply_checked = False

        if pending is not None:
            time.sleep(0.15)
            continue

        if tracker.board.is_game_over():
            print("[web] game over; waiting for a new game")
            waiting_new_game = True
            continue
        turn_white = tracker.board.turn == chess.WHITE
        if turn_white != board.white_at_bottom:
            time.sleep(0.3)
            continue

        # Choose a target time from the start of our turn to the first click.
        is_first_move_as_white = (
            board.white_at_bottom
            and ply_count == 0
            and not first_move_done
        )
        if is_first_move_as_white:
            # White's opening move: use tight 300-500ms human burst.
            target_delay_ms = sampleRange(args.first_move_lo, args.first_move_hi)
            first_move_done = True
            print(f"[tempo] white-first-move target {target_delay_ms}ms")
        elif args.auto_speed and speed_matcher.samples:
            matched_ms = speed_matcher.ms
            target_delay_ms = max(0, matched_ms - TEMPO_LEAD_MS)
            print(f"[tempo] opponent ~{matched_ms}ms; target ~{target_delay_ms}ms")
        else:
            target_delay_ms = gaussClamped(
                (args.delay_lo + args.delay_hi) // 2,
                max(1, (args.delay_hi - args.delay_lo) // 4),
                args.delay_lo,
                args.delay_hi,
            )

        fen = tracker.board.fen()
        if selection_fen != fen:
            # Keep CEE grades and the weighted choice for this position across
            # repeated frames and missed click retries.
            engine_movetime = sampleRange(args.movetime_lo, args.movetime_hi)
            if pause.wait():
                continue
            if callable(getattr(engine, 'analyzeBoard', None)):
                analysis = engine.analyzeBoard(
                    tracker.board,
                    multipv=getattr(args, "candidate_lines", 4),
                )
                best = analysis.bestmove
                engine_candidates = analysis.candidates
            elif callable(getattr(engine, "analyze", None)):
                analysis = engine.analyze(
                    fen, movetime_ms=engine_movetime,
                    multipv=getattr(args, "candidate_lines", 4),
                )
                best = analysis.bestmove
                engine_candidates = analysis.candidates
            else:
                best = engine.bestMove(fen, movetime_ms=engine_movetime)
                engine_candidates = (best,)
            print(f"[fen] {fen}")
            print(f"[engine] {best}")
            legal_candidates = tuple(dict.fromkeys(
                move.uci() for uci in engine_candidates
                if (move := legalQueenMove(tracker.board, uci)) is not None
            ))
            if not legal_candidates:
                if empty_candidates_fen != fen:
                    empty_candidates_fen = fen
                    empty_candidates_attempts = 0
                empty_candidates_attempts += 1
                if empty_candidates_attempts >= EMPTY_ENGINE_CANDIDATE_RETRIES:
                    raise RuntimeError(
                        f"engine returned no legal move for {fen} after "
                        f"{empty_candidates_attempts} analyses; inspect the "
                        "configured model and its search output."
                    )
                print(f"[engine] no legal candidate for {fen}; retrying once")
                time.sleep(0.3)
                continue
            empty_candidates_fen = None
            empty_candidates_attempts = 0
            if best not in legal_candidates:
                if legalQueenMove(tracker.board, best) is None:
                    print(f"[engine] rejected unavailable bestmove {best}; considering other lines")
                else:
                    print(f"[promotion] choosing queen instead of {best}")
            labels = None
            if grade_ranges is not None and not callable(getattr(engine, "classifyMoves", None)):
                raise RuntimeError(f"CEE grade probabilities need move classifications for {fen}")
            if callable(getattr(engine, 'classifyMoves', None)):
                if pause.wait():
                    continue
                try:
                    candidate_labels = engine.classifyMoves(fen, legal_candidates)
                except (RuntimeError, ValueError, OSError) as exc:
                    if grade_ranges is not None:
                        raise RuntimeError(
                            f"CEE grade probabilities need classifications for {fen}"
                        ) from exc
                    print(f"[engine] classification unavailable: {exc}; using engine bestmove")
                else:
                    if all(move in candidate_labels for move in legal_candidates):
                        alternatives = tuple(
                            uci for uci, grade in candidate_labels.items()
                            if uci not in legal_candidates
                            and isinstance(grade, str)
                            and grade.strip().upper().removeprefix("MOVE_CLASSIFICATION_") == "BEST"
                            and (alternative_move := legalQueenMove(tracker.board, uci)) is not None
                            and alternative_move.uci() == uci
                        )
                        legal_candidates += alternatives
                        labels = {uci: candidate_labels[uci] for uci in legal_candidates}
                        if alternatives:
                            print(f"[engine] CEE BEST alternative: {', '.join(alternatives)}")
                        print(f"[engine] CEE grades {labels}")
                    else:
                        if grade_ranges is not None:
                            raise RuntimeError(
                                f"CEE returned incomplete move grades for {fen}"
                            )
                        print("[engine] incomplete CEE grades; using engine bestmove")
            selection_fen = fen
            selection_candidates = legal_candidates
            selection_labels = labels
            selection_weights = (
                sampleGradeWeights(dict(grade_ranges))
                if labels is not None and grade_ranges is not None else None
            )
            selection_choice = None
            if selection_weights is not None and args.verbose:
                print(f"[engine] sampled grade weights {selection_weights}")
            selection_none_logged = False
            selection_none_since = None
            selection_expanded = False

        selected = selection_candidates[0]
        if selection_labels is not None:
            if selection_weights is not None:
                if selection_choice is None:
                    selection_choice = chooseWeightedClassifiedMove(
                        selection_candidates, selection_labels, selection_weights,
                        random_value=random.random,
                    )
                selected = selection_choice
            else:
                selected = chooseClassifiedMove(
                    selection_candidates, selection_labels,
                    good_chance=legacy_good_chance,
                )
            if selected is None:
                if selection_none_since is None:
                    selection_none_since = pause.now()
                if pause.now() - selection_none_since >= UNCLASSIFIED_MOVE_RETRY_S:
                    if not selection_expanded:
                        remaining = tuple(dict.fromkeys(
                            queen.uci() for move in tracker.board.legal_moves
                            if (queen := legalQueenMove(tracker.board, move.uci())) is not None
                            and queen.uci() not in selection_candidates
                        ))[:EXTRA_GRADE_CANDIDATES]
                        if remaining:
                            try:
                                additional = engine.classifyMoves(
                                    fen, remaining,
                                    timeout_s=EXTRA_GRADE_TIMEOUT_S,
                                    retry=False,
                                )
                            except (RuntimeError, ValueError, OSError) as exc:
                                raise RuntimeError(
                                    f"CEE could not grade additional legal moves in {fen}"
                                ) from exc
                            valid = tuple(
                                uci for uci in remaining if isinstance(additional.get(uci), str)
                            )
                            alternatives = tuple(
                                uci for uci, grade in additional.items()
                                if uci not in selection_candidates and uci not in valid
                                and isinstance(grade, str)
                                and grade.strip().upper().removeprefix("MOVE_CLASSIFICATION_") == "BEST"
                                and (move := legalQueenMove(tracker.board, uci)) is not None
                                and move.uci() == uci
                            )
                            selection_candidates += valid + alternatives
                            selection_labels.update({
                                uci: additional[uci] for uci in valid + alternatives
                            })
                            if selection_weights is not None:
                                selection_choice = chooseWeightedClassifiedMove(
                                    selection_candidates, selection_labels, selection_weights,
                                    random_value=random.random,
                                )
                                selected = selection_choice
                            else:
                                selected = chooseClassifiedMove(
                                    selection_candidates, selection_labels,
                                    good_chance=legacy_good_chance,
                                )
                        selection_expanded = True
                    if selected is None:
                        good_moves = tuple(
                            uci for uci in selection_candidates
                            if selection_labels[uci].strip().upper().removeprefix(
                                "MOVE_CLASSIFICATION_"
                            ) == "GOOD"
                        )
                        if selection_weights is None and legacy_good_chance > 0 and good_moves:
                            selected = good_moves[0]
                            print(f"[engine] using eligible Good move {selected} after bounded wait")
                        else:
                            raise RuntimeError(
                                f"no policy-eligible CEE move in {fen}; "
                                f"grades: {selection_labels}"
                            )
                    print(f"[engine] selected {selected} after grading other legal moves")
                else:
                    if not selection_none_logged:
                        print("[engine] no eligible CEE grade this attempt; waiting")
                        selection_none_logged = True
                    time.sleep(0.3)
                    continue
            else:
                print(f"[engine] selected {selected} ({selection_labels[selected]})")
        mv = chess.Move.from_uci(selected)
        if our_turn_started_at is None:
            our_turn_started_at = pause.now()
        elapsed_ms = (pause.now() - our_turn_started_at) * 1000.0
        remaining_ms = max(0.0, target_delay_ms - elapsed_ms - click_overhead_ms)
        if _sleepWithPause(remaining_ms / 1000.0, pause):
            continue
        # The result can appear while the engine is thinking or during the
        # reaction delay. Recheck the pixels before either click reaches it.
        try:
            pre_click_frame = _grabBeforeMove(driver)
        except WindowOccludedError as exc:
            if not occlusion_warned:
                print(f"[web] {exc}; waiting for Chrome to be visible")
            occlusion_warned = True
            time.sleep(0.2)
            continue
        if _winDialogVisible(pre_click_frame, last_good_board, board):
            win_dialog_frames = 1
            time.sleep(0.2)
            continue
        if findStartGameButton(pre_click_frame, board) is not None:
            last_obs = None
            orientation = None
            time.sleep(0.2)
            continue
        if (board.x < 0 or board.y < 0
                or board.x + board.side > pre_click_frame.shape[1]
                or board.y + board.side > pre_click_frame.shape[0]):
            last_good_board = None
            if selection_weights is None:
                selection_fen = None
            time.sleep(0.2)
            continue
        pre_click_obs = classifyTiles(
            board.crop(pre_click_frame), board.side, board.white_at_bottom,
        )
        if pre_click_obs != last_obs:
            if args.verbose:
                print("[vision] board changed during engine delay; checking the new position")
            if selection_weights is None:
                selection_fen = None
            time.sleep(0.15)
            continue
        src = chess.square_name(mv.from_square)
        dst = chess.square_name(mv.to_square)
        sx, sy = board.squareCenter(src, args.jitter)
        dx, dy = board.squareCenter(dst, args.jitter)
        if pause.wait():
            continue
        click_started_at = pause.now()
        driver.click(sx, sy)
        # Distinct pause between SELECT click and MOVE click looks human.
        paused_after_select = _sleepWithPause(
            args.select_pause_ms / 1000.0 + random.uniform(0, 0.08), pause,
        )
        stale_after_pause = False
        while paused_after_select or pause.wait():
            # A player may have changed the board while the selected piece was
            # waiting. Recheck before delivering its destination click.
            try:
                resumed_frame = driver.grab()
            except WindowOccludedError:
                stale_after_pause = True
                break
            if (_winDialogVisible(resumed_frame, last_good_board, board)
                    or findStartGameButton(resumed_frame, board) is not None
                    or classifyTiles(board.crop(resumed_frame), board.side,
                                      board.white_at_bottom) != last_obs):
                stale_after_pause = True
                break
            paused_after_select = False
        if stale_after_pause:
            if selection_weights is None:
                selection_fen = None
            continue
        driver.click(dx, dy)
        pending = mv
        pending_at = pause.now()
        pending_reply = None
        pending_reply_hits.clear()
        pending_stall_warned = False
        if mv.promotion:
            promotion_started_at = pending_at
        promotion_before_board = board.crop(pre_click_frame).copy() if mv.promotion else None
        promotion_choice_count = 0
        promotion_stall_warned = False
        click_overhead_ms = (pending_at - click_started_at) * 1000.0
        provisional_move = None
        provisional_frames = 0
        print(f"[sent] CLICK-SELECT ({sx},{sy}) {src} -> CLICK-MOVE ({dx},{dy}) {dst}")

    return 0


def main() -> int:
    import sys

    p = argparse.ArgumentParser(
        description="Chess.com browser automation with OpenCV",
        add_help=False, allow_abbrev=False,
    )
    p.add_argument("-h", action="help", help="show this help message and exit")
    p.add_argument("-c", dest="config", default=str(DEFAULT_CONFIG_PATH),
                   help="engine configuration YAML (default: project config.yaml)")
    p.add_argument("-l", dest="launch", action="store_true", default=True,
                   help="open Chess.com in a new Chrome Incognito window (default ON)")
    p.add_argument("-nl", dest="launch", action="store_false",
                   help="attach to an existing Chrome window")
    p.add_argument("-t", dest="title", default="chess.com", help="window title substring")
    p.add_argument("-e", dest="elo", type=int,
                   help="CEE player Elo in game metadata (default: engine.cee.elo)")
    p.add_argument("-d", dest="depth_limit", type=int,
                   help="CEE RUN_SEARCH depth cap (1 to 99), combined with move time cap")
    p.add_argument("-s", dest="strength", choices=("fast", "standard", "deep", "maximum"),
                   help="CEE search preset; chooses its own time and candidate count")
    p.add_argument("-ml", dest="movetime_lo", type=int,
                   help="minimum engine think ms (default: config.yaml)")
    p.add_argument("-mh", dest="movetime_hi", type=int,
                   help="maximum engine think ms (default: config.yaml)")
    p.add_argument("-ca", dest="candidate_lines", type=int, default=4,
                   help="number of engine candidates (CEE grades these; Maia3 ranks by policy)")
    p.add_argument("-gc", dest="good_chance", type=float,
                   help="use the legacy grade priority with this Good chance (0 to 1); "
                        "otherwise CEE uses configured grade probabilities")
    p.add_argument("-dl", dest="delay_lo", type=int, default=350, help="minimum reaction delay before clicking, ms")
    p.add_argument("-dh", dest="delay_hi", type=int, default=2200, help="maximum reaction delay before clicking, ms")
    p.add_argument("-fl", dest="first_move_lo", type=int, default=300, help="White's first move reaction minimum, ms")
    p.add_argument("-fh", dest="first_move_hi", type=int, default=500, help="White's first move reaction maximum, ms")
    p.add_argument("-m", dest="match_speed", action="store_true", help="enable automatic speed matching (default ON)")
    p.add_argument("-sw", dest="speed_window", type=int, default=6, help="recent opponent move count for speed averaging")
    p.add_argument("-ns", dest="no_auto_speed", action="store_true", help="disable automatic speed matching")
    p.add_argument("-j", dest="jitter", type=float, default=0.08, help="click offset fraction, from 0 up to but excluding 0.25")
    p.add_argument("-sp", dest="select_pause_ms", type=int, default=140, help="pause between piece and destination clicks, ms")
    p.add_argument("-cl", dest="click_new_game_selection",
                   nargs="?", const="current", default=None,
                   choices=("current", "1", "3", "10"), metavar="{1,3,10}",
                   help="select a 1/3/10 minute game and click New X min after results; "
                        "without a value, keep the current time control")
    p.add_argument("-ci", dest="initial_minutes",
                   type=int, choices=(1, 3, 10), metavar="{1,3,10}",
                   help="choose a 1, 3, or 10 minute game before Start Game")
    p.add_argument("-v", dest="verbose", action="store_true", help="detailed debug output")
    arguments = sys.argv[1:]
    for argument in arguments:
        option = argument.partition("=")[0]
        if option.startswith("-") and option[1:].isalpha() and len(option) > 3:
            # argparse can interpret an old name such as -mtl as -m -t l.
            # Reject longer names before that short option grouping occurs.
            p.error(f"unrecognised option {option}; use -h for available options")
    a = p.parse_args(arguments)
    a.click_new_game = a.click_new_game_selection is not None
    if a.click_new_game_selection not in (None, "current"):
        requested_minutes = int(a.click_new_game_selection)
        if a.initial_minutes is not None and a.initial_minutes != requested_minutes:
            p.error("-ci and -cl request different game lengths")
        a.initial_minutes = requested_minutes
    if a.good_chance is not None and not 0.0 <= a.good_chance <= 1.0:
        p.error("-gc must be between 0 and 1")
    if not 1 <= a.candidate_lines <= 384:
        p.error("-ca must be between 1 and 384")
    if a.speed_window < 1:
        p.error("-sw must be at least 1")
    if not math.isfinite(a.jitter) or not 0 <= a.jitter < 0.25:
        p.error("-j must be between 0 and 0.25 (exclusive)")
    if a.depth_limit is not None and a.strength is not None:
        p.error("-d and -s select different CEE search modes")
    try:
        a.engine_config = loadEngineConfig(a.config)
    except (OSError, ValueError) as exc:
        p.error(str(exc))
    if a.movetime_lo is None:
        a.movetime_lo = a.engine_config.movetime_lo
    if a.movetime_hi is None:
        a.movetime_hi = a.engine_config.movetime_hi
    if not 1 <= a.movetime_lo <= a.movetime_hi <= 600_000:
        p.error("-ml and -mh must be ordered integers from 1 to 600000 ms")
    if a.engine_config.name == "cee":
        if a.elo is None:
            a.elo = a.engine_config.cee_elo
        if a.depth_limit is None and a.strength is None:
            a.depth_limit = a.engine_config.cee_depth_limit
            a.strength = a.engine_config.cee_strength
    else:
        if a.depth_limit is not None or a.strength is not None:
            p.error("-d and -s require engine.name: cee")
        if a.elo is None:
            a.elo = 3500
    if not 0 <= a.elo <= 5000:
        p.error("-e must be between 0 and 5000")
    if a.depth_limit is not None and not 1 <= a.depth_limit <= 99:
        p.error("-d must be between 1 and 99")
    a.auto_speed = not a.no_auto_speed
    if a.match_speed:
        a.auto_speed = True  # deprecated flag folds into auto
    return run(a)


if __name__ == "__main__":
    raise SystemExit(main())
