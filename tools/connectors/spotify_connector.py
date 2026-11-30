from typing import Any, Dict, List, Optional

from tools.connectors.base import (
    BaseWebAppConnector,
    ConnectorRiskTier,
    SelectorNotFoundError,
    SelectorSpec,
    is_gaming_mode_active,
    wrap_untrusted_content,
)
from tools.spotify_agent import SpotifyAgent


class SpotifyConnector(BaseWebAppConnector):
    """
    Spotify connector:
      1. Primary path: Official Spotify Web API via SpotifyAgent (OAuth tokens stored in keyring)
         supporting play, pause, search, queue, and volume.
      2. Fallback path: Isolated Playwright Spotify Web Player (.libra_profiles/spotify)
         ONLY when the official Web API is unavailable/unconfigured.
    All playback/search/queue/volume actions are Green tier (read-only / media control).
    Automatically disabled in Gaming Mode.
    """

    CONNECTOR_NAME = "spotify"
    DISPLAY_NAME = "Spotify"
    LOGIN_URL = "https://accounts.spotify.com/en/login"
    APP_URL = "https://open.spotify.com"

    # ------------------------------------------------------------------
    # Centralized structure-based selectors for Web Player fallback only
    # ------------------------------------------------------------------
    SELECTORS: Dict[str, SelectorSpec] = {
        "play_button": SelectorSpec(
            key="play_button",
            description="Spotify Web Player Play button",
            role="button",
            name="Play",
            aria_css=(
                'button[aria-label="Play" i]',
                '[role="button"][aria-label="Play" i]',
            ),
            optional=True,
        ),
        "pause_button": SelectorSpec(
            key="pause_button",
            description="Spotify Web Player Pause button",
            role="button",
            name="Pause",
            aria_css=(
                'button[aria-label="Pause" i]',
                '[role="button"][aria-label="Pause" i]',
            ),
            optional=True,
        ),
        "playback_toggle": SelectorSpec(
            key="playback_toggle",
            description="Spotify Web Player Play or Pause toggle control",
            aria_css=(
                'button[aria-label="Play" i]',
                'button[aria-label="Pause" i]',
                '[role="button"][aria-label="Play" i]',
                '[role="button"][aria-label="Pause" i]',
            ),
        ),
        "search_input": SelectorSpec(
            key="search_input",
            description="Spotify Web Player search input",
            role="searchbox",
            placeholder="What do you want to play?",
            aria_css=(
                'input[role="searchbox"]',
                'input[aria-label*="What do you want to play" i]',
                'input[placeholder*="What do you want to play" i]',
            ),
        ),
        "search_results": SelectorSpec(
            key="search_results",
            description="Spotify Web Player search result track rows",
            role="row",
            aria_css=(
                '[role="grid"] [role="row"]',
                '[role="list"] [role="listitem"]',
            ),
            optional=True,
        ),
        "volume_slider": SelectorSpec(
            key="volume_slider",
            description="Spotify Web Player volume slider",
            role="slider",
            name="Change volume",
            aria_css=(
                '[role="slider"][aria-label*="volume" i]',
                'input[type="range"][aria-label*="volume" i]',
            ),
        ),
    }

    # ------------------------------------------------------------------
    # Tool JSON Schemas (registered directly in ConnectorRegistry)
    # ------------------------------------------------------------------
    TOOL_SCHEMAS: Dict[str, Dict[str, Any]] = {
        "spotify_control": {
            "description": (
                "Control Spotify (play, pause, search, queue, volume) using the official "
                "Spotify Web API (OAuth tokens in keyring), falling back to the isolated "
                "Playwright web player only if the API is unavailable. Green tier."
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
                        "description": "Optional Spotify URI (spotify:track:...).",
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
            "description": "Verify Spotify Web API authentication status and Web Player fallback selectors.",
            "risk_tier": ConnectorRiskTier.GREEN.value,
            "parameters": {
                "type": "object",
                "required": [],
                "additionalProperties": False,
                "properties": {},
            },
        },
        "spotify_login": {
            "description": "Open isolated headed Chromium at Spotify Web Player for manual login (only needed for web fallback).",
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

    def _run_web_player_fallback(
        self,
        action: str,
        args: Dict[str, Any],
        page: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Fallback controller using isolated Spotify Web Player DOM controls."""

        def _exec(active_page: Any) -> Dict[str, Any]:
            try:
                if action == "play":
                    query = (args.get("query") or "").strip()
                    if query:
                        search_box = self.resolve_locator(active_page, "search_input", required=True)
                        search_box.first.click()
                        search_box.first.fill(query)
                        results = self.resolve_locator(active_page, "search_results", required=False)
                        if results is not None and results.count() > 0:
                            results.first.click()
                    play_btn = self.resolve_locator(active_page, "play_button", required=True)
                    play_btn.first.click()
                    label = query or "Spotify Web Player"
                    return {
                        "status": "success",
                        "mode": "web_fallback",
                        "connector": self.CONNECTOR_NAME,
                        "action": "play",
                        "risk_tier": ConnectorRiskTier.GREEN.value,
                        "voice_response": f"Playing {label} via Spotify Web Player.",
                    }

                if action == "pause":
                    pause_btn = self.resolve_locator(active_page, "pause_button", required=True)
                    pause_btn.first.click()
                    return {
                        "status": "success",
                        "mode": "web_fallback",
                        "connector": self.CONNECTOR_NAME,
                        "action": "pause",
                        "risk_tier": ConnectorRiskTier.GREEN.value,
                        "voice_response": "Paused Spotify Web Player.",
                    }

                if action == "search":
                    query = (args.get("query") or "").strip()
                    if not query:
                        return {
                            "status": "validation_error",
                            "mode": "web_fallback",
                            "voice_response": "Please tell me what to search for on Spotify.",
                        }
                    search_box = self.resolve_locator(active_page, "search_input", required=True)
                    search_box.first.click()
                    search_box.first.fill(query)
                    results_loc = self.resolve_locator(active_page, "search_results", required=False)
                    items: List[str] = []
                    if results_loc is not None:
                        for i in range(min(results_loc.count(), int(args.get("limit", 5)))):
                            txt = results_loc.nth(i).inner_text().strip()
                            if txt:
                                items.append(txt)
                    wrapped = wrap_untrusted_content("\n".join(items), source="spotify_web_search")
                    return {
                        "status": "success" if items else "not_found",
                        "mode": "web_fallback",
                        "connector": self.CONNECTOR_NAME,
                        "action": "search",
                        "risk_tier": ConnectorRiskTier.GREEN.value,
                        "results": items,
                        "untrusted_content": wrapped,
                        "voice_response": (
                            f"Found {len(items)} results for {query} on Spotify Web Player."
                            if items
                            else f"No results found for {query} on Spotify Web Player."
                        ),
                    }

                if action == "volume":
                    vol = int(args.get("volume_percent", 50))
                    slider = self.resolve_locator(active_page, "volume_slider", required=True)
                    slider.first.fill(str(vol))
                    return {
                        "status": "success",
                        "mode": "web_fallback",
                        "connector": self.CONNECTOR_NAME,
                        "action": "volume",
                        "volume_percent": vol,
                        "risk_tier": ConnectorRiskTier.GREEN.value,
                        "voice_response": f"Set Spotify Web Player volume to {vol} percent.",
                    }

                if action == "queue":
                    return {
                        "status": "api_required",
                        "mode": "web_fallback",
                        "connector": self.CONNECTOR_NAME,
                        "action": "queue",
                        "voice_response": (
                            "Queueing tracks requires the official Spotify Web API. "
                            "Please verify your Spotify OAuth credentials in Windows Credential Manager."
                        ),
                    }
            except SelectorNotFoundError as sel_err:
                return {
                    "status": "selector_failed",
                    "mode": "web_fallback",
                    "connector": self.CONNECTOR_NAME,
                    "action": action,
                    "broken_selector": sel_err.selector_key,
                    "voice_response": (
                        f"Spotify Web Player's {sel_err.selector_key.replace('_', ' ')} wasn't found. "
                        "I won't guess—please run the Spotify health check or check your Spotify login."
                    ),
                }

            return {"status": "error", "mode": "web_fallback", "voice_response": f"Unsupported Spotify action: {action}."}

        if page is not None:
            return _exec(page)
        try:
            with self.open_page(url=self.APP_URL, headless=True) as live_page:
                return _exec(live_page)
        except Exception as e:
            return {
                "status": "error",
                "mode": "web_fallback",
                "connector": self.CONNECTOR_NAME,
                "action": action,
                "error": str(e),
                "voice_response": f"Spotify Web API is unavailable and Web Player fallback failed: {e}",
            }

    def spotify_control(
        self,
        action: str,
        args: Dict[str, Any],
        page: Optional[Any] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Executes Spotify control via official Web API first, falling back to Web Player only if API is unavailable."""
        if is_gaming_mode_active():
            return self._gaming_blocked_response(f"spotify_{action}")

        target_label = str(args.get("query") or args.get("uri") or args.get("volume_percent") or action)
        api_res: Optional[Dict[str, Any]] = None

        # 1. Official Spotify Web API path
        if self.agent.has_api_access() or dry_run:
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

        if api_res is not None and api_res.get("status") not in ("api_unavailable", "api_error"):
            api_res["connector"] = self.CONNECTOR_NAME
            api_res["risk_tier"] = ConnectorRiskTier.GREEN.value
            if action == "search" and api_res.get("results"):
                summary_lines = [
                    f"{r.get('name', '')} — {r.get('artist', '')}" for r in api_res["results"]
                ]
                api_res["untrusted_content"] = wrap_untrusted_content(
                    "\n".join(summary_lines), source="spotify_api_search"
                )
            self.audit_logger.log_action(
                connector=self.CONNECTOR_NAME,
                action=f"spotify_{action}",
                target=target_label,
                risk_tier=ConnectorRiskTier.GREEN.value,
                status=api_res.get("status", "success"),
                extra={"mode": api_res.get("mode", "api")},
            )
            return api_res

        # 2. Isolated Playwright Web Player fallback ONLY when official API is unavailable/errored
        fb_res = self._run_web_player_fallback(action=action, args=args, page=page)
        self.audit_logger.log_action(
            connector=self.CONNECTOR_NAME,
            action=f"spotify_{action}",
            target=target_label,
            risk_tier=ConnectorRiskTier.GREEN.value,
            status=fb_res.get("status", "error"),
            extra={"mode": "web_fallback"},
        )
        return fb_res

    def health_check(self, page: Optional[Any] = None) -> Dict[str, Any]:
        """Checks official Spotify Web API readiness and optional Web Player fallback selectors."""
        if is_gaming_mode_active():
            return self._gaming_blocked_response("spotify_health_check")

        api_ready = self.agent.has_api_access()
        if page is not None:
            web_res = super().health_check(page=page)
            web_res["api_available"] = api_ready
            return web_res

        status = "healthy" if api_ready else "degraded"
        voice = (
            "Spotify connector is healthy using the official Spotify Web API."
            if api_ready
            else "Spotify Web API credentials are not configured in keyring yet. Run Spotify setup or use Web Player login."
        )
        self.audit_logger.log_action(
            connector=self.CONNECTOR_NAME,
            action="health_check",
            target="spotify_api",
            risk_tier=ConnectorRiskTier.GREEN.value,
            status=status,
            extra={"api_available": api_ready},
        )
        return {
            "status": status,
            "connector": self.CONNECTOR_NAME,
            "api_available": api_ready,
            "healthy_selectors": ["spotify_web_api"] if api_ready else [],
            "broken_selectors": [] if api_ready else [{"selector": "spotify_web_api", "description": "Spotify OAuth credentials in keyring"}],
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
