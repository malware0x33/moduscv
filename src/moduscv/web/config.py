
from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

import yaml

from .move_selection import GRADE_KEYS


_SOURCE_CONFIG_PATH = Path(__file__).resolve().parents[3] / "config.yaml"
_BUNDLED_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config.yaml"
DEFAULT_CONFIG_PATH = (
    _SOURCE_CONFIG_PATH if _SOURCE_CONFIG_PATH.is_file() else _BUNDLED_CONFIG_PATH
)


@dataclass(frozen=True)
class EngineConfig:
    name: str
    capture: str = "stream"
    movetime_lo: int = 300
    movetime_hi: int = 600
    executable: Path | None = None
    model_dir: Path | None = None
    self_elo: int | None = None
    opponent_elo: int | None = None
    cee_elo: int | None = None
    cee_depth_limit: int | None = None
    cee_strength: str | None = None
    cee_grade_probabilities: tuple[tuple[str, tuple[int, int]], ...] | None = None


def _rating(value: object, key: str) -> int:
    if type(value) is not int or not 0 <= value <= 5000:
        raise ValueError(f"{key} must be an integer from 0 to 5000")
    return value


def _moveTimeRange(value: object) -> tuple[int, int]:
    if (not isinstance(value, (list, tuple)) or len(value) != 2
            or any(type(endpoint) is not int for endpoint in value)):
        raise ValueError("move_time_ms must be [minimum, maximum] integer milliseconds")
    lower, upper = value
    if not 1 <= lower <= upper <= 600_000:
        raise ValueError("move_time_ms must satisfy 1 <= minimum <= maximum <= 600000")
    return lower, upper


def _depth(value: object) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not 1 <= value <= 99:
        raise ValueError("engine.cee.depth_limit must be an integer from 1 to 99 or null")
    return value


def _strength(value: object) -> str | None:
    if value is None:
        return None
    if value not in ("fast", "standard", "deep", "maximum"):
        raise ValueError("engine.cee.strength must be fast, standard, deep, maximum, or null")
    return value


def _gradeProbabilities(value: object) -> tuple[tuple[str, tuple[int, int]], ...]:
    if not isinstance(value, dict) or set(value) != set(GRADE_KEYS):
        raise ValueError(
            "engine.cee.grade_probabilities must contain exactly "
            + ", ".join(GRADE_KEYS)
        )
    ranges = []
    for grade in GRADE_KEYS:
        endpoints = value[grade]
        if (not isinstance(endpoints, (list, tuple)) or len(endpoints) != 2
                or any(type(endpoint) is not int for endpoint in endpoints)):
            raise ValueError(
                f"engine.cee.grade_probabilities.{grade} must be [min, max] "
                "with integer percentages"
            )
        lower, upper = endpoints
        if not 0 <= lower <= upper <= 100:
            raise ValueError(
                f"engine.cee.grade_probabilities.{grade} must satisfy "
                "0 <= min <= max <= 100"
            )
        ranges.append((grade, (lower, upper)))
    if not (sum(lower for _grade, (lower, _upper) in ranges) <= 100
            <= sum(upper for _grade, (_lower, upper) in ranges)):
        raise ValueError(
            "engine.cee.grade_probabilities ranges must permit a 100% total"
        )
    return tuple(ranges)


def _executable(value: object, name: str, config_path: Path) -> Path:
    """Search PATH for a bare executable name before resolving relative paths against the configuration directory. Empty settings and missing files raise errors."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(
            f"engine.{name}.executable is required when engine.name is {name}; "
            "the CEE WASM does not provide this UCI engine"
        )
    raw = value.strip()
    if not Path(raw).is_absolute() and not any(sep in raw for sep in ("/", "\\")):
        found = shutil.which(raw)
        if found:
            return Path(found).resolve()
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = config_path.parent / path
    path = path.resolve()
    if not path.is_file():
        raise FileNotFoundError(f"engine.{name}.executable not found: {path}")
    return path


def _maia3ModelDir(value: object, config_path: Path) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("engine.maia3.model_dir is required when engine.name is maia3")
    path = Path(value.strip()).expanduser()
    if not path.is_absolute():
        path = config_path.parent / path
    path = path.resolve()
    for filename in ("manifest.json", "maia3-5m.onnx", "move-vocabulary-v1.txt"):
        if not (path / filename).is_file():
            raise FileNotFoundError(f"engine.maia3.model_dir is missing {filename}: {path}")
    return path


def loadEngineConfig(path: str | Path = DEFAULT_CONFIG_PATH) -> EngineConfig:
    """Read YAML into validated runtime settings, resolving model paths relative to the configuration file. Invalid controls or missing required files fail before gameplay."""
    config_path = Path(path).expanduser().resolve()
    try:
        data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"invalid YAML in {config_path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("engine"), dict):
        raise ValueError(f"{config_path}: expected an engine mapping")
    capture = data.get("capture", "stream")
    if capture not in ("stream", "screenshot"):
        raise ValueError("capture must be stream or screenshot")
    movetime_lo, movetime_hi = _moveTimeRange(data.get("move_time_ms", [300, 600]))
    engine = data["engine"]
    name = engine.get("name")
    if name not in ("cee", "maia3", "komodo"):
        raise ValueError("engine.name must be cee, maia3, or komodo")
    if name == "cee":
        selected = engine.get("cee", {})
        if not isinstance(selected, dict):
            raise ValueError("engine.cee must be a mapping")
        depth = _depth(selected.get("depth_limit"))
        strength = _strength(selected.get("strength"))
        if depth is not None and strength is not None:
            raise ValueError("engine.cee.depth_limit and strength select different search modes")
        return EngineConfig(
            name="cee",
            capture=capture,
            movetime_lo=movetime_lo,
            movetime_hi=movetime_hi,
            cee_elo=_rating(selected.get("elo", 2800), "engine.cee.elo"),
            cee_depth_limit=depth,
            cee_strength=strength,
            cee_grade_probabilities=(
                _gradeProbabilities(selected["grade_probabilities"])
                if "grade_probabilities" in selected else None
            ),
        )
    selected = engine.get(name)
    if not isinstance(selected, dict):
        raise ValueError(f"engine.{name} must be a mapping")
    if name == "maia3":
        return EngineConfig(
            name=name,
            capture=capture,
            movetime_lo=movetime_lo,
            movetime_hi=movetime_hi,
            model_dir=_maia3ModelDir(selected.get("model_dir"), config_path),
            self_elo=_rating(selected.get("self_elo"), "engine.maia3.self_elo"),
            opponent_elo=_rating(selected.get("opponent_elo"), "engine.maia3.opponent_elo"),
        )
    return EngineConfig(
        name=name, capture=capture,
        movetime_lo=movetime_lo, movetime_hi=movetime_hi,
        executable=_executable(selected.get("executable"), name, config_path),
    )
