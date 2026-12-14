# Ubuntu Remote Executor Redeploy & Verification Guide

Project Libra's Windows workstation (`RemoteGUIControlAgent` / `RemoteTaskClient`) expects the Ubuntu execution node to run the matching `remote_node/executor_server.py` (Protocol v2 with `/version`, `/apps/launch` `dry_run`, structured `app_not_found` JSON errors, and XFCE app aliases).

If Ubuntu Live shows **`● Outdated · Update Node`** or `POST /apps/launch -> 404: Ubuntu executor is outdated`, update `remote_node/executor_server.py` on the Ubuntu host and restart the daemon.

## 1. Copy the Updated Executor File to Ubuntu

From your Windows PowerShell repository root (`LibraAi`):

```powershell
scp remote_node/executor_server.py <ubuntu-user>@<ubuntu-tailscale-ip>:~/LibraAi/remote_node/executor_server.py
```

*(Or `git pull` on the Ubuntu node if you deploy from the same git repository.)*

## 2. Restart the Ubuntu Executor Daemon

On the Ubuntu node (inside your X11/TigerVNC session, typically `DISPLAY=:1`):

### Option A: Foreground / Screen / Tmux (`start_ubuntu_executor.sh`)

```bash
cd ~/LibraAi
pkill -f "remote_node/executor_server.py" || true
export DISPLAY="${DISPLAY:-:1}"
export EXECUTOR_TOKEN="<your-token-at-least-16-chars>"
export EXECUTOR_BIND_HOST="$(tailscale ip -4 | head -n1)"
bash remote_node/start_ubuntu_executor.sh
```

### Option B: Systemd Service (if configured as a service)

```bash
sudo systemctl restart libra-ubuntu-executor
sudo systemctl status libra-ubuntu-executor --no-pager
```

## 3. Verify From Windows (Safe Read-Only + `dry_run=True` Check)

Run the diagnostic script from the Windows repository root. It reads your configured host and token securely (without printing or logging the token), checks `/health`, `/version`, and all required routes, and runs a non-destructive `POST /apps/launch` with `{"app": "terminal", "dry_run": true}`:

```powershell
.\venv\Scripts\python.exe scripts/check_ubuntu_executor.py
```

Optional overrides:

```powershell
.\venv\Scripts\python.exe scripts/check_ubuntu_executor.py --host 100.87.162.69 --port 8790 --timeout 5
```

Expected output ends with:

```text
ALL CHECKS PASSED: Ubuntu executor node is up to date and ready.
```
