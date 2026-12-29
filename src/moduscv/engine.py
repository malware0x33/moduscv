
from __future__ import annotations

import base64
import json
import queue
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import chess


@dataclass(frozen=True)
class EngineAnalysis:
    bestmove: str
    candidates: tuple[str, ...]


class EngineProcessError(RuntimeError):
    """Raised when the engine closes stdout, allowing transport failures to be retried separately from invalid protocol responses."""


def _legalUci(board: chess.Board, value: str) -> bool:
    try:
        return chess.Move.from_uci(value) in board.legal_moves
    except ValueError:
        return False


def _pvCandidates(lines: list[str], board: chess.Board, multipv: int) -> tuple[str, ...]:
    """Use the deepest complete MultiPV iteration, falling back to the widest incomplete iteration and discarding illegal moves."""
    iterations: dict[int, dict[int, str]] = {}
    for line in lines:
        parts = line.split()
        if (not parts or parts[0] != "info" or "depth" not in parts
                or "pv" not in parts or "score" not in parts
                or "upperbound" in parts or "lowerbound" in parts):
            continue
        try:
            depth = int(parts[parts.index("depth") + 1])
            rank = int(parts[parts.index("multipv") + 1]) if "multipv" in parts else 1
            move = parts[parts.index("pv") + 1]
        except (ValueError, IndexError):
            continue
        if depth < 1 or not 1 <= rank <= multipv or not _legalUci(board, move):
            continue
        iterations.setdefault(depth, {})[rank] = move

    if not iterations:
        return ()
    expected = min(multipv, board.legal_moves.count())
    complete = [depth for depth, entries in iterations.items()
                if all(rank in entries for rank in range(1, expected + 1))]
    if complete:
        selected = iterations[max(complete)]
    else:
        # A short search can stop before its first complete iteration. Prefer
        # the iteration with the most lines, then the greatest depth.
        selected = iterations[max(iterations, key=lambda depth: (len(iterations[depth]), depth))]
    return tuple(move for _rank, move in sorted(selected.items()))


class UciEngine:
    """Run UCI searches or bundled CEE features through one subprocess, with response deadlines and recovery after transport failures."""
    _STARTUP_TIMEOUT_S = 30.0
    _CLASSIFICATION_TIMEOUT_S = 30.0
    _CLASSIFICATION_PER_MOVE_TIMEOUT_S = 8.0
    _STRENGTH_TIMEOUT_S = {"fast": 20.0, "standard": 40.0,
                           "deep": 75.0, "maximum": 125.0}

    def __init__(self, binary_path: str | Path | None = None, elo: int = 2800,
                 backend: str | None = None, maia3_self_elo: int = 1500,
                 maia3_opponent_elo: int = 1500, *,
                 cee_depth_limit: int | None = None,
                 cee_strength: str | None = None) -> None:
        if binary_path:
            resolved = Path(binary_path)
            if backend not in (None, "maia3", "komodo"):
                raise ValueError(f"unsupported external UCI backend: {backend}")
            self.backend = backend or "custom"
        else:
            if backend not in (None, "cee-wasm"):
                raise ValueError(f"{backend} requires a UCI executable path")
            resolved = self._autodiscoverWasm()
            self.backend = "cee-wasm"
        if cee_depth_limit is not None:
            if type(cee_depth_limit) is not int or not 1 <= cee_depth_limit <= 99:
                raise ValueError("CEE depth limit must be an integer from 1 to 99")
        if cee_strength is not None and cee_strength not in (
            "fast", "standard", "deep", "maximum"
        ):
            raise ValueError("CEE strength must be fast, standard, deep, or maximum")
        if cee_depth_limit is not None and cee_strength is not None:
            raise ValueError("CEE depth limit and strength preset are mutually exclusive")
        if self.backend != "cee-wasm" and (cee_depth_limit is not None or cee_strength is not None):
            raise ValueError("CEE depth and strength controls require the bundled CEE engine")
        if not resolved.exists():
            raise FileNotFoundError(f"engine not found: {resolved}")
        if resolved.suffix == ".js":
            node = shutil.which("node")
            if node is None:
                raise FileNotFoundError("Node.js is required to run the CEE WASM bridge")
            argv = [node, str(resolved)]
        else:
            argv = [str(resolved)]
        self.binary_path = resolved
        self._argv = argv
        self.elo = elo
        self.maia3_self_elo = maia3_self_elo
        self.maia3_opponent_elo = maia3_opponent_elo
        self.cee_depth_limit = cee_depth_limit
        self.cee_strength = cee_strength
        self._multipv = 1
        self._startProcess()
        try:
            self._initializeProcess()
        except Exception:
            self._terminateProcess()
            raise
        print(f"[engine] {self.backend}: {resolved} (pid {self._proc.pid})", flush=True)

    def _startProcess(self) -> None:
        self._proc = subprocess.Popen(
            self._argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        self._stdout_queue: queue.Queue[str | None] = queue.Queue()
        proc = self._proc
        output = self._stdout_queue

        def pump() -> None:
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    output.put(line)
            finally:
                output.put(None)

        self._reader = threading.Thread(target=pump, name="moduscv-engine-output", daemon=True)
        self._reader.start()

    def _initializeProcess(self) -> None:
        self._send("uci")
        banner = self._waitFor("uciok", self._STARTUP_TIMEOUT_S)
        self._verifyIdentity(banner)
        self._configure(self.elo, self.maia3_self_elo, self.maia3_opponent_elo)

    def _terminateProcess(self) -> None:
        proc = getattr(self, "_proc", None)
        if proc is None:
            return
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
            proc.wait(timeout=5)
        reader = getattr(self, "_reader", None)
        if reader is not None:
            reader.join(timeout=0.5)

    def restart(self) -> None:
        self._terminateProcess()
        self._startProcess()
        try:
            self._initializeProcess()
        except Exception:
            self._terminateProcess()
            raise

    @contextmanager
    def _responseWindow(self, seconds: float, operation: str):
        previous = getattr(self, "_response_deadline", None)
        previous_operation = getattr(self, "_response_operation", None)
        self._response_deadline = time.monotonic() + seconds
        self._response_operation = operation
        try:
            yield
        finally:
            self._response_deadline = previous
            self._response_operation = previous_operation

    @staticmethod
    def _autodiscoverWasm() -> Path:
        here = Path(__file__).resolve()
        required = ("uci-bridge.js", "explanation-engine.js", "explanation-engine.wasm")
        candidates = (here.parents[2] / "models" / "cee",
                      here.parent / "models" / "cee")
        cee_dir = next(
            (path for path in candidates
             if all((path / name).is_file() for name in required)), None,
        )
        if cee_dir is None:
            missing = [name for name in required if not (candidates[0] / name).is_file()]
            raise FileNotFoundError(
                f"CEE WASM bundle incomplete in {candidates[0]} or {candidates[1]}: "
                f"missing {', '.join(missing)}"
            )
        if shutil.which("node") is None:
            raise FileNotFoundError("node.js is required to run the CEE WASM bridge")
        return cee_dir / "uci-bridge.js"

    @staticmethod
    def _autodiscoverNative() -> Path:
        here = Path(__file__).resolve()
        for parent in (here.parents[2], here.parents[3]):
            candidate = parent / "tools"
            if candidate.is_dir():
                for name in ("komodo.exe", "komodo", "stockfish.exe", "stockfish"):
                    hit = candidate / name
                    if hit.exists():
                        return hit
        found = shutil.which("komodo") or shutil.which("stockfish")
        if not found:
            raise FileNotFoundError("no engine on PATH or in tools/")
        return Path(found)

    def _send(self, line: str) -> None:
        assert self._proc.stdin is not None
        self._proc.stdin.write(line + "\n")
        self._proc.stdin.flush()

    def _readLine(self) -> str:
        """Read a stripped output line, stopping the subprocess on deadline expiry and raising EngineProcessError when stdout closes."""
        output = getattr(self, "_stdout_queue", None)
        if output is None:
            # Permit lightweight test doubles that supply an in-memory stdout.
            assert self._proc.stdout is not None
            line = self._proc.stdout.readline()
        else:
            deadline = getattr(self, "_response_deadline", None)
            if deadline is None:
                deadline = time.monotonic() + self._STARTUP_TIMEOUT_S
            try:
                line = output.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty as exc:
                operation = getattr(self, "_response_operation", "engine response")
                self._terminateProcess()
                raise TimeoutError(f"{operation} timed out; engine subprocess stopped") from exc
        if not line:
            raise EngineProcessError(
                f"engine process closed stdout (exit code {self._proc.poll()})"
            )
        return line.strip()

    def _waitFor(self, token: str, timeout_s: float | None = None) -> list[str]:
        """Collect nonempty output until a line contains token, using the supplied timeout or the startup deadline."""
        lines: list[str] = []
        with self._responseWindow(timeout_s or self._STARTUP_TIMEOUT_S, token):
            while True:
                line = self._readLine()
                if not line:
                    continue
                lines.append(line)
                if token in line:
                    return lines

    def _verifyIdentity(self, banner: list[str]) -> None:
        if self.backend not in ("maia3", "komodo"):
            return
        names = " ".join(line.casefold() for line in banner if line.startswith("id name "))
        expected = ("maia3",) if self.backend == "maia3" else ("komodo", "dragon")
        if not any(name in names for name in expected):
            raise RuntimeError(
                f"configured {self.backend} executable did not identify as {self.backend}: "
                f"{names or 'no UCI id name'}"
            )

    def _configure(self, elo: int, maia3_self_elo: int = 1500,
                   maia3_opponent_elo: int = 1500) -> None:
        if self.backend == "cee-wasm":
            # CEE's feature API also needs ratings in NEW_GAME metadata.
            # The bridge uses cee-elo for that internal path.
            self._send(f"setoption name WhiteElo value {elo}")
            self._send(f"setoption name BlackElo value {elo}")
            self._send(f"cee-elo {elo}")
        elif self.backend == "maia3":
            self._send(f"setoption name SelfElo value {maia3_self_elo}")
            self._send(f"setoption name OppoElo value {maia3_opponent_elo}")
        elif self.backend == "custom":
            skill = max(0, min(20, int(round((elo - 800) / 100))))
            self._send(f"setoption name Skill Level value {skill}")
        self._send("isready")
        self._waitFor("readyok")

    def bestMove(self, fen: str, movetime_ms: int = 600) -> str:
        """Return a bestmove string from either backend. Failed output transport or response deadlines permit one restart."""
        if self.backend == "cee-wasm":
            return self.analyze(fen, movetime_ms=movetime_ms, multipv=1).bestmove
        for attempt in range(2):
            try:
                self._send(f"position fen {fen}")
                self._send(f"go movetime {movetime_ms}")
                for line in self._waitFor("bestmove", max(10.0, movetime_ms / 1000 + 10.0)):
                    if line.startswith("bestmove"):
                        return line.split()[1]
                raise RuntimeError("no bestmove")
            except (TimeoutError, EngineProcessError, BrokenPipeError):
                if attempt:
                    raise
                print("[engine] UCI search stopped responding; restarting once", flush=True)
                self.restart()
        raise RuntimeError("no bestmove")

    def _bridgeResponse(self, command: str, prefix: str, operation: str,
                         timeout_s: float, *, retry: bool = True):
        """Decode the bridge's prefixed JSON response. Transport failures can restart the engine once, while malformed responses raise RuntimeError."""
        for attempt in range(2 if retry else 1):
            try:
                with self._responseWindow(timeout_s, operation):
                    self._send(command)
                    while True:
                        line = self._readLine()
                        if line.startswith("cee-error "):
                            try:
                                detail = json.loads(line.removeprefix("cee-error "))
                            except json.JSONDecodeError as exc:
                                raise RuntimeError(f"{operation} error: {line}") from exc
                            message = detail.get("message", detail) if isinstance(detail, dict) else detail
                            raise RuntimeError(f"{operation} error: {message}")
                        if line.startswith(prefix):
                            try:
                                return json.loads(line.removeprefix(prefix))
                            except json.JSONDecodeError as exc:
                                raise RuntimeError(f"invalid {operation} response: {line}") from exc
            except (TimeoutError, EngineProcessError, BrokenPipeError):
                if attempt or not retry:
                    raise
                print(f"[engine] {operation} stopped responding; restarting once", flush=True)
                self.restart()
        raise RuntimeError(f"{operation} returned no response")

    def analyze(self, fen: str, movetime_ms: int = 600,
                multipv: int = 4) -> EngineAnalysis:
        """Search a FEN and return legal candidates. Successful CEE searches retain their time, variation and depth or strength settings for classification."""
        board = chess.Board(fen)
        if self.backend != "cee-wasm":
            best = self.bestMove(fen, movetime_ms)
            return EngineAnalysis(best, (best,) if _legalUci(board, best) else ())
        self._last_cee_search = None
        if board.is_game_over():
            return EngineAnalysis("0000", ())
        multipv = max(1, min(384, int(multipv)))
        encoded_fen = base64.b64encode(fen.encode("utf-8")).decode("ascii")
        control = None
        if (depth := getattr(self, "cee_depth_limit", None)) is not None:
            control = f"depth={depth}"
        elif (strength := getattr(self, "cee_strength", None)) is not None:
            control = f"strength={strength}"
        think_ms = max(1, int(movetime_ms))
        suffix = f" {control}" if control else ""
        timeout_s = (self._STRENGTH_TIMEOUT_S[strength]
                     if (strength := getattr(self, "cee_strength", None)) is not None
                     else max(15.0, min(615.0, think_ms / 1000.0 + 15.0)))
        result = self._bridgeResponse(
            f"cee-search {encoded_fen} {think_ms} {multipv}{suffix}",
            "cee-search-result ", "CEE RUN_SEARCH", timeout_s,
        )
        if not isinstance(result, dict) or not isinstance(result.get("candidates"), list):
            raise RuntimeError("invalid CEE RUN_SEARCH response: expected candidates array")
        best = result.get("bestmove")
        candidates = tuple(dict.fromkeys(
            move for move in result["candidates"]
            if isinstance(move, str) and _legalUci(board, move)
        ))
        if best == "0000" and board.is_game_over():
            return EngineAnalysis("0000", ())
        if not isinstance(best, str) or not _legalUci(board, best):
            raise RuntimeError(f"CEE RUN_SEARCH returned illegal bestmove: {best!r}")
        if best not in candidates:
            candidates = (best,) + candidates
        self._last_cee_search = (fen, think_ms, multipv, control)
        return EngineAnalysis(best, candidates[:multipv])

    def classifyMoves(self, fen: str, moves: tuple[str, ...] | list[str], *,
                      timeout_s: float | None = None,
                      retry: bool = True) -> dict[str, str]:
        """Return legal CEE move grades, reusing search settings only for the same FEN and returning an empty mapping for other backends."""
        if self.backend != "cee-wasm" or not moves:
            return {}
        unique_moves = tuple(dict.fromkeys(moves))
        encoded_fen = base64.b64encode(fen.encode("utf-8")).decode("ascii")
        settings = getattr(self, "_last_cee_search", None)
        options = ""
        if settings is not None and settings[0] == fen:
            _fen, think_ms, multipv, control = settings
            options = f" time={think_ms} lines={multipv}"
            if control:
                options += f" {control}"
        labels = self._bridgeResponse(
            f"cee-classify {encoded_fen}{options} {' '.join(unique_moves)}",
            "cee-classifications ", "CEE classification",
            (timeout_s if timeout_s is not None else
             max(self._CLASSIFICATION_TIMEOUT_S,
                 len(unique_moves) * self._CLASSIFICATION_PER_MOVE_TIMEOUT_S)),
            retry=retry,
        )
        if not isinstance(labels, dict):
            raise RuntimeError("invalid CEE classification response: expected an object")
        board = chess.Board(fen)
        return {move: label for move, label in labels.items()
                if isinstance(move, str) and isinstance(label, str)
                and _legalUci(board, move)}

    def close(self) -> None:
        if self._proc.poll() is not None:
            reader = getattr(self, "_reader", None)
            if reader is not None:
                reader.join(timeout=0.5)
            return
        try:
            self._send("quit")
        except (BrokenPipeError, OSError):
            pass
        try:
            self._proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait(timeout=5)
        reader = getattr(self, "_reader", None)
        if reader is not None:
            reader.join(timeout=0.5)
