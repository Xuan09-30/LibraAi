#!/usr/bin/env bash
# ==============================================================================
# Project Libra — Ubuntu Remote Execution Node Launcher (Protocol v2)
#
# Starts the token-authenticated FastAPI executor daemon bound to your Tailscale
# IP (or 127.0.0.1 if unset) on DISPLAY=:1 alongside optional noVNC (:6080).
#
# Usage:
#   export EXECUTOR_TOKEN="<32-char-random-secret>"
#   export EXECUTOR_BIND_HOST="$(tailscale ip -4 | head -n1)"
#   export EXECUTOR_ALLOW_SHELL=0   # Set to 1 only if you opt in to shell exec
#   bash remote_node/start_ubuntu_executor.sh
# ==============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

export DISPLAY="${DISPLAY:-:1}"
export EXECUTOR_PORT="${EXECUTOR_PORT:-8790}"
export EXECUTOR_CDP_PORT="${EXECUTOR_CDP_PORT:-9222}"
export EXECUTOR_ALLOW_SHELL="${EXECUTOR_ALLOW_SHELL:-0}"

if [[ -z "${EXECUTOR_BIND_HOST:-}" ]]; then
  if command -v tailscale >/dev/null 2>&1; then
    TS_IP="$(tailscale ip -4 2>/dev/null | head -n1 || true)"
    export EXECUTOR_BIND_HOST="${TS_IP:-127.0.0.1}"
  else
    export EXECUTOR_BIND_HOST="127.0.0.1"
  fi
fi

if [[ -z "${EXECUTOR_TOKEN:-}" || ${#EXECUTOR_TOKEN} -lt 16 ]]; then
  echo "[Error] EXECUTOR_TOKEN must be set and at least 16 characters long." >&2
  echo "Generate one with: python3 -c \"import secrets; print(secrets.token_urlsafe(32))\"" >&2
  exit 1
fi

PYTHON_BIN="python3"
if [[ -x "${REPO_ROOT}/.venv/bin/python" ]]; then
  PYTHON_BIN="${REPO_ROOT}/.venv/bin/python"
elif [[ -x "${REPO_ROOT}/venv/bin/python" ]]; then
  PYTHON_BIN="${REPO_ROOT}/venv/bin/python"
fi

echo "================================================================"
echo "  Project Libra Ubuntu Executor Node (Protocol v2)"
echo "  Bind Address: http://${EXECUTOR_BIND_HOST}:${EXECUTOR_PORT}"
echo "  X11 Display:  ${DISPLAY}"
echo "  Shell Exec:   $([[ "${EXECUTOR_ALLOW_SHELL}" == "1" ]] && echo "ENABLED (opt-in)" || echo "DISABLED")"
echo "================================================================"

exec "${PYTHON_BIN}" "${SCRIPT_DIR}/executor_server.py"
