"""One user-owned NTL configuration, independent of the client's working directory."""

from __future__ import annotations

import json
import math
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_PORT = 8765
PATH_FIELDS = ("database", "cuda_cache", "cuda_e5_snapshot", "cuda_v2_m3_snapshot")
FIELDS = (*PATH_FIELDS, "port", "cuda_device")
# Feedback policy is read from config.json only; CLI and environment do not override it.
FEEDBACK_BOOLEAN_FIELDS = ("soft_start_feedback_reinforcement", "outcome_driven_feedback_deactivation")
FEEDBACK_RATIO_FIELDS = ("soft_start_feedback_ratio", "confirmation_decay_ratio")
FEEDBACK_FIELDS = (*FEEDBACK_BOOLEAN_FIELDS, *FEEDBACK_RATIO_FIELDS, "sibling_feedback_normalization")
CONFIG_FIELDS = (*FIELDS, *FEEDBACK_FIELDS)


# Before the rename to Neuron Tickets Library (#361) the home, the environment
# variables and the executable carried the NGR name. The legacy home is moved once
# (home_migration.migrate_legacy_home); legacy variables are read as a fallback.
ENVIRONMENT_PREFIX = "NTL_"
LEGACY_ENVIRONMENT_PREFIX = "NGR_"


def ntl_home(home: str | Path | None = None) -> Path:
    return (Path.home() if home is None else Path(home)) / ".ntl"


def legacy_home(home: str | Path | None = None) -> Path:
    return (Path.home() if home is None else Path(home)) / ".ngr"


def environment_value(environment: Mapping[str, str], suffix: str) -> tuple[str, str | None]:
    """Return (name, value) of NTL_<suffix>, falling back to the legacy NGR_<suffix>."""
    name = ENVIRONMENT_PREFIX + suffix
    if name in environment:
        return name, environment[name]
    legacy = LEGACY_ENVIRONMENT_PREFIX + suffix
    if legacy in environment:
        return legacy, environment[legacy]
    return name, None


def config_path(home: str | Path | None = None) -> Path:
    return ntl_home(home) / "config.json"


def require_home_available(home: str | Path | None = None) -> None:
    if (ntl_home(home) / "home-migration.pending").exists():
        raise ValueError("Home migration is pending; stop all clients and rerun --migrate-home --confirm-stopped")


def read_config(home: str | Path | None = None) -> dict[str, Any]:
    path = config_path(home)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (ValueError, UnicodeError) as error:
        raise ValueError("NTL config.json must be valid UTF-8 JSON") from error
    validate_config(value)
    return value


def validate_config(value: Any) -> None:
    if not isinstance(value, dict) or set(value) - set(CONFIG_FIELDS):
        raise ValueError("NTL config.json has unsupported fields or is not an object")
    for name in PATH_FIELDS:
        if name in value and (not isinstance(value[name], str) or not value[name].strip()):
            raise ValueError(f"NTL {name} must be a nonempty path")
    for name, minimum, maximum in (("port", 1, 65535), ("cuda_device", 0, None)):
        if name in value:
            number = value[name]
            if (type(number) is not int or number < minimum
                    or (maximum is not None and number > maximum)):
                raise ValueError(f"NTL {name} has an invalid integer value")
    validate_feedback(value)


def validate_feedback(value: Mapping[str, Any]) -> None:
    """Apply the standalone stdio CLI feedback rules to config.json fields."""
    for name in FEEDBACK_BOOLEAN_FIELDS:
        if name in value and type(value[name]) is not bool:
            raise ValueError(f"NTL {name} must be a boolean")
    for name in FEEDBACK_RATIO_FIELDS:
        if name in value:
            number = value[name]
            if (isinstance(number, bool) or not isinstance(number, (int, float))
                    or not math.isfinite(number) or not 0.0 < number < 1.0):
                raise ValueError(f"NTL {name} must be a number strictly between 0.0 and 1.0")
    # Same closed interval as --sibling-feedback-normalization; independent of soft-start.
    if "sibling_feedback_normalization" in value:
        number = value["sibling_feedback_normalization"]
        if (isinstance(number, bool) or not isinstance(number, (int, float))
                or not math.isfinite(number) or not 0.0 <= number <= 1.0):
            raise ValueError("NTL sibling_feedback_normalization must be a number from 0.0 through 1.0")
    soft_start = value.get("soft_start_feedback_reinforcement", False)
    if soft_start:
        if "confirmation_decay_ratio" not in value:
            raise ValueError("NTL soft_start_feedback_reinforcement requires confirmation_decay_ratio")
        if "soft_start_feedback_ratio" not in value:
            raise ValueError("NTL soft_start_feedback_reinforcement requires soft_start_feedback_ratio")
    else:
        # confirmed-only is not selectable here, so soft-start is the only policy these values serve.
        if "confirmation_decay_ratio" in value:
            raise ValueError("NTL confirmation_decay_ratio requires soft_start_feedback_reinforcement")
        if "soft_start_feedback_ratio" in value:
            raise ValueError("NTL soft_start_feedback_ratio requires soft_start_feedback_reinforcement")
        if value.get("outcome_driven_feedback_deactivation", False):
            raise ValueError("NTL outcome_driven_feedback_deactivation requires soft_start_feedback_reinforcement")


def feedback_settings(value: Mapping[str, Any]) -> dict[str, Any]:
    """Return the EngineConfig keyword arguments that differ from the default-off policy."""
    validate_feedback(value)
    settings: dict[str, Any] = {}
    if value.get("soft_start_feedback_reinforcement", False):
        settings.update(
            soft_start_feedback_reinforcement=True,
            soft_start_feedback_ratio=float(value["soft_start_feedback_ratio"]),
            confirmation_decay_ratio=float(value["confirmation_decay_ratio"]),
        )
        if value.get("outcome_driven_feedback_deactivation", False):
            settings["outcome_driven_feedback_deactivation"] = True
    sibling = float(value.get("sibling_feedback_normalization", 0.0))
    if sibling > 0.0:
        settings["sibling_feedback_normalization"] = sibling
    return settings


def write_config(value: dict[str, Any], *, home: str | Path | None = None) -> None:
    validate_config(value)
    atomic_json(config_path(home), value)


def ensure_config(*, home: str | Path | None = None) -> None:
    path = config_path(home)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as stream:
            stream.write("{}\n")
    except FileExistsError:
        read_config(home)


def atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def expand_path(value: str | Path, home: Path, *, base: Path | None = None) -> Path:
    text = str(value)
    if text == "~":
        path = home
    elif text.startswith(("~/", "~\\")):
        path = home / text[2:]
    else:
        path = Path(text).expanduser()
    if base is not None and not path.is_absolute():
        path = base / path
    return path


@dataclass(frozen=True)
class SharedConfiguration:
    database: Path
    port: int
    database_source: str = "default"
    cuda_cache: Path | None = None
    cuda_e5_snapshot: Path | None = None
    cuda_v2_m3_snapshot: Path | None = None
    cuda_device: int = 0
    feedback: Mapping[str, Any] = field(default_factory=dict, hash=False)

    def cuda_identity(self) -> dict[str, Any]:
        if self.cuda_cache is None:
            return {}
        return {**{name: str(getattr(self, name)) for name in PATH_FIELDS[1:]},
                "cuda_device": self.cuda_device}

    def feedback_identity(self) -> dict[str, Any]:
        """Service identity entry; empty under the default-off policy so old identities still match."""
        return {"feedback": dict(self.feedback)} if self.feedback else {}

    def engine_config(self) -> Any:
        from .evidence_feedback import EngineConfig

        return EngineConfig(**self.feedback)

    def apply(self, namespace: Any) -> None:
        for name in FIELDS:
            setattr(namespace, name, getattr(self, name))


def resolve_shared(command_line: Any = None, *, environ: Mapping[str, str] | None = None,
                   home: str | Path | None = None) -> SharedConfiguration:
    from .database_home import resolve_database

    root = Path.home() if home is None else Path(home)
    require_home_available(root)
    environment = os.environ if environ is None else environ
    document = read_config(root)
    values: dict[str, Any] = {}
    for name in FIELDS[1:]:
        cli = getattr(command_line, name, None)
        env_name, env = environment_value(environment, name.upper())
        if cli is not None:
            value = cli
        elif env is not None:
            if not env.strip():
                raise ValueError(f"{env_name} must not be empty")
            value = env
        else:
            value = document.get(name, DEFAULT_PORT if name == "port" else 0 if name == "cuda_device" else None)
        if name in ("port", "cuda_device"):
            if isinstance(value, bool):
                raise ValueError(f"NTL {name} must be an integer")
            value = int(value)
        elif value is not None:
            value = expand_path(value, root, base=ntl_home(root) if cli is None and env is None else None).resolve()
        values[name] = value
    validate_config({name: value for name, value in values.items() if name in ("port", "cuda_device")})
    paths = [values[name] for name in PATH_FIELDS[1:]]
    if any(paths) and not all(paths):
        raise ValueError("CUDA requires all three path options")
    if not any(paths) and values["cuda_device"] != 0:
        raise ValueError("cuda_device requires CUDA path options")
    database = resolve_database(getattr(command_line, "database", None), environ=environment, home=root,
                                configuration=document)
    return SharedConfiguration(database.path.resolve(), database_source=database.source,
                               feedback=feedback_settings(document), **values)
