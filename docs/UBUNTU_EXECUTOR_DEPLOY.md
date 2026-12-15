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

## 4. Visible Remote Cursor in noVNC

The `mss` screenshot capture path on X11 excludes the hardware/X11 mouse pointer, so LIBRA renders a compact crosshair overlay on `/screenshot?cursor=1` for VLM observations and Ubuntu Live snapshot mode.

For live **noVNC** viewing (including View-Only mode where `show_dot=true` and `window.UI.rfb.showDotCursor = true` are enabled), the remote VNC server must also transmit X11 cursor shapes and pointer position updates:

- **x11vnc**: start with cursor shape and pointer tracking enabled:
  ```bash
  x11vnc -display :1 -cursor most -forever -shared -rfbport 5900
  ```
- **TigerVNC**: ensure cursor pseudo-encodings (`Cursor` / `ExtendedDesktopSize`) are enabled in the VNC server/session (default in modern `Xtigervnc`; avoid `-CursorPos` / `-nocursor` flags that suppress cursor updates).

### Checking & Testing Cursor Visibility on the Node

Read-only pointer position check (safe to run at any time):

```bash
DISPLAY=:1 xdotool getmouselocation --shell
```

Manual pointer movement check (run interactively by the owner to confirm cursor movement in noVNC View-Only mode; **do not** run `xdotool` pointer moves during automated agent verification):

```bash
DISPLAY=:1 xdotool mousemove 500 300
```

## 5. Restarting Libra Desktop After Branch Changes

While `CodeReloader` monitors `.py` files during active development, switching git branches or editing multiple interconnected modules (`core/model_manager.py`, `tools/ubuntu_autonomous_agent.py`, `ui/services/remote_node_controller.py`) can leave background threads with half-reloaded modules. Always **restart Libra Desktop after branch changes** (`Alt+F4` / tray exit and relaunch `start_libra.bat`).

## 6. Chrome Keyring & Credentials Security

To avoid interactive GNOME Keyring unlock prompts on headless/VNC sessions, `remote_node/executor_server.py` launches Chrome/Chromium with:

```text
--password-store=basic --no-first-run --no-default-browser-check
```

Configurable via `EXECUTOR_CHROME_PASSWORD_STORE` (defaults to `basic`; set to `system` to re-enable OS keyring integration).

> **Security trade-off:** With `--password-store=basic`, any passwords saved inside the node's isolated Chrome profile (`/srv/homelab/libra-executor/chrome-profile`) are stored unencrypted (not protected by GNOME Keyring). **Use the node's browser only for non-personal accounts.**

- Never store passwords or secrets in any config file, prompt, test, or log. LIBRA automatically pauses with `needs_help` (`Password prompt detected. Use Take Over to enter it yourself.`) if a password, keyring, `sudo`, or `polkit` prompt appears.
- If a node maintenance command requires root privileges, rely on the `libra-executor.service` systemd unit or a narrowly scoped `/etc/sudoers.d/libra-executor` `NOPASSWD` rule for that exact binary (never store or pipe a user password).
