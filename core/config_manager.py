"""
Project Libra — Unified Atomic Configuration Manager (F1)

Provides a single thread-safe, atomic configuration hierarchy:
    DEFAULTS -> config.json (tracked defaults) -> config.local.json (gitignored user overrides/secrets)

Guarantees:
  - Never mutates git-tracked `config.json`.
  - Never silently resets a corrupted `config.local.json` (raises `ValueError` instead of
    clobbering existing authentication secrets).
  - Writes `config.local.json` atomically using a same-directory temp file + `fsync` + `os.replace`
    under a module-level `threading.RLock`.
  - Provides optional OS `keyring` secret helpers (`get_secret` / `set_secret`) with clean fallback
    when `keyring` is unavailable or headless.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import tempfile
import threading
from typing import Any, Dict, Optional, Tuple


logger = logging.getLogger(__name__)

PROJECT_ROOT: str = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_CONFIG_LOCK = threading.RLock()


def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """
    Recursively merges `override` onto `base` without mutating either input dict.
    Nested dicts are merged recursively; lists, scalars, and None values replace cleanly.
    """
    result = copy.deepcopy(base) if isinstance(base, dict) else {}
    if not isinstance(override, dict):
        return result
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def get_config_paths(
    project_root: Optional[str] = None,
    config_path: Optional[str] = None,
) -> Tuple[str, str]:
    """
    Resolves `(config_json_path, config_local_json_path)`.

    Resolves `PROJECT_ROOT` dynamically at call time so tests monkeypatching
    `config_manager.PROJECT_ROOT` or passing `project_root` / `config_path`
    stay completely isolated from the repository root.
    """
    if project_root is not None:
        root = os.path.abspath(str(project_root))
        if config_path:
            cfg_str = str(config_path)
            base_path = os.path.abspath(cfg_str) if os.path.isabs(cfg_str) else os.path.join(root, cfg_str)
        else:
            base_path = os.path.join(root, "config.json")
        local_path = os.path.join(root, "config.local.json")
        return base_path, local_path

    if config_path:
        cfg_str = str(config_path)
        if os.path.isabs(cfg_str):
            base_path = os.path.abspath(cfg_str)
        else:
            base_path = os.path.join(os.path.abspath(PROJECT_ROOT), cfg_str)
        local_path = os.path.join(os.path.dirname(base_path), "config.local.json")
        return base_path, local_path

    root = os.path.abspath(PROJECT_ROOT)
    return os.path.join(root, "config.json"), os.path.join(root, "config.local.json")


def _read_json_dict_safe(path: str) -> Dict[str, Any]:
    """Reads a JSON object file tolerantly for startup/read paths; warns and returns `{}` on error."""
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            logger.warning("Ignoring non-object JSON config at %s (got %s)", path, type(data).__name__)
            return {}
        return data
    except Exception as exc:
        logger.warning("Could not parse config file %s: %s", path, exc)
        return {}


def read_local_config(
    *,
    project_root: Optional[str] = None,
    config_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Strictly reads `config.local.json`.
    - Returns `{}` if the file does not exist.
    - Reads with `utf-8-sig` to tolerate Windows BOMs.
    - Raises `ValueError` if the file exists but contains malformed JSON or a non-dict root.
      NEVER silently returns `{}` on parse error so user auth secrets cannot be clobbered.
    """
    _, local_path = get_config_paths(project_root=project_root, config_path=config_path)
    if not os.path.exists(local_path):
        return {}

    try:
        with open(local_path, "r", encoding="utf-8-sig") as f:
            raw_text = f.read()
    except OSError as exc:
        raise ValueError(f"Unable to read local config file {local_path}: {exc}") from exc

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Malformed JSON in local config {local_path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError(
            f"Invalid root type in local config {local_path}: expected JSON object, got {type(data).__name__}."
        )
    return data


def load_merged_config(
    defaults: Optional[Dict[str, Any]] = None,
    *,
    project_root: Optional[str] = None,
    config_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Deep-merges `defaults -> config.json -> config.local.json`.
    Never raises on missing `config.json` or missing `config.local.json`.
    Always returns a fresh copy without mutating `defaults`.
    """
    merged: Dict[str, Any] = copy.deepcopy(defaults) if isinstance(defaults, dict) else {}
    base_path, local_path = get_config_paths(project_root=project_root, config_path=config_path)

    base_cfg = _read_json_dict_safe(base_path)
    if base_cfg:
        merged = deep_merge(merged, base_cfg)

    local_cfg = _read_json_dict_safe(local_path)
    if local_cfg:
        merged = deep_merge(merged, local_cfg)

    return merged


def load_section(
    section: str,
    defaults: Optional[Dict[str, Any]] = None,
    *,
    project_root: Optional[str] = None,
    config_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Loads and deep-merges a single top-level section from the unified configuration."""
    base: Dict[str, Any] = copy.deepcopy(defaults) if isinstance(defaults, dict) else {}
    merged = load_merged_config(project_root=project_root, config_path=config_path)
    sec_val = merged.get(section)
    if isinstance(sec_val, dict):
        return deep_merge(base, sec_val)
    return base


def save_local_config_section(
    section: str,
    updates: Dict[str, Any],
    *,
    merge: bool = True,
    project_root: Optional[str] = None,
    config_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Thread-safely and atomically updates ONLY `section` in `config.local.json`.

    - Acquires module-level `_CONFIG_LOCK`.
    - Reads existing `config.local.json` via `read_local_config()` (propagates `ValueError`
      if corrupted so existing secrets are never wiped).
    - Preserves all unrelated sections verbatim.
    - Writes via `mkstemp` in the target directory + `flush` + `fsync` + `os.replace`,
      cleaning up temp files on error.
    - NEVER touches tracked `config.json`.
    """
    if not isinstance(section, str) or not section.strip():
        raise ValueError("section must be a non-empty string.")
    if not isinstance(updates, dict):
        raise ValueError("updates must be a dictionary.")

    sec_key = section.strip()
    _, local_path = get_config_paths(project_root=project_root, config_path=config_path)
    parent_dir = os.path.dirname(os.path.abspath(local_path)) or "."

    with _CONFIG_LOCK:
        current = read_local_config(project_root=project_root, config_path=config_path)
        existing_section = current.get(sec_key)
        if merge and isinstance(existing_section, dict):
            updated_section = deep_merge(existing_section, updates)
        else:
            updated_section = copy.deepcopy(updates)

        current[sec_key] = updated_section
        os.makedirs(parent_dir, exist_ok=True)

        fd, tmp_path = tempfile.mkstemp(
            prefix=".config.local.",
            suffix=".tmp",
            dir=parent_dir,
        )
        fd_owned_by_file = False
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
                fd_owned_by_file = True
                json.dump(current, tmp_file, indent=2, ensure_ascii=False)
                tmp_file.write("\n")
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.replace(tmp_path, local_path)
        except Exception:
            if not fd_owned_by_file:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            except OSError:
                pass
            raise

        return copy.deepcopy(updated_section)


def _get_keyring_module() -> Optional[Any]:
    """Lazily imports optional OS `keyring` library; returns None if unavailable."""
    try:
        import keyring  # type: ignore
        return keyring
    except Exception:
        return None


def get_secret(service: str, key: str) -> Optional[str]:
    """Retrieves a secret from OS keyring, returning None cleanly if unavailable or absent."""
    if not service or not key:
        return None
    kr = _get_keyring_module()
    if kr is None:
        return None
    try:
        val = kr.get_password(service, key)
        if isinstance(val, str) and val:
            return val
        return None
    except Exception:
        return None


def set_secret(service: str, key: str, value: str) -> bool:
    """Stores a secret in OS keyring; returns True on success, False if unavailable or failed."""
    if not service or not key:
        return False
    kr = _get_keyring_module()
    if kr is None:
        return False
    try:
        kr.set_password(service, key, "" if value is None else str(value))
        return True
    except Exception:
        return False


def delete_secret(service: str, key: str) -> bool:
    """Removes a secret from OS keyring; returns True on success, False if unavailable or absent."""
    if not service or not key:
        return False
    kr = _get_keyring_module()
    if kr is None:
        return False
    try:
        if hasattr(kr, "delete_password"):
            kr.delete_password(service, key)
            return True
        kr.set_password(service, key, "")
        return True
    except Exception:
        return False
