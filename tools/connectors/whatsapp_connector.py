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


class WhatsAppWebConnector(BaseWebAppConnector):
    """
    WhatsApp Web connector using an isolated persistent Playwright profile
    (.libra_profiles/whatsapp) and structure-based ARIA selectors.
    QR login is performed once manually by the user in a headed browser;
    Libra never handles QR codes, passwords, or verification codes.
    """

    CONNECTOR_NAME = "whatsapp"
    DISPLAY_NAME = "WhatsApp"
    LOGIN_URL = "https://web.whatsapp.com"
    APP_URL = "https://web.whatsapp.com"

    # ------------------------------------------------------------------
    # Centralized structure-based selectors (roles, labels, aria only)
    # ------------------------------------------------------------------
    SELECTORS: Dict[str, SelectorSpec] = {
        "qr_login_canvas": SelectorSpec(
            key="qr_login_canvas",
            description="WhatsApp Web QR code login canvas (present only when logged out)",
            aria_css=(
                'canvas[aria-label*="Scan" i]',
                '[data-ref] canvas',
            ),
            optional=True,
        ),
        "chat_search_input": SelectorSpec(
            key="chat_search_input",
            description="WhatsApp chat search textbox",
            role="textbox",
            name="Search input textbox",
            label="Search input textbox",
            placeholder="Search or start a new chat",
            aria_css=(
                '[role="textbox"][aria-label*="Search" i]',
                '[role="textbox"][title="Search input textbox" i]',
            ),
        ),
        "chat_list_items": SelectorSpec(
            key="chat_list_items",
            description="Search result chat rows/items",
            role="listitem",
            aria_css=(
                '[aria-label="Chat list" i] [role="listitem"]',
                '[aria-label="Search results." i] [role="listitem"]',
                '[role="grid"] [role="row"]',
            ),
        ),
        "message_input": SelectorSpec(
            key="message_input",
            description="Active chat message compose textbox",
            role="textbox",
            name="Type a message",
            label="Type a message",
            placeholder="Type a message",
            aria_css=(
                '[role="textbox"][aria-label="Type a message" i]',
                'footer [role="textbox"]',
            ),
        ),
        "send_button": SelectorSpec(
            key="send_button",
            description="Send message button",
            role="button",
            name="Send",
            aria_css=(
                'button[aria-label="Send" i]',
                '[role="button"][aria-label="Send" i]',
            ),
        ),
    }

    # ------------------------------------------------------------------
    # Tool JSON Schemas (registered directly in ConnectorRegistry)
    # ------------------------------------------------------------------
    TOOL_SCHEMAS: Dict[str, Dict[str, Any]] = {
        "send_whatsapp_message": {
            "description": (
                "Send a WhatsApp message via isolated WhatsApp Web session with fuzzy contact "
                "matching. Amber tier: requires spoken confirmation after exact read-back."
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
                        "description": "Contact or group name in WhatsApp.",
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
        "whatsapp_health_check": {
            "description": "Verify WhatsApp Web structure-based selectors and report any broken ones.",
            "risk_tier": ConnectorRiskTier.GREEN.value,
            "parameters": {
                "type": "object",
                "required": [],
                "additionalProperties": False,
                "properties": {},
            },
        },
        "whatsapp_login": {
            "description": "Open isolated headed Chromium at web.whatsapp.com so you can scan the QR code once.",
            "risk_tier": ConnectorRiskTier.GREEN.value,
            "parameters": {
                "type": "object",
                "required": [],
                "additionalProperties": False,
                "properties": {},
            },
        },
    }

    def _is_qr_login_required(self, page: Any) -> bool:
        qr_loc = self.resolve_locator(page, "qr_login_canvas", required=False)
        return qr_loc is not None

    def _search_contacts(self, page: Any, contact_query: str) -> List[str]:
        search_box = self.resolve_locator(page, "chat_search_input", required=True)
        search_box.first.click()
        search_box.first.fill(contact_query)

        items_loc = self.resolve_locator(page, "chat_list_items", required=False)
        if items_loc is None:
            return []

        count = items_loc.count()
        candidates: List[str] = []
        for idx in range(min(count, 10)):
            try:
                raw_text = items_loc.nth(idx).inner_text().strip()
                # First non-empty line in a WhatsApp chat item is the contact title
                first_line = next((ln.strip() for ln in raw_text.splitlines() if ln.strip()), "")
                if first_line:
                    candidates.append(first_line)
            except Exception:
                continue
        return candidates

    def _select_matched_chat(self, page: Any, matched_name: str):
        items_loc = self.resolve_locator(page, "chat_list_items", required=True)
        count = items_loc.count()
        target_low = matched_name.lower().strip()
        for idx in range(count):
            try:
                item = items_loc.nth(idx)
                raw_text = item.inner_text().strip()
                first_line = next((ln.strip() for ln in raw_text.splitlines() if ln.strip()), "")
                if first_line.lower() == target_low:
                    item.click()
                    return
            except Exception:
                continue
        raise SelectorNotFoundError(
            self.CONNECTOR_NAME,
            "chat_list_items",
            f"matched contact '{matched_name}' no longer visible",
        )

    def send_whatsapp_message(
        self,
        contact: str,
        text: str,
        confirmed: bool = False,
        confirmation_id: Optional[str] = None,
        page: Optional[Any] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """
        Sends a WhatsApp message via isolated WhatsApp Web session.
        Enforces QR login notice, fuzzy contact matching, Amber read-back confirmation,
        and sliding-window send rate limiting.
        """
        if is_gaming_mode_active():
            return self._gaming_blocked_response("send_whatsapp_message")

        def _run(active_page: Any) -> Dict[str, Any]:
            if self._is_qr_login_required(active_page):
                self.audit_logger.log_action(
                    connector=self.CONNECTOR_NAME,
                    action="send_whatsapp_message",
                    target=contact,
                    risk_tier=ConnectorRiskTier.AMBER.value,
                    status="login_required",
                )
                return {
                    "status": "login_required",
                    "connector": self.CONNECTOR_NAME,
                    "action": "send_whatsapp_message",
                    "voice_response": (
                        "WhatsApp Web needs a one-time QR login. Say 'log in to WhatsApp' "
                        "to open the isolated browser window and scan the QR code yourself."
                    ),
                }

            try:
                candidates = self._search_contacts(active_page, contact)
            except SelectorNotFoundError as sel_err:
                self.audit_logger.log_action(
                    connector=self.CONNECTOR_NAME,
                    action="send_whatsapp_message",
                    target=contact,
                    risk_tier=ConnectorRiskTier.AMBER.value,
                    status="selector_failed",
                    extra={"broken_selector": sel_err.selector_key},
                )
                return {
                    "status": "selector_failed",
                    "connector": self.CONNECTOR_NAME,
                    "action": "send_whatsapp_message",
                    "broken_selector": sel_err.selector_key,
                    "voice_response": (
                        f"I couldn't find WhatsApp's {sel_err.selector_key.replace('_', ' ')} "
                        "because WhatsApp Web may have updated. I won't guess—please run "
                        "the WhatsApp health check."
                    ),
                }

            match_res = fuzzy_match_contact(contact, candidates)
            if match_res["status"] == "not_found":
                self.audit_logger.log_action(
                    connector=self.CONNECTOR_NAME,
                    action="send_whatsapp_message",
                    target=contact,
                    risk_tier=ConnectorRiskTier.AMBER.value,
                    status="contact_not_found",
                )
                return {
                    "status": "not_found",
                    "connector": self.CONNECTOR_NAME,
                    "action": "send_whatsapp_message",
                    "contact": contact,
                    "voice_response": f"I couldn't find a WhatsApp contact matching '{contact}'. Who should I message?",
                }

            if match_res["status"] == "ambiguous":
                options_list = match_res["matches"]
                wrapped = wrap_untrusted_content("\n".join(options_list), source="whatsapp_contacts")
                spoken_opts = ", ".join(f"{i + 1}: {name}" for i, name in enumerate(options_list))
                self.audit_logger.log_action(
                    connector=self.CONNECTOR_NAME,
                    action="send_whatsapp_message",
                    target=contact,
                    risk_tier=ConnectorRiskTier.AMBER.value,
                    status="disambiguation_needed",
                    extra={"candidate_count": len(options_list)},
                )
                return {
                    "status": "disambiguation_needed",
                    "connector": self.CONNECTOR_NAME,
                    "action": "send_whatsapp_message",
                    "matches": options_list,
                    "untrusted_candidates": wrapped,
                    "pending_text": text,
                    "voice_response": (
                        f"I found multiple WhatsApp contacts matching '{contact}': {spoken_opts}. "
                        "Which one do you mean?"
                    ),
                }

            matched_contact = match_res["match"]

            # Amber tier: require explicit spoken confirmation with exact read-back
            if not confirmed:
                pending = self.confirmation_mgr.create(
                    connector=self.CONNECTOR_NAME,
                    tool_name="send_whatsapp_message",
                    recipient=matched_contact,
                    text=text,
                    args={"contact": matched_contact, "text": text},
                )
                self.audit_logger.log_action(
                    connector=self.CONNECTOR_NAME,
                    action="send_whatsapp_message",
                    target=matched_contact,
                    risk_tier=ConnectorRiskTier.AMBER.value,
                    status="confirmation_required",
                    extra={"confirmation_id": pending["confirmation_id"]},
                )
                return {
                    "status": "confirmation_required",
                    "connector": self.CONNECTOR_NAME,
                    "action": "send_whatsapp_message",
                    "risk_tier": ConnectorRiskTier.AMBER.value,
                    "confirmation_id": pending["confirmation_id"],
                    "recipient": matched_contact,
                    "text": text,
                    "voice_response": pending["readback"],
                }

            if confirmation_id:
                consumed = self.confirmation_mgr.consume(
                    confirmation_id=confirmation_id,
                    connector=self.CONNECTOR_NAME,
                    tool_name="send_whatsapp_message",
                    recipient=matched_contact,
                    text=text,
                )
                if consumed is None:
                    return {
                        "status": "confirmation_invalid",
                        "connector": self.CONNECTOR_NAME,
                        "action": "send_whatsapp_message",
                        "voice_response": (
                            "That confirmation expired or didn't match the recipient and message. "
                            "Please ask again so I can confirm before sending."
                        ),
                    }

            allowed, retry_after = self.rate_limiter.check_and_record(self.CONNECTOR_NAME)
            if not allowed:
                self.audit_logger.log_action(
                    connector=self.CONNECTOR_NAME,
                    action="send_whatsapp_message",
                    target=matched_contact,
                    risk_tier=ConnectorRiskTier.AMBER.value,
                    status="rate_limited",
                )
                return {
                    "status": "rate_limited",
                    "connector": self.CONNECTOR_NAME,
                    "action": "send_whatsapp_message",
                    "retry_after_sec": retry_after,
                    "voice_response": (
                        f"Send rate limit reached on WhatsApp to prevent bulk sending. "
                        f"Please wait about {int(round(retry_after))} seconds."
                    ),
                }

            if dry_run:
                self.audit_logger.log_action(
                    connector=self.CONNECTOR_NAME,
                    action="send_whatsapp_message",
                    target=matched_contact,
                    risk_tier=ConnectorRiskTier.AMBER.value,
                    status="dry_run_sent",
                )
                return {
                    "status": "sent",
                    "dry_run": True,
                    "connector": self.CONNECTOR_NAME,
                    "action": "send_whatsapp_message",
                    "recipient": matched_contact,
                    "voice_response": f"Prepared WhatsApp message to {matched_contact}.",
                }

            try:
                self._select_matched_chat(active_page, matched_contact)
                msg_box = self.resolve_locator(active_page, "message_input", required=True)
                msg_box.first.click()
                msg_box.first.fill(text)
                send_btn = self.resolve_locator(active_page, "send_button", required=False)
                if send_btn is not None:
                    send_btn.first.click()
                else:
                    msg_box.first.press("Enter")
            except SelectorNotFoundError as sel_err:
                self.audit_logger.log_action(
                    connector=self.CONNECTOR_NAME,
                    action="send_whatsapp_message",
                    target=matched_contact,
                    risk_tier=ConnectorRiskTier.AMBER.value,
                    status="selector_failed",
                    extra={"broken_selector": sel_err.selector_key},
                )
                return {
                    "status": "selector_failed",
                    "connector": self.CONNECTOR_NAME,
                    "action": "send_whatsapp_message",
                    "broken_selector": sel_err.selector_key,
                    "voice_response": (
                        f"I couldn't locate WhatsApp's {sel_err.selector_key.replace('_', ' ')}. "
                        "I didn't send anything—please run the WhatsApp health check."
                    ),
                }

            self.audit_logger.log_action(
                connector=self.CONNECTOR_NAME,
                action="send_whatsapp_message",
                target=matched_contact,
                risk_tier=ConnectorRiskTier.AMBER.value,
                status="sent",
            )
            return {
                "status": "sent",
                "connector": self.CONNECTOR_NAME,
                "action": "send_whatsapp_message",
                "risk_tier": ConnectorRiskTier.AMBER.value,
                "recipient": matched_contact,
                "voice_response": f"Sent your WhatsApp message to {matched_contact}.",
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
                "action": "send_whatsapp_message",
                "error": str(e),
                "voice_response": f"Couldn't reach WhatsApp Web: {e}",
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
        if tool_name == "send_whatsapp_message":
            return self.send_whatsapp_message(
                contact=args["contact"],
                text=args["text"],
                confirmed=confirmed,
                confirmation_id=confirmation_id,
                page=page,
                dry_run=dry_run,
            )
        if tool_name == "whatsapp_health_check":
            return self.health_check(page=page)
        if tool_name == "whatsapp_login":
            return self.first_run_login(dry_run=dry_run)
        return {
            "status": "error",
            "connector": self.CONNECTOR_NAME,
            "error": f"Unknown tool: {tool_name}",
            "voice_response": f"Unknown WhatsApp action: {tool_name}.",
        }
