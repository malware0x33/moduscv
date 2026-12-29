
from __future__ import annotations

from dataclasses import dataclass

import chess


@dataclass(frozen=True)
class TileObservation:

    square: str
    occupancy: bool
    is_white_piece: bool


START_OCCUPANCY: dict[str, tuple[bool, bool]] = {}
_start_board = chess.Board()
for _square in chess.SQUARES:
    _piece = _start_board.piece_at(_square)
    if _piece is not None:
        START_OCCUPANCY[chess.square_name(_square)] = (True, _piece.color)


def _matchesBoard(
    board: chess.Board, observations: dict[str, tuple[bool, bool]]
) -> bool:
    if len(observations) != 64:
        return False
    for square in chess.SQUARES:
        observed = observations.get(chess.square_name(square))
        if observed is None:
            return False
        occupied, is_white = observed
        piece = board.piece_at(square)
        if bool(occupied) != (piece is not None):
            return False
        if piece is not None and bool(is_white) != piece.color:
            return False
    return True


class StateTracker:
    """Match occupancy and colour readings against legal successors. Matching leaves the tracked board unchanged until an apply or bootstrap operation succeeds."""

    def __init__(self, board: chess.Board | None = None) -> None:
        self.board = board if board is not None else chess.Board()

    def bootstrapFromObservations(
        self, obs: dict[str, TileObservation], white_at_bottom: bool
    ) -> bool:
        return self.bootstrapFromTileObservations(
            {name: (o.occupancy, o.is_white_piece) for name, o in obs.items()},
            white_at_bottom,
        )

    def applyObservationDelta(
        self, prev: dict[str, TileObservation], curr: dict[str, TileObservation]
    ) -> chess.Move | None:
        return self.applyTileDelta(
            {name: (o.occupancy, o.is_white_piece) for name, o in prev.items()},
            {name: (o.occupancy, o.is_white_piece) for name, o in curr.items()},
            white_at_bottom=True,
        )

    def bootstrapFromTileObservations(
        self,
        obs: dict[str, tuple[bool, bool]],
        white_at_bottom: bool,
    ) -> bool:
        # the image readers already map rotated boards to algebraeic square names.
        """Initialise from the standard opening or one uniquely matched first move. Failed matches leave the existing board unchanged."""
        del white_at_bottom
        start = chess.Board()
        if _matchesBoard(start, obs):
            self.board = start
            return True

        # The program may attach just after White's opening move. Piece types
        # are still known from the initial position, so accept a unique legal
        # successor.
        matches = []
        for move in start.legal_moves:
            candidate = start.copy(stack=False)
            candidate.push(move)
            if _matchesBoard(candidate, obs):
                matches.append(candidate)
        if len(matches) != 1:
            return False
        self.board = matches[0]
        return True

    def applyTileDelta(
        self,
        prev: dict[str, tuple[bool, bool]],
        curr: dict[str, tuple[bool, bool]],
        white_at_bottom: bool,
    ) -> chess.Move | None:
        move = self.matchTileDelta(prev, curr, white_at_bottom)
        if move is not None:
            self.board.push(move)
        return move

    def matchTileDelta(
        self,
        prev: dict[str, tuple[bool, bool]],
        curr: dict[str, tuple[bool, bool]],
        white_at_bottom: bool,
    ) -> chess.Move | None:
        """Return None for unchanged, inconsistent or ambiguous readings, including promotions whose occupancy and colour do not identify the promoted piece."""
        # orientation was resolved when the image reader assigned square names.
        del white_at_bottom
        if not _matchesBoard(self.board, prev) or _matchesBoard(self.board, curr):
            return None

        matching_move: chess.Move | None = None
        for move in self.board.legal_moves:
            candidate = self.board.copy(stack=False)
            candidate.push(move)
            if not _matchesBoard(candidate, curr):
                continue
            if matching_move is not None:
                # promotions can have identical occupancy and colour.
                return None
            matching_move = move

        return matching_move

    def matchPendingReply(
        self,
        prev: dict[str, tuple[bool, bool]],
        curr: dict[str, tuple[bool, bool]],
        pending: chess.Move,
    ) -> chess.Move | None:
        """Find the unique reply after a legal pending move, returning None when the frame only confirms the pending move or remains ambiguous."""
        if not _matchesBoard(self.board, prev) or pending not in self.board.legal_moves:
            return None
        after_pending = self.board.copy(stack=False)
        after_pending.push(pending)
        if _matchesBoard(after_pending, curr):
            return None

        matching_reply: chess.Move | None = None
        for reply in after_pending.legal_moves:
            after_reply = after_pending.copy(stack=False)
            after_reply.push(reply)
            if not _matchesBoard(after_reply, curr):
                continue
            if matching_reply is not None:
                # Promotions can share occupancy and colour. Do not guess.
                return None
            matching_reply = reply
        return matching_reply

    def matchTwoPlyDelta(
        self,
        prev: dict[str, tuple[bool, bool]],
        curr: dict[str, tuple[bool, bool]],
    ) -> tuple[chess.Move, chess.Move] | None:
        """Recover two legal plies missed between captures, accepting the pair only when no other sequence produces the observed occupancy and colours."""
        if not _matchesBoard(self.board, prev) or _matchesBoard(self.board, curr):
            return None
        matched: tuple[chess.Move, chess.Move] | None = None
        for first in self.board.legal_moves:
            after_first = self.board.copy(stack=False)
            after_first.push(first)
            for second in after_first.legal_moves:
                after_second = after_first.copy(stack=False)
                after_second.push(second)
                if not _matchesBoard(after_second, curr):
                    continue
                if matched is not None:
                    return None
                matched = first, second
        return matched

    def matchingPromotionMoves(
        self,
        prev: dict[str, tuple[bool, bool]],
        curr: dict[str, tuple[bool, bool]],
    ) -> tuple[chess.Move, ...]:
        """Return promotion candidates sharing departure and destination when occupancy cannot distinguish their identities, leaving piece recognition to the caller."""
        if not _matchesBoard(self.board, prev) or _matchesBoard(self.board, curr):
            return ()
        matches = tuple(
            move for move in self.board.legal_moves
            if move.promotion is not None and self.matchesExpectedMove(prev, curr, move)
        )
        if len(matches) < 2:
            return ()
        first = matches[0]
        if any((move.from_square, move.to_square) !=
               (first.from_square, first.to_square) for move in matches[1:]):
            return ()
        return matches

    def matchesExpectedMove(
        self,
        prev: dict[str, tuple[bool, bool]],
        curr: dict[str, tuple[bool, bool]],
        move: chess.Move,
    ) -> bool:
        if move not in self.board.legal_moves or not _matchesBoard(self.board, prev):
            return False
        successor = self.board.copy(stack=False)
        successor.push(move)
        return _matchesBoard(successor, curr)
