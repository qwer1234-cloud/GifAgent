import yaml
import os
from pathlib import Path
from typing import Any

_config: dict[str, Any] = {}

def load_config(path: str | None = None) -> dict[str, Any]:
    global _config
    if path is None:
        # Explicit reloads must honor the same runtime as the initial import.
        path = os.environ.get("GIFAGENT_CONFIG", "configs/models.yaml")
    with open(path, "r", encoding="utf-8") as f:
        _config = yaml.safe_load(f)
    return _config

def get(key: str, default: Any = None) -> Any:
    keys = key.split(".")
    val: Any = _config
    for k in keys:
        if isinstance(val, dict):
            val = val.get(k)
        else:
            return default
    return val if val is not None else default

def set_config_override(config: dict) -> None:
    """Replace the global config dict with *config* (used by stage mode)."""
    import app.config as mod

    mod._config = config


def swap_config_override(config: dict) -> dict:
    """Replace the global config dict and return the previous one.

    Stage mode uses this so an in-process stage run can restore the
    previous config afterwards instead of leaking the job snapshot into
    the rest of the process.
    """
    previous = _config
    set_config_override(config)
    return previous


_config_path = os.environ.get("GIFAGENT_CONFIG", "configs/models.yaml")
if Path(_config_path).exists():
    load_config(_config_path)
