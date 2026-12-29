
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import chess
import numpy as np

from .engine import EngineAnalysis


_HISTORY_POSITIONS = 8
_VOCABULARY_SIZE = 4352
_INPUT_SPECS = {
    "tokens": ("tensor(float)", (None, 64, 96)),
    "self_elos": ("tensor(int64)", (None,)),
    "opponent_elos": ("tensor(int64)", (None,)),
}
_OUTPUT_SPECS = {
    "move_logits": ("tensor(float)", (None, _VOCABULARY_SIZE)),
    "value_logits": ("tensor(float)", (None, 3)),
    "ponder_logits": ("tensor(float)", (None,)),
}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _mirrorMoveUci(move: chess.Move) -> str:
    return (
        chess.square_name(chess.square_mirror(move.from_square))
        + chess.square_name(chess.square_mirror(move.to_square))
        + (chess.piece_symbol(move.promotion) if move.promotion else "")
    )


def _tokenizeBoard(board: chess.Board) -> np.ndarray:
    """Encode 64 squares as 12 float32 piece channels. Black positions are mirrored with colours swapped before tokenisation."""
    oriented = board.mirror() if board.turn == chess.BLACK else board
    tokens = np.zeros((64, 12), dtype=np.float32)
    for square in chess.SQUARES:
        piece = oriented.piece_at(square)
        if piece is not None:
            channel = piece.piece_type - 1 + (6 if piece.color == chess.BLACK else 0)
            tokens[square, channel] = 1.0
    return tokens


def _historyTokens(board: chess.Board) -> np.ndarray:
    """Build chronological history with shape (1, 64, 96), padding short move stacks by repeating the oldest available position."""
    cursor = board.copy(stack=True)
    positions = [_tokenizeBoard(cursor)]
    for _ in range(min(_HISTORY_POSITIONS - 1, len(cursor.move_stack))):
        cursor.pop()
        positions.append(_tokenizeBoard(cursor))
    positions.reverse()
    if len(positions) < _HISTORY_POSITIONS:
        positions = [positions[0]] * (_HISTORY_POSITIONS - len(positions)) + positions
    return np.concatenate(positions, axis=1)[np.newaxis, :, :]


def _validateNodes(nodes: list, expected: dict, kind: str) -> None:
    actual = {node.name: node for node in nodes}
    if set(actual) != set(expected):
        raise RuntimeError(
            f"Maia3 ONNX {kind} mismatch: expected {sorted(expected)}, got {sorted(actual)}"
        )
    for name, (dtype, shape) in expected.items():
        node = actual[name]
        if node.type != dtype or len(node.shape) != len(shape):
            raise RuntimeError(
                f"Maia3 ONNX {kind} {name} mismatch: {node.type} {node.shape}"
            )
        # The first dimension is the graph's dynamic batch axis.
        if any(got != want for got, want in zip(node.shape[1:], shape[1:])):
            raise RuntimeError(
                f"Maia3 ONNX {kind} {name} shape mismatch: {node.shape}"
            )


class Maia3OnnxEngine:

    backend = "maia3-onnx"

    def __init__(
        self,
        model_dir: str | Path,
        self_elo: int = 1500,
        opponent_elo: int = 1500,
    ) -> None:
        self.model_dir = Path(model_dir).expanduser().resolve()
        self.self_elo = int(self_elo)
        self.opponent_elo = int(opponent_elo)
        if not 0 <= self.self_elo <= 5000 or not 0 <= self.opponent_elo <= 5000:
            raise ValueError("Maia3 Elo inputs must be between 0 and 5000")

        manifest_path = self.model_dir / "manifest.json"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            contract = manifest["contract"]
            graph = manifest["graph"]
            vocabulary = manifest["vocabulary"]
            if (
                manifest["schema"] != 1
                or manifest["model_id"] != "maia3-5m"
                or contract["history_positions"] != _HISTORY_POSITIONS
                or set(contract["inputs"]) != set(_INPUT_SPECS)
                or set(contract["outputs"]) != set(_OUTPUT_SPECS)
                or graph["file"] != "maia3-5m.onnx"
                or vocabulary["file"] != "move-vocabulary-v1.txt"
                or vocabulary["count"] != _VOCABULARY_SIZE
            ):
                raise ValueError("unexpected Maia3 model contract")
        except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"invalid Maia3 manifest: {manifest_path}: {exc}") from exc

        graph_path = self.model_dir / graph["file"]
        vocabulary_path = self.model_dir / vocabulary["file"]
        try:
            if graph_path.stat().st_size != graph["size"]:
                raise ValueError("ONNX file size differs from manifest")
            for path, record in ((graph_path, graph), (vocabulary_path, vocabulary)):
                if _sha256(path) != record["sha256"]:
                    raise ValueError(f"SHA-256 mismatch for {path.name}")
            moves = vocabulary_path.read_text(encoding="utf-8").splitlines()
            if len(moves) != _VOCABULARY_SIZE or len(set(moves)) != len(moves):
                raise ValueError("Maia3 move vocabulary is incomplete or duplicated")
        except (OSError, KeyError, TypeError, ValueError, UnicodeError) as exc:
            raise RuntimeError(f"invalid Maia3 assets in {self.model_dir}: {exc}") from exc
        self._move_index = {move: index for index, move in enumerate(moves)}

        try:
            import onnxruntime as ort
        except ImportError as exc:
            raise RuntimeError(
                "Maia3 ONNX inference requires onnxruntime; install it with "
                "'python -m pip install onnxruntime'"
            ) from exc

        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        self._session = ort.InferenceSession(
            str(graph_path), sess_options=options, providers=["CPUExecutionProvider"]
        )
        _validateNodes(self._session.get_inputs(), _INPUT_SPECS, "inputs")
        _validateNodes(self._session.get_outputs(), _OUTPUT_SPECS, "outputs")

    def predictDistribution(self, board: chess.Board) -> tuple[tuple[str, float], ...]:
        """Normalise policy logits over legal moves and rank probabilities in descending order. Queen promotion is the only promotion considered."""
        if self._session is None:
            raise RuntimeError("maia3 ONNX engine is closed")
        # The browser's promotion flow always chooses a queen. Keep the policy
        # shortlist aligned so an underpromotion cannot displace that choice.
        legal = [move for move in board.legal_moves
                 if move.promotion is None or move.promotion == chess.QUEEN]
        if not legal:
            return ()
        indices = []
        for move in legal:
            policy_uci = move.uci() if board.turn == chess.WHITE else _mirrorMoveUci(move)
            try:
                indices.append(self._move_index[policy_uci])
            except KeyError as exc:
                raise RuntimeError(f"move absent from Maia3 vocabulary: {policy_uci}") from exc

        output = self._session.run(
            ["move_logits"],
            {
                "tokens": _historyTokens(board),
                "self_elos": np.asarray([self.self_elo], dtype=np.int64),
                "opponent_elos": np.asarray([self.opponent_elo], dtype=np.int64),
            },
        )[0]
        if output.shape != (1, _VOCABULARY_SIZE):
            raise RuntimeError(f"maia3 policy output has unexpected shape: {output.shape}")
        logits = np.asarray(output[0, indices], dtype=np.float64)
        if not np.all(np.isfinite(logits)):
            raise RuntimeError("maia3 policy returned non-finite legal-move logits")
        weights = np.exp(logits - logits.max())
        total = float(weights.sum())
        if not math.isfinite(total) or total <= 0:
            raise RuntimeError("maia3 policy could not normalize legal-move logits")
        ranked = ((move.uci(), float(weight / total)) for move, weight in zip(legal, weights))
        return tuple(sorted(ranked, key=lambda item: (-item[1], item[0])))

    def analyzeBoard(self, board: chess.Board, multipv: int = 4) -> EngineAnalysis:
        ranked = self.predictDistribution(board)
        if not ranked:
            return EngineAnalysis("0000", ())
        candidates = tuple(move for move, _probability in ranked[:max(1, int(multipv))])
        return EngineAnalysis(candidates[0], candidates)

    def analyze(
        self, fen: str, movetime_ms: int = 600, multipv: int = 4
    ) -> EngineAnalysis:
        # ONNX policy inf is a single pass; movetime_ms is a UCI allowable
        # argument retained for the web app's shared engine interface.
        del movetime_ms
        return self.analyzeBoard(chess.Board(fen), multipv=multipv)

    def bestMove(self, fen: str, movetime_ms: int = 600) -> str:
        return self.analyze(fen, movetime_ms=movetime_ms, multipv=1).bestmove

    def close(self) -> None:
        self._session = None
