
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from importlib import resources

import chess
import cv2
import numpy as np


_PROMOTION_TYPES = (chess.QUEEN, chess.ROOK, chess.BISHOP, chess.KNIGHT)
_FEATURE_SIDE = 96


@dataclass(frozen=True)
class PromotionTemplates:

    edges: dict[tuple[bool, int], tuple[np.ndarray, ...]]


def _squareTile(board_img: np.ndarray, square: int, white_at_bottom: bool) -> np.ndarray | None:
    if (board_img.ndim != 3 or board_img.shape[2] != 3
            or not 0 <= square < 64):
        return None
    h, w = board_img.shape[:2]
    if min(h, w) < 160 or abs(h - w) > .03 * max(h, w):
        return None
    file_index = chess.square_file(square)
    rank_index = chess.square_rank(square)
    col = file_index if white_at_bottom else 7 - file_index
    row = 7 - rank_index if white_at_bottom else rank_index
    y0, y1 = round(row * h / 8), round((row + 1) * h / 8)
    x0, x1 = round(col * w / 8), round((col + 1) * w / 8)
    return board_img[y0:y1, x0:x1]


def _pieceEdges(tile: np.ndarray) -> np.ndarray:
    interpolation = cv2.INTER_AREA if min(tile.shape[:2]) >= _FEATURE_SIDE else cv2.INTER_LINEAR
    resized = cv2.resize(tile, (_FEATURE_SIDE, _FEATURE_SIDE), interpolation=interpolation)
    gray = cv2.cvtColor(resized, cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(cv2.GaussianBlur(gray, (3, 3), 0), 35, 110)
    # Board borders and corner coordinates do not belong to the piece sprite.
    edges[:7, :] = 0
    edges[-7:, :] = 0
    edges[:, :7] = 0
    edges[:, -7:] = 0
    return edges


def capturePromotionTemplates(
    board_img: np.ndarray, board: chess.Board, white_at_bottom: bool,
) -> PromotionTemplates:
    found: dict[tuple[bool, int], list[np.ndarray]] = {}
    for square, piece in board.piece_map().items():
        if piece.piece_type not in _PROMOTION_TYPES:
            continue
        tile = _squareTile(board_img, square, white_at_bottom)
        if tile is None:
            continue
        edges = _pieceEdges(tile)
        if cv2.countNonZero(edges) < 45:
            continue
        found.setdefault((piece.color, piece.piece_type), []).append(edges)
    return PromotionTemplates({key: tuple(value) for key, value in found.items()})


def enrichPromotionTemplates(
    board_img: np.ndarray,
    board: chess.Board,
    white_at_bottom: bool,
    templates: PromotionTemplates,
) -> PromotionTemplates:
    """Add only missing colour and piece reference groups from a confirmed frame. Existing references remain unchanged, and no additions return the original templates object."""
    captured = capturePromotionTemplates(board_img, board, white_at_bottom)
    missing = {
        key: references for key, references in captured.edges.items()
        if key not in templates.edges
    }
    if not missing:
        return templates
    return PromotionTemplates({**templates.edges, **missing})


def _alignedEdgeScore(target: np.ndarray, reference: np.ndarray) -> float:
    if cv2.countNonZero(reference) < 45:
        return 0.0
    padded = cv2.copyMakeBorder(target, 4, 4, 4, 4, cv2.BORDER_CONSTANT, value=0)
    return float(cv2.matchTemplate(padded, reference, cv2.TM_CCOEFF_NORMED).max())


def identifyPromotedPiece(
    board_img: np.ndarray,
    destination_square: int,
    mover_color: bool,
    white_at_bottom: bool,
    templates: PromotionTemplates | None,
) -> int | None:
    """Require references for at least two promotion types of the moving colour. Return a piece type only when correlation and separation thresholds distinguish the leading match."""
    if templates is None:
        return None
    available_types = tuple(
        piece_type for piece_type in _PROMOTION_TYPES
        if templates.edges.get((mover_color, piece_type))
    )
    # One reference cannot distinguish a matching piece from another promotion
    # choice. Missing an unrelated opening piece should not hide a clear match.
    if len(available_types) < 2:
        return None
    tile = _squareTile(board_img, destination_square, white_at_bottom)
    if tile is None:
        return None
    target = _pieceEdges(tile)
    if cv2.countNonZero(target) < 45:
        return None
    scores = {
        piece_type: max(
            _alignedEdgeScore(target, reference)
            for reference in templates.edges[(mover_color, piece_type)]
        )
        for piece_type in available_types
    }
    ranked = sorted(scores, key=scores.get, reverse=True)
    minimum_score = .48 if len(available_types) == len(_PROMOTION_TYPES) else .62
    if scores[ranked[0]] < minimum_score or scores[ranked[0]] - scores[ranked[1]] < .08:
        return None
    return ranked[0]


@lru_cache(maxsize=1)
def _queenPieceGray() -> np.ndarray:
    icon = resources.files("moduscv.web").joinpath("assets/queen_white.png")
    image = cv2.imdecode(np.frombuffer(icon.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise RuntimeError("The queen promotion reference image could not be loaded")
    h, w = image.shape[:2]
    piece = image[round(h * .12):round(h * .97), round(w * .12):round(w * .95)]
    return cv2.cvtColor(piece, cv2.COLOR_BGR2GRAY)


def _queenScore(tile: np.ndarray) -> float:
    edges = cv2.Canny(cv2.cvtColor(tile, cv2.COLOR_BGR2GRAY), 35, 120)
    source = _queenPieceGray()
    best = 0.0
    base_scale = tile.shape[1] / 164.0
    for factor in (.78, .88, .96, 1.00, 1.04, 1.12):
        scale = base_scale * factor
        template_gray = cv2.resize(source, None, fx=scale, fy=scale)
        template = cv2.Canny(template_gray, 35, 120)
        if template.shape[0] > edges.shape[0] or template.shape[1] > edges.shape[1]:
            continue
        best = max(best, float(cv2.matchTemplate(
            edges, template, cv2.TM_CCOEFF_NORMED
        ).max()))
    return best


def promotionPickerVisible(
    before_board_img: np.ndarray,
    current_board_img: np.ndarray,
    destination_col: int,
) -> bool:
    if not 0 <= destination_col < 8 or before_board_img.shape != current_board_img.shape:
        return False
    h, w = current_board_img.shape[:2]
    if min(h, w) < 300 or abs(h - w) > .03 * max(h, w):
        return False
    before = cv2.resize(before_board_img, (640, 640), interpolation=cv2.INTER_AREA)
    current = cv2.resize(current_board_img, (640, 640), interpolation=cv2.INTER_AREA)
    x0 = destination_col * 80
    changed = 0
    for row in range(4):
        y0 = row * 80
        old = before[y0:y0 + 80, x0:x0 + 80]
        new = current[y0:y0 + 80, x0:x0 + 80]
        if float(np.mean(cv2.absdiff(old, new))) >= 12:
            changed += 1
    return changed >= 3


def findQueenPromotionChoice(
    before_board_img: np.ndarray,
    current_board_img: np.ndarray,
    destination_col: int,
) -> tuple[int, int] | None:
    """Return coordinates relative to the board crop for a distinguishable queen in the promotion picker. Missing picker evidence or ambiguous correlations produce no choice."""
    if not promotionPickerVisible(before_board_img, current_board_img, destination_col):
        return None
    h, w = current_board_img.shape[:2]
    scores = [
        _queenScore(current_board_img[
            round(row * h / 8):round((row + 1) * h / 8),
            round(destination_col * w / 8):round((destination_col + 1) * w / 8),
        ])
        for row in range(4)
    ]
    best_row = int(np.argmax(scores))
    runner_up = sorted(scores)[-2]
    if scores[best_row] < .35 or scores[best_row] - runner_up < .08:
        return None
    return round((destination_col + .5) * w / 8), round((best_row + .5) * h / 8)
