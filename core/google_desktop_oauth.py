"""
Google Desktop App OAuth 2.0 Client (Loopback Redirect + PKCE).

Designed exclusively for personal, local-only access (e.g., reading the user's
own Gmail and managing their own Google Calendar) without requiring a public
domain, web hosting, or reverse tunnel.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import secrets
import threading
import time
import urllib.parse
import webbrowser
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence

import requests

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
DEFAULT_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/calendar",
)


def _project_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def default_client_secret_path() -> str:
    return os.path.join(_project_root(), "assets", "google_desktop_client_secret.json")


def default_token_path() -> str:
    return os.path.join(_project_root(), "assets", "google_desktop_token.json")


@dataclass(frozen=True)
class DesktopOAuthConfig:
    client_id: str
    client_secret: str
    auth_uri: str = GOOGLE_AUTH_URL
    token_uri: str = GOOGLE_TOKEN_URL


def load_desktop_oauth_config(
    client_secret_path: Optional[str] = None,
    config_local_path: Optional[str] = None,
) -> DesktopOAuthConfig:
    """Loads Desktop App OAuth credentials from Google's downloaded JSON or config.local.json."""
    root = _project_root()
    candidates = [
        client_secret_path,
        os.environ.get("GOOGLE_DESKTOP_CLIENT_SECRET_PATH"),
        default_client_secret_path(),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            section = data.get("installed") or data.get("web") or data
            cid = str(section.get("client_id", "")).strip()
            csec = str(section.get("client_secret", "")).strip()
            if cid:
                return DesktopOAuthConfig(
                    client_id=cid,
                    client_secret=csec,
                    auth_uri=section.get("auth_uri", GOOGLE_AUTH_URL),
                    token_uri=section.get("token_uri", GOOGLE_TOKEN_URL),
                )

    local_cfg = config_local_path or os.path.join(root, "config.local.json")
    if os.path.isfile(local_cfg):
        with open(local_cfg, "r", encoding="utf-8") as f:
            cdata = json.load(f)
        gd = cdata.get("google_desktop_oauth", {})
        cid = str(gd.get("client_id", "")).strip()
        csec = str(gd.get("client_secret", "")).strip()
        if cid:
            return DesktopOAuthConfig(client_id=cid, client_secret=csec)

    env_cid = os.environ.get("GOOGLE_DESKTOP_CLIENT_ID", "").strip()
    env_csec = os.environ.get("GOOGLE_DESKTOP_CLIENT_SECRET", "").strip()
    if env_cid:
        return DesktopOAuthConfig(client_id=env_cid, client_secret=env_csec)

    raise FileNotFoundError(
        "Google Desktop OAuth client credentials not found. Place your downloaded "
        f"Desktop client JSON at '{default_client_secret_path()}' or configure "
        "'google_desktop_oauth' in config.local.json."
    )


def _generate_pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


class _LoopbackCallbackServer(http.server.HTTPServer):
    allow_reuse_address = True

    def __init__(self, expected_state: str):
        self.expected_state = expected_state
        self.auth_code: Optional[str] = None
        self.auth_error: Optional[str] = None
        self.done_event = threading.Event()
        super().__init__(("127.0.0.1", 0), _LoopbackHandler)


class _LoopbackHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)
        srv: _LoopbackCallbackServer = self.server  # type: ignore[assignment]

        state = (params.get("state") or [""])[0]
        error = (params.get("error") or [""])[0]
        code = (params.get("code") or [""])[0]

        if state != srv.expected_state:
            srv.auth_error = "OAuth state mismatch."
            body = b"<h1>Authorization failed</h1><p>Invalid state parameter.</p>"
            status = 400
        elif error:
            srv.auth_error = error
            body = f"<h1>Authorization denied</h1><p>{error}</p>".encode("utf-8")
            status = 400
        elif not code:
            srv.auth_error = "Missing authorization code."
            body = b"<h1>Authorization failed</h1><p>No code returned.</p>"
            status = 400
        else:
            srv.auth_code = code
            body = (
                b"<html><body style='font-family:sans-serif;padding:40px;background:#131314;color:#e3e3e3;'>"
                b"<h1>Project Libra Connected</h1>"
                b"<p>Google authorization succeeded. You may close this tab and return to Libra.</p>"
                b"</body></html>"
            )
            status = 200

        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        srv.done_event.set()

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


class GoogleDesktopOAuthClient:
    """Manages Desktop App OAuth tokens for Gmail + Calendar personal access."""

    def __init__(
        self,
        config: Optional[DesktopOAuthConfig] = None,
        token_path: Optional[str] = None,
        scopes: Sequence[str] = DEFAULT_SCOPES,
        http_post: Callable[..., requests.Response] = requests.post,
    ):
        self._config = config
        self.token_path = token_path or default_token_path()
        self.scopes = list(scopes)
        self._http_post = http_post

    @property
    def config(self) -> DesktopOAuthConfig:
        if self._config is None:
            self._config = load_desktop_oauth_config()
        return self._config

    def load_token(self) -> Optional[Dict[str, Any]]:
        if not os.path.isfile(self.token_path):
            return None
        try:
            with open(self.token_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return None

    def save_token(self, token_data: Dict[str, Any]) -> None:
        os.makedirs(os.path.dirname(self.token_path), exist_ok=True)
        with open(self.token_path, "w", encoding="utf-8") as f:
            json.dump(token_data, f, indent=2)

    def authorize_interactive(
        self,
        timeout_seconds: int = 180,
        open_browser: bool = True,
    ) -> Dict[str, Any]:
        """Runs the localhost loopback OAuth 2.0 flow with PKCE and persists the token."""
        verifier, challenge = _generate_pkce_pair()
        state = secrets.token_urlsafe(24)
        server = _LoopbackCallbackServer(expected_state=state)
        port = server.server_address[1]
        redirect_uri = f"http://127.0.0.1:{port}/callback"

        query = urllib.parse.urlencode(
            {
                "client_id": self.config.client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": " ".join(self.scopes),
                "access_type": "offline",
                "prompt": "consent",
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        auth_url = f"{self.config.auth_uri}?{query}"

        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            if open_browser:
                webbrowser.open(auth_url)
            if not server.done_event.wait(timeout=timeout_seconds):
                raise TimeoutError("Timed out waiting for Google OAuth loopback callback.")
            if server.auth_error or not server.auth_code:
                raise RuntimeError(f"Google OAuth failed: {server.auth_error or 'unknown error'}")
            code = server.auth_code
        finally:
            server.shutdown()
            server.server_close()

        return self._exchange_code(code=code, redirect_uri=redirect_uri, code_verifier=verifier)

    def _exchange_code(
        self,
        code: str,
        redirect_uri: str,
        code_verifier: str,
    ) -> Dict[str, Any]:
        payload = {
            "client_id": self.config.client_id,
            "client_secret": self.config.client_secret,
            "code": code,
            "code_verifier": code_verifier,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        }
        resp = self._http_post(self.config.token_uri, data=payload, timeout=20)
        resp.raise_for_status()
        data = resp.json()
        token_data = {
            "access_token": data["access_token"],
            "refresh_token": data.get("refresh_token", ""),
            "token_type": data.get("token_type", "Bearer"),
            "scope": data.get("scope", " ".join(self.scopes)),
            "expires_at": time.time() + int(data.get("expires_in", 3600)),
        }
        self.save_token(token_data)
        return token_data

    def refresh_access_token(self, token_data: Dict[str, Any]) -> Dict[str, Any]:
        refresh_token = token_data.get("refresh_token")
        if not refresh_token:
            raise RuntimeError("No refresh_token available; interactive re-authorization required.")
        payload = {
            "client_id": self.config.client_id,
            "client_secret": self.config.client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }
        resp = self._http_post(self.config.token_uri, data=payload, timeout=20)
        resp.raise_for_status()
        data = resp.json()
        updated = {
            **token_data,
            "access_token": data["access_token"],
            "expires_at": time.time() + int(data.get("expires_in", 3600)),
        }
        if data.get("refresh_token"):
            updated["refresh_token"] = data["refresh_token"]
        self.save_token(updated)
        return updated

    def get_valid_access_token(self, allow_interactive: bool = False) -> str:
        """Returns a non-expired access token, refreshing automatically if needed."""
        token_data = self.load_token()
        if not token_data:
            if not allow_interactive:
                raise RuntimeError(
                    "Google Desktop OAuth is not authorized yet. Run authorize_interactive() first."
                )
            token_data = self.authorize_interactive()

        expires_at = float(token_data.get("expires_at", 0))
        if time.time() >= (expires_at - 60):
            token_data = self.refresh_access_token(token_data)
        return str(token_data["access_token"])
