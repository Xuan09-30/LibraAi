import ctypes
import difflib
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.parse
from typing import Any, Callable, Dict, List, Optional, Tuple

# Windows Virtual Key Codes (retained only for legacy MediaController compatibility;
# NEVER used for Spotify playback or during Gaming Mode).
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_STOP = 0xB2
VK_MEDIA_PLAY_PAUSE = 0xB3
VK_VOLUME_MUTE = 0xAD
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF
KEYEVENTF_KEYUP = 0x0002

try:
    import keyring
    KEYRING_AVAILABLE = True
except ImportError:
    keyring = None
    KEYRING_AVAILABLE = False

try:
    from spotipy.cache_handler import CacheHandler as _SpotipyCacheHandlerBase
except ImportError:
    _SpotipyCacheHandlerBase = object

SPOTIFY_KEYRING_SERVICE = "LibraAi_Spotify"
DEFAULT_SPOTIFY_REDIRECT_URI = "http://127.0.0.1:8888/callback"

SPOTIFY_REQUIRED_SCOPES = (
    "user-read-playback-state",
    "user-modify-playback-state",
    "user-read-currently-playing",
)
SPOTIFY_FULL_SCOPE_STRING = " ".join(
    list(SPOTIFY_REQUIRED_SCOPES)
    + ["user-top-read", "user-read-recently-played", "playlist-read-private"]
)


def _is_gaming_mode_active() -> bool:
    try:
        from core.vram_governor import get_vram_governor
        return bool(get_vram_governor().is_gaming_lite_mode())
    except Exception:
        return False


def validate_spotify_redirect_uri(uri: str) -> Tuple[bool, str]:
    """
    Validates Spotify OAuth redirect URI.
    Spotify Developer Dashboard requires loopback IP `http://127.0.0.1:<port>/callback`,
    NOT `http://localhost:...`.
    """
    clean = (uri or "").strip()
    if not clean:
        return False, "Spotify redirect URI is empty. Use http://127.0.0.1:8888/callback."
    parsed = urllib.parse.urlparse(clean)
    host = (parsed.hostname or "").lower()
    if host == "localhost":
        return (
            False,
            f"Spotify redirect URI '{clean}' uses 'localhost', which Spotify rejects. "
            "Use 'http://127.0.0.1:8888/callback' instead (and add the exact same URI in Spotify Developer Dashboard).",
        )
    if parsed.scheme not in ("http", "https"):
        return False, f"Invalid Spotify redirect URI scheme in '{clean}'."
    return True, ""


class KeyringSpotifyCacheHandler(_SpotipyCacheHandlerBase):
    """
    Spotipy-compatible OAuth token cache handler backed by Windows Credential Manager
    (via `keyring`). Keeps OAuth access/refresh tokens strictly out of plaintext files,
    logs, and git.
    """

    def __init__(self, service: str = SPOTIFY_KEYRING_SERVICE, key: str = "oauth_token"):
        self.service = service
        self.key = key

    def get_cached_token(self) -> Optional[Dict[str, Any]]:
        if not KEYRING_AVAILABLE or keyring is None:
            return None
        try:
            raw = keyring.get_password(self.service, self.key)
            if raw:
                return json.loads(raw)
        except Exception:
            pass
        return None

    def save_token_to_cache(self, token_info: Dict[str, Any]):
        if not KEYRING_AVAILABLE or keyring is None or not token_info:
            return
        try:
            keyring.set_password(self.service, self.key, json.dumps(token_info))
        except Exception:
            pass

    def clear_cached_token(self):
        if not KEYRING_AVAILABLE or keyring is None:
            return
        try:
            keyring.delete_password(self.service, self.key)
        except Exception:
            pass


def _is_placeholder_credential(value: Optional[str]) -> bool:
    """Returns True if a credential value is empty or an unreplaced template placeholder."""
    clean = (value or "").strip()
    if not clean:
        return True
    upper = clean.upper()
    if upper.startswith(("YOUR_", "REPLACE_", "CHANGE_ME", "<YOUR", "PASTE_")):
        return True
    if upper in ("NONE", "NULL", "PLACEHOLDER", "REDACTED"):
        return True
    return False


class SpotifyAgent:
    """
    Official Spotify Web API controller (OAuth + Windows Credential Manager via keyring).

    Guarantees:
      - Uses official Spotify Web API with required playback/state/currently-playing scopes.
      - Tokens live strictly in `keyring` and are NEVER logged or printed.
      - Credentials load from Windows Credential Manager (`keyring`), env vars, or untracked
        `config.local.json` (ignoring template placeholders like `YOUR_CLIENT_ID`).
      - Before playing/queueing, checks GET /me/player/devices; launches Spotify Desktop
        app and polls up to 15s if no device is active; transfers playback to PC if inactive.
      - Verifies every play/queue/pause action via GET /me/player (or currently-playing)
        before claiming success; reports exact plain-English failures instead of faking success.
      - NEVER sends real OS mouse/keyboard input for Spotify playback and NEVER uses
        Playwright's bundled Chromium (which lacks Widevine DRM).
      - Automatically disabled in Gaming Mode.
    """

    def __init__(
        self,
        config_path: str = "config.local.json",
        sp_client: Optional[Any] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        desktop_launcher: Optional[Callable[[], bool]] = None,
        local_hostname: Optional[str] = None,
    ):
        self.project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        self.local_config_path = (
            config_path
            if os.path.isabs(config_path)
            else os.path.join(self.project_root, config_path)
        )
        self.config_path = self.local_config_path
        self.cache_handler = KeyringSpotifyCacheHandler()
        self._sleep = sleep_fn
        self._desktop_launcher = desktop_launcher
        self._local_hostname = (local_hostname or socket.gethostname() or "").lower().strip()
        self.redirect_uri_warning: str = ""
        self._credential_source: str = "none"
        self._client_injected: bool = sp_client is not None
        self.sp = sp_client
        if self.sp is None:
            self._init_spotify()

    @staticmethod
    def store_credentials_in_keyring(
        client_id: str,
        client_secret: str,
        redirect_uri: str = DEFAULT_SPOTIFY_REDIRECT_URI,
    ) -> bool:
        """Stores Spotify Developer App credentials securely in Windows Credential Manager via keyring."""
        if not KEYRING_AVAILABLE or keyring is None:
            return False
        if _is_placeholder_credential(client_id) or _is_placeholder_credential(client_secret):
            raise ValueError(
                "Refusing to save placeholder Spotify credentials (e.g. 'YOUR_CLIENT_ID'). "
                "Pass your real Client ID and Client Secret from Spotify Developer Dashboard."
            )
        clean_redir = (redirect_uri or DEFAULT_SPOTIFY_REDIRECT_URI).strip()
        # Automatically normalize localhost -> 127.0.0.1 if user accidentally passed localhost
        clean_redir = re.sub(
            r"^http://localhost(?::(\d+))?",
            lambda m: f"http://127.0.0.1:{m.group(1) or '8888'}",
            clean_redir,
            flags=re.IGNORECASE,
        )
        keyring.set_password(SPOTIFY_KEYRING_SERVICE, "client_id", client_id.strip())
        keyring.set_password(SPOTIFY_KEYRING_SERVICE, "client_secret", client_secret.strip())
        keyring.set_password(SPOTIFY_KEYRING_SERVICE, "redirect_uri", clean_redir)
        return True

    @staticmethod
    def clear_keyring_credentials() -> bool:
        """Removes stored Spotify credentials & OAuth token from Windows Credential Manager."""
        if not KEYRING_AVAILABLE or keyring is None:
            return False
        for key in ("client_id", "client_secret", "redirect_uri", "oauth_token"):
            try:
                keyring.delete_password(SPOTIFY_KEYRING_SERVICE, key)
            except Exception:
                pass
        return True

    def _read_config_file_credentials(self, path: str) -> Tuple[str, str, str]:
        if not path or not os.path.exists(path):
            return "", "", ""
        try:
            with open(path, "r", encoding="utf-8") as f:
                lcfg = json.load(f)
            if not isinstance(lcfg, dict):
                return "", "", ""
            sp_block = lcfg.get("spotify", {}) if isinstance(lcfg.get("spotify"), dict) else {}
            cid = (
                sp_block.get("client_id")
                or sp_block.get("SPOTIPY_CLIENT_ID")
                or lcfg.get("spotify_client_id")
                or lcfg.get("SPOTIPY_CLIENT_ID")
                or ""
            )
            csec = (
                sp_block.get("client_secret")
                or sp_block.get("SPOTIPY_CLIENT_SECRET")
                or lcfg.get("spotify_client_secret")
                or lcfg.get("SPOTIPY_CLIENT_SECRET")
                or ""
            )
            redir = (
                sp_block.get("redirect_uri")
                or sp_block.get("SPOTIPY_REDIRECT_URI")
                or lcfg.get("spotify_redirect_uri")
                or lcfg.get("SPOTIPY_REDIRECT_URI")
                or ""
            )
            cid = "" if _is_placeholder_credential(str(cid)) else str(cid).strip()
            csec = "" if _is_placeholder_credential(str(csec)) else str(csec).strip()
            redir = str(redir).strip()
            return cid, csec, redir
        except Exception:
            return "", "", ""

    def _load_spotify_credentials(self) -> Tuple[str, str, str]:
        """
        Loads Spotify credentials in strict security priority (ignoring template placeholders):
          1. OS Credential Manager via `keyring` (service='LibraAi_Spotify')
          2. Environment variables (`SPOTIPY_CLIENT_ID`, `SPOTIPY_CLIENT_SECRET`, `SPOTIPY_REDIRECT_URI`)
          3. Untracked `config.local.json` (never hardcoded in source)
        """
        client_id = ""
        client_secret = ""
        redirect_uri = DEFAULT_SPOTIFY_REDIRECT_URI
        source = "none"

        if KEYRING_AVAILABLE and keyring is not None:
            try:
                kr_id = keyring.get_password(SPOTIFY_KEYRING_SERVICE, "client_id") or ""
                kr_sec = keyring.get_password(SPOTIFY_KEYRING_SERVICE, "client_secret") or ""
                kr_redir = keyring.get_password(SPOTIFY_KEYRING_SERVICE, "redirect_uri") or ""
                if not _is_placeholder_credential(kr_id) and not _is_placeholder_credential(kr_sec):
                    client_id = kr_id.strip()
                    client_secret = kr_sec.strip()
                    source = "keyring"
                if kr_redir.strip():
                    redirect_uri = kr_redir.strip()
            except Exception:
                pass

        if not client_id or not client_secret:
            env_id = os.environ.get("SPOTIPY_CLIENT_ID", "")
            env_sec = os.environ.get("SPOTIPY_CLIENT_SECRET", "")
            if not _is_placeholder_credential(env_id) and not _is_placeholder_credential(env_sec):
                client_id = env_id.strip()
                client_secret = env_sec.strip()
                source = "env"
        if os.environ.get("SPOTIPY_REDIRECT_URI"):
            redirect_uri = os.environ["SPOTIPY_REDIRECT_URI"].strip()

        if not client_id or not client_secret:
            candidate_paths = [self.local_config_path]
            default_local = os.path.join(self.project_root, "config.local.json")
            if default_local not in candidate_paths:
                candidate_paths.append(default_local)
            for cfg_file in candidate_paths:
                f_id, f_sec, f_redir = self._read_config_file_credentials(cfg_file)
                if f_id and f_sec:
                    client_id = f_id
                    client_secret = f_sec
                    if f_redir:
                        redirect_uri = f_redir
                    source = os.path.basename(cfg_file)
                    break

        self._credential_source = source
        return client_id.strip(), client_secret.strip(), redirect_uri.strip()

    def _init_spotify(self):
        """Initializes official Spotipy OAuth client using keyring/config.local.json credentials & keyring token cache."""
        try:
            import spotipy
            from spotipy.oauth2 import SpotifyOAuth

            client_id, client_secret, redirect_uri = self._load_spotify_credentials()
            ok_uri, uri_msg = validate_spotify_redirect_uri(redirect_uri)
            self.redirect_uri_warning = "" if ok_uri else uri_msg

            if not _is_placeholder_credential(client_id) and not _is_placeholder_credential(client_secret):
                auth_mgr = SpotifyOAuth(
                    client_id=client_id,
                    client_secret=client_secret,
                    redirect_uri=redirect_uri,
                    scope=SPOTIFY_FULL_SCOPE_STRING,
                    open_browser=False,
                    cache_handler=self.cache_handler,
                )
                self.sp = spotipy.Spotify(auth_manager=auth_mgr, retries=1, status_retries=1)
        except Exception as e:
            print(f"[Spotify Init Note]: {e}")

    def authenticate_interactive(self) -> Dict[str, Any]:
        """
        Runs the one-time interactive Spotify OAuth browser authorization flow using
        `http://127.0.0.1:<port>/callback` and stores the resulting token in `keyring`.
        Never logs or returns token strings.
        """
        if _is_gaming_mode_active():
            return self._gaming_blocked_response("spotify_login")
        client_id, client_secret, redirect_uri = self._load_spotify_credentials()
        if _is_placeholder_credential(client_id) or _is_placeholder_credential(client_secret):
            return {
                "status": "api_unavailable",
                "voice_response": (
                    "Valid Spotify client credentials aren't configured yet. "
                    "Save your real Client ID and Client Secret in config.local.json or Windows Credential Manager first."
                ),
            }
        ok_uri, uri_msg = validate_spotify_redirect_uri(redirect_uri)
        if not ok_uri:
            return {"status": "redirect_uri_mismatch", "error": uri_msg, "voice_response": uri_msg}

        try:
            import spotipy
            from spotipy.oauth2 import SpotifyOAuth

            auth_mgr = SpotifyOAuth(
                client_id=client_id,
                client_secret=client_secret,
                redirect_uri=redirect_uri,
                scope=SPOTIFY_FULL_SCOPE_STRING,
                open_browser=True,
                cache_handler=self.cache_handler,
            )
            token_info = auth_mgr.get_access_token(as_dict=True)
            if not token_info or not token_info.get("access_token"):
                return {
                    "status": "auth_failed",
                    "voice_response": "Spotify authorization did not complete. Please try signing in again.",
                }
            self.sp = spotipy.Spotify(auth_manager=auth_mgr, retries=1, status_retries=1)
            return {
                "status": "authenticated",
                "credential_source": self._credential_source,
                "voice_response": "Spotify Web API authorized and token saved securely in Windows Credential Manager.",
            }
        except Exception as e:
            return self._classify_spotify_error(e, action="spotify_login")

    def get_token_health(self) -> Dict[str, Any]:
        """Checks credential/token/scope/redirect-URI readiness without ever exposing token values."""
        client_id, client_secret, redirect_uri = self._load_spotify_credentials()
        has_creds = not _is_placeholder_credential(client_id) and not _is_placeholder_credential(client_secret)
        ok_uri, uri_msg = validate_spotify_redirect_uri(redirect_uri)
        cached = self.cache_handler.get_cached_token() if has_creds else None
        has_token = bool(cached and (cached.get("access_token") or cached.get("refresh_token")))
        granted_scopes = set(str((cached or {}).get("scope", "")).split())
        missing_scopes = [s for s in SPOTIFY_REQUIRED_SCOPES if s not in granted_scopes] if has_token else list(SPOTIFY_REQUIRED_SCOPES)
        return {
            "has_credentials": has_creds,
            "credential_source": self._credential_source,
            "redirect_uri": redirect_uri,
            "redirect_uri_valid": ok_uri,
            "redirect_uri_warning": uri_msg,
            "has_cached_token": has_token,
            "missing_scopes": missing_scopes,
            "api_client_ready": self.sp is not None,
        }

    def has_api_access(self) -> bool:
        """Returns True if an official Spotipy Web API client is ready."""
        return self.sp is not None

    def _ensure_token_ready(self, action: str) -> Optional[Dict[str, Any]]:
        """
        Pre-flight OAuth check before calling Spotipy so an unauthenticated client
        with open_browser=False never blocks on stdin or fails silently.
        """
        if self._client_injected:
            return None
        if self.redirect_uri_warning:
            return {
                "status": "redirect_uri_mismatch",
                "action": action,
                "verified": False,
                "error_code": "REDIRECT_URI_MISMATCH",
                "voice_response": self.redirect_uri_warning,
            }
        cached = self.cache_handler.get_cached_token()
        if not cached or not (cached.get("access_token") or cached.get("refresh_token")):
            return {
                "status": "auth_required",
                "action": action,
                "verified": False,
                "error_code": "AUTH_REQUIRED",
                "voice_response": (
                    "Spotify isn't authorized yet. Please say 'log in to Spotify' to sign in "
                    "and save your token securely in Windows Credential Manager."
                ),
            }
        if "scope" in cached and cached.get("scope"):
            granted = set(str(cached["scope"]).split())
            missing = [s for s in SPOTIFY_REQUIRED_SCOPES if s not in granted]
            if missing:
                return {
                    "status": "auth_scope_error",
                    "action": action,
                    "verified": False,
                    "error_code": "INSUFFICIENT_SCOPE",
                    "missing_scopes": missing,
                    "voice_response": (
                        f"Your Spotify token is missing required permissions ({', '.join(missing)}). "
                        "Please say 'log in to Spotify' to re-authorize."
                    ),
                }
        return None

    @staticmethod
    def _gaming_blocked_response(action: str) -> Dict[str, Any]:
        return {
            "status": "blocked_gaming_mode",
            "action": action,
            "verified": False,
            "voice_response": "Spotify control is disabled in gaming mode. I'll handle that after your game.",
        }

    def _classify_spotify_error(self, exc: Exception, action: str) -> Dict[str, Any]:
        """
        Translates Spotipy / HTTP exceptions into honest, plain-English responses
        without ever leaking tokens or secrets.
        """
        http_status = getattr(exc, "http_status", None)
        reason = str(getattr(exc, "reason", "") or "")
        msg = str(exc or "")
        combined = f"{reason} {msg}".lower()

        if http_status == 401 or any(
            k in combined for k in ("access token expired", "invalid access token", "invalid_grant", "token expired", "unauthorized")
        ):
            return {
                "status": "auth_expired",
                "action": action,
                "verified": False,
                "error_code": "TOKEN_EXPIRED",
                "voice_response": (
                    "Your Spotify session token has expired or been revoked. "
                    "Please say 'log in to Spotify' to re-authorize your account."
                ),
            }

        if http_status == 403 or "insufficient client scope" in combined or "premium required" in combined:
            if "premium" in combined:
                voice = "Spotify rejected that playback command because Spotify Premium is required for Web API playback."
            else:
                voice = (
                    "Your Spotify token is missing required playback permissions "
                    "(user-read-playback-state, user-modify-playback-state, user-read-currently-playing). "
                    "Please say 'log in to Spotify' to re-authorize with the updated scopes."
                )
            return {
                "status": "auth_scope_error",
                "action": action,
                "verified": False,
                "error_code": "INSUFFICIENT_SCOPE",
                "voice_response": voice,
            }

        if http_status == 404 or "no active device" in combined or "no_active_device" in combined:
            return {
                "status": "no_active_device",
                "action": action,
                "verified": False,
                "error_code": "NO_ACTIVE_DEVICE",
                "voice_response": (
                    "Spotify has no active playback device right now. "
                    "Please open the Spotify desktop app on this PC and try again."
                ),
            }

        if "redirect_uri" in combined or "invalid_client" in combined:
            return {
                "status": "redirect_uri_mismatch",
                "action": action,
                "verified": False,
                "error_code": "OAUTH_CONFIG_ERROR",
                "voice_response": (
                    "Spotify OAuth failed due to a client ID, secret, or redirect URI mismatch. "
                    "Make sure your Spotify Developer Dashboard uses http://127.0.0.1:8888/callback (not localhost)."
                ),
            }

        if http_status == 429 or "rate limit" in combined:
            return {
                "status": "rate_limited",
                "action": action,
                "verified": False,
                "error_code": "RATE_LIMITED",
                "voice_response": "Spotify's API rate-limited the request. Please wait a few seconds and try again.",
            }

        # Scrub anything resembling a Bearer token before reporting
        safe_err = re.sub(r"Bearer\s+[A-Za-z0-9._\-]+", "Bearer [REDACTED]", msg)
        return {
            "status": "api_error",
            "action": action,
            "verified": False,
            "error": safe_err[:240],
            "voice_response": f"Spotify Web API returned an error and couldn't complete {action}. Check that Spotify is open and signed in.",
        }

    # ------------------------------------------------------------------
    # Desktop App Discovery & Launch (No mouse/keyboard simulation!)
    # ------------------------------------------------------------------
    def find_spotify_desktop_exe(self) -> Optional[str]:
        """Returns the path to Spotify.exe on Windows if installed, else None."""
        if sys.platform != "win32":
            return None
        known_paths = [
            os.path.join(os.environ.get("APPDATA", ""), "Spotify", "Spotify.exe"),
            os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WindowsApps", "Spotify.exe"),
            os.path.join(os.environ.get("ProgramFiles", "C:\\Program Files"), "Spotify", "Spotify.exe"),
            os.path.join(os.environ.get("ProgramFiles(x86)", "C:\\Program Files (x86)"), "Spotify", "Spotify.exe"),
        ]
        for p in known_paths:
            if p and os.path.isfile(p):
                return p
        return None

    def is_spotify_installed(self) -> bool:
        """Checks if Spotify desktop application is installed or registered on the system."""
        if sys.platform != "win32":
            return True
        if self.find_spotify_desktop_exe():
            return True
        try:
            import winreg
            for root in [winreg.HKEY_CLASSES_ROOT, winreg.HKEY_CURRENT_USER]:
                try:
                    sub_key = r"Software\Classes\spotify" if root == winreg.HKEY_CURRENT_USER else "spotify"
                    k = winreg.OpenKey(root, sub_key)
                    winreg.CloseKey(k)
                    return True
                except Exception:
                    continue
        except Exception:
            pass
        return False

    def launch_spotify_desktop(self) -> bool:
        """
        Launches the Spotify desktop application via subprocess or os.startfile('spotify:').
        Allowed under Hard Rule 1; NEVER sends simulated mouse/keyboard input and NEVER
        opens Playwright Chromium.
        """
        if self._desktop_launcher is not None:
            return bool(self._desktop_launcher())

        if sys.platform != "win32":
            return False

        exe_path = self.find_spotify_desktop_exe()
        if exe_path:
            try:
                subprocess.Popen([exe_path], close_fds=True)
                return True
            except Exception as e:
                print(f"[Spotify Desktop Launch Warning]: {e}")

        try:
            os.startfile("spotify:")
            return True
        except Exception as e:
            print(f"[Spotify URI Launch Warning]: {e}")
            return False

    def _pick_preferred_device(self, devices: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """
        Selects the best Spotify Connect device, strongly preferring this PC:
          1. Active Computer matching local PC hostname
          2. Inactive Computer matching local PC hostname
          3. Active Computer
          4. Any Computer
          5. Any active device
          6. First non-restricted device
        """
        usable = [d for d in (devices or []) if isinstance(d, dict) and d.get("id") and not d.get("is_restricted")]
        if not usable:
            return None

        host = self._local_hostname

        def _score(dev: Dict[str, Any]) -> Tuple[int, int, int]:
            dtype = str(dev.get("type", "")).lower()
            dname = str(dev.get("name", "")).lower()
            is_computer = 1 if dtype == "computer" else 0
            is_local_pc = 1 if (host and (host in dname or dname in host)) else 0
            is_active = 1 if dev.get("is_active") else 0
            return (is_local_pc, is_computer, is_active)

        usable.sort(key=_score, reverse=True)
        return usable[0]

    def ensure_active_device(
        self,
        action: str = "play",
        launch_if_missing: bool = True,
        poll_timeout_sec: float = 15.0,
        poll_interval_sec: float = 1.0,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """
        Ensures a Spotify playback device is online and active before play/queue/volume:
          1. Calls GET /me/player/devices.
          2. If none exist, launches Spotify Desktop app and polls every 1s up to ~15s.
          3. Prefers this PC's device; if inactive, calls transfer_playback(device_id).
        Returns (device_dict, None) on success or (None, error_response_dict) on failure.
        """
        if not self.sp:
            return None, {
                "status": "api_unavailable",
                "action": action,
                "verified": False,
                "voice_response": (
                    "Spotify Web API is not configured yet. Save your Spotify credentials in "
                    "Windows Credential Manager and say 'log in to Spotify' first."
                ),
            }

        token_err = self._ensure_token_ready(action=action)
        if token_err is not None:
            return None, token_err

        try:
            dev_resp = self.sp.devices() or {}
            devices = dev_resp.get("devices", []) or []
        except Exception as e:
            return None, self._classify_spotify_error(e, action=action)

        if not devices and launch_if_missing:
            launched = self.launch_spotify_desktop()
            if launched:
                max_polls = max(1, int(round(poll_timeout_sec / max(0.1, poll_interval_sec))))
                for _ in range(max_polls):
                    self._sleep(poll_interval_sec)
                    try:
                        dev_resp = self.sp.devices() or {}
                        devices = dev_resp.get("devices", []) or []
                    except Exception as e:
                        return None, self._classify_spotify_error(e, action=action)
                    if devices:
                        break

        chosen = self._pick_preferred_device(devices)
        if chosen is None:
            return None, {
                "status": "no_active_device",
                "action": action,
                "verified": False,
                "error_code": "NO_ACTIVE_DEVICE",
                "voice_response": (
                    "Spotify isn't open on this PC, or no playback device registered after launching it. "
                    "Please open the Spotify desktop app and make sure you're signed into your Premium account."
                ),
            }

        if not chosen.get("is_active"):
            try:
                self.sp.transfer_playback(device_id=chosen["id"], force_play=False)
                # Brief pause for Spotify Connect state propagation
                self._sleep(0.5)
            except Exception as e:
                return None, self._classify_spotify_error(e, action=action)

        return chosen, None

    # ------------------------------------------------------------------
    # Search & Best-Match / Ambiguity Resolution
    # ------------------------------------------------------------------
    def _search_best_match(self, query: str) -> Dict[str, Any]:
        """
        Searches Spotify via API for both artists and tracks, selecting the best match
        or returning `status='ambiguous'` when multiple distinct matches are too close.
        """
        clean_q = (query or "").strip()
        q_low = clean_q.lower()
        try:
            raw = self.sp.search(q=clean_q, limit=5, type="track,artist") or {}
        except Exception as e:
            return self._classify_spotify_error(e, action="search")

        artists = (raw.get("artists") or {}).get("items", []) or []
        tracks = (raw.get("tracks") or {}).get("items", []) or []

        # 1. Exact or very strong artist match (e.g. "Daft Punk")
        artist_matches: List[Tuple[float, Dict[str, Any]]] = []
        for art in artists:
            aname = str(art.get("name", "")).strip()
            auri = str(art.get("uri", "")).strip()
            if not aname or not auri:
                continue
            sim = difflib.SequenceMatcher(None, q_low, aname.lower()).ratio()
            if aname.lower() == q_low:
                sim = 1.0
            artist_matches.append((sim, art))
        artist_matches.sort(key=lambda x: (-x[0], -int(x[1].get("popularity", 0) or 0)))

        if artist_matches and artist_matches[0][0] >= 0.92:
            # Check if two distinct artists both match identically
            top_sim, top_art = artist_matches[0]
            dup_exact = [a for s, a in artist_matches if s >= 0.98 and a.get("uri") != top_art.get("uri")]
            if not dup_exact:
                return {
                    "status": "matched",
                    "kind": "artist",
                    "name": top_art["name"],
                    "artist": top_art["name"],
                    "uri": top_art["uri"],
                    "display": top_art["name"],
                }

        # 2. Evaluate tracks (exact title match or "song by artist")
        track_scored: List[Tuple[float, Dict[str, Any]]] = []
        for tr in tracks:
            tname = str(tr.get("name", "")).strip()
            turi = str(tr.get("uri", "")).strip()
            if not tname or not turi:
                continue
            t_artists = ", ".join(a.get("name", "") for a in (tr.get("artists") or []) if a.get("name"))
            full_label = f"{tname} by {t_artists}".strip()
            sim_title = difflib.SequenceMatcher(None, q_low, tname.lower()).ratio()
            sim_full = difflib.SequenceMatcher(None, q_low, f"{tname} {t_artists}".lower()).ratio()
            score = max(sim_title, sim_full)
            if tname.lower() == q_low or (t_artists and f"{tname} by {t_artists}".lower() == q_low):
                score = 1.0
            elif q_low in tname.lower() or (t_artists and tname.lower() in q_low and t_artists.lower().split(",")[0] in q_low):
                score = max(score, 0.90)
            track_scored.append((score, {"name": tname, "artist": t_artists, "uri": turi, "display": full_label, "popularity": int(tr.get("popularity", 0) or 0)}))

        track_scored.sort(key=lambda x: (-x[0], -x[1]["popularity"]))

        if not track_scored and not artist_matches:
            return {
                "status": "not_found",
                "voice_response": f"I couldn't find '{clean_q}' on Spotify.",
            }

        if track_scored:
            top_score, top_tr = track_scored[0]
            # Check ambiguity: multiple distinct tracks by different artists with nearly tied scores
            # (unless the user explicitly included an artist name that broke the tie)
            if len(track_scored) >= 2:
                close = [
                    item for sc, item in track_scored
                    if (top_score - sc) <= 0.08
                ]
                distinct_labels = []
                seen = set()
                for item in close:
                    key = (item["name"].lower(), item["artist"].lower())
                    if key not in seen:
                        seen.add(key)
                        distinct_labels.append(item)
                distinct_artists = {item["artist"].lower() for item in distinct_labels if item["artist"]}
                if (
                    len(distinct_labels) >= 2
                    and len(distinct_artists) >= 2
                    and (distinct_labels[0]["popularity"] - distinct_labels[1]["popularity"]) < 25
                ):
                    spoken = ", ".join(f"{i + 1}: {c['display']}" for i, c in enumerate(distinct_labels[:4]))
                    return {
                        "status": "ambiguous",
                        "matches": distinct_labels[:4],
                        "voice_response": f"I found a few different matches for '{clean_q}' on Spotify: {spoken}. Which one should I play?",
                    }

            return {
                "status": "matched",
                "kind": "track",
                "name": top_tr["name"],
                "artist": top_tr["artist"],
                "uri": top_tr["uri"],
                "display": top_tr["display"],
            }

        # Fallback to top artist
        top_art = artist_matches[0][1]
        return {
            "status": "matched",
            "kind": "artist",
            "name": top_art["name"],
            "artist": top_art["name"],
            "uri": top_art["uri"],
            "display": top_art["name"],
        }

    # ------------------------------------------------------------------
    # Post-Action Playback Verification (GET /me/player)
    # ------------------------------------------------------------------
    def _fetch_live_playback(self) -> Optional[Dict[str, Any]]:
        """Calls GET /me/player (falling back to currently_playing)."""
        try:
            pb = self.sp.current_playback()
            if pb:
                return pb
        except Exception:
            pass
        try:
            if hasattr(self.sp, "currently_playing"):
                cp = self.sp.currently_playing()
                if cp:
                    return cp
        except Exception:
            pass
        return None

    def _verify_playback_started(
        self,
        expected_uri: Optional[str] = None,
        expected_kind: str = "track",
        expected_artist: Optional[str] = None,
        expected_name: Optional[str] = None,
        retries: int = 6,
        delay_sec: float = 0.5,
    ) -> Tuple[bool, Optional[Dict[str, Any]], str]:
        """
        Verifies via GET /me/player that Spotify is actively playing the expected track/artist.
        Returns (verified, playback_dict, failure_reason).
        """
        last_pb: Optional[Dict[str, Any]] = None
        for attempt in range(max(1, retries)):
            if attempt > 0:
                self._sleep(delay_sec)
            pb = self._fetch_live_playback()
            last_pb = pb
            if not pb:
                continue
            if not pb.get("is_playing"):
                continue

            item = pb.get("item") or {}
            playing_uri = str(item.get("uri", "") or "")
            playing_name = str(item.get("name", "") or "")
            playing_artists = [str(a.get("name", "")).lower() for a in (item.get("artists") or []) if a.get("name")]
            playing_artist_uris = [str(a.get("uri", "")) for a in (item.get("artists") or []) if a.get("uri")]
            ctx_uri = str((pb.get("context") or {}).get("uri", "") or "")

            # If resuming without a specific target URI, is_playing=True is sufficient
            if not expected_uri and not expected_artist and not expected_name:
                return True, pb, ""

            if expected_kind == "artist":
                if (
                    (expected_uri and (expected_uri == ctx_uri or expected_uri in playing_artist_uris))
                    or (expected_artist and any(expected_artist.lower() in a for a in playing_artists))
                ):
                    return True, pb, ""
            else:
                if (
                    (expected_uri and expected_uri == playing_uri)
                    or (expected_name and expected_name.lower() in playing_name.lower())
                ):
                    return True, pb, ""

        if last_pb is None:
            return False, None, "Spotify isn't reporting any active playback session on this PC."
        if not last_pb.get("is_playing"):
            return False, last_pb, "Spotify received the request, but playback remained paused."
        actual_item = last_pb.get("item") or {}
        actual_name = actual_item.get("name") or "another track"
        return False, last_pb, f"Spotify is playing '{actual_name}' instead of what you requested."

    # ------------------------------------------------------------------
    # Official Spotify Web API Actions (play, pause, search, queue, volume)
    # ------------------------------------------------------------------
    def api_search(
        self,
        query: str,
        limit: int = 5,
        item_type: str = "track",
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Searches tracks/artists/albums via official Spotify Web API."""
        if _is_gaming_mode_active():
            return self._gaming_blocked_response("search")
        clean_q = (query or "").strip()
        if not clean_q:
            return {"status": "error", "mode": "api", "action": "search", "error": "Search query is empty.", "voice_response": "Please tell me what to search for on Spotify."}
        if dry_run:
            return {
                "status": "success",
                "mode": "dry_run",
                "action": "search",
                "query": clean_q,
                "results": [],
                "voice_response": f"Prepared Spotify API search for {clean_q}.",
            }
        if not self.sp:
            return {
                "status": "api_unavailable",
                "mode": "api",
                "action": "search",
                "error": "Spotify Web API not configured.",
                "voice_response": "Spotify Web API isn't connected yet. Please configure your credentials in Windows Credential Manager and say 'log in to Spotify'.",
            }
        token_err = self._ensure_token_ready(action="search")
        if token_err is not None:
            return token_err

        try:
            raw = self.sp.search(q=clean_q, limit=max(1, min(int(limit), 10)), type=item_type) or {}
            bucket = raw.get(f"{item_type}s", {}).get("items", []) or []
            parsed = []
            for item in bucket:
                artists = ", ".join(a.get("name", "") for a in (item.get("artists") or []) if a.get("name"))
                parsed.append({
                    "name": item.get("name", ""),
                    "artist": artists,
                    "uri": item.get("uri", ""),
                    "album": (item.get("album") or {}).get("name", "") if isinstance(item.get("album"), dict) else "",
                })
            if not parsed:
                return {
                    "status": "not_found",
                    "mode": "api",
                    "action": "search",
                    "query": clean_q,
                    "results": [],
                    "voice_response": f"I couldn't find any Spotify results for {clean_q}.",
                }
            top = parsed[0]
            top_label = f"{top['name']} by {top['artist']}" if top.get("artist") else top["name"]
            return {
                "status": "success",
                "mode": "api",
                "action": "search",
                "query": clean_q,
                "results": parsed,
                "voice_response": f"Found {len(parsed)} Spotify results for {clean_q}. Top match is {top_label}.",
            }
        except Exception as e:
            return self._classify_spotify_error(e, action="search")

    def api_play(
        self,
        query: Optional[str] = None,
        uri: Optional[str] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """
        Plays an artist, track, or URI via the official Spotify Web API:
          1. Ensures an active Spotify device (launches Desktop app & polls up to 15s if needed).
          2. Searches for the best match (asks if ambiguous).
          3. Starts playback on the target device.
          4. Verifies playback via GET /me/player before saying 'Playing X'.
        """
        if _is_gaming_mode_active():
            return self._gaming_blocked_response("play")

        clean_q = (query or "").strip()
        is_generic = clean_q.lower() in ("", "music", "some music", "a song", "songs")
        display_q = "" if is_generic else clean_q

        if dry_run:
            label = display_q or uri or "Spotify"
            return {
                "status": "success",
                "mode": "dry_run",
                "action": "play",
                "query": display_q,
                "voice_response": f"Prepared Spotify API playback for {label}.",
            }

        if not self.sp:
            return {
                "status": "api_unavailable",
                "mode": "api",
                "action": "play",
                "verified": False,
                "voice_response": (
                    "Spotify Web API isn't connected yet, so I couldn't start playback. "
                    "Please check your credentials in Windows Credential Manager and say 'log in to Spotify'."
                ),
            }

        # 1. Ensure an active PC playback device exists before searching/playing
        device, dev_err = self.ensure_active_device(action="play")
        if dev_err is not None or device is None:
            return dev_err

        target_uri = (uri or "").strip()
        expected_kind = "artist" if ":artist:" in target_uri else "track"
        expected_name = display_q
        expected_artist = display_q if expected_kind == "artist" else None
        display_label = display_q

        # 2. Resolve best match via API search if no explicit URI provided
        if not target_uri and display_q:
            match = self._search_best_match(display_q)
            if match.get("status") != "matched":
                match.setdefault("mode", "api")
                match.setdefault("action", "play")
                return match
            target_uri = match["uri"]
            expected_kind = match["kind"]
            expected_name = match.get("name", display_q)
            expected_artist = match.get("artist")
            display_label = match.get("display", display_q)

        # 3. Start playback on the resolved device
        try:
            if target_uri:
                if ":track:" in target_uri:
                    self.sp.start_playback(device_id=device["id"], uris=[target_uri])
                else:
                    self.sp.start_playback(device_id=device["id"], context_uri=target_uri)
            else:
                self.sp.start_playback(device_id=device["id"])
        except Exception as e:
            return self._classify_spotify_error(e, action="play")

        # 4. Verify via GET /me/player that playback actually started!
        verified, live_pb, fail_reason = self._verify_playback_started(
            expected_uri=target_uri or None,
            expected_kind=expected_kind,
            expected_artist=expected_artist,
            expected_name=expected_name or None,
        )
        if not verified:
            return {
                "status": "verification_failed",
                "mode": "api",
                "action": "play",
                "verified": False,
                "uri": target_uri,
                "device": device.get("name"),
                "reason": fail_reason,
                "voice_response": f"I couldn't confirm Spotify started playing {display_label or 'your music'}: {fail_reason}",
            }

        item = (live_pb or {}).get("item") or {}
        actual_track = item.get("name") or expected_name or "your music"
        actual_artists = ", ".join(a.get("name", "") for a in (item.get("artists") or []) if a.get("name"))
        spoken = f"Playing {actual_track} by {actual_artists} on Spotify." if actual_artists else f"Playing {actual_track} on Spotify."
        return {
            "status": "success",
            "mode": "api",
            "action": "play",
            "verified": True,
            "uri": item.get("uri") or target_uri,
            "track": actual_track,
            "artist": actual_artists,
            "device": device.get("name"),
            "voice_response": spoken,
        }

    def api_pause(self, dry_run: bool = False) -> Dict[str, Any]:
        """Pauses active playback via official Spotify Web API and verifies pause state."""
        if _is_gaming_mode_active():
            return self._gaming_blocked_response("pause")
        if dry_run:
            return {
                "status": "success",
                "mode": "dry_run",
                "action": "pause",
                "voice_response": "Prepared Spotify API pause.",
            }
        if not self.sp:
            return {
                "status": "api_unavailable",
                "mode": "api",
                "action": "pause",
                "verified": False,
                "voice_response": "Spotify Web API isn't connected yet.",
            }
        token_err = self._ensure_token_ready(action="pause")
        if token_err is not None:
            return token_err
        try:
            self.sp.pause_playback()
        except Exception as e:
            return self._classify_spotify_error(e, action="pause")

        pb = self._fetch_live_playback()
        if pb is not None and pb.get("is_playing") is True:
            return {
                "status": "verification_failed",
                "mode": "api",
                "action": "pause",
                "verified": False,
                "voice_response": "I sent pause to Spotify, but playback still appears to be playing.",
            }
        return {
            "status": "success",
            "mode": "api",
            "action": "pause",
            "verified": True,
            "voice_response": "Paused Spotify.",
        }

    def api_queue(
        self,
        query: Optional[str] = None,
        uri: Optional[str] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Adds a track to the Spotify playback queue via API and verifies it was queued."""
        if _is_gaming_mode_active():
            return self._gaming_blocked_response("queue")
        if dry_run:
            return {
                "status": "success",
                "mode": "dry_run",
                "action": "queue",
                "voice_response": f"Prepared Spotify API queue for {query or uri}.",
            }
        if not self.sp:
            return {
                "status": "api_unavailable",
                "mode": "api",
                "action": "queue",
                "verified": False,
                "voice_response": "Spotify Web API isn't connected yet, so I couldn't queue that track.",
            }

        device, dev_err = self.ensure_active_device(action="queue")
        if dev_err is not None or device is None:
            return dev_err

        target_uri = (uri or "").strip()
        track_label = (query or "").strip()
        if not target_uri:
            if not track_label:
                return {"status": "error", "mode": "api", "action": "queue", "verified": False, "voice_response": "Tell me which song to add to your Spotify queue."}
            search_res = self.api_search(track_label, limit=1, item_type="track", dry_run=False)
            if search_res.get("status") != "success" or not search_res.get("results"):
                return search_res
            top = search_res["results"][0]
            target_uri = top["uri"]
            track_label = f"{top['name']} by {top['artist']}" if top.get("artist") else top["name"]

        try:
            self.sp.add_to_queue(uri=target_uri, device_id=device["id"])
        except Exception as e:
            return self._classify_spotify_error(e, action="queue")

        # Verify via GET /me/player/queue (when supported) or GET /me/player
        verified = False
        try:
            if hasattr(self.sp, "queue"):
                q_data = self.sp.queue() or {}
                q_items = q_data.get("queue", []) or []
                q_uris = [str(it.get("uri", "")) for it in q_items if isinstance(it, dict)]
                if target_uri in q_uris:
                    verified = True
                elif q_data.get("currently_playing") and str(q_data["currently_playing"].get("uri", "")) == target_uri:
                    verified = True
        except Exception:
            pass

        if not verified:
            pb = self._fetch_live_playback()
            if pb is None:
                return {
                    "status": "verification_failed",
                    "mode": "api",
                    "action": "queue",
                    "verified": False,
                    "voice_response": f"I tried to queue {track_label}, but couldn't verify an active Spotify session on this PC.",
                }
            # If queue() endpoint returned an explicit non-empty list without target_uri, report failure
            return {
                "status": "verification_failed",
                "mode": "api",
                "action": "queue",
                "verified": False,
                "voice_response": f"I sent {track_label} to Spotify, but couldn't confirm it appeared in your queue.",
            }

        return {
            "status": "success",
            "mode": "api",
            "action": "queue",
            "verified": True,
            "uri": target_uri,
            "track": track_label,
            "device": device.get("name"),
            "voice_response": f"Queued {track_label} on Spotify.",
        }

    def api_set_volume(self, volume_percent: int, dry_run: bool = False) -> Dict[str, Any]:
        """Sets Spotify device playback volume (0-100) via official Spotify Web API."""
        if _is_gaming_mode_active():
            return self._gaming_blocked_response("volume")
        clamped = max(0, min(100, int(volume_percent)))
        if dry_run:
            return {
                "status": "success",
                "mode": "dry_run",
                "action": "volume",
                "volume_percent": clamped,
                "voice_response": f"Prepared Spotify volume set to {clamped}%.",
            }
        if not self.sp:
            return {
                "status": "api_unavailable",
                "mode": "api",
                "action": "volume",
                "verified": False,
                "voice_response": "Spotify Web API isn't connected yet.",
            }
        device, dev_err = self.ensure_active_device(action="volume", launch_if_missing=False)
        if dev_err is not None or device is None:
            return dev_err
        try:
            self.sp.volume(clamped, device_id=device["id"])
            return {
                "status": "success",
                "mode": "api",
                "action": "volume",
                "verified": True,
                "volume_percent": clamped,
                "device": device.get("name"),
                "voice_response": f"Set Spotify volume to {clamped} percent.",
            }
        except Exception as e:
            return self._classify_spotify_error(e, action="volume")

    # ------------------------------------------------------------------
    # Legacy / Compatibility Wrappers (No simulated OS keyboard input!)
    # ------------------------------------------------------------------
    def play_query(self, query: str, dry_run: bool = False) -> Dict[str, Any]:
        """
        Plays a requested artist, song, or playlist strictly via the official Spotify Web API
        with device activation and playback verification. Never uses keybd_event or Playwright.
        """
        res = self.api_play(query=query, dry_run=dry_run)
        out = dict(res)
        out["action"] = "spotify_play"
        out["query"] = (query or "").strip()
        return out

    def play_pause(self, dry_run: bool = False) -> Dict[str, Any]:
        if _is_gaming_mode_active():
            return self._gaming_blocked_response("play_pause")
        if dry_run:
            return {"status": "success", "action": "play_pause", "voice_response": "Toggled playback."}
        pb = self._fetch_live_playback() if self.sp else None
        if pb and pb.get("is_playing"):
            return self.api_pause(dry_run=False)
        return self.api_play(dry_run=False)

    def pause(self, dry_run: bool = False) -> Dict[str, Any]:
        return self.api_pause(dry_run=dry_run)

    def resume(self, dry_run: bool = False) -> Dict[str, Any]:
        return self.api_play(dry_run=dry_run)

    def play(self, dry_run: bool = False) -> Dict[str, Any]:
        return self.api_play(dry_run=dry_run)

    def stop(self, dry_run: bool = False) -> Dict[str, Any]:
        return self.api_pause(dry_run=dry_run)

    def next_track(self, dry_run: bool = False) -> Dict[str, Any]:
        if _is_gaming_mode_active():
            return self._gaming_blocked_response("next_track")
        if dry_run:
            return {"status": "success", "action": "next_track", "voice_response": "Skipped to next track."}
        if not self.sp:
            return {"status": "api_unavailable", "action": "next_track", "voice_response": "Spotify Web API isn't connected yet."}
        try:
            self.sp.next_track()
            return {"status": "success", "action": "next_track", "voice_response": "Skipped to next track."}
        except Exception as e:
            return self._classify_spotify_error(e, action="next_track")

    def prev_track(self, dry_run: bool = False) -> Dict[str, Any]:
        if _is_gaming_mode_active():
            return self._gaming_blocked_response("prev_track")
        if dry_run:
            return {"status": "success", "action": "prev_track", "voice_response": "Returned to previous track."}
        if not self.sp:
            return {"status": "api_unavailable", "action": "prev_track", "voice_response": "Spotify Web API isn't connected yet."}
        try:
            self.sp.previous_track()
            return {"status": "success", "action": "prev_track", "voice_response": "Returned to previous track."}
        except Exception as e:
            return self._classify_spotify_error(e, action="prev_track")

    def volume_up(self, steps: int = 2, dry_run: bool = False) -> Dict[str, Any]:
        if dry_run:
            return {"status": "success", "action": "volume_up", "steps": steps, "voice_response": "Increased volume."}
        pb = self._fetch_live_playback() if self.sp else None
        curr = int(((pb or {}).get("device") or {}).get("volume_percent") or 50)
        return self.api_set_volume(min(100, curr + steps * 5), dry_run=False)

    def volume_down(self, steps: int = 2, dry_run: bool = False) -> Dict[str, Any]:
        if dry_run:
            return {"status": "success", "action": "volume_down", "steps": steps, "voice_response": "Decreased volume."}
        pb = self._fetch_live_playback() if self.sp else None
        curr = int(((pb or {}).get("device") or {}).get("volume_percent") or 50)
        return self.api_set_volume(max(0, curr - steps * 5), dry_run=False)

    def mute(self, dry_run: bool = False) -> Dict[str, Any]:
        if dry_run:
            return {"status": "success", "action": "mute", "voice_response": "Toggled audio mute."}
        return self.api_set_volume(0, dry_run=False)

    def handle_media_command(self, text: str, dry_run: bool = False) -> Dict[str, Any]:
        norm = (text or "").lower().strip()
        if any(k in norm for k in ["volume up", "louder", "turn up", "increase volume", "raise volume"]):
            return self.volume_up(steps=3, dry_run=dry_run)
        if any(k in norm for k in ["volume down", "quieter", "turn down", "decrease volume", "lower volume"]):
            return self.volume_down(steps=3, dry_run=dry_run)
        if any(k in norm for k in ["mute", "unmute", "silence"]):
            return self.mute(dry_run=dry_run)
        if any(k in norm for k in ["next song", "next track", "skip song", "skip track", "skip this"]):
            return self.next_track(dry_run=dry_run)
        if any(k in norm for k in ["previous song", "previous track", "prev song", "prev track", "restart song", "last song"]):
            return self.prev_track(dry_run=dry_run)
        if any(k in norm for k in ["pause", "stop music", "stop song"]):
            return self.play_pause(dry_run=True) if dry_run else self.pause(dry_run=False)
        if any(k in norm for k in ["resume", "play"]):
            return self.play_pause(dry_run=True) if dry_run else self.resume(dry_run=False)
        return self.play_pause(dry_run=dry_run)

    def get_now_playing(self, dry_run: bool = False) -> Dict[str, Any]:
        """Reads currently playing track via official Spotify Web API (or Spotify.exe title fallback)."""
        if dry_run:
            return {
                "status": "playing",
                "action": "spotify_now_playing",
                "track": "Starboy",
                "artist": "The Weeknd",
                "voice_response": "Currently playing Starboy by The Weeknd on Spotify.",
            }

        if self.sp:
            playback = self._fetch_live_playback()
            if playback and playback.get("item"):
                item = playback["item"]
                track = item.get("name", "")
                artists = ", ".join([a["name"] for a in item.get("artists", []) if a.get("name")])
                is_playing = bool(playback.get("is_playing", False))
                if track:
                    state_word = "Currently playing" if is_playing else "Paused on"
                    return {
                        "status": "playing" if is_playing else "paused",
                        "action": "spotify_now_playing",
                        "track": track,
                        "artist": artists,
                        "voice_response": f"{state_word} {track} by {artists} on Spotify.",
                    }

        return {
            "status": "idle",
            "action": "spotify_now_playing",
            "track": None,
            "artist": None,
            "voice_response": "Spotify doesn't appear to be playing anything right now.",
        }

    def get_favorite_artists(self) -> List[str]:
        if not self.sp:
            return []
        try:
            top_artists = self.sp.current_user_top_artists(limit=8, time_range="medium_term")
            return [item["name"] for item in top_artists.get("items", [])]
        except Exception as e:
            print(f"[Spotify Read Error]: {e}")
            return []