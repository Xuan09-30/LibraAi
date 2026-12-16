"""
Project Libra — Remote GUI Control Proxy (Part B)

Drop-in remote client matching `tools.gui_control.GUIControlAgent`'s interface so
Project Libra ("Brain" on Windows 11) can dispatch mouse, keyboard, screenshot,
window focus, and Chromium CDP actions to a dedicated Ubuntu execution node
("Hands + Eyes") over Tailscale without injecting synthetic inputs on the host PC.
"""

from __future__ import annotations

import io
import math
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlencode

import requests

try:
    from PIL import Image
    PIL_AVAILABLE = True
except ImportError:
    Image = None
    PIL_AVAILABLE = False

from core.config_manager import (
    delete_secret,
    get_secret,
    load_section,
    save_local_config_section,
    set_secret,
)
from core.version import get_client_build_header
from tools.gui_control import GUIControlAgent


PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

REMOTE_EXECUTOR_KEYRING_SERVICE = "libra_remote_executor"
REMOTE_EXECUTOR_KEYRING_KEY = "token"

DEFAULT_REMOTE_EXECUTOR_CONFIG: Dict[str, Any] = {
    "enabled": False,
    "host": "",
    "port": 8790,
    "novnc_port": 6080,
    "cdp_port": 9222,
    "scheme": "http",
    "token": "",
    "timeout_sec": 10.0,
    "bypass_local_anticheat_guard": True,
    "label": "Ubuntu Executor",
}

REQUIRED_EXECUTOR_ROUTES: Tuple[str, ...] = (
    "/health",
    "/version",
    "/capabilities",
    "/screenshot",
    "/cursor",
    "/click",
    "/move",
    "/hover",
    "/double_click",
    "/drag",
    "/scroll",
    "/press",
    "/hotkey",
    "/type",
    "/focus_window",
    "/browser/launch",
    "/browser/navigate",
    "/windows",
    "/apps/launch",
    "/clipboard",
    "/input/release_all",
)

MIN_EXECUTOR_BUILD_ID = "2026-12-15-v2.2"
POINTER_MISMATCH_TOLERANCE_PX = 8


def is_outdated_executor_build(build: Any) -> bool:
    """Returns True when a reported node `build` string is known older than MIN_EXECUTOR_BUILD_ID."""
    if not isinstance(build, str):
        return False
    b = build.strip()
    if not b:
        return False
    m = re.match(r"^(\d{4}-\d{2}-\d{2})(?:-v(\d+)(?:\.(\d+))?)?", b)
    if m:
        date_part = m.group(1)
        if date_part < "2026-12-15":
            return True
        if date_part > "2026-12-15":
            return False
        if m.group(2) is not None:
            ver = (int(m.group(2)), int(m.group(3) or 0))
            return ver < (2, 2)
        return b < MIN_EXECUTOR_BUILD_ID
    low = b.lower()
    if low.startswith(("old", "v1", "legacy")):
        return True
    return False


def format_outdated_build_message(build: Any = None) -> str:
    """Formats an outdated-executor message for an older node build/protocol."""
    b = str(build or "unknown").strip() or "unknown"
    return (
        f"Ubuntu executor is outdated (executor outdated: old node build {b}). "
        "Copy remote_node/executor_server.py to the node and restart it."
    )


def check_node_routes(
    routes: Optional[List[str]],
    required: Tuple[str, ...] = REQUIRED_EXECUTOR_ROUTES,
) -> List[str]:
    """Returns any required executor routes missing from the node's advertised route list."""
    if not isinstance(routes, (list, tuple, set)):
        return list(required)
    available = {str(r).strip() for r in routes if r}
    return [r for r in required if r not in available]


def format_outdated_executor_message(missing_routes: Optional[List[str]] = None) -> str:
    """Formats an actionable outdated-node message naming the missing routes."""
    missing = [str(r).strip() for r in (missing_routes or []) if str(r).strip()]
    missing_str = ", ".join(missing) if missing else "/version"
    return (
        f"Ubuntu executor is outdated (missing {missing_str}). "
        "Copy remote_node/executor_server.py to the node and restart it."
    )


def is_remote_token_configured(token: Optional[str]) -> bool:
    """Returns True when a non-empty, non-placeholder executor token is configured."""
    if not token or not isinstance(token, str):
        return False
    cleaned = token.strip()
    if len(cleaned) < 8:
        return False
    upper = cleaned.upper()
    if upper.startswith("YOUR_") or upper in {"CHANGE_ME", "REPLACE_ME", "TOKEN", "SECRET"}:
        return False
    return True


def _parse_bool_env(val: str) -> bool:
    return val.strip().lower() in {"1", "true", "yes", "on"}


def _is_masked_or_blank_token(val: Any) -> bool:
    if val is None or not isinstance(val, str):
        return True
    cleaned = val.strip()
    if not cleaned:
        return True
    return set(cleaned) <= {"*", "•"}


def _normalize_remote_executor_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(DEFAULT_REMOTE_EXECUTOR_CONFIG)
    if isinstance(cfg, dict):
        out.update(cfg)

    out["enabled"] = bool(out.get("enabled", False))
    out["host"] = str(out.get("host") or "").strip()
    out["scheme"] = str(out.get("scheme") or "http").strip().lower()
    if out["scheme"] not in ("http", "https"):
        out["scheme"] = "http"

    for port_key, default_port in (("port", 8790), ("novnc_port", 6080), ("cdp_port", 9222)):
        try:
            pval = int(out.get(port_key, default_port))
            if not (1 <= pval <= 65535):
                pval = default_port
            out[port_key] = pval
        except (TypeError, ValueError):
            out[port_key] = default_port

    try:
        tval = float(out.get("timeout_sec", 10.0))
        out["timeout_sec"] = max(0.5, min(120.0, tval))
    except (TypeError, ValueError):
        out["timeout_sec"] = 10.0

    out["bypass_local_anticheat_guard"] = bool(out.get("bypass_local_anticheat_guard", True))
    out["label"] = str(out.get("label") or "Ubuntu Executor").strip() or "Ubuntu Executor"
    out["token"] = str(out.get("token") or "").strip()
    if "token_in_keyring" in out:
        out["token_in_keyring"] = bool(out["token_in_keyring"])
    return out


def load_remote_executor_config(project_root: Optional[str] = None) -> Dict[str, Any]:
    """
    Loads `remote_executor` configuration via `core.config_manager`:
      1. `DEFAULT_REMOTE_EXECUTOR_CONFIG`
      2. `config.json` (tracked defaults with `enabled: false`)
      3. `config.local.json` (gitignored user overrides & secrets)
      4. Optional OS keyring token (`libra_remote_executor/token`) when configured
      5. `LIBRA_REMOTE_EXECUTOR_*` environment variables (highest precedence)
    """
    cfg = load_section(
        "remote_executor",
        defaults=DEFAULT_REMOTE_EXECUTOR_CONFIG,
        project_root=project_root,
    )

    if (
        not is_remote_token_configured(cfg.get("token"))
        and "LIBRA_REMOTE_EXECUTOR_TOKEN" not in os.environ
        and (project_root is None or bool(cfg.get("token_in_keyring")))
    ):
        kr_token = get_secret(REMOTE_EXECUTOR_KEYRING_SERVICE, REMOTE_EXECUTOR_KEYRING_KEY)
        if is_remote_token_configured(kr_token):
            cfg["token"] = kr_token.strip()
            cfg["token_in_keyring"] = True

    # Environment variable overrides (highest precedence)
    if "LIBRA_REMOTE_EXECUTOR_ENABLED" in os.environ:
        cfg["enabled"] = _parse_bool_env(os.environ["LIBRA_REMOTE_EXECUTOR_ENABLED"])
    if "LIBRA_REMOTE_EXECUTOR_HOST" in os.environ:
        cfg["host"] = os.environ["LIBRA_REMOTE_EXECUTOR_HOST"].strip()
    if "LIBRA_REMOTE_EXECUTOR_PORT" in os.environ:
        try:
            cfg["port"] = int(os.environ["LIBRA_REMOTE_EXECUTOR_PORT"])
        except ValueError:
            pass
    if "LIBRA_REMOTE_EXECUTOR_NOVNC_PORT" in os.environ:
        try:
            cfg["novnc_port"] = int(os.environ["LIBRA_REMOTE_EXECUTOR_NOVNC_PORT"])
        except ValueError:
            pass
    if "LIBRA_REMOTE_EXECUTOR_CDP_PORT" in os.environ:
        try:
            cfg["cdp_port"] = int(os.environ["LIBRA_REMOTE_EXECUTOR_CDP_PORT"])
        except ValueError:
            pass
    if "LIBRA_REMOTE_EXECUTOR_TOKEN" in os.environ:
        cfg["token"] = os.environ["LIBRA_REMOTE_EXECUTOR_TOKEN"].strip()
    if "LIBRA_REMOTE_EXECUTOR_SCHEME" in os.environ:
        cfg["scheme"] = os.environ["LIBRA_REMOTE_EXECUTOR_SCHEME"].strip() or "http"
    if "LIBRA_REMOTE_EXECUTOR_LABEL" in os.environ:
        lbl = os.environ["LIBRA_REMOTE_EXECUTOR_LABEL"].strip()
        if lbl:
            cfg["label"] = lbl

    return _normalize_remote_executor_config(cfg)


def save_remote_executor_config(
    cfg: Dict[str, Any],
    *,
    store_token_in_keyring: bool = False,
    clear_token: bool = False,
    project_root: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Atomically persists `remote_executor` settings to `config.local.json["remote_executor"]`
    without modifying unrelated sections (such as `web_server` auth secrets) or tracked `config.json`.

    - Blank or masked (`****` / `••••`) token values preserve the existing saved token unless
      `clear_token=True`.
    - When `store_token_in_keyring=True`, stores the token in OS keyring and omits plaintext from
      `config.local.json`, falling back safely to `config.local.json` if keyring is unavailable.
    """
    if not isinstance(cfg, dict):
        raise ValueError("Remote executor configuration updates must be a dictionary.")

    existing_sec = load_section(
        "remote_executor",
        defaults=DEFAULT_REMOTE_EXECUTOR_CONFIG,
        project_root=project_root,
    )
    existing_token = str(existing_sec.get("token") or "").strip()
    existing_in_keyring = bool(existing_sec.get("token_in_keyring", False))
    if not is_remote_token_configured(existing_token) and (project_root is None or existing_in_keyring):
        kr_existing = get_secret(REMOTE_EXECUTOR_KEYRING_SERVICE, REMOTE_EXECUTOR_KEYRING_KEY)
        if is_remote_token_configured(kr_existing):
            existing_token = kr_existing.strip()
            existing_in_keyring = True

    updates: Dict[str, Any] = {}
    for port_key in ("port", "novnc_port", "cdp_port"):
        if port_key in cfg and cfg[port_key] is not None:
            try:
                pval = int(cfg[port_key])
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Invalid {port_key}: must be an integer between 1 and 65535.") from exc
            if not (1 <= pval <= 65535):
                raise ValueError(f"Invalid {port_key}: {pval} is outside valid range 1..65535.")
            updates[port_key] = pval

    if "enabled" in cfg:
        updates["enabled"] = bool(cfg["enabled"])
    if "host" in cfg:
        updates["host"] = str(cfg.get("host") or "").strip()
    if "label" in cfg:
        updates["label"] = str(cfg.get("label") or "Ubuntu Executor").strip() or "Ubuntu Executor"
    if "scheme" in cfg:
        scheme = str(cfg.get("scheme") or "http").strip().lower()
        updates["scheme"] = scheme if scheme in ("http", "https") else "http"
    if "timeout_sec" in cfg and cfg["timeout_sec"] is not None:
        try:
            tval = float(cfg["timeout_sec"])
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid timeout_sec: must be numeric.") from exc
        updates["timeout_sec"] = max(0.5, min(120.0, tval))
    if "bypass_local_anticheat_guard" in cfg:
        updates["bypass_local_anticheat_guard"] = bool(cfg["bypass_local_anticheat_guard"])

    incoming_has_token = "token" in cfg
    incoming_raw = cfg.get("token")
    if clear_token:
        if existing_in_keyring or store_token_in_keyring:
            delete_secret(REMOTE_EXECUTOR_KEYRING_SERVICE, REMOTE_EXECUTOR_KEYRING_KEY)
        updates["token"] = ""
        updates["token_in_keyring"] = False
    else:
        if incoming_has_token and not _is_masked_or_blank_token(incoming_raw):
            effective_token = str(incoming_raw).strip()
            has_explicit_new_token = True
        else:
            effective_token = existing_token
            has_explicit_new_token = False

        if store_token_in_keyring and effective_token:
            stored = set_secret(REMOTE_EXECUTOR_KEYRING_SERVICE, REMOTE_EXECUTOR_KEYRING_KEY, effective_token)
            if stored:
                updates["token"] = ""
                updates["token_in_keyring"] = True
            else:
                updates["token"] = effective_token
                updates["token_in_keyring"] = False
        elif has_explicit_new_token:
            updates["token"] = effective_token
            updates["token_in_keyring"] = False
        elif existing_in_keyring and not is_remote_token_configured(existing_sec.get("token")):
            updates["token"] = ""
            updates["token_in_keyring"] = True
        elif effective_token:
            updates["token"] = effective_token
            updates["token_in_keyring"] = False

    save_local_config_section(
        "remote_executor",
        updates,
        merge=True,
        project_root=project_root,
    )
    effective = load_remote_executor_config(project_root=project_root)
    effective["token_configured"] = is_remote_token_configured(effective.get("token"))
    effective["token_in_keyring"] = bool(updates.get("token_in_keyring", existing_in_keyring and not clear_token))
    return effective


def build_novnc_url(cfg: Dict[str, Any], *, view_only: bool = False) -> str:
    """Builds the noVNC live viewing URL for the remote Ubuntu desktop."""
    host = str(cfg.get("host") or "").strip()
    if not host:
        return ""
    scheme = str(cfg.get("scheme") or "http").strip().lower()
    if scheme not in ("http", "https"):
        scheme = "http"
    novnc_port = int(cfg.get("novnc_port", 6080))
    params: Dict[str, str] = {"autoconnect": "true", "resize": "scale", "show_dot": "true"}
    if view_only:
        params["view_only"] = "true"
    query = urlencode(params)
    return f"{scheme}://{host}:{novnc_port}/vnc.html?{query}"


def get_remote_executor_status_copy(cfg: Dict[str, Any]) -> str:
    """Returns clear, user-friendly status copy without raw internal config file jargon."""
    if not cfg.get("enabled"):
        return "Ubuntu Executor is turned off. Enable it in Desktop Settings -> Ubuntu Live."
    if not str(cfg.get("host") or "").strip():
        return "Ubuntu Executor host address is not configured. Enter your Ubuntu Tailscale IP in Ubuntu Live setup."
    if not is_remote_token_configured(cfg.get("token")):
        return "Ubuntu Executor access token is not configured. Add your token in Ubuntu Live setup."
    return "Ubuntu Executor is enabled and configured."


class RemoteGUIControlAgent:
    """
    Remote drop-in replacement for `GUIControlAgent` targeting Project Libra's
    Ubuntu execution node (`remote_node/executor_server.py`) over Tailscale.
    """

    is_remote: bool = True

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        session: Optional[Any] = None,
        on_action_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ):
        cfg = _normalize_remote_executor_config(config or {})

        self.config = cfg
        self.host = str(cfg.get("host") or "").strip()
        self.port = int(cfg.get("port", 8790))
        self.novnc_port = int(cfg.get("novnc_port", 6080))
        self.cdp_port = int(cfg.get("cdp_port", 9222))
        self.scheme = str(cfg.get("scheme") or "http").strip().lower()
        self._token = str(cfg.get("token") or "").strip()
        self.timeout_sec = float(cfg.get("timeout_sec", 10.0))
        self.bypass_local_anticheat_guard = bool(cfg.get("bypass_local_anticheat_guard", True))
        self.label = str(cfg.get("label") or "Ubuntu Executor")

        self.base_url = f"{self.scheme}://{self.host}:{self.port}" if self.host else ""
        self.cdp_url = f"http://{self.host}:{self.cdp_port}" if self.host else ""
        self.novnc_url = build_novnc_url(cfg)

        self._session = session or requests.Session()
        self._last_screen_size: Tuple[int, int] = (1280, 720)
        self._caps_cache: Optional[Dict[str, Any]] = None
        self._version_check_cache: Optional[Dict[str, Any]] = None
        self._node_outdated: bool = False
        self._version_notice_emitted: bool = False
        self.on_action_callback: Optional[Callable[[Dict[str, Any]], None]] = on_action_callback
        self.active_job_id: Optional[str] = None

    def set_active_job_id(self, job_id: Optional[str]) -> None:
        """Sets or clears the active X-Libra-Job-Id attached to mutating remote calls."""
        self.active_job_id = str(job_id).strip() if job_id else None

    def set_on_action_callback(self, callback: Optional[Callable[[Dict[str, Any]], None]]) -> None:
        """Attaches or clears the live desktop Activity Feed action telemetry observer."""
        self.on_action_callback = callback

    def _emit_action(self, action: str, detail: str, ok: bool, **extra: Any) -> None:
        cb = self.on_action_callback
        if cb is None:
            return
        event: Dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "action": str(action),
            "detail": str(detail),
            "ok": bool(ok),
        }
        for k, v in extra.items():
            if v is not None:
                event[k] = v
        try:
            cb(event)
        except Exception:
            pass

    def _sanitize_error(self, message: Any) -> str:
        text = str(message or "")
        if self._token and self._token in text:
            text = text.replace(self._token, "[REDACTED]")
        return text

    def _error_response(self, action: str, exc: Exception, **extra: Any) -> Dict[str, Any]:
        status_code = getattr(exc, "status_code", None)
        out: Dict[str, Any] = {
            "status": "error",
            "action": action,
            "remote": True,
            "message": self._sanitize_error(exc),
        }
        if status_code is not None:
            out["status_code"] = int(status_code)
            if int(status_code) == 409:
                out["paused_by_gate"] = True
        for k, v in extra.items():
            if v is not None:
                out[k] = v
        return out

    def _headers(self, job_id: Optional[str] = None) -> Dict[str, str]:
        headers = {
            "Accept": "application/json",
            "X-Libra-Client-Build": get_client_build_header(),
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
            headers["X-Executor-Token"] = self._token
        eff_job = job_id if job_id is not None else self.active_job_id
        if eff_job:
            headers["X-Libra-Job-Id"] = str(eff_job)
        return headers

    def _request_json(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        job_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not self.base_url:
            raise RuntimeError("Remote executor host is not configured.")
        method_upper = method.upper()
        clean_path = "/" + path.split("?", 1)[0].lstrip("/")
        url = f"{self.base_url}{path}"
        resp = self._session.request(
            method=method_upper,
            url=url,
            json=payload,
            headers=self._headers(job_id=job_id),
            timeout=timeout or self.timeout_sec,
        )
        if resp.status_code >= 400:
            body: Dict[str, Any] = {}
            detail = ""
            try:
                parsed = resp.json()
                if isinstance(parsed, dict):
                    body = parsed
                    detail = str(parsed.get("detail") or parsed.get("error") or parsed)
                else:
                    detail = str(parsed)
            except Exception:
                detail = (resp.text or "")[:200]

            err_code = body.get("error")
            tried = body.get("tried") if isinstance(body.get("tried"), list) else None
            outdated = False
            missing_routes: Optional[List[str]] = None

            if resp.status_code == 404 and err_code == "app_not_found":
                tried_txt = ", ".join(str(t) for t in tried) if tried else str(body.get("app") or "")
                msg = f"{method_upper} {clean_path} -> 404: app_not_found"
                if tried_txt:
                    msg += f" (tried: {tried_txt})"
            elif resp.status_code == 404:
                msg = f"{method_upper} {clean_path} -> 404: {detail or 'Not Found'}"
                if clean_path not in ("/version", "/health"):
                    try:
                        ver = self.check_version(timeout=min(2.5, float(timeout or self.timeout_sec)))
                        if ver.get("outdated"):
                            outdated = True
                            missing_routes = list(ver.get("missing_routes") or [])
                            if clean_path not in missing_routes and ver.get("version_missing"):
                                missing_routes = [clean_path] + missing_routes
                            missing_for_msg = (
                                [clean_path]
                                if (ver.get("version_missing") or clean_path in missing_routes)
                                else missing_routes
                            )
                            msg = f"{method_upper} {clean_path} -> 404: {format_outdated_executor_message(missing_for_msg)}"
                    except Exception:
                        pass
            else:
                msg = f"{method_upper} {clean_path} -> {resp.status_code}: {detail}"
                if resp.status_code == 400 and (
                    err_code == "missing_coordinates"
                    or "x and y coordinates are required" in detail.lower()
                ):
                    msg += " (Libra Desktop may be running old code; check the branch and restart Libra Desktop.)"

            err = RuntimeError(self._sanitize_error(msg))
            setattr(err, "status_code", resp.status_code)
            if err_code is not None:
                setattr(err, "error_code", err_code)
            if tried is not None:
                setattr(err, "tried", tried)
            if outdated:
                setattr(err, "outdated", True)
            if missing_routes is not None:
                setattr(err, "missing_routes", missing_routes)
            raise err
        return resp.json()

    # ------------------------------------------------------------------
    # Health, Version, Capabilities, Screen Capture & Public Sanitized Status
    # ------------------------------------------------------------------

    def check_version(self, timeout: float = 2.5) -> Dict[str, Any]:
        """Probes `GET /version` (and `/health` on 404) to verify node route compatibility."""
        try:
            data = self._request_json("GET", "/version", timeout=timeout)
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            if status_code == 404:
                missing: List[str] = list(REQUIRED_EXECUTOR_ROUTES)
                health_routes: Optional[List[str]] = None
                try:
                    hdata = self._request_json("GET", "/health", timeout=timeout)
                    if isinstance(hdata, dict) and isinstance(hdata.get("routes"), list):
                        health_routes = [str(r) for r in hdata["routes"]]
                        missing = check_node_routes(health_routes)
                        if "/version" not in missing:
                            missing = ["/version"] + missing
                except Exception:
                    pass
                msg = format_outdated_executor_message(["/version"])
                return {
                    "ok": False,
                    "outdated": True,
                    "version_missing": True,
                    "missing_routes": missing,
                    "routes": health_routes or [],
                    "launch_dry_run": False,
                    "message": msg,
                }
            return {
                "ok": False,
                "outdated": False,
                "missing_routes": [],
                "error": self._sanitize_error(exc),
                "status_code": status_code,
            }

        if not isinstance(data, dict):
            return {"ok": True, "outdated": False, "missing_routes": [], "routes": []}

        raw_proto = data.get("protocol")
        proto: Optional[int] = None
        if raw_proto is not None and not isinstance(raw_proto, bool):
            try:
                proto = int(raw_proto)
            except (TypeError, ValueError):
                proto = None
        build = data.get("build")
        launch_dry_run = bool(data.get("launch_dry_run", False))

        routes = data.get("routes")
        if isinstance(routes, list):
            missing = check_node_routes(routes)
            if missing:
                return {
                    "ok": False,
                    "outdated": True,
                    "missing_routes": missing,
                    "routes": list(routes),
                    "protocol": raw_proto,
                    "build": build,
                    "launch_dry_run": launch_dry_run,
                    "message": format_outdated_executor_message(missing),
                }
            if (proto is not None and proto < 2) or is_outdated_executor_build(build):
                return {
                    "ok": False,
                    "outdated": True,
                    "missing_routes": [],
                    "routes": list(routes),
                    "protocol": raw_proto,
                    "build": build,
                    "launch_dry_run": launch_dry_run,
                    "message": format_outdated_build_message(build),
                }
            return {
                "ok": True,
                "outdated": False,
                "missing_routes": [],
                "routes": list(routes),
                "protocol": raw_proto,
                "build": build,
                "launch_dry_run": launch_dry_run,
                "message": "",
            }

        if proto is not None and proto < 2:
            missing = list(REQUIRED_EXECUTOR_ROUTES)
            return {
                "ok": False,
                "outdated": True,
                "version_missing": True,
                "missing_routes": missing,
                "routes": [],
                "protocol": raw_proto,
                "build": build,
                "launch_dry_run": launch_dry_run,
                "message": format_outdated_executor_message(["/version"]),
            }

        if is_outdated_executor_build(build):
            return {
                "ok": False,
                "outdated": True,
                "missing_routes": [],
                "routes": [],
                "protocol": raw_proto,
                "build": build,
                "launch_dry_run": launch_dry_run,
                "message": format_outdated_build_message(build),
            }

        return {
            "ok": True,
            "outdated": False,
            "missing_routes": [],
            "routes": [],
            "protocol": raw_proto,
            "build": build,
            "launch_dry_run": launch_dry_run,
            "message": "",
        }

    def ensure_version_checked(self, timeout: float = 2.5) -> Dict[str, Any]:
        """Checks node version/routes once per client instance; non-fatal on transient errors."""
        if self._version_check_cache is not None:
            return dict(self._version_check_cache)
        if not self.base_url:
            return {
                "ok": False,
                "outdated": False,
                "missing_routes": [],
                "error": "Remote executor host is not configured.",
            }
        ver = self.check_version(timeout=timeout)
        if ver.get("outdated"):
            self._node_outdated = True
            self._version_check_cache = dict(ver)
            if not self._version_notice_emitted:
                self._version_notice_emitted = True
                raw_msg = str(ver.get("message") or format_outdated_executor_message(ver.get("missing_routes")))
                detail = raw_msg if "executor outdated" in raw_msg.lower() else f"executor outdated: {raw_msg}"
                self._emit_action(
                    "executor_version",
                    detail,
                    False,
                    outdated=True,
                    missing_routes=list(ver.get("missing_routes") or []),
                )
            return dict(ver)
        if ver.get("ok"):
            self._node_outdated = False
            self._version_check_cache = dict(ver)
        return dict(ver)

    def get_capabilities(self, force_refresh: bool = False, timeout: float = 3.0) -> Dict[str, Any]:
        if not force_refresh and isinstance(self._caps_cache, dict):
            return dict(self._caps_cache)
        try:
            data = self._request_json("GET", "/capabilities", timeout=timeout)
            if isinstance(data, dict):
                sz = data.get("screen_size")
                if isinstance(sz, list) and len(sz) == 2:
                    self._last_screen_size = (int(sz[0]), int(sz[1]))
                self._caps_cache = dict(data)
                return dict(data)
        except Exception:
            pass
        return {}

    def health_check(self, timeout: float = 2.5) -> Dict[str, Any]:
        try:
            data = self._request_json("GET", "/health", timeout=timeout)
            sz = data.get("screen_size")
            if isinstance(sz, list) and len(sz) == 2:
                self._last_screen_size = (int(sz[0]), int(sz[1]))
            return {"healthy": True, **data}
        except Exception as e:
            return {"healthy": False, "error": self._sanitize_error(e)}

    def is_available(self) -> bool:
        return bool(self.health_check(timeout=2.0).get("healthy"))

    def get_novnc_url(self, *, view_only: bool = False) -> str:
        if not view_only:
            return self.novnc_url
        return build_novnc_url(self.config, view_only=True)

    def get_public_status(self, check_health: bool = True, timeout: float = 2.0) -> Dict[str, Any]:
        """Returns sanitized status for the Desktop UI (NEVER includes the secret token)."""
        health = self.health_check(timeout=timeout) if check_health else {"healthy": False}
        effective_cfg = {**self.config, "enabled": True, "token": self._token}
        return {
            "enabled": True,
            "label": self.label,
            "host": self.host,
            "port": self.port,
            "novnc_port": self.novnc_port,
            "cdp_port": self.cdp_port,
            "novnc_url": self.novnc_url,
            "token_configured": is_remote_token_configured(self._token),
            "bypass_local_anticheat_guard": self.bypass_local_anticheat_guard,
            "healthy": bool(health.get("healthy", False)),
            "screen_size": health.get("screen_size", list(self._last_screen_size)),
            "display": health.get("display", ""),
            "browser_running": bool(health.get("browser_running", False)),
            "status_message": get_remote_executor_status_copy(effective_cfg),
            "error": health.get("error", "") if not health.get("healthy") else "",
        }

    def capture_screenshot(
        self,
        fmt: str = "png",
        quality: int = 80,
        max_width: int = 0,
        bbox: Optional[Tuple[int, int, int, int]] = None,
        include_cursor: bool = False,
    ) -> Optional[Any]:
        """Fetches a live PIL RGB screenshot from the remote Ubuntu X11 display."""
        if not PIL_AVAILABLE or not self.base_url:
            return None
        try:
            params: Dict[str, Any] = {"fmt": fmt, "quality": quality}
            if max_width > 0:
                params["max_width"] = max_width
            if bbox is not None and len(bbox) == 4:
                params["x"], params["y"], params["w"], params["h"] = [int(v) for v in bbox]
            if include_cursor:
                params["cursor"] = "1"
            resp = self._session.request(
                method="GET",
                url=f"{self.base_url}/screenshot",
                params=params,
                headers=self._headers(),
                timeout=self.timeout_sec,
            )
            if resp.status_code != 200 or not resp.content:
                return None
            img = Image.open(io.BytesIO(resp.content)).convert("RGB")
            hdrs = getattr(resp, "headers", None) or {}
            sw_hdr = hdrs.get("X-Screen-Width") or hdrs.get("x-screen-width")
            sh_hdr = hdrs.get("X-Screen-Height") or hdrs.get("x-screen-height")
            if sw_hdr and sh_hdr and str(sw_hdr).isdigit() and str(sh_hdr).isdigit():
                self._last_screen_size = (int(sw_hdr), int(sh_hdr))
            elif bbox is None and max_width <= 0:
                self._last_screen_size = img.size
            return img
        except Exception:
            return None

    # ------------------------------------------------------------------
    # GUIControlAgent-Compatible Interface
    # ------------------------------------------------------------------

    def get_screen_size(self) -> Tuple[int, int]:
        try:
            data = self._request_json("GET", "/screen_size", timeout=3.0)
            w, h = int(data["width"]), int(data["height"])
            self._last_screen_size = (w, h)
            return w, h
        except Exception:
            return self._last_screen_size

    def get_mouse_position(self) -> Tuple[int, int]:
        try:
            data = self._request_json("GET", "/mouse_position", timeout=3.0)
            return int(data["x"]), int(data["y"])
        except Exception:
            return 0, 0

    def get_active_window_title(self) -> str:
        try:
            data = self._request_json("GET", "/active_window", timeout=3.0)
            return str(data.get("title") or "").strip()
        except Exception:
            return ""

    def silent_ui_click(self, control_name_or_id: str, dry_run: bool = False) -> Dict[str, Any]:
        if dry_run:
            return {
                "status": "success",
                "action": "silent_ui_click",
                "target": control_name_or_id,
                "dry_run": True,
                "remote": True,
                "voice_response": f"Prepared remote click on {control_name_or_id}.",
            }
        return {
            "status": "fallback_needed",
            "remote": True,
            "message": "Windows UIAutomation unavailable on remote Linux node; use visual/CDP click.",
        }

    @staticmethod
    def _resolve_mark_center(target: Any) -> Tuple[Optional[int], Optional[int]]:
        """Extracts finite (center_x, center_y) from a mark dict, falling back to bbox centre."""
        if not isinstance(target, dict):
            return None, None
        cx_raw = target.get("center_x")
        cy_raw = target.get("center_y")
        if (
            cx_raw is not None
            and cy_raw is not None
            and not isinstance(cx_raw, bool)
            and not isinstance(cy_raw, bool)
        ):
            try:
                return int(round(float(cx_raw))), int(round(float(cy_raw)))
            except (TypeError, ValueError, OverflowError):
                pass
        raw_bbox = target.get("bbox")
        if isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) == 4:
            if not any(v is None or isinstance(v, bool) for v in raw_bbox):
                try:
                    bx, by, bw, bh = [float(v) for v in raw_bbox]
                    if bw >= 0 and bh >= 0:
                        return int(round(bx + bw / 2.0)), int(round(by + bh / 2.0))
                except (TypeError, ValueError, OverflowError):
                    pass
        return None, None

    @staticmethod
    def _parse_bool_flag(val: Any) -> bool:
        if val is True:
            return True
        if val is False or val is None:
            return False
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return val == 1
        if isinstance(val, str):
            return val.strip().lower() in ("true", "1", "yes")
        return False

    @staticmethod
    def _parse_int_coord(val: Any) -> Optional[int]:
        if val is None or isinstance(val, bool):
            return None
        try:
            fval = float(val)
            if not math.isfinite(fval):
                return None
            return int(round(fval))
        except (TypeError, ValueError, OverflowError):
            return None

    def _annotate_cursor_verification(
        self,
        res: Any,
        target_x: Optional[int],
        target_y: Optional[int],
        *,
        is_drag: bool = False,
    ) -> Dict[str, Any]:
        if not isinstance(res, dict):
            return {"status": "success", "result": res, "remote": True}
        px_raw = res.get("cursor_x")
        py_raw = res.get("cursor_y")
        if (px_raw is None or py_raw is None) and isinstance(res.get("cursor"), dict):
            px_raw = res["cursor"].get("x")
            py_raw = res["cursor"].get("y")
        px = self._parse_int_coord(px_raw)
        py = self._parse_int_coord(py_raw)
        if px is None or py is None:
            return res

        res["cursor_x"] = px
        res["cursor_y"] = py

        tx = self._parse_int_coord(res.get("x2") if is_drag else res.get("x"))
        ty = self._parse_int_coord(res.get("y2") if is_drag else res.get("y"))
        if tx is None or ty is None:
            tx = self._parse_int_coord(target_x)
            ty = self._parse_int_coord(target_y)
        if tx is not None and ty is not None:
            mismatch = (
                abs(px - tx) > POINTER_MISMATCH_TOLERANCE_PX
                or abs(py - ty) > POINTER_MISMATCH_TOLERANCE_PX
            )
            res["pointer_mismatch"] = bool(mismatch)
        return res

    def move(
        self,
        x: Optional[int] = None,
        y: Optional[int] = None,
        duration: float = 0.0,
        dry_run: bool = False,
        at_current: bool = False,
    ) -> Dict[str, Any]:
        dur = max(0.0, float(duration or 0.0))
        px = self._parse_int_coord(x)
        py = self._parse_int_coord(y)
        at_cur = self._parse_bool_flag(at_current)
        invalid_coord = (x is not None and px is None) or (y is not None and py is None)
        if invalid_coord or ((px is None or py is None) and not at_cur):
            self._emit_action("move", "Move blocked: pointer action without coordinates", False)
            return {
                "status": "error",
                "action": "move",
                "error": "missing_coordinates",
                "remote": True,
                "message": "pointer action without coordinates",
            }
        if dry_run:
            return {
                "status": "success",
                "action": "move",
                "x": px,
                "y": py,
                "at_current": at_cur,
                "duration": dur,
                "dry_run": True,
                "remote": True,
            }
        try:
            payload: Dict[str, Any] = {"duration": dur}
            if px is not None and py is not None:
                payload["x"] = px
                payload["y"] = py
            if at_cur:
                payload["at_current"] = True
            res = self._request_json(
                "POST",
                "/move",
                payload,
                timeout=max(self.timeout_sec, dur + 4.0),
            )
            res["remote"] = True
            self._annotate_cursor_verification(res, px, py)
            if px is not None and py is not None:
                move_detail = f"Moved cursor to ({px}, {py})"
            elif at_cur:
                move_detail = "Moved cursor at current position (at_current)"
            else:
                move_detail = "Moved cursor"
            self._emit_action("move", move_detail, res.get("status", "success") != "error")
            return res
        except Exception as e:
            msg = self._sanitize_error(e)
            self._emit_action("move", f"Move to ({px}, {py}) failed: {msg}", False)
            return self._error_response("move", e, x=px, y=py)

    def hover(
        self,
        x: Optional[int] = None,
        y: Optional[int] = None,
        duration: float = 0.35,
        dwell_sec: float = 0.25,
        dry_run: bool = False,
        at_current: bool = False,
    ) -> Dict[str, Any]:
        dur = max(0.0, float(duration or 0.0))
        dwell = max(0.0, float(dwell_sec or 0.0))
        px = self._parse_int_coord(x)
        py = self._parse_int_coord(y)
        at_cur = self._parse_bool_flag(at_current)
        invalid_coord = (x is not None and px is None) or (y is not None and py is None)
        if invalid_coord or ((px is None or py is None) and not at_cur):
            self._emit_action("hover", "Hover blocked: pointer action without coordinates", False)
            return {
                "status": "error",
                "action": "hover",
                "error": "missing_coordinates",
                "remote": True,
                "message": "pointer action without coordinates",
            }
        if dry_run:
            return {
                "status": "success",
                "action": "hover",
                "x": px,
                "y": py,
                "at_current": at_cur,
                "duration": dur,
                "dwell_sec": dwell,
                "dry_run": True,
                "remote": True,
                "voice_response": f"Prepared remote hover at ({px}, {py}).",
            }
        try:
            payload: Dict[str, Any] = {"duration": dur, "dwell_sec": dwell}
            if px is not None and py is not None:
                payload["x"] = px
                payload["y"] = py
            if at_cur:
                payload["at_current"] = True
            res = self._request_json(
                "POST",
                "/hover",
                payload,
                timeout=max(self.timeout_sec, dur + dwell + 4.0),
            )
            res["remote"] = True
            self._annotate_cursor_verification(res, px, py)
            if px is not None and py is not None:
                hover_detail = f"Hovered cursor at ({px}, {py})"
            elif at_cur:
                hover_detail = "Hovered cursor at current position (at_current)"
            else:
                hover_detail = "Hovered cursor"
            self._emit_action("hover", hover_detail, res.get("status", "success") != "error")
            return res
        except Exception as e:
            if getattr(e, "status_code", None) in (404, 405, 501):
                mv = self.move(x=px, y=py, duration=dur, dry_run=False, at_current=at_cur)
                if mv.get("status") == "error":
                    return mv
                if dwell > 0:
                    time.sleep(min(dwell, 5.0))
                if px is not None and py is not None:
                    fb_detail = f"Hovered cursor at ({px}, {py}) (fallback)"
                elif at_cur:
                    fb_detail = "Hovered cursor at current position (at_current) (fallback)"
                else:
                    fb_detail = "Hovered cursor (fallback)"
                self._emit_action("hover", fb_detail, True)
                out: Dict[str, Any] = {
                    "status": "success",
                    "action": "hover",
                    "x": px if px is not None else mv.get("x"),
                    "y": py if py is not None else mv.get("y"),
                    "duration": dur,
                    "dwell_sec": dwell,
                    "remote": True,
                    "fallback": True,
                }
                for ck in ("cursor_x", "cursor_y", "cursor", "pointer_mismatch"):
                    if ck in mv:
                        out[ck] = mv[ck]
                return out
            msg = self._sanitize_error(e)
            self._emit_action("hover", f"Hover at ({px}, {py}) failed: {msg}", False)
            return self._error_response("hover", e, x=px, y=py)

    def hover_mark(
        self,
        mark_id: int,
        mark_dict: Dict[int, Dict[str, Any]],
        duration: float = 0.35,
        dwell_sec: float = 0.25,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        try:
            in_dict = isinstance(mark_dict, dict) and mark_id in mark_dict
        except TypeError:
            in_dict = False
        if not in_dict:
            self._emit_action("hover_mark", f"Mark [{mark_id}] not found in Set-of-Mark index", False)
            return {
                "status": "error",
                "action": "hover_mark",
                "remote": True,
                "message": f"Mark [{mark_id}] not found in Set-of-Mark index.",
                "voice_response": f"I could not locate element {mark_id} on the remote screen.",
            }
        target = mark_dict[mark_id]
        cx, cy = self._resolve_mark_center(target)
        if cx is None or cy is None:
            self._emit_action("hover_mark", f"Mark [{mark_id}] has no valid coordinates", False)
            return {
                "status": "error",
                "action": "hover_mark",
                "remote": True,
                "mark_id": mark_id,
                "message": f"Mark [{mark_id}] has no valid coordinates.",
                "voice_response": f"Element {mark_id} has no valid coordinates.",
            }
        name = (target.get("name") if isinstance(target, dict) else None) or f"element [{mark_id}]"
        res = self.hover(x=cx, y=cy, duration=duration, dwell_sec=dwell_sec, dry_run=dry_run)
        res["mark_id"] = mark_id
        res["target_name"] = name
        if res.get("status") == "success":
            res["voice_response"] = f"Hovered over {name}."
        return res

    def drag(
        self,
        x1: Optional[int],
        y1: Optional[int],
        x2: Optional[int],
        y2: Optional[int],
        duration: float = 0.3,
        button: str = "left",
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        dur = max(0.0, float(duration or 0.0))
        px1 = self._parse_int_coord(x1)
        py1 = self._parse_int_coord(y1)
        px2 = self._parse_int_coord(x2)
        py2 = self._parse_int_coord(y2)
        if None in (px1, py1, px2, py2):
            self._emit_action("drag", "Drag blocked: pointer action without coordinates", False)
            return {
                "status": "error",
                "action": "drag",
                "error": "missing_coordinates",
                "remote": True,
                "message": "pointer action without coordinates",
            }
        if dry_run:
            return {
                "status": "success",
                "action": "drag",
                "x1": px1,
                "y1": py1,
                "x2": px2,
                "y2": py2,
                "duration": dur,
                "button": button,
                "dry_run": True,
                "remote": True,
            }
        try:
            res = self._request_json(
                "POST",
                "/drag",
                {
                    "x1": px1,
                    "y1": py1,
                    "x2": px2,
                    "y2": py2,
                    "duration": dur,
                    "button": button,
                },
                timeout=max(self.timeout_sec, dur + 4.0),
            )
            res["remote"] = True
            self._annotate_cursor_verification(res, px2, py2, is_drag=True)
            self._emit_action(
                "drag",
                f"Dragged {button} from ({px1}, {py1}) to ({px2}, {py2})",
                res.get("status", "success") != "error",
            )
            return res
        except Exception as e:
            msg = self._sanitize_error(e)
            self._emit_action("drag", f"Drag failed: {msg}", False)
            return self._error_response("drag", e, x1=px1, y1=py1, x2=px2, y2=py2)

    def scroll(
        self,
        clicks: int,
        x: Optional[int] = None,
        y: Optional[int] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        px = self._parse_int_coord(x)
        py = self._parse_int_coord(y)
        if (x is not None and px is None) or (y is not None and py is None):
            return {
                "status": "error",
                "action": "scroll",
                "error": "missing_coordinates",
                "remote": True,
                "message": "pointer action without coordinates",
            }
        if dry_run:
            return {"status": "success", "action": "scroll", "clicks": clicks, "x": px, "y": py, "dry_run": True, "remote": True}
        try:
            payload: Dict[str, Any] = {"clicks": int(clicks)}
            if px is not None and py is not None:
                payload["x"] = px
                payload["y"] = py
            res = self._request_json("POST", "/scroll", payload)
            res["remote"] = True
            self._emit_action("scroll", f"Scrolled {int(clicks)} steps", res.get("status", "success") != "error")
            return res
        except Exception as e:
            msg = self._sanitize_error(e)
            self._emit_action("scroll", f"Scroll failed: {msg}", False)
            return self._error_response("scroll", e, clicks=clicks, x=px, y=py)

    def click(
        self,
        x: Optional[int] = None,
        y: Optional[int] = None,
        button: str = "left",
        clicks: int = 1,
        dry_run: bool = False,
        move_duration: float = 0.0,
        hover_delay: float = 0.0,
        at_current: bool = False,
    ) -> Dict[str, Any]:
        move_dur = max(0.0, float(move_duration or 0.0))
        hover_dly = max(0.0, float(hover_delay or 0.0))
        px = self._parse_int_coord(x)
        py = self._parse_int_coord(y)
        at_cur = self._parse_bool_flag(at_current)
        invalid_coord = (x is not None and px is None) or (y is not None and py is None)
        if invalid_coord or ((px is None or py is None) and not at_cur and not dry_run):
            self._emit_action("click", "Click blocked: pointer action without coordinates", False)
            return {
                "status": "error",
                "action": "click",
                "error": "missing_coordinates",
                "remote": True,
                "verified_change": False,
                "message": "pointer action without coordinates",
            }
        if dry_run:
            return {
                "status": "success",
                "action": "click",
                "x": px,
                "y": py,
                "at_current": at_cur,
                "button": button,
                "clicks": int(clicks),
                "move_duration": move_dur,
                "hover_delay": hover_dly,
                "dry_run": True,
                "remote": True,
                "verified_change": True,
                "voice_response": f"Prepared remote {button} click at {px if px is not None else 'current'}, {py if py is not None else 'current'}.",
            }
        try:
            payload: Dict[str, Any] = {
                "button": button,
                "clicks": int(clicks),
                "verify_change": True,
            }
            if px is not None and py is not None:
                payload["x"] = px
                payload["y"] = py
            if at_cur:
                payload["at_current"] = True
            if move_dur > 0:
                payload["move_duration"] = move_dur
            if hover_dly > 0:
                payload["hover_delay"] = hover_dly
            res = self._request_json(
                "POST",
                "/click",
                payload,
                timeout=max(self.timeout_sec, move_dur + hover_dly + 4.0),
            )
            res["remote"] = True
            self._annotate_cursor_verification(res, px, py)
            if px is not None and py is not None:
                click_detail = f"{button} click x{int(clicks)} at ({px}, {py})"
            elif at_cur:
                click_detail = f"{button} click x{int(clicks)} at current position (at_current)"
            else:
                click_detail = f"{button} click x{int(clicks)}"
            self._emit_action(
                "click",
                click_detail,
                res.get("status", "success") != "error",
            )
            return res
        except Exception as e:
            msg = self._sanitize_error(e)
            self._emit_action("click", f"Click failed: {msg}", False)
            return self._error_response(
                "click",
                e,
                x=px,
                y=py,
                verified_change=False,
                voice_response=f"Remote click failed: {msg}",
            )

    def double_click(
        self,
        x: Optional[int] = None,
        y: Optional[int] = None,
        dry_run: bool = False,
        *,
        button: str = "left",
        move_duration: float = 0.0,
        hover_delay: float = 0.0,
        at_current: bool = False,
    ) -> Dict[str, Any]:
        move_dur = max(0.0, float(move_duration or 0.0))
        hover_dly = max(0.0, float(hover_delay or 0.0))
        px = self._parse_int_coord(x)
        py = self._parse_int_coord(y)
        at_cur = self._parse_bool_flag(at_current)
        invalid_coord = (x is not None and px is None) or (y is not None and py is None)
        if invalid_coord or ((px is None or py is None) and not at_cur and not dry_run):
            self._emit_action("double_click", "Double click blocked: pointer action without coordinates", False)
            return {
                "status": "error",
                "action": "double_click",
                "error": "missing_coordinates",
                "remote": True,
                "verified_change": False,
                "message": "pointer action without coordinates",
            }
        if dry_run:
            return {
                "status": "success",
                "action": "double_click",
                "x": px,
                "y": py,
                "at_current": at_cur,
                "button": button,
                "clicks": 2,
                "move_duration": move_dur,
                "hover_delay": hover_dly,
                "dry_run": True,
                "remote": True,
                "verified_change": True,
                "voice_response": f"Prepared remote double click at {px if px is not None else 'current'}, {py if py is not None else 'current'}.",
            }
        try:
            payload: Dict[str, Any] = {
                "button": button,
                "verify_change": True,
            }
            if px is not None and py is not None:
                payload["x"] = px
                payload["y"] = py
            if at_cur:
                payload["at_current"] = True
            if move_dur > 0:
                payload["move_duration"] = move_dur
            if hover_dly > 0:
                payload["hover_delay"] = hover_dly
            res = self._request_json(
                "POST",
                "/double_click",
                payload,
                timeout=max(self.timeout_sec, move_dur + hover_dly + 4.0),
            )
            res["remote"] = True
            self._annotate_cursor_verification(res, px, py)
            if px is not None and py is not None:
                dc_detail = f"{button} double_click at ({px}, {py})"
            elif at_cur:
                dc_detail = f"{button} double_click at current position (at_current)"
            else:
                dc_detail = f"{button} double_click"
            self._emit_action("double_click", dc_detail, res.get("status", "success") != "error")
            return res
        except Exception as e:
            if getattr(e, "status_code", None) in (404, 405, 501):
                return self.click(
                    x=px,
                    y=py,
                    button=button,
                    clicks=2,
                    dry_run=False,
                    move_duration=move_dur,
                    hover_delay=hover_dly,
                    at_current=at_cur,
                )
            msg = self._sanitize_error(e)
            self._emit_action("double_click", f"Double click failed: {msg}", False)
            return self._error_response(
                "double_click",
                e,
                x=px,
                y=py,
                verified_change=False,
                voice_response=f"Remote double click failed: {msg}",
            )

    def right_click(
        self,
        x: Optional[int] = None,
        y: Optional[int] = None,
        dry_run: bool = False,
        *,
        move_duration: float = 0.0,
        hover_delay: float = 0.0,
        at_current: bool = False,
    ) -> Dict[str, Any]:
        return self.click(
            x=x,
            y=y,
            button="right",
            clicks=1,
            dry_run=dry_run,
            move_duration=move_duration,
            hover_delay=hover_delay,
            at_current=at_current,
        )

    def press_key(self, key_name: str, dry_run: bool = False) -> Dict[str, Any]:
        clean_key = (key_name or "").lower().strip()
        if dry_run:
            return {
                "status": "success",
                "action": "press_key",
                "key": clean_key,
                "dry_run": True,
                "remote": True,
                "voice_response": f"Prepared remote key press: {clean_key}.",
            }
        try:
            res = self._request_json("POST", "/press", {"key": clean_key})
            res["remote"] = True
            self._emit_action("press_key", f"Pressed key '{clean_key}'", res.get("status", "success") != "error")
            return res
        except Exception as e:
            msg = self._sanitize_error(e)
            self._emit_action("press_key", f"Key press '{clean_key}' failed: {msg}", False)
            return self._error_response(
                "press_key",
                e,
                key=clean_key,
                voice_response=f"Remote key press failed: {msg}",
            )

    def hotkey(self, *keys, dry_run: bool = False) -> Dict[str, Any]:
        clean_keys = [str(k).lower().strip() for k in keys if k]
        if dry_run:
            return {
                "status": "success",
                "action": "hotkey",
                "keys": clean_keys,
                "dry_run": True,
                "remote": True,
                "voice_response": f"Prepared remote hotkey: {'+'.join(clean_keys)}.",
            }
        try:
            res = self._request_json("POST", "/hotkey", {"keys": clean_keys})
            res["remote"] = True
            self._emit_action("hotkey", f"Pressed hotkey {'+'.join(clean_keys)}", res.get("status", "success") != "error")
            return res
        except Exception as e:
            msg = self._sanitize_error(e)
            self._emit_action("hotkey", f"Hotkey {'+'.join(clean_keys)} failed: {msg}", False)
            return self._error_response(
                "hotkey",
                e,
                keys=clean_keys,
                voice_response=f"Remote hotkey failed: {msg}",
            )

    def type_text(self, text: str, interval: float = 0.01, dry_run: bool = False) -> Dict[str, Any]:
        text_val = str(text or "")
        iv = max(0.0, float(interval or 0.0))
        if dry_run:
            return {
                "status": "success",
                "action": "type_text",
                "text": text_val,
                "dry_run": True,
                "remote": True,
                "voice_response": f"Prepared to type remotely: {text_val[:20]}.",
            }
        if not text_val:
            return {"status": "success", "action": "type_text", "text": "", "remote": True, "skipped": True}
        try:
            res = self._request_json(
                "POST",
                "/type",
                {"text": text_val, "interval": iv},
                timeout=max(self.timeout_sec, len(text_val) * iv + 4.0),
            )
            res["remote"] = True
            self._emit_action("type_text", f"Typed {len(text_val)} chars", res.get("status", "success") != "error")
            return res
        except Exception as e:
            msg = self._sanitize_error(e)
            self._emit_action("type_text", f"Typing {len(text_val)} chars failed: {msg}", False)
            return self._error_response(
                "type_text",
                e,
                voice_response=f"Remote typing failed: {msg}",
            )

    def focus_window_by_title(self, title_substring: str) -> bool:
        try:
            res = self._request_json("POST", "/focus_window", {"title": title_substring}, timeout=4.0)
            focused = bool(res.get("focused"))
            self._emit_action("focus_window", f"Focus window '{title_substring}'", focused)
            return focused
        except Exception as e:
            self._emit_action("focus_window", f"Focus window '{title_substring}' failed: {self._sanitize_error(e)}", False)
            return False

    def select_chrome_profile_ui(self, profile_index: int = 0, dry_run: bool = False) -> Dict[str, Any]:
        if dry_run:
            return {
                "status": "success",
                "action": "select_chrome_profile",
                "index": profile_index,
                "dry_run": True,
                "remote": True,
                "voice_response": f"Selecting account {profile_index + 1} on remote Chrome.",
            }
        self.focus_window_by_title("Chrome")
        time.sleep(0.15)
        for _ in range(max(0, int(profile_index))):
            res = self.press_key("tab", dry_run=False)
            if res.get("status") != "success":
                return res
            time.sleep(0.05)
        res = self.press_key("enter", dry_run=False)
        if res.get("status") == "success":
            return {
                "status": "success",
                "action": "select_chrome_profile",
                "index": profile_index,
                "remote": True,
                "voice_response": f"Selected account {profile_index + 1} on remote Chrome.",
            }
        return res

    def click_mark(
        self,
        mark_id: int,
        mark_dict: Dict[int, Dict[str, Any]],
        button: str = "left",
        clicks: int = 1,
        dry_run: bool = False,
        move_duration: float = 0.0,
        hover_delay: float = 0.0,
    ) -> Dict[str, Any]:
        try:
            in_dict = isinstance(mark_dict, dict) and mark_id in mark_dict
        except TypeError:
            in_dict = False
        if not in_dict:
            self._emit_action("click_mark", f"Mark [{mark_id}] not found in Set-of-Mark index", False)
            return {
                "status": "error",
                "action": "click_mark",
                "remote": True,
                "message": f"Mark [{mark_id}] not found in Set-of-Mark index.",
                "voice_response": f"I could not locate element {mark_id} on the remote screen.",
            }
        target = mark_dict[mark_id]
        cx, cy = self._resolve_mark_center(target)
        if cx is None or cy is None:
            self._emit_action("click_mark", f"Mark [{mark_id}] has no valid coordinates", False)
            return {
                "status": "error",
                "action": "click_mark",
                "remote": True,
                "mark_id": mark_id,
                "message": f"Mark [{mark_id}] has no valid coordinates.",
                "voice_response": f"Element {mark_id} has no valid coordinates.",
            }
        name = (target.get("name") if isinstance(target, dict) else None) or f"element [{mark_id}]"

        res = self.click(
            x=cx,
            y=cy,
            button=button,
            clicks=clicks,
            dry_run=dry_run,
            move_duration=move_duration,
            hover_delay=hover_delay,
        )
        res["mark_id"] = mark_id
        res["target_name"] = name
        if res.get("status") == "success":
            res["voice_response"] = f"Clicked {name}."
        return res

    # ------------------------------------------------------------------
    # Remote Browser Control (Chromium / Chrome with CDP)
    # ------------------------------------------------------------------

    def launch_remote_browser(self, url: Optional[str] = None, cdp_port: Optional[int] = None) -> Dict[str, Any]:
        try:
            payload: Dict[str, Any] = {"cdp_port": int(cdp_port or self.cdp_port)}
            if url:
                payload["url"] = url
            res = self._request_json("POST", "/browser/launch", payload, timeout=max(self.timeout_sec, 12.0))
            res["remote"] = True
            target_desc = f" ({url})" if url else ""
            self._emit_action("launch_browser", f"Launched remote browser{target_desc}", res.get("status", "success") != "error")
            return res
        except Exception as e:
            msg = self._sanitize_error(e)
            extra_meta: Dict[str, Any] = {}
            if getattr(e, "outdated", False):
                extra_meta["outdated"] = True
                extra_meta["missing_routes"] = getattr(e, "missing_routes", None)
                extra_meta["version_warning"] = msg
            self._emit_action("launch_browser", f"Launch remote browser failed: {msg}", False, **extra_meta)
            return self._error_response(
                "launch_browser",
                e,
                error_code=getattr(e, "error_code", None),
                outdated=True if getattr(e, "outdated", False) else None,
                missing_routes=getattr(e, "missing_routes", None),
            )

    def navigate_browser(self, url: str, dry_run: bool = False) -> Dict[str, Any]:
        clean_url = str(url or "").strip()
        if clean_url and "://" not in clean_url and not clean_url.startswith("javascript:") and not clean_url.startswith("data:"):
            clean_url = f"https://{clean_url}"
        if not clean_url:
            return {"status": "error", "action": "open_url", "remote": True, "message": "URL is required."}
        if dry_run:
            return {
                "status": "success",
                "action": "open_url",
                "url": clean_url,
                "dry_run": True,
                "remote": True,
            }
        try:
            res = self._request_json(
                "POST",
                "/browser/navigate",
                {"url": clean_url},
                timeout=max(self.timeout_sec, 10.0),
            )
            res["remote"] = True
            self._emit_action("open_url", f"Opened URL {clean_url}", res.get("status", "success") != "error")
            return res
        except Exception as e:
            if getattr(e, "status_code", None) in (404, 405, 501):
                fallback = self.launch_remote_browser(url=clean_url)
                if fallback.get("status") != "error":
                    fallback["fallback"] = True
                return fallback
            msg = self._sanitize_error(e)
            self._emit_action("open_url", f"Open URL '{clean_url}' failed: {msg}", False)
            return self._error_response("open_url", e, url=clean_url)

    def open_url(self, url: str, dry_run: bool = False) -> Dict[str, Any]:
        return self.navigate_browser(url=url, dry_run=dry_run)

    def get_browser_status(self, cdp_port: Optional[int] = None) -> Dict[str, Any]:
        try:
            port = int(cdp_port or self.cdp_port)
            return self._request_json("GET", f"/browser/status?cdp_port={port}", timeout=3.0)
        except Exception as e:
            return {"running": False, "cdp_port": int(cdp_port or self.cdp_port), "error": str(e)}

    # ------------------------------------------------------------------
    # Protocol v2: General OS, App, Clipboard, Input Release & Shell
    # ------------------------------------------------------------------

    def list_windows(self) -> list:
        try:
            data = self._request_json("GET", "/windows", timeout=4.0)
            wins = data.get("windows")
            return wins if isinstance(wins, list) else []
        except Exception:
            return []

    def list_installed_apps(self) -> list:
        try:
            data = self._request_json("GET", "/apps/installed", timeout=5.0)
            apps = data.get("apps")
            return apps if isinstance(apps, list) else []
        except Exception:
            return []

    def launch_app(
        self,
        app: str,
        *,
        args: Optional[list] = None,
        url: Optional[str] = None,
        focus_if_running: bool = True,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        clean_app = str(app or "").strip()
        if not clean_app:
            return {"status": "error", "action": "launch_app", "remote": True, "message": "App name is required."}
        if dry_run:
            return {
                "status": "success",
                "action": "launch_app",
                "app": clean_app,
                "dry_run": True,
                "remote": True,
                "voice_response": f"Prepared to launch {clean_app} on Ubuntu.",
            }
        try:
            payload: Dict[str, Any] = {
                "app": clean_app,
                "args": list(args or []),
                "focus_if_running": bool(focus_if_running),
            }
            if url:
                payload["url"] = str(url).strip()
            res = self._request_json("POST", "/apps/launch", payload, timeout=max(self.timeout_sec, 12.0))
            res["remote"] = True
            self._emit_action("launch_app", f"Launched/focused '{clean_app}'", res.get("status") != "error")
            return res
        except Exception as e:
            msg = self._sanitize_error(e)
            extra_meta: Dict[str, Any] = {}
            if getattr(e, "outdated", False):
                extra_meta["outdated"] = True
                extra_meta["missing_routes"] = getattr(e, "missing_routes", None)
                extra_meta["version_warning"] = msg
            self._emit_action("launch_app", f"Launch '{clean_app}' failed: {msg}", False, **extra_meta)
            return self._error_response(
                "launch_app",
                e,
                app=clean_app,
                error_code=getattr(e, "error_code", None),
                tried=getattr(e, "tried", None),
                outdated=True if getattr(e, "outdated", False) else None,
                missing_routes=getattr(e, "missing_routes", None),
            )

    def get_clipboard(self) -> str:
        try:
            data = self._request_json("GET", "/clipboard", timeout=3.0)
            return str(data.get("text") or "")
        except Exception:
            return ""

    def set_clipboard(self, text: str) -> Dict[str, Any]:
        try:
            res = self._request_json("POST", "/clipboard", {"text": str(text or "")}, timeout=4.0)
            res["remote"] = True
            return res
        except Exception as e:
            return {"status": "error", "remote": True, "message": str(e)}

    def paste_unicode_text(self, text: str, dry_run: bool = False) -> Dict[str, Any]:
        """Reliably inputs Unicode/emoji/multiline text via remote clipboard + Ctrl+V."""
        if dry_run:
            return {"status": "success", "action": "paste_text", "dry_run": True, "remote": True}
        clip_res = self.set_clipboard(text)
        if clip_res.get("status") == "error":
            return self.type_text(text, dry_run=False)
        time.sleep(0.06)
        res = self.hotkey("ctrl", "v", dry_run=False)
        if res.get("status") == "success":
            self._emit_action("paste_text", f"Pasted {len(text or '')} chars via clipboard", True)
        return res

    def release_all_inputs(self) -> Dict[str, Any]:
        try:
            res = self._request_json("POST", "/input/release_all", timeout=3.0)
            res["remote"] = True
            return res
        except Exception as e:
            return {"status": "error", "remote": True, "message": str(e)}

    def exec_shell(
        self,
        command: str,
        *,
        cwd: Optional[str] = None,
        timeout_sec: float = 15.0,
    ) -> Dict[str, Any]:
        try:
            payload: Dict[str, Any] = {"command": str(command or ""), "timeout_sec": float(timeout_sec)}
            if cwd:
                payload["cwd"] = str(cwd)
            res = self._request_json("POST", "/shell/exec", payload, timeout=max(self.timeout_sec, timeout_sec + 5.0))
            res["remote"] = True
            self._emit_action("shell_exec", f"Ran command: {str(command)[:60]}", res.get("returncode") == 0)
            return res
        except Exception as e:
            self._emit_action("shell_exec", f"Shell exec failed: {e}", False)
            return {"status": "error", "remote": True, "message": str(e)}


def create_gui_control_agent(
    project_root: Optional[str] = None,
    on_action_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Any:
    """
    Factory returning `RemoteGUIControlAgent` when `remote_executor.enabled` is True
    in the unified config (or env), otherwise standard local `GUIControlAgent`.
    """
    cfg = load_remote_executor_config(project_root=project_root)
    if cfg.get("enabled") and cfg.get("host"):
        return RemoteGUIControlAgent(config=cfg, on_action_callback=on_action_callback)
    return GUIControlAgent()
