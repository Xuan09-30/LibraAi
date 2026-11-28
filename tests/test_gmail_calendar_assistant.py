import json
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

LIBRA_ROOT = Path(__file__).resolve().parent.parent
if str(LIBRA_ROOT) not in sys.path:
    sys.path.insert(0, str(LIBRA_ROOT))

from core.google_desktop_oauth import (
    DesktopOAuthConfig,
    GoogleDesktopOAuthClient,
    load_desktop_oauth_config,
)
from core.trust_guard import TrustGuard
from tools.gmail_calendar_assistant import (
    EmailCategory,
    EmailMessage,
    GmailCalendarAssistant,
    SubscriptionTracker,
    classify_email,
)


def _mock_response(payload: dict, status_code: int = 200):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload
    resp.raise_for_status.return_value = None
    return resp


def test_load_desktop_oauth_installed_json(tmp_path):
    secret_file = tmp_path / "client_secret.json"
    secret_file.write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": "123-desktop.apps.googleusercontent.com",
                    "client_secret": "GOCSPX-secret",
                    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                }
            }
        ),
        encoding="utf-8",
    )
    cfg = load_desktop_oauth_config(client_secret_path=str(secret_file))
    assert cfg.client_id == "123-desktop.apps.googleusercontent.com"
    assert cfg.client_secret == "GOCSPX-secret"


def test_desktop_oauth_refreshes_expired_token(tmp_path):
    token_path = tmp_path / "token.json"
    token_path.write_text(
        json.dumps(
            {
                "access_token": "old-access",
                "refresh_token": "keep-refresh",
                "expires_at": time.time() - 120,
            }
        ),
        encoding="utf-8",
    )
    mock_post = MagicMock(
        return_value=_mock_response({"access_token": "new-access", "expires_in": 3600})
    )
    client = GoogleDesktopOAuthClient(
        config=DesktopOAuthConfig(client_id="cid", client_secret="csec"),
        token_path=str(token_path),
        http_post=mock_post,
    )
    token = client.get_valid_access_token(allow_interactive=False)
    assert token == "new-access"
    assert mock_post.call_count == 1
    saved = json.loads(token_path.read_text(encoding="utf-8"))
    assert saved["access_token"] == "new-access"
    assert saved["refresh_token"] == "keep-refresh"


def test_classify_subscription_and_event_and_receipt():
    sub_msg = EmailMessage(
        message_id="m1",
        subject="Your Spotify Premium monthly subscription",
        sender="Spotify Billing <no-reply@spotify.com>",
        body_text="Your recurring monthly plan of RM 15.90 will auto-renew on 2026-12-01.",
    )
    cls_sub = classify_email(sub_msg)
    assert cls_sub.category == EmailCategory.SUBSCRIPTION_BILLING
    assert cls_sub.currency == "MYR"
    assert cls_sub.amount == pytest.approx(15.90)
    assert cls_sub.billing_cycle == "monthly"
    assert cls_sub.next_renewal_iso == "2026-12-01"

    evt_msg = EmailMessage(
        message_id="m2",
        subject="Invitation: Project Libra Sync",
        sender="Alice <alice@example.com>",
        body_text="Meeting scheduled for 2026-11-25 14:30. Location: Google Meet",
    )
    cls_evt = classify_email(evt_msg)
    assert cls_evt.category == EmailCategory.CALENDAR_EVENT
    assert cls_evt.event_start_iso == "2026-11-25T14:30:00"
    assert cls_evt.event_location == "Google Meet"

    rcpt_msg = EmailMessage(
        message_id="m3",
        subject="Your order receipt #9941",
        sender="Shop <orders@shop.example>",
        body_text="Payment received: $42.00. Thank you for your purchase.",
    )
    cls_rcpt = classify_email(rcpt_msg)
    assert cls_rcpt.category == EmailCategory.RECEIPT_INVOICE
    assert cls_rcpt.amount == pytest.approx(42.00)


def test_subscription_tracker_dedup_and_summary(tmp_path):
    db_path = tmp_path / "subs.db"
    tracker = SubscriptionTracker(db_path=str(db_path))

    msg = EmailMessage(
        message_id="sub-1",
        subject="GitHub Pro subscription renewal",
        sender="GitHub <noreply@github.com>",
        body_text="Your monthly subscription of $4.00 renews on 2026-11-28.",
    )
    cls = classify_email(msg)
    rec1 = tracker.record_from_classification(msg, cls)
    rec2 = tracker.record_from_classification(msg, cls)  # duplicate message_id
    assert rec1 is not None
    assert rec2 is None

    summary = tracker.spend_summary()
    assert summary["USD"]["monthly"] == pytest.approx(4.0)
    assert summary["USD"]["yearly"] == pytest.approx(48.0)


def test_calendar_event_requires_confirmation_gate(tmp_path):
    token_path = tmp_path / "token.json"
    token_path.write_text(
        json.dumps({"access_token": "valid-tok", "expires_at": time.time() + 3600}),
        encoding="utf-8",
    )
    oauth = GoogleDesktopOAuthClient(
        config=DesktopOAuthConfig(client_id="cid", client_secret="csec"),
        token_path=str(token_path),
    )
    mock_post = MagicMock(
        return_value=_mock_response({"id": "evt-123", "htmlLink": "https://calendar.google.com/e/123"})
    )
    guard = TrustGuard(trash_dir=str(tmp_path / "trash"))
    assistant = GmailCalendarAssistant(
        oauth_client=oauth,
        tracker=SubscriptionTracker(db_path=str(tmp_path / "subs.db")),
        trust_guard=guard,
        http_post=mock_post,
    )

    # Step 1: Propose event -> MUST NOT call Calendar API yet
    proposal = assistant.propose_calendar_event(
        summary="Dentist Appointment",
        start_iso="2026-11-22T10:00:00",
        end_iso="2026-11-22T11:00:00",
        location="KL Dental",
    )
    assert proposal["status"] == "pending_confirmation"
    assert mock_post.call_count == 0

    # Step 2a: Rejecting does NOT call Calendar API
    proposal_reject = assistant.propose_calendar_event(
        summary="Cancelable Event",
        start_iso="2026-11-23T10:00:00",
        end_iso="2026-11-23T11:00:00",
    )
    rejected = assistant.confirm_calendar_event(proposal_reject["ticket_token"], approved=False)
    assert rejected["status"] == "rejected"
    assert mock_post.call_count == 0

    # Step 2b: Approving calls Calendar API POST
    created = assistant.confirm_calendar_event(proposal["ticket_token"], approved=True)
    assert created["status"] == "created"
    assert created["event_id"] == "evt-123"
    assert mock_post.call_count == 1
