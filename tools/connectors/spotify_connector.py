from typing import Any, Dict, List, Optional

from tools.connectors.base import (
    BaseWebAppConnector,
    ConnectorRiskTier,
    SelectorSpec,
    is_gaming_mode_active,
    wrap_untrusted_content,
)
from tools.spotify_agent import SPOTIFY_REQUIRED_SCOPES, SpotifyAgent


class SpotifyConnector(BaseWebAppConnector):
    """
    Official Spotify Web API connector (Premium playback + Windows Credential Manager via keyring).

    Design guarantees:
      - Strictly uses the official Spotify Web API via SpotifyAgent (play, pause, search,
        queue, volume) with scopes:
          user-read-playback-state, user-modify-playback-state, user-read-currently-playing.
      - NEVER launches Playwright's bundled Chromium for Spotify playback (lacks Widevine
        EME/DRM so Spotify Web Player cannot play audio).
      - Before playing/queueing, checks GET /me/player/devices, launches the installed
        Spotify desktop app if no device is online (polling every 1s up to ~15s), and
        transfers playback to this PC if inactive.
      - Verifies playback/queue/pause via GET /me/player before claiming success.
      - Never simulates OS mouse/keyboard input and is automatically disabled in Gaming Mode.
      - Wraps all external Spotify metadata (search results / ambiguous choices) as
        untrusted external data.
    """

    CONNECTOR_NAME = "spotify"
    DISPLAY_NAME = "Spotify"
    LOGIN_URL = "https://accounts.spotify.com/authorize"
    APP_URL = "https://open.spotify.com"

    # Official API-only connector: Playwright Chromium is intentionally NEVER used for Spotify.
    SELECTORS: Dict[str, SelectorSpec] = {}

    # ------------------------------------------------------------------
    # Tool JSON Schemas (registered directly in ConnectorRegistry)
    # ------------------------------------------------------------------
    TOOL_SCHEMAS: Dict[str, Dict[str, Any]] = {
        "spotify_control": {
            "description": (
                "Control Spotify (play, pause, search, queue, volume) strictly via the official "
                "Spotify Web API (OAuth tokens in keyring) with device activation and post-action "
                "playback verification. Green tier."
            ),
            "risk_tier": ConnectorRiskTier.GREEN.value,
            "parameters": {
                "type": "object",
                "required": ["action"],
                "additionalProperties": False,
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["play", "pause", "search", "queue", "volume"],
                        "description": "Spotify operation to execute.",
                    },
                    "query": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 200,
                        "description": "Song, artist, or playlist query (for play, search, or queue).",
                    },
                    "uri": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 200,
                        "description": "Optional Spotify URI (spotify:track:... or spotify:artist:...).",
                    },
                    "volume_percent": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 100,
                        "description": "Target playback volume percentage (0-100) for action='volume'.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 10,
                        "description": "Max search results to return (default 5).",
                    },
                },
            },
        },
        "spotify_health_check": {
            "description": (
                "Verify Spotify Web API credentials, redirect URI (127.0.0.1), OAuth scopes, "
                "and active Spotify Connect devices."
            ),
            "risk_tier": ConnectorRiskTier.GREEN.value,
            "parameters": {
                "type": "object",
                "required": [],
                "additionalProperties": False,
                "properties": {},
            },
        },
        "spotify_login": {
            "description": (
                "Run official Spotify OAuth authorization in your default browser using "
                "http://127.0.0.1:8888/callback and store the token in Windows Credential Manager."
            ),
            "risk_tier": ConnectorRiskTier.GREEN.value,
            "parameters": {
                "type": "object",
                "required": [],
                "additionalProperties": False,
                "properties": {},
            },
        },
    }

    def __init__(self, spotify_agent: Optional[SpotifyAgent] = None, **kwargs):
        super().__init__(**kwargs)
        self.agent = spotify_agent if spotify_agent is not None else SpotifyAgent()

    def first_run_login(self, dry_run: bool = False) -> Dict[str, Any]:
        """
        Runs official Spotify Web API OAuth flow (storing tokens in keyring).
        Never opens Playwright's bundled Chromium.
        """
        if is_gaming_mode_active():
            return self._gaming_blocked_response("spotify_login")

        if dry_run:
            return {
                "status": "dry_run",
                "connector": self.CONNECTOR_NAME,
                "action": "spotify_login",
                "mode": "api",
                "voice_response": "Prepared official Spotify Web API OAuth authorization.",
            }

        res = self.agent.authenticate_interactive()
        res["connector"] = self.CONNECTOR_NAME
        res["action"] = "spotify_login"
        res["mode"] = "api"
        res["risk_tier"] = ConnectorRiskTier.GREEN.value
        self.audit_logger.log_action(
            connector=self.CONNECTOR_NAME,
            action="spotify_login",
            target="spotify_oauth",
            risk_tier=ConnectorRiskTier.GREEN.value,
            status=res.get("status", "error"),
            extra={"mode": "api"},
        )
        return res

    def spotify_control(
        self,
        action: str,
        args: Dict[str, Any],
        page: Optional[Any] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """
        Executes Spotify control strictly via the official Spotify Web API.
        Never falls back to Playwright's bundled Chromium; reports real failures honestly.
        """
        del page  # Intentionally unused: Playwright Chromium is never used for Spotify playback.

        if is_gaming_mode_active():
            return self._gaming_blocked_response(f"spotify_{action}")

        target_label = str(args.get("query") or args.get("uri") or args.get("volume_percent") or action)

        if action == "play":
            api_res = self.agent.api_play(query=args.get("query"), uri=args.get("uri"), dry_run=dry_run)
        elif action == "pause":
            api_res = self.agent.api_pause(dry_run=dry_run)
        elif action == "search":
            api_res = self.agent.api_search(
                query=args.get("query", ""),
                limit=int(args.get("limit", 5)),
                dry_run=dry_run,
            )
        elif action == "queue":
            api_res = self.agent.api_queue(query=args.get("query"), uri=args.get("uri"), dry_run=dry_run)
        elif action == "volume":
            if "volume_percent" not in args or args["volume_percent"] is None:
                return {
                    "status": "validation_error",
                    "connector": self.CONNECTOR_NAME,
                    "action": "volume",
                    "voice_response": "Please specify a volume percentage between 0 and 100.",
                }
            api_res = self.agent.api_set_volume(int(args["volume_percent"]), dry_run=dry_run)
        else:
            api_res = {
                "status": "error",
                "mode": "api",
                "action": action,
                "verified": False,
                "voice_response": f"Unsupported Spotify action: {action}.",
            }

        api_res = dict(api_res)
        api_res["connector"] = self.CONNECTOR_NAME
        api_res["risk_tier"] = ConnectorRiskTier.GREEN.value
        api_res.setdefault("mode", "dry_run" if dry_run else "api")

        # Wrap all external Spotify text as untrusted data before returning to LLM
        if action == "search" and api_res.get("results"):
            summary_lines = [
                f"{r.get('name', '')} — {r.get('artist', '')}" for r in api_res["results"]
            ]
            api_res["untrusted_content"] = wrap_untrusted_content(
                "\n".join(summary_lines), source="spotify_api_search"
            )
        elif api_res.get("status") == "ambiguous" and api_res.get("matches"):
            summary_lines = [
                f"{i + 1}. {m.get('display', m.get('name', ''))}"
                for i, m in enumerate(api_res["matches"])
            ]
            api_res["untrusted_content"] = wrap_untrusted_content(
                "\n".join(summary_lines), source="spotify_api_disambiguation"
            )

        self.audit_logger.log_action(
            connector=self.CONNECTOR_NAME,
            action=f"spotify_{action}",
            target=target_label,
            risk_tier=ConnectorRiskTier.GREEN.value,
            status=api_res.get("status", "error"),
            extra={
                "mode": api_res.get("mode", "api"),
                "verified": bool(api_res.get("verified", False)),
            },
        )
        return api_res

    def health_check(self, page: Optional[Any] = None) -> Dict[str, Any]:
        """
        Verifies Spotify Web API credentials, redirect URI (127.0.0.1), OAuth token/scopes,
        and live Spotify Connect device availability via GET /me/player/devices.
        """
        del page  # API-only connector; Playwright Chromium is never used.

        if is_gaming_mode_active():
            return self._gaming_blocked_response("spotify_health_check")

        health = self.agent.get_token_health()
        injected = bool(getattr(self.agent, "_client_injected", False))
        broken: List[Dict[str, str]] = []
        healthy_checks: List[str] = []

        if not injected:
            if health["redirect_uri_valid"]:
                healthy_checks.append("redirect_uri")
            else:
                broken.append({
                    "selector": "redirect_uri",
                    "description": health["redirect_uri_warning"],
                })

            if health["has_credentials"]:
                healthy_checks.append("keyring_credentials")
            else:
                broken.append({
                    "selector": "keyring_credentials",
                    "description": "Spotify Client ID/Secret not configured in Windows Credential Manager.",
                })

            if health["has_cached_token"]:
                healthy_checks.append("oauth_token")
            else:
                broken.append({
                    "selector": "oauth_token",
                    "description": "No cached Spotify OAuth token in keyring. Say 'log in to Spotify' to authorize.",
                })

            if health["has_cached_token"] and not health["missing_scopes"]:
                healthy_checks.append("oauth_scopes")
            elif health["has_cached_token"] and health["missing_scopes"]:
                broken.append({
                    "selector": "oauth_scopes",
                    "description": f"Missing required scopes: {', '.join(health['missing_scopes'])}.",
                })

        devices: List[Dict[str, Any]] = []
        api_available = self.agent.has_api_access()
        probe_error: Optional[Dict[str, Any]] = None

        if api_available and (injected or not broken):
            try:
                dev_resp = self.agent.sp.devices() or {}
                raw_devs = dev_resp.get("devices", []) or []
                devices = [
                    {
                        "id": d.get("id"),
                        "name": d.get("name"),
                        "type": d.get("type"),
                        "is_active": bool(d.get("is_active", False)),
                    }
                    for d in raw_devs
                    if isinstance(d, dict)
                ]
                healthy_checks.append("spotify_web_api")
            except Exception as e:
                probe_error = self.agent._classify_spotify_error(e, action="health_check")
                broken.append({
                    "selector": "spotify_web_api",
                    "description": probe_error.get("voice_response", "Spotify API probe failed."),
                })
        elif not api_available:
            broken.append({
                "selector": "spotify_web_api",
                "description": "Spotify Web API client is unavailable.",
            })

        status = "healthy" if (api_available and not broken) else "degraded"
        if probe_error:
            voice = probe_error["voice_response"]
        elif status == "healthy":
            if devices:
                dev_names = ", ".join(d["name"] for d in devices if d.get("name"))
                voice = f"Spotify connector is healthy using the official Web API. Devices found: {dev_names}."
            else:
                voice = (
                    "Spotify Web API credentials and token are healthy, "
                    "though no Spotify app is currently open (Libra will launch Spotify desktop when you play music)."
                )
        else:
            voice = broken[0]["description"] if broken else "Spotify connector is degraded."

        self.audit_logger.log_action(
            connector=self.CONNECTOR_NAME,
            action="health_check",
            target="spotify_api",
            risk_tier=ConnectorRiskTier.GREEN.value,
            status=status,
            extra={"api_available": api_available, "device_count": len(devices)},
        )
        return {
            "status": status,
            "connector": self.CONNECTOR_NAME,
            "api_available": api_available,
            "credential_source": health.get("credential_source", "none"),
            "redirect_uri": health["redirect_uri"],
            "redirect_uri_valid": health["redirect_uri_valid"],
            "required_scopes": list(SPOTIFY_REQUIRED_SCOPES),
            "missing_scopes": [] if injected else health["missing_scopes"],
            "devices": devices,
            "healthy_selectors": healthy_checks,
            "broken_selectors": broken,
            "voice_response": voice,
        }

    def execute_tool(
        self,
        tool_name: str,
        args: Dict[str, Any],
        confirmed: bool = False,
        confirmation_id: Optional[str] = None,
        page: Optional[Any] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        del confirmed, confirmation_id  # All Spotify controls are Green tier.
        if tool_name == "spotify_control":
            return self.spotify_control(
                action=args["action"],
                args=args,
                page=page,
                dry_run=dry_run,
            )
        if tool_name == "spotify_health_check":
            return self.health_check(page=page)
        if tool_name == "spotify_login":
            return self.first_run_login(dry_run=dry_run)
        return {
            "status": "error",
            "connector": self.CONNECTOR_NAME,
            "error": f"Unknown tool: {tool_name}",
            "voice_response": f"Unknown Spotify action: {tool_name}.",
        }
