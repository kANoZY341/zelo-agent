"""Bounded, untrusted MIME text extraction for future email adapters."""

import re
from dataclasses import dataclass, field
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser

from app.channel_contracts import CHANNEL_TEXT_BYTES, derive_opaque_channel_key
from app.email_address import email_address
from app.email_thread_hints import UntrustedEmailThreadHints, project_email_thread_hints

MAX_EMAIL_MESSAGE_BYTES = 256 * 1024
MAX_EMAIL_PART_BYTES = 64 * 1024
MAX_EMAIL_MIME_PARTS = 64
MAX_EMAIL_MIME_DEPTH = 16
_CHARSET = re.compile(r"[A-Za-z0-9_-]{1,64}\Z", re.ASCII)
_TRANSFER_ENCODINGS = frozenset({"7bit", "8bit", "binary", "quoted-printable", "base64"})
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


@dataclass(frozen=True, repr=False)
class UntrustedEmailTextMessage:
    """Sender-controlled text and opaque thread claims; no mailbox authority."""

    text: str
    hints: UntrustedEmailThreadHints
    sender_key: str
    sender_address: str = field(repr=False)
    message_id: str = field(repr=False)
    subject: str | None = field(repr=False)
    references: str | None = field(repr=False)
    provider_authenticated: bool = False
    thread_bound: bool = False
    mind_admission_authority: bool = False
    delivery_authority: bool = False


def _header(message: EmailMessage, name: str, *, required: bool) -> str | None:
    values = message.get_all(name, [])
    if len(values) != 1:
        if not values and not required:
            return None
        raise ValueError("email_text_headers_invalid")
    header = values[0]
    if getattr(header, "defects", ()):
        raise ValueError("email_text_headers_invalid")
    value = str(header).strip()
    if not value or "\r" in value or "\n" in value or "\x00" in value:
        raise ValueError("email_text_headers_invalid")
    return value


def _sender_identity(message: EmailMessage, account_secret: bytes) -> tuple[str, str]:
    values = message.get_all("From", [])
    if len(values) != 1 or getattr(values[0], "defects", ()):
        raise ValueError("email_text_sender_invalid")
    header = values[0]
    groups = getattr(header, "groups", ())
    # The flattened addresses property ignores empty groups and a trailing comma.
    if (
        len(groups) != 1
        or groups[0].display_name is not None
        or len(getattr(header, "_parse_tree", ())) != 1
        or len(groups[0].addresses) != 1
    ):
        raise ValueError("email_text_sender_invalid")
    try:
        address = email_address(groups[0].addresses[0].addr_spec)
    except ValueError:
        raise ValueError("email_text_sender_invalid") from None
    return derive_opaque_channel_key(
        account_secret, channel="email", purpose="sender", raw_identifier=address
    ), address


def _plain_parts(message: EmailMessage) -> list[EmailMessage]:
    candidates: list[EmailMessage] = []
    stack = [(message, 0, False)]
    seen = 0
    while stack:
        part, depth, excluded = stack.pop()
        seen += 1
        if seen > MAX_EMAIL_MIME_PARTS or depth > MAX_EMAIL_MIME_DEPTH:
            raise ValueError("email_text_message_complexity_invalid")
        if part.defects or any(getattr(header, "defects", ()) for header in part.values()):
            raise ValueError("email_text_message_invalid")
        for name in ("Content-Type", "Content-Disposition", "Content-Transfer-Encoding"):
            if len(part.get_all(name, [])) > 1:
                raise ValueError("email_text_message_invalid")
        disposition = part.get_content_disposition()
        excluded = (
            excluded or disposition == "attachment" or part.get_content_maintype() == "message"
        )
        if part.is_multipart():
            stack.extend(
                (child, depth + 1, excluded) for child in reversed(list(part.iter_parts()))
            )
        elif not excluded and part.get_content_type() == "text/plain":
            candidates.append(part)
    return candidates


def _validate_quoted_printable(payload: object) -> None:
    if type(payload) is not str or not payload.isascii():
        raise ValueError("email_text_transfer_invalid")
    index = 0
    while index < len(payload):
        if payload[index] != "=":
            index += 1
        elif payload[index + 1 : index + 3] == "\r\n":
            index += 3
        elif payload[index + 1 : index + 2] == "\n":
            index += 2
        elif len(payload) - index >= 3 and all(
            char in _HEX_DIGITS for char in payload[index + 1 : index + 3]
        ):
            index += 3
        else:
            raise ValueError("email_text_transfer_invalid")


def _body(candidates: list[EmailMessage]) -> str:
    if len(candidates) != 1:
        raise ValueError("email_text_body_unsupported")
    part = candidates[0]
    transfer = str(part.get("Content-Transfer-Encoding", "7bit")).strip().lower()
    if transfer not in _TRANSFER_ENCODINGS:
        raise ValueError("email_text_transfer_invalid")
    if transfer == "quoted-printable":
        _validate_quoted_printable(part.get_payload(decode=False))
    charset = part.get_content_charset() or "us-ascii"
    if type(charset) is not str or _CHARSET.fullmatch(charset) is None:
        raise ValueError("email_text_charset_invalid")
    encoded = part.get_payload(decode=True)
    if part.defects:
        raise ValueError("email_text_message_invalid")
    if type(encoded) is not bytes or not 1 <= len(encoded) <= MAX_EMAIL_PART_BYTES:
        raise ValueError("email_text_body_invalid")
    try:
        text = encoded.decode(charset, "strict").strip()
        utf8 = text.encode("utf-8")
    except LookupError:
        raise ValueError("email_text_charset_invalid") from None
    except UnicodeError:
        raise ValueError("email_text_body_invalid") from None
    if not text or "\x00" in text or len(utf8) > CHANNEL_TEXT_BYTES:
        raise ValueError("email_text_body_invalid")
    return text


def parse_untrusted_email_text(
    raw_message: bytes, *, account_secret: bytes
) -> UntrustedEmailTextMessage:
    """Parse one bounded MIME message without trusting its headers or origin.

    A future mailbox adapter must authenticate the account, verify provider
    thread facts and bind the selected Zelo conversation before Mind admission.
    """

    if (
        type(raw_message) is not bytes
        or not 1 <= len(raw_message) <= MAX_EMAIL_MESSAGE_BYTES
        or b"\x00" in raw_message
    ):
        raise ValueError("email_text_message_size_invalid")
    try:
        message = BytesParser(policy=policy.default).parsebytes(raw_message)
        candidates = _plain_parts(message)
    except RecursionError:
        raise ValueError("email_text_message_complexity_invalid") from None
    message_id = _header(message, "Message-ID", required=True)
    in_reply_to = _header(message, "In-Reply-To", required=False)
    references = _header(message, "References", required=False)
    hints = project_email_thread_hints(
        account_secret,
        message_id=message_id,
        in_reply_to=in_reply_to,
        references=references,
    )
    sender_key, sender_address = _sender_identity(message, account_secret)
    subject = _header(message, "Subject", required=False)
    return UntrustedEmailTextMessage(
        text=_body(candidates),
        hints=hints,
        sender_key=sender_key,
        sender_address=sender_address,
        message_id=message_id,
        subject=subject,
        references=references,
    )
