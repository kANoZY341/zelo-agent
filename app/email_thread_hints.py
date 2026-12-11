"""Conservative email Message-ID hints without mailbox or Mind authority."""

import re
from dataclasses import dataclass

from app.channel_contracts import derive_opaque_channel_key

_MESSAGE_ID = re.compile(
    r"<([A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,128})@([A-Za-z0-9.-]{1,253})>\Z",
    flags=re.ASCII,
)
MAX_EMAIL_REFERENCES = 32
MAX_EMAIL_REFERENCES_BYTES = 4096


@dataclass(frozen=True, repr=False)
class UntrustedEmailThreadHints:
    """Keyed header claims only; no verified mailbox/thread relationship."""

    message_key: str
    in_reply_to_key: str | None
    reference_keys: tuple[str, ...]
    provider_authenticated: bool = False
    thread_bound: bool = False
    mind_admission_authority: bool = False
    delivery_authority: bool = False


def _message_id(value: str) -> str:
    if type(value) is not str:
        raise ValueError("email_message_id_invalid")
    match = _MESSAGE_ID.fullmatch(value)
    if match is None:
        raise ValueError("email_message_id_invalid")
    local, domain = match.groups()
    if local.startswith(".") or local.endswith(".") or ".." in local:
        raise ValueError("email_message_id_invalid")
    if domain.startswith(".") or domain.endswith(".") or ".." in domain:
        raise ValueError("email_message_id_invalid")
    if any(
        len(label) > 63 or label.startswith("-") or label.endswith("-")
        for label in domain.split(".")
    ):
        raise ValueError("email_message_id_invalid")
    return value


def _references(value: str | None) -> tuple[str, ...]:
    if value is None:
        return ()
    if (
        type(value) is not str
        or not 1 <= len(value) <= MAX_EMAIL_REFERENCES_BYTES
        or not value.isascii()
        or any(ord(character) < 32 and character != "\t" for character in value)
        or "\x7f" in value
    ):
        raise ValueError("email_references_invalid")
    tokens = value.split()
    if not 1 <= len(tokens) <= MAX_EMAIL_REFERENCES or len(tokens) != len(set(tokens)):
        raise ValueError("email_references_invalid")
    try:
        return tuple(_message_id(token) for token in tokens)
    except ValueError:
        raise ValueError("email_references_invalid") from None


def project_email_thread_hints(
    account_secret: bytes,
    *,
    message_id: str,
    in_reply_to: str | None = None,
    references: str | None = None,
) -> UntrustedEmailThreadHints:
    """Project strict RFC-like header hints to per-account opaque message keys.

    A future authenticated provider adapter must supply an account-specific
    secret and independently verify mailbox ownership, provider thread IDs,
    replay and a selected Zelo conversation. Headers alone prove none of this.
    """

    current = _message_id(message_id)
    parent = _message_id(in_reply_to) if in_reply_to is not None else None
    ancestors = _references(references)
    if current == parent or current in ancestors:
        raise ValueError("email_thread_cycle_invalid")
    if parent is not None and ancestors and ancestors[-1] != parent:
        raise ValueError("email_references_invalid")

    def opaque(raw: str) -> str:
        return derive_opaque_channel_key(
            account_secret, channel="email", purpose="message", raw_identifier=raw
        )

    return UntrustedEmailThreadHints(
        message_key=opaque(current),
        in_reply_to_key=opaque(parent) if parent is not None else None,
        reference_keys=tuple(opaque(reference) for reference in ancestors),
    )
