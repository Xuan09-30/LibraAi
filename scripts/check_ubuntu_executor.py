"""
Project Libra — Ubuntu Remote Executor Diagnostic Check

Safely verifies connectivity, protocol version, required route registration, and
(when supported by the server) a non-destructive `dry_run=True` app-launch probe
against the remote Ubuntu executor node.

NEVER prints or logs the authentication token.
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Any, Callable, Dict, List, Optional

import requests

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tools.remote_gui_control import (
    REQUIRED_EXECUTOR_ROUTES,
    is_remote_token_configured,
    load_remote_executor_config,
)


def _sanitize(text: Any, token: str) -> str:
    s = str(text or "")
    if token and token in s:
        s = s.replace(token, "[REDACTED]")
    return s


def _headers(token: str) -> Dict[str, str]:
    hdrs: Dict[str, str] = {"Accept": "application/json"}
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
        hdrs["X-Executor-Token"] = token
    return hdrs


def _fix_for_route(route: str, status_code: Optional[int] = None, detail: str = "") -> str:
    if status_code in (401, 503):
        return (
            "Verify EXECUTOR_TOKEN on the Ubuntu node matches your local config "
            "(length >= 16, non-placeholder) and restart the executor."
        )
    if route == "/health" and status_code is None:
        return (
            "Ensure the Ubuntu node is reachable over Tailscale and start the executor: "
            "bash remote_node/start_ubuntu_executor.sh"
        )
    if route == "/version" or status_code == 404:
        return (
            "Copy the latest remote_node/executor_server.py to the Ubuntu node and restart it "
            "(see docs/UBUNTU_EXECUTOR_DEPLOY.md)."
        )
    if detail:
        return f"Inspect executor logs on Ubuntu ({detail}) and restart remote_node/executor_server.py."
    return "Copy remote_node/executor_server.py to the Ubuntu node and restart it."


def run_check(
    *,
    host: Optional[str] = None,
    port: Optional[int] = None,
    scheme: Optional[str] = None,
    timeout: float = 4.0,
    config: Optional[Dict[str, Any]] = None,
    session: Optional[Any] = None,
    printer: Callable[[str], None] = print,
) -> int:
    cfg = dict(config) if isinstance(config, dict) else load_remote_executor_config(project_root=PROJECT_ROOT)
    eff_host = (host if host is not None else str(cfg.get("host") or "")).strip()
    eff_port = int(port if port is not None else cfg.get("port", 8790))
    eff_scheme = (scheme if scheme is not None else str(cfg.get("scheme") or "http")).strip().lower()
    if eff_scheme not in ("http", "https"):
        eff_scheme = "http"
    token = str(cfg.get("token") or "").strip()

    def emit(line: str) -> None:
        printer(_sanitize(line, token))

    if not eff_host:
        emit("FAIL config: Ubuntu executor host is not configured.")
        emit("  Fix: Set remote_executor.host in config.local.json or pass --host <tailscale-ip>.")
        return 2

    if not is_remote_token_configured(token):
        emit("FAIL auth: Ubuntu executor access token is not configured.")
        emit("  Fix: Configure remote_executor.token (via Ubuntu Live setup or LIBRA_REMOTE_EXECUTOR_TOKEN).")
        return 2

    base_url = f"{eff_scheme}://{eff_host}:{eff_port}"
    sess = session or requests.Session()
    hdrs = _headers(token)
    failures = 0

    emit(f"Checking Ubuntu executor at {base_url} (token: [REDACTED])")

    # 1. GET /health
    health_data: Dict[str, Any] = {}
    try:
        r_health = sess.request("GET", f"{base_url}/health", headers=hdrs, timeout=timeout)
        if r_health.status_code == 200:
            health_data = r_health.json() if hasattr(r_health, "json") else {}
            emit(
                f"PASS GET /health -> 200 "
                f"(display={health_data.get('display', '?')}, protocol={health_data.get('protocol', health_data.get('protocol_version', '?'))})"
            )
        else:
            failures += 1
            emit(f"FAIL GET /health -> {r_health.status_code}")
            emit(f"  Fix: {_fix_for_route('/health', r_health.status_code)}")
    except Exception as exc:
        failures += 1
        emit(f"FAIL GET /health -> error ({_sanitize(exc, token)})")
        emit(f"  Fix: {_fix_for_route('/health')}")
        return 1

    # 2. GET /version
    version_data: Dict[str, Any] = {}
    version_ok = False
    advertised_routes: List[str] = []
    try:
        r_ver = sess.request("GET", f"{base_url}/version", headers=hdrs, timeout=timeout)
        if r_ver.status_code == 200:
            version_data = r_ver.json() if hasattr(r_ver, "json") else {}
            if isinstance(version_data.get("routes"), list):
                advertised_routes = [str(x) for x in version_data["routes"]]
            version_ok = True
            emit(
                f"PASS GET /version -> 200 "
                f"(protocol={version_data.get('protocol')}, build={version_data.get('build')}, "
                f"launch_dry_run={bool(version_data.get('launch_dry_run', False))})"
            )
        else:
            failures += 1
            emit(f"FAIL GET /version -> {r_ver.status_code}")
            emit(f"  Fix: {_fix_for_route('/version', r_ver.status_code)}")
            if isinstance(health_data.get("routes"), list):
                advertised_routes = [str(x) for x in health_data["routes"]]
    except Exception as exc:
        failures += 1
        emit(f"FAIL GET /version -> error ({_sanitize(exc, token)})")
        emit(f"  Fix: {_fix_for_route('/version')}")

    # 3. Verify every required route in /version["routes"]
    route_set = set(advertised_routes)
    for route in REQUIRED_EXECUTOR_ROUTES:
        if route in route_set:
            emit(f"PASS ROUTE {route}")
        else:
            failures += 1
            emit(f"FAIL ROUTE {route} (missing from node route manifest)")
            emit(f"  Fix: {_fix_for_route(route, 404)}")

    # 4. Safe POST /apps/launch dry-run probe ONLY when /version advertises launch_dry_run=True
    supports_dry_run = bool(version_ok and version_data.get("launch_dry_run") is True)
    if supports_dry_run:
        try:
            r_launch = sess.request(
                "POST",
                f"{base_url}/apps/launch",
                json={"app": "terminal", "dry_run": True},
                headers=hdrs,
                timeout=timeout,
            )
            body: Dict[str, Any] = {}
            try:
                body = r_launch.json()
            except Exception:
                body = {}
            if r_launch.status_code == 200:
                emit(
                    f"PASS POST /apps/launch (dry_run=True) -> 200 "
                    f"(command={body.get('command')})"
                )
            elif r_launch.status_code == 404 and body.get("error") == "app_not_found":
                failures += 1
                emit(
                    f"FAIL POST /apps/launch (dry_run=True) -> 404 app_not_found "
                    f"(tried={body.get('tried', [])})"
                )
                emit("  Fix: Install xfce4-terminal, gnome-terminal, or xterm on the Ubuntu node.")
            else:
                failures += 1
                emit(f"FAIL POST /apps/launch (dry_run=True) -> {r_launch.status_code}")
                emit(f"  Fix: {_fix_for_route('/apps/launch', r_launch.status_code)}")
        except Exception as exc:
            failures += 1
            emit(f"FAIL POST /apps/launch (dry_run=True) -> error ({_sanitize(exc, token)})")
            emit(f"  Fix: {_fix_for_route('/apps/launch')}")
    else:
        if "/apps/launch" in route_set:
            emit(
                "PASS POST /apps/launch route verified via /version "
                "(skipped live call because launch_dry_run is not enabled)"
            )
        else:
            emit(
                "SKIP POST /apps/launch live probe "
                "(node does not advertise launch_dry_run=True; upgrade executor_server.py)"
            )

    if failures == 0:
        emit("ALL CHECKS PASSED: Ubuntu executor node is up to date and ready.")
        return 0
    emit(f"FAILED: {failures} check(s) failed.")
    return 1


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify Project Libra Ubuntu remote executor health, version, and routes."
    )
    parser.add_argument("--host", default=None, help="Override Ubuntu executor host/IP")
    parser.add_argument("--port", type=int, default=None, help="Override Ubuntu executor port")
    parser.add_argument("--scheme", default=None, choices=("http", "https"), help="HTTP scheme")
    parser.add_argument("--timeout", type=float, default=4.0, help="Request timeout in seconds")
    args = parser.parse_args(argv)
    return run_check(
        host=args.host,
        port=args.port,
        scheme=args.scheme,
        timeout=args.timeout,
    )


if __name__ == "__main__":
    raise SystemExit(main())
