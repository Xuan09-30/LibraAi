from typing import Any, Dict, List, Optional

from tools.connectors.base import (
    BaseWebAppConnector,
    ConnectorRiskTier,
    SelectorNotFoundError,
    SelectorSpec,
    fuzzy_match_contact,
    is_gaming_mode_active,
    wrap_untrusted_content,
)


class DiscordWebConnector(BaseWebAppConnector):
    """
    Discord Web connector using an isolated persistent Playwright profile
    (.libra_profiles/discord) and structure-based ARIA selectors.
    Never touches the user's real browser, mouse, or keyboard.
    """

    CONNECTOR_NAME = "discord"
    DISPLAY_NAME = "Discord"
    LOGIN_URL = "https://discord.com/login"
    APP_URL = "https://discord.com/channels/@me"

    # ------------------------------------------------------------------
    # Centralized structure-based selectors (roles, labels, aria only)
    # ------------------------------------------------------------------
    SELECTORS: Dict[str, SelectorSpec] = {
        "quick_switcher_trigger": SelectorSpec(
            key="quick_switcher_trigger",
            description="Quick Switcher button ('Find or start a conversation')",
            role="button",
            name="Find or start a conversation",
            aria_css=(
                '[role="button"][aria-label*="Find or start a conversation" i]',
                'button[aria-label*="Quick switcher" i]',
            ),
            optional=True,
        ),
        "quick_switcher_input": SelectorSpec(
            key="quick_switcher_input",
            description="Ctrl+K Quick Switcher search input",
            role="combobox",
            name="Quick switcher",
            label="Quick switcher",
            placeholder="Where would you like to go?",
            aria_css=(
                'input[aria-label="Quick switcher" i]',
                'input[placeholder*="Where would you like to go" i]',
            ),
        ),
        "quick_switcher_results": SelectorSpec(
            key="quick_switcher_results",
            description="Quick Switcher matching contact options",
            role="option",
            aria_css=(
                '[role="listbox"] [role="option"]',
                '[aria-label="Quick switcher" i] [role="option"]',
            ),
        ),
        "message_input": SelectorSpec(
            key="message_input",
            description="Active channel/DM message compose textbox",
            role="textbox",
            aria_css=(
                '[role="textbox"][aria-label^="Message " i]',
                '[role="textbox"][aria-label*="Message" i]',
            ),
        ),
        "message_list": SelectorSpec(
            key="message_list",
            description="Visible message list container",
            role="list",
            aria_css=(
                '[role="list"][aria-label*="Messages" i]',
                'ol[aria-label*="Messages" i]',
            ),
            optional=True,
        ),
    }

    # ------------------------------------------------------------------
    # Tool JSON Schemas (registered directly in ConnectorRegistry)
    # ------------------------------------------------------------------
    TOOL_SCHEMAS: Dict[str, Dict[str, Any]] = {
        "send_discord_message": {
            "description": (
                "Send a Discord message to a contact via the isolated Discord Web Ctrl+K "
                "quick switcher. Amber tier: requires spoken confirmation with read-back."
            ),
            "risk_tier": ConnectorRiskTier.AMBER.value,
            "parameters": {
                "type": "object",
                "required": ["contact", "text"],
                "additionalProperties": False,
                "properties": {
                    "contact": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 100,
                        "description": "Display name or username of the Discord contact/DM.",
                    },
                    "text": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 1800,
                        "description": "Exact message text to send after spoken confirmation.",
                    },
                },
            },
        },
        "discord_health_check": {
            "description": "Verify Discord Web structure-based selectors and report any broken ones.",
            "risk_tier": ConnectorRiskTier.GREEN.value,
            "parameters": {
                "type": "object",
                "required": [],
                "additionalProperties": False,
                "properties": {},
            },
        },
        "discord_login": {
            "description": "Open an isolated headed Chromium window for manual Discord login (password/2FA handled by user).",
            "risk_tier": ConnectorRiskTier.GREEN.value,
            "parameters": {
                "type": "object",
                "required": [],
                "additionalProperties": False,
                "properties": {},
            },
        },
    }

    def _open_quick_switcher_and_find_contacts(self, page: Any, contact_query: str) -> List[str]:
        """Opens Discord's Ctrl+K quick switcher inside Playwright (never OS keyboard) and lists matches."""
        if hasattr(page, "keyboard") and hasattr(page.keyboard, "press"):
            page.keyboard.press("Control+k")
        else:
            trigger = self.resolve_locator(page, "quick_switcher_trigger", required=False)
            if trigger is not None:
                trigger.first.click()

        qs_input = self.resolve_locator(page, "quick_switcher_input", required=True)
        qs_input.first.fill(contact_query)

        results_loc = self.resolve_locator(page, "quick_switcher_results", required=False)
        if results_loc is None:
            return []

        count = results_loc.count()
        candidates: List[str] = []
        for idx in range(min(count, 10)):
            try:
                raw_label = results_loc.nth(idx).inner_text().strip()
                if raw_label:
                    candidates.append(raw_label)
            except Exception:
                continue
        return candidates

    def _select_matched_contact(self, page: Any, matched_name: str):
        results_loc = self.resolve_locator(page, "quick_switcher_results", required=True)
        count = results_loc.count()
        target_low = matched_name.lower().strip()
        for idx in range(count):
            try:
                opt = results_loc.nth(idx)
                if opt.inner_text().strip().lower() == target_low:
                    opt.click()
                    return
            except Exception:
                continue
        # Never guess if the exact matched option disappeared
        raise SelectorNotFoundError(
            self.CONNECTOR_NAME,
            "quick_switcher_results",
            f"matched contact '{matched_name}' no longer visible",
        )

    def health_check(self, page: Optional[Any] = None) -> Dict[str, Any]:
        """
        Tests Discord Web selectors (activating the Ctrl+K Quick Switcher first so
        modal selectors are also verified cleanly).
        """
        if is_gaming_mode_active():
            return self._gaming_blocked_response("discord_health_check")

        def _inspect(active_page: Any) -> Dict[str, Any]:
            if hasattr(active_page, "keyboard") and hasattr(active_page.keyboard, "press"):
                try:
                    active_page.keyboard.press("Control+k")
                except Exception:
                    pass
            return super(DiscordWebConnector, self).health_check(page=active_page)

        if page is not None:
            return _inspect(page)
        try:
            with self.open_page(url=self.APP_URL, headless=True) as live_page:
                return _inspect(live_page)
        except Exception as e:
            return {
                "status": "error",
                "connector": self.CONNECTOR_NAME,
                "error": str(e),
                "broken_selectors": [
                    {"selector": k, "description": s.description}
                    for k, s in self.SELECTORS.items()
                    if not s.optional
                ],
                "voice_response": f"Couldn't run Discord health check: {e}",
            }

    def send_discord_message(
        self,
        contact: str,
        text: str,
        confirmed: bool = False,
        confirmation_id: Optional[str] = None,
        page: Optional[Any] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """
        Sends a Discord message via Ctrl+K quick switcher with fuzzy contact matching,
        Amber spoken read-back confirmation, and sliding-window rate limiting.
        """
        if is_gaming_mode_active():
            return self._gaming_blocked_response("send_discord_message")

        def _run(active_page: Any) -> Dict[str, Any]:
            # Check for unauthenticated login screen (never automate password/2FA)
            curr_url = str(getattr(active_page, "url", "") or "").lower()
            if "/login" in curr_url:
                self.audit_logger.log_action(
                    connector=self.CONNECTOR_NAME,
                    action="send_discord_message",
                    target=contact,
                    risk_tier=ConnectorRiskTier.AMBER.value,
                    status="login_required",
                )
                return {
                    "status": "login_required",
                    "connector": self.CONNECTOR_NAME,
                    "action": "send_discord_message",
                    "voice_response": (
                        "Discord isn't signed in yet. Say 'log in to Discord' to open "
                        "the isolated login window and sign in manually."
                    ),
                }

            try:
                candidates = self._open_quick_switcher_and_find_contacts(active_page, contact)
            except SelectorNotFoundError as sel_err:
                self.audit_logger.log_action(
                    connector=self.CONNECTOR_NAME,
                    action="send_discord_message",
                    target=contact,
                    risk_tier=ConnectorRiskTier.AMBER.value,
                    status="selector_failed",
                    extra={"broken_selector": sel_err.selector_key},
                )
                return {
                    "status": "selector_failed",
                    "connector": self.CONNECTOR_NAME,
                    "action": "send_discord_message",
                    "broken_selector": sel_err.selector_key,
                    "voice_response": (
                        f"I couldn't find Discord's {sel_err.selector_key.replace('_', ' ')} "
                        "because the page layout may have changed. I won't guess—please run "
                        "the Discord health check or check your Discord login."
                    ),
                }

            match_res = fuzzy_match_contact(contact, candidates)
            if match_res["status"] == "not_found":
                self.audit_logger.log_action(
                    connector=self.CONNECTOR_NAME,
                    action="send_discord_message",
                    target=contact,
                    risk_tier=ConnectorRiskTier.AMBER.value,
                    status="contact_not_found",
                )
                return {
                    "status": "not_found",
                    "connector": self.CONNECTOR_NAME,
                    "action": "send_discord_message",
                    "contact": contact,
                    "voice_response": f"I couldn't find a Discord contact matching '{contact}'. Who should I message instead?",
                }

            if match_res["status"] == "ambiguous":
                options_list = match_res["matches"]
                wrapped = wrap_untrusted_content("\n".join(options_list), source="discord_contacts")
                spoken_opts = ", ".join(f"{i + 1}: {name}" for i, name in enumerate(options_list))
                self.audit_logger.log_action(
                    connector=self.CONNECTOR_NAME,
                    action="send_discord_message",
                    target=contact,
                    risk_tier=ConnectorRiskTier.AMBER.value,
                    status="disambiguation_needed",
                    extra={"candidate_count": len(options_list)},
                )
                return {
                    "status": "disambiguation_needed",
                    "connector": self.CONNECTOR_NAME,
                    "action": "send_discord_message",
                    "matches": options_list,
                    "untrusted_candidates": wrapped,
                    "pending_text": text,
                    "voice_response": (
                        f"I found multiple Discord contacts matching '{contact}': {spoken_opts}. "
                        "Which one do you mean?"
                    ),
                }

            matched_contact = match_res["match"]

            # Amber tier: require explicit spoken confirmation with read-back
            if not confirmed:
                pending = self.confirmation_mgr.create(
                    connector=self.CONNECTOR_NAME,
                    tool_name="send_discord_message",
                    recipient=matched_contact,
                    text=text,
                    args={"contact": matched_contact, "text": text},
                )
                self.audit_logger.log_action(
                    connector=self.CONNECTOR_NAME,
                    action="send_discord_message",
                    target=matched_contact,
                    risk_tier=ConnectorRiskTier.AMBER.value,
                    status="confirmation_required",
                    extra={"confirmation_id": pending["confirmation_id"]},
                )
                return {
                    "status": "confirmation_required",
                    "connector": self.CONNECTOR_NAME,
                    "action": "send_discord_message",
                    "risk_tier": ConnectorRiskTier.AMBER.value,
                    "confirmation_id": pending["confirmation_id"],
                    "recipient": matched_contact,
                    "text": text,
                    "voice_response": pending["readback"],
                }

            # Verify confirmation token matches exact recipient + text
            if confirmation_id:
                consumed = self.confirmation_mgr.consume(
                    confirmation_id=confirmation_id,
                    connector=self.CONNECTOR_NAME,
                    tool_name="send_discord_message",
                    recipient=matched_contact,
                    text=text,
                )
                if consumed is None:
                    return {
                        "status": "confirmation_invalid",
                        "connector": self.CONNECTOR_NAME,
                        "action": "send_discord_message",
                        "voice_response": (
                            "That confirmation expired or didn't match the message details. "
                            "Please ask again so I can confirm before sending."
                        ),
                    }

            # Enforce send rate limit (no bulk/unattended sending)
            allowed, retry_after = self.rate_limiter.check_and_record(self.CONNECTOR_NAME)
            if not allowed:
                self.audit_logger.log_action(
                    connector=self.CONNECTOR_NAME,
                    action="send_discord_message",
                    target=matched_contact,
                    risk_tier=ConnectorRiskTier.AMBER.value,
                    status="rate_limited",
                )
                return {
                    "status": "rate_limited",
                    "connector": self.CONNECTOR_NAME,
                    "action": "send_discord_message",
                    "retry_after_sec": retry_after,
                    "voice_response": (
                        f"Send rate limit reached on Discord to prevent accidental bulk messages. "
                        f"Please wait about {int(round(retry_after))} seconds."
                    ),
                }

            if dry_run:
                self.audit_logger.log_action(
                    connector=self.CONNECTOR_NAME,
                    action="send_discord_message",
                    target=matched_contact,
                    risk_tier=ConnectorRiskTier.AMBER.value,
                    status="dry_run_sent",
                )
                return {
                    "status": "sent",
                    "dry_run": True,
                    "connector": self.CONNECTOR_NAME,
                    "action": "send_discord_message",
                    "recipient": matched_contact,
                    "voice_response": f"Prepared Discord message to {matched_contact}.",
                }

            try:
                self._select_matched_contact(active_page, matched_contact)
                msg_box = self.resolve_locator(active_page, "message_input", required=True)
                msg_box.first.fill(text)
                msg_box.first.press("Enter")
            except SelectorNotFoundError as sel_err:
                self.audit_logger.log_action(
                    connector=self.CONNECTOR_NAME,
                    action="send_discord_message",
                    target=matched_contact,
                    risk_tier=ConnectorRiskTier.AMBER.value,
                    status="selector_failed",
                    extra={"broken_selector": sel_err.selector_key},
                )
                return {
                    "status": "selector_failed",
                    "connector": self.CONNECTOR_NAME,
                    "action": "send_discord_message",
                    "broken_selector": sel_err.selector_key,
                    "voice_response": (
                        f"I opened Discord but couldn't locate the {sel_err.selector_key.replace('_', ' ')}. "
                        "I didn't send anything—please run the Discord health check."
                    ),
                }

            self.audit_logger.log_action(
                connector=self.CONNECTOR_NAME,
                action="send_discord_message",
                target=matched_contact,
                risk_tier=ConnectorRiskTier.AMBER.value,
                status="sent",
            )
            return {
                "status": "sent",
                "connector": self.CONNECTOR_NAME,
                "action": "send_discord_message",
                "risk_tier": ConnectorRiskTier.AMBER.value,
                "recipient": matched_contact,
                "voice_response": f"Sent your Discord message to {matched_contact}.",
            }

        if page is not None:
            return _run(page)
        try:
            with self.open_page(url=self.APP_URL, headless=True) as live_page:
                return _run(live_page)
        except Exception as e:
            return {
                "status": "error",
                "connector": self.CONNECTOR_NAME,
                "action": "send_discord_message",
                "error": str(e),
                "voice_response": f"Couldn't reach Discord Web: {e}",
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
        if tool_name == "send_discord_message":
            return self.send_discord_message(
                contact=args["contact"],
                text=args["text"],
                confirmed=confirmed,
                confirmation_id=confirmation_id,
                page=page,
                dry_run=dry_run,
            )
        if tool_name == "discord_health_check":
            return self.health_check(page=page)
        if tool_name == "discord_login":
            return self.first_run_login(dry_run=dry_run)
        return {
            "status": "error",
            "connector": self.CONNECTOR_NAME,
            "error": f"Unknown tool: {tool_name}",
            "voice_response": f"Unknown Discord action: {tool_name}.",
        }
