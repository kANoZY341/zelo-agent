"""Inert Gmail and Graph MIME reply request projections."""

import base64
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage
from email.utils import format_datetime

from app.channel_contracts import CHANNEL_TEXT_BYTES
from app.email_mailbox_identity import _address
from app.email_provider_read import EmailProvider, _identifier
from app.email_text_message import MAX_EMAIL_MESSAGE_BYTES
from app.email_thread_hints import _message_id, _references

MAX_EMAIL_SUBJECT_BYTES = 512


@dataclass(frozen=True, repr=False)
class UntrustedEmailSendProjection:
    """Request bytes for review; no approved intent or provider authority."""

    provider: EmailProvider
    url: str
    content_type: str
    body: bytes
    send_authority: bool = field(default=False, init=False)
    delivery_authority: bool = field(default=False, init=False)


def project_untrusted_email_reply(
    *,
    provider: EmailProvider,
    sender: str,
    recipient: str,
    subject: str,
    text: str,
    message_id: str,
    parent_message_id: str,
    sent_at: datetime,
    references: str | None = None,
    gmail_thread_id: str | None = None,
) -> UntrustedEmailSendProjection:
    """Build a single-recipient plain-text reply without making a request.

    Caller-supplied identities and ancestry are syntactic inputs only. A future
    sender must bind them to an approved exact reply, selected mailbox and
    verified thread before spending a durable one-use send claim.
    """

    if type(provider) is not str or provider not in ("gmail", "microsoft"):
        raise ValueError("email_send_provider_invalid")
    sender = _address(sender)
    recipient = _address(recipient)
    current = _message_id(message_id)
    parent = _message_id(parent_message_id)
    ancestors = _references(references) if references is not None else (parent,)
    if current == parent or current in ancestors or not ancestors or ancestors[-1] != parent:
        raise ValueError("email_send_ancestry_invalid")
    if type(subject) is not str:
        raise ValueError("email_send_subject_invalid")
    try:
        subject_size = len(subject.encode("utf-8"))
    except UnicodeError:
        raise ValueError("email_send_subject_invalid") from None
    if (
        not subject
        or subject_size > MAX_EMAIL_SUBJECT_BYTES
        or any(ord(character) < 32 or ord(character) == 127 for character in subject)
    ):
        raise ValueError("email_send_subject_invalid")
    if type(text) is not str:
        raise ValueError("email_send_text_invalid")
    try:
        text_size = len(text.encode("utf-8"))
    except UnicodeError:
        raise ValueError("email_send_text_invalid") from None
    if (
        not text.strip()
        or "\x00" in text
        or text_size > CHANNEL_TEXT_BYTES
    ):
        raise ValueError("email_send_text_invalid")
    if (
        type(sent_at) is not datetime
        or sent_at.tzinfo is None
        or sent_at.utcoffset() is None
    ):
        raise ValueError("email_send_date_invalid")
    try:
        date_header = format_datetime(sent_at.astimezone(UTC), usegmt=True)
    except (OverflowError, ValueError):
        raise ValueError("email_send_date_invalid") from None
    if provider == "gmail":
        thread_id = _identifier(gmail_thread_id)
    elif gmail_thread_id is not None:
        raise ValueError("email_send_thread_invalid")

    message = EmailMessage(policy=policy.SMTP)
    message["From"] = sender
    message["To"] = recipient
    message["Date"] = date_header
    message["Subject"] = subject
    message["Message-ID"] = current
    message["In-Reply-To"] = parent
    message["References"] = " ".join(ancestors)
    message.set_content(text, subtype="plain", charset="utf-8")
    raw = message.as_bytes()
    if len(raw) > MAX_EMAIL_MESSAGE_BYTES:
        raise ValueError("email_send_message_size_invalid")

    if provider == "gmail":
        body = json.dumps(
            {
                "raw": base64.urlsafe_b64encode(raw).decode("ascii").rstrip("="),
                "threadId": thread_id,
            },
            separators=(",", ":"),
        ).encode("ascii")
        return UntrustedEmailSendProjection(
            provider=provider,
            url="https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
            content_type="application/json",
            body=body,
        )
    return UntrustedEmailSendProjection(
        provider=provider,
        url="https://graph.microsoft.com/v1.0/me/sendMail",
        content_type="text/plain",
        body=base64.b64encode(raw),
    )
