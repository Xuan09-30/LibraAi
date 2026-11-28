"""
Personal Gmail & Google Calendar Assistant for Project Libra.

Uses Desktop App OAuth 2.0 (loopback redirect, no public domain required) to:
1. Read and classify personal Gmail messages.
2. Track recurring subscriptions and upcoming renewals in SQLite.
3. Propose and create Google Calendar events with an explicit TrustGuard
   confirmation step before any calendar write occurs.
"""

from __future__ import annotations

import base64
import email.utils
import os
import re
import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Callable, Dict, List, Optional

import requests

from core.google_desktop_oauth import GoogleDesktopOAuthClient
from core.trust_guard import TrustGuard, get_trust_guard

GMAIL_API_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
CALENDAR_API_BASE = "https://www.googleapis.com/calendar/v3"


class EmailCategory(str, Enum):
    SUBSCRIPTION_BILLING = "subscription_billing"
    CALENDAR_EVENT = "calendar_invite_or_event"
    RECEIPT_INVOICE = "receipt_invoice"
    ACTION_REQUIRED = "action_required"
    NEWSLETTER_PROMO = "newsletter_promo"
    PERSONAL = "personal"
    OTHER = "other"


@dataclass
class EmailMessage:
    message_id: str
    subject: str
    sender: str
    date_header: str = ""
    snippet: str = ""
    body_text: str = ""
    labels: List[str] = field(default_factory=list)


@dataclass
class EmailClassification:
    category: EmailCategory
    confidence: float
    service_name: str = ""
    sender_domain: str = ""
    amount: Optional[float] = None
    currency: str = ""
    billing_cycle: str = ""  # monthly | yearly | weekly | ""
    next_renewal_iso: str = ""
    event_title: str = ""
    event_start_iso: str = ""
    event_location: str = ""
    reasons: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["category"] = self.category.value
        return d


_AMOUNT_RE = re.compile(
    r"(?P<cur>RM|MYR|USD|EUR|GBP|SGD|\$|€|£)\s*(?P<amt>\d{1,5}(?:[.,]\d{2})?)",
    re.IGNORECASE,
)
_ISO_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})(?:[T\s](\d{2}:\d{2}))?\b")
_SUBSCRIPTION_KWS = (
    "subscription",
    "auto-renew",
    "autorenew",
    "recurring",
    "membership",
    "renewal",
    "renews on",
    "next billing",
    "billing cycle",
    "monthly plan",
    "annual plan",
    "yearly plan",
    "free trial",
    "trial ends",
)
_EVENT_KWS = (
    "invitation:",
    "calendar",
    "meeting",
    "appointment",
    "webinar",
    "zoom.us",
    "meet.google.com",
    "teams.microsoft.com",
    "rsvp",
    "flight",
    "boarding pass",
    "reservation confirmed",
    "scheduled for",
)
_RECEIPT_KWS = ("receipt", "invoice", "order confirmed", "payment received", "thank you for your purchase")
_ACTION_KWS = (
    "action required",
    "verify your",
    "security alert",
    "suspicious sign-in",
    "password reset",
    "verification code",
    "due today",
    "overdue",
)
_PROMO_KWS = ("unsubscribe", "view in browser", "limited time offer", "% off", "promo code", "newsletter")


def _extract_domain(sender: str) -> str:
    _, addr = email.utils.parseaddr(sender)
    if "@" in addr:
        return addr.split("@", 1)[1].lower().strip()
    return ""


def _infer_service_name(sender: str, domain: str) -> str:
    display, _ = email.utils.parseaddr(sender)
    clean_display = re.sub(r"\b(billing|support|no-?reply|notifications?|team|hello)\b", "", display, flags=re.I).strip(" -|:")
    if clean_display:
        return clean_display
    if domain:
        parts = domain.split(".")
        core = parts[-2] if len(parts) >= 2 else parts[0]
        return core.capitalize()
    return "Unknown Service"


def _normalize_currency(raw: str) -> str:
    mapping = {"$": "USD", "€": "EUR", "£": "GBP", "RM": "MYR"}
    up = raw.upper()
    return mapping.get(up, up)


def _detect_billing_cycle(text: str) -> str:
    low = text.lower()
    if any(k in low for k in ("annual", "yearly", "per year", "/year", "/yr", "every year")):
        return "yearly"
    if any(k in low for k in ("weekly", "per week", "/week", "/wk")):
        return "weekly"
    if any(k in low for k in ("monthly", "per month", "/month", "/mo", "every month")):
        return "monthly"
    return ""


def classify_email(msg: EmailMessage) -> EmailClassification:
    """Classifies a Gmail message and extracts subscription or calendar metadata."""
    combined = f"{msg.subject}\n{msg.snippet}\n{msg.body_text}"
    low = combined.lower()
    domain = _extract_domain(msg.sender)
    service_name = _infer_service_name(msg.sender, domain)
    reasons: List[str] = []

    amount: Optional[float] = None
    currency = ""
    amt_match = _AMOUNT_RE.search(combined)
    if amt_match:
        currency = _normalize_currency(amt_match.group("cur"))
        try:
            amount = float(amt_match.group("amt").replace(",", ""))
        except ValueError:
            amount = None

    cycle = _detect_billing_cycle(combined)

    sub_hits = [k for k in _SUBSCRIPTION_KWS if k in low]
    evt_hits = [k for k in _EVENT_KWS if k in low]
    rcpt_hits = [k for k in _RECEIPT_KWS if k in low]
    act_hits = [k for k in _ACTION_KWS if k in low]
    promo_hits = [k for k in _PROMO_KWS if k in low]

    if sub_hits or (rcpt_hits and cycle):
        reasons.extend(f"sub:{k}" for k in sub_hits[:3])
        next_renewal = ""
        date_m = _ISO_DATE_RE.search(combined)
        if date_m:
            next_renewal = date_m.group(1)
        elif cycle == "monthly":
            next_renewal = (datetime.now(timezone.utc) + timedelta(days=30)).strftime("%Y-%m-%d")
        elif cycle == "yearly":
            next_renewal = (datetime.now(timezone.utc) + timedelta(days=365)).strftime("%Y-%m-%d")
        return EmailClassification(
            category=EmailCategory.SUBSCRIPTION_BILLING,
            confidence=0.9 if sub_hits else 0.78,
            service_name=service_name,
            sender_domain=domain,
            amount=amount,
            currency=currency,
            billing_cycle=cycle or "monthly",
            next_renewal_iso=next_renewal,
            reasons=reasons or ["receipt_with_cycle"],
        )

    if evt_hits:
        reasons.extend(f"event:{k}" for k in evt_hits[:3])
        event_start = ""
        date_m = _ISO_DATE_RE.search(combined)
        if date_m:
            event_start = f"{date_m.group(1)}T{date_m.group(2) or '09:00'}:00"
        loc_m = re.search(r"(?:location|where|join(?: at)?):\s*([^\n\r]+)", combined, re.IGNORECASE)
        return EmailClassification(
            category=EmailCategory.CALENDAR_EVENT,
            confidence=0.88,
            sender_domain=domain,
            event_title=msg.subject.strip() or "Calendar Event",
            event_start_iso=event_start,
            event_location=loc_m.group(1).strip() if loc_m else "",
            reasons=reasons,
        )

    if act_hits:
        return EmailClassification(
            category=EmailCategory.ACTION_REQUIRED,
            confidence=0.85,
            sender_domain=domain,
            reasons=[f"action:{k}" for k in act_hits[:3]],
        )

    if rcpt_hits:
        return EmailClassification(
            category=EmailCategory.RECEIPT_INVOICE,
            confidence=0.82,
            service_name=service_name,
            sender_domain=domain,
            amount=amount,
            currency=currency,
            reasons=[f"receipt:{k}" for k in rcpt_hits[:3]],
        )

    if promo_hits:
        return EmailClassification(
            category=EmailCategory.NEWSLETTER_PROMO,
            confidence=0.75,
            sender_domain=domain,
            reasons=[f"promo:{k}" for k in promo_hits[:3]],
        )

    if "CATEGORY_PERSONAL" in msg.labels:
        return EmailClassification(
            category=EmailCategory.PERSONAL,
            confidence=0.7,
            sender_domain=domain,
            reasons=["gmail_category_personal"],
        )

    return EmailClassification(
        category=EmailCategory.OTHER,
        confidence=0.5,
        sender_domain=domain,
        reasons=["default"],
    )


class SubscriptionTracker:
    """SQLite-backed tracker for recurring subscriptions detected from Gmail."""

    def __init__(self, db_path: Optional[str] = None):
        if db_path is None:
            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            db_path = os.path.join(root, "assets", "libra_subscriptions.db")
        self.db_path = db_path
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS subscriptions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    service_name TEXT NOT NULL,
                    sender_domain TEXT NOT NULL DEFAULT '',
                    amount REAL,
                    currency TEXT NOT NULL DEFAULT '',
                    billing_cycle TEXT NOT NULL DEFAULT 'monthly',
                    last_charged_at TEXT NOT NULL DEFAULT '',
                    next_renewal_at TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    source_message_id TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_sub_service_domain
                ON subscriptions (LOWER(service_name), LOWER(sender_domain))
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS processed_messages (
                    message_id TEXT PRIMARY KEY,
                    category TEXT NOT NULL,
                    processed_at TEXT NOT NULL
                )
                """
            )

    def record_from_classification(
        self,
        msg: EmailMessage,
        classification: EmailClassification,
    ) -> Optional[Dict[str, Any]]:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            already = conn.execute(
                "SELECT 1 FROM processed_messages WHERE message_id = ?",
                (msg.message_id,),
            ).fetchone()
            if already:
                return None

            conn.execute(
                "INSERT INTO processed_messages (message_id, category, processed_at) VALUES (?, ?, ?)",
                (msg.message_id, classification.category.value, now_iso),
            )

            if classification.category != EmailCategory.SUBSCRIPTION_BILLING:
                return None

            service = classification.service_name or "Unknown Service"
            domain = classification.sender_domain or ""
            conn.execute(
                """
                INSERT INTO subscriptions (
                    service_name, sender_domain, amount, currency, billing_cycle,
                    last_charged_at, next_renewal_at, status, source_message_id, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                ON CONFLICT(LOWER(service_name), LOWER(sender_domain)) DO UPDATE SET
                    amount = COALESCE(excluded.amount, subscriptions.amount),
                    currency = CASE WHEN excluded.currency != '' THEN excluded.currency ELSE subscriptions.currency END,
                    billing_cycle = CASE WHEN excluded.billing_cycle != '' THEN excluded.billing_cycle ELSE subscriptions.billing_cycle END,
                    last_charged_at = excluded.last_charged_at,
                    next_renewal_at = CASE WHEN excluded.next_renewal_at != '' THEN excluded.next_renewal_at ELSE subscriptions.next_renewal_at END,
                    source_message_id = excluded.source_message_id,
                    updated_at = excluded.updated_at
                """,
                (
                    service,
                    domain,
                    classification.amount,
                    classification.currency,
                    classification.billing_cycle or "monthly",
                    now_iso[:10],
                    classification.next_renewal_iso,
                    msg.message_id,
                    now_iso,
                ),
            )
            row = conn.execute(
                "SELECT * FROM subscriptions WHERE LOWER(service_name)=LOWER(?) AND LOWER(sender_domain)=LOWER(?)",
                (service, domain),
            ).fetchone()
            return dict(row) if row else None

    def list_subscriptions(self, active_only: bool = True) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            if active_only:
                rows = conn.execute(
                    "SELECT * FROM subscriptions WHERE status = 'active' ORDER BY next_renewal_at ASC, service_name ASC"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM subscriptions ORDER BY status ASC, service_name ASC"
                ).fetchall()
            return [dict(r) for r in rows]

    def upcoming_renewals(self, within_days: int = 14) -> List[Dict[str, Any]]:
        cutoff = (datetime.now(timezone.utc) + timedelta(days=within_days)).strftime("%Y-%m-%d")
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM subscriptions
                WHERE status = 'active'
                  AND next_renewal_at != ''
                  AND next_renewal_at >= ?
                  AND next_renewal_at <= ?
                ORDER BY next_renewal_at ASC
                """,
                (today, cutoff),
            ).fetchall()
            return [dict(r) for r in rows]

    def spend_summary(self) -> Dict[str, Dict[str, float]]:
        """Returns normalized monthly & annual spend grouped by currency."""
        totals: Dict[str, Dict[str, float]] = {}
        for sub in self.list_subscriptions(active_only=True):
            amt = sub.get("amount")
            cur = sub.get("currency") or "UNKNOWN"
            if amt is None:
                continue
            cycle = (sub.get("billing_cycle") or "monthly").lower()
            if cycle == "yearly":
                monthly = amt / 12.0
            elif cycle == "weekly":
                monthly = amt * 52.0 / 12.0
            else:
                monthly = amt
            bucket = totals.setdefault(cur, {"monthly": 0.0, "yearly": 0.0})
            bucket["monthly"] = round(bucket["monthly"] + monthly, 2)
            bucket["yearly"] = round(bucket["monthly"] * 12.0, 2)
        return totals

    def set_status(self, service_name: str, status: str = "cancelled") -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE subscriptions SET status = ?, updated_at = ? WHERE LOWER(service_name) = LOWER(?)",
                (status, datetime.now(timezone.utc).isoformat(), service_name),
            )
            return cur.rowcount > 0


def _decode_gmail_body(payload: Dict[str, Any]) -> str:
    """Extracts plain-text body from a Gmail API message payload."""
    if not payload:
        return ""
    mime = payload.get("mimeType", "")
    body_data = (payload.get("body") or {}).get("data")
    if mime == "text/plain" and body_data:
        padded = body_data + "=" * (-len(body_data) % 4)
        return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", errors="replace")
    for part in payload.get("parts") or []:
        text = _decode_gmail_body(part)
        if text:
            return text
    if body_data:
        padded = body_data + "=" * (-len(body_data) % 4)
        return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", errors="replace")
    return ""


class GmailCalendarAssistant:
    """High-level personal Gmail + Calendar assistant using Desktop App OAuth."""

    def __init__(
        self,
        oauth_client: Optional[GoogleDesktopOAuthClient] = None,
        tracker: Optional[SubscriptionTracker] = None,
        trust_guard: Optional[TrustGuard] = None,
        http_get: Callable[..., requests.Response] = requests.get,
        http_post: Callable[..., requests.Response] = requests.post,
    ):
        self.oauth = oauth_client or GoogleDesktopOAuthClient()
        self.tracker = tracker or SubscriptionTracker()
        self.trust_guard = trust_guard or get_trust_guard()
        self._http_get = http_get
        self._http_post = http_post
        self._pending_events: Dict[str, Dict[str, Any]] = {}

    def _headers(self) -> Dict[str, str]:
        token = self.oauth.get_valid_access_token(allow_interactive=False)
        return {"Authorization": f"Bearer {token}"}

    def scan_gmail_messages(
        self,
        max_results: int = 20,
        query: str = "",
    ) -> List[Dict[str, Any]]:
        """Fetches recent Gmail messages, classifies them, and records subscriptions."""
        params: Dict[str, Any] = {"maxResults": max_results}
        if query:
            params["q"] = query
        list_resp = self._http_get(
            f"{GMAIL_API_BASE}/messages",
            headers=self._headers(),
            params=params,
            timeout=20,
        )
        list_resp.raise_for_status()
        stubs = list_resp.json().get("messages") or []

        results: List[Dict[str, Any]] = []
        for stub in stubs:
            mid = stub["id"]
            msg_resp = self._http_get(
                f"{GMAIL_API_BASE}/messages/{mid}",
                headers=self._headers(),
                params={"format": "full"},
                timeout=20,
            )
            msg_resp.raise_for_status()
            raw = msg_resp.json()
            headers_list = (raw.get("payload") or {}).get("headers") or []
            hdrs = {h.get("name", "").lower(): h.get("value", "") for h in headers_list}

            msg = EmailMessage(
                message_id=mid,
                subject=hdrs.get("subject", "(No Subject)"),
                sender=hdrs.get("from", ""),
                date_header=hdrs.get("date", ""),
                snippet=raw.get("snippet", ""),
                body_text=_decode_gmail_body(raw.get("payload") or {}),
                labels=raw.get("labelIds") or [],
            )
            cls = classify_email(msg)
            recorded = self.tracker.record_from_classification(msg, cls)
            results.append(
                {
                    "message_id": mid,
                    "subject": msg.subject,
                    "sender": msg.sender,
                    "classification": cls.to_dict(),
                    "subscription_recorded": recorded is not None,
                }
            )
        return results

    def list_upcoming_events(
        self,
        max_results: int = 10,
        calendar_id: str = "primary",
    ) -> List[Dict[str, Any]]:
        now_iso = datetime.now(timezone.utc).isoformat()
        resp = self._http_get(
            f"{CALENDAR_API_BASE}/calendars/{calendar_id}/events",
            headers=self._headers(),
            params={
                "timeMin": now_iso,
                "maxResults": max_results,
                "singleEvents": "true",
                "orderBy": "startTime",
            },
            timeout=20,
        )
        resp.raise_for_status()
        return resp.json().get("items") or []

    def propose_calendar_event(
        self,
        summary: str,
        start_iso: str,
        end_iso: str,
        description: str = "",
        location: str = "",
        calendar_id: str = "primary",
        timezone_name: str = "Asia/Kuala_Lumpur",
    ) -> Dict[str, Any]:
        """
        Stages a Google Calendar event creation behind a TrustGuard confirmation step.
        Does NOT write to Google Calendar until confirm_calendar_event(token, approved=True).
        """
        event_payload: Dict[str, Any] = {
            "summary": summary,
            "start": {"dateTime": start_iso, "timeZone": timezone_name},
            "end": {"dateTime": end_iso, "timeZone": timezone_name},
        }
        if description:
            event_payload["description"] = description
        if location:
            event_payload["location"] = location

        preview = (
            f"Create Google Calendar Event ({calendar_id}):\n"
            f"  Title: {summary}\n"
            f"  Start: {start_iso} ({timezone_name})\n"
            f"  End:   {end_iso} ({timezone_name})\n"
            f"  Location: {location or 'N/A'}"
        )
        ticket = self.trust_guard.request_red_approval(
            action_name="google_calendar_create_event",
            target=f"{calendar_id}:{summary}",
            description=f"Create Google Calendar event '{summary}'",
            diff_preview=preview,
        )
        token = ticket["token"]
        self._pending_events[token] = {
            "calendar_id": calendar_id,
            "payload": event_payload,
        }
        return {
            "status": "pending_confirmation",
            "ticket_token": token,
            "preview": preview,
            "event_payload": event_payload,
        }

    def confirm_calendar_event(
        self,
        ticket_token: str,
        approved: bool = True,
    ) -> Dict[str, Any]:
        """Resolves the confirmation ticket and creates the event only if approved."""
        pending = self._pending_events.get(ticket_token)
        if not pending:
            return {"status": "error", "detail": "Unknown or expired calendar confirmation token."}

        resolution = self.trust_guard.resolve_approval(ticket_token, approved=approved)
        self._pending_events.pop(ticket_token, None)
        if not approved:
            return {"status": "rejected", "resolution": resolution}

        cal_id = pending["calendar_id"]
        resp = self._http_post(
            f"{CALENDAR_API_BASE}/calendars/{cal_id}/events",
            headers={**self._headers(), "Content-Type": "application/json"},
            json=pending["payload"],
            timeout=20,
        )
        resp.raise_for_status()
        created = resp.json()
        return {
            "status": "created",
            "event_id": created.get("id", ""),
            "html_link": created.get("htmlLink", ""),
            "event": created,
        }
