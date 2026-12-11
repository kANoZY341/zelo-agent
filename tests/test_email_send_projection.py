"""Inert Gmail and Graph request shapes for one bounded email reply."""

import base64
import json
from datetime import UTC, datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser

import pytest

from app.email_send_projection import project_untrusted_email_reply


def _reply(provider: str, **changes):
    arguments = dict(
        provider=provider,
        sender="zelo@example.com",
        recipient="ahmad@example.net",
        subject="Re: Friday plan",
        text="The plan is ready.\n",
        message_id="<reply@example.com>",
        parent_message_id="<inbound@example.net>",
        sent_at=datetime(2026, 12, 11, 9, 30, tzinfo=UTC),
        references="<earlier@example.net> <inbound@example.net>",
        gmail_thread_id="thread-123" if provider == "gmail" else None,
    )
    arguments.update(changes)
    return project_untrusted_email_reply(**arguments)


@pytest.mark.parametrize("provider", ["gmail", "microsoft"])
def test_project_reply_has_one_recipient_and_thread_headers(provider):
    projection = _reply(provider)
    assert not projection.send_authority
    assert not projection.delivery_authority
    if provider == "gmail":
        assert projection.url == "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
        assert projection.content_type == "application/json"
        payload = json.loads(projection.body)
        assert set(payload) == {"raw", "threadId"}
        assert payload["threadId"] == "thread-123"
        raw = base64.urlsafe_b64decode(payload["raw"] + "=" * (-len(payload["raw"]) % 4))
    else:
        assert projection.url == "https://graph.microsoft.com/v1.0/me/sendMail"
        assert projection.content_type == "text/plain"
        raw = base64.b64decode(projection.body, validate=True)
    message = BytesParser(policy=policy.default).parsebytes(raw)
    assert message["From"] == "zelo@example.com"
    assert message["To"] == "ahmad@example.net"
    assert message["Date"].datetime == datetime(2026, 12, 11, 9, 30, tzinfo=UTC)
    assert message["Subject"] == "Re: Friday plan"
    assert message["Message-ID"] == "<reply@example.com>"
    assert message["In-Reply-To"] == "<inbound@example.net>"
    assert message["References"] == "<earlier@example.net> <inbound@example.net>"
    assert message.get_content() == "The plan is ready.\r\n"
    assert message.get_content_type() == "text/plain"
    assert not message.defects


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"sender": "zelo@example.com\r\nBcc: other@example.net"}, "address_invalid"),
        ({"subject": "Plan\r\nBcc: other@example.net"}, "subject_invalid"),
        ({"subject": "\ud800"}, "subject_invalid"),
        ({"text": "x" * 16385}, "text_invalid"),
        ({"text": "\ud800"}, "text_invalid"),
        ({"message_id": "<inbound@example.net>"}, "ancestry_invalid"),
        ({"references": "<other@example.net>"}, "ancestry_invalid"),
        ({"sent_at": datetime(2026, 12, 11)}, "date_invalid"),
        ({"sent_at": datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=14)))}, "date_invalid"),
    ],
)
def test_invalid_reply_input_is_refused(change, reason):
    with pytest.raises(ValueError, match=reason):
        _reply("gmail", **change)


def test_provider_specific_thread_id_is_required_only_for_gmail():
    with pytest.raises(ValueError, match="identifier_invalid"):
        _reply("gmail", gmail_thread_id=None)
    with pytest.raises(ValueError, match="thread_invalid"):
        _reply("microsoft", gmail_thread_id="thread-123")


def test_send_projection_normalizes_address_domains():
    payload = json.loads(
        _reply("gmail", sender="Zelo@EXAMPLE.COM", recipient="ahmad@EXAMPLE.NET").body
    )
    raw = base64.urlsafe_b64decode(payload["raw"] + "=" * (-len(payload["raw"]) % 4))
    message = BytesParser(policy=policy.default).parsebytes(raw)
    assert message["From"] == "Zelo@example.com"
    assert message["To"] == "ahmad@example.net"
