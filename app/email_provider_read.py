"""Private mock-only Gmail and Microsoft Graph email read candidates."""

import asyncio
import base64
import binascii
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import quote

import httpx

from app.channel_contracts import derive_opaque_channel_key
from app.email_text_message import MAX_EMAIL_MESSAGE_BYTES, parse_untrusted_email_text
from app.email_thread_hints import UntrustedEmailThreadHints, project_email_thread_hints

EmailProvider = Literal["gmail", "microsoft"]
MAX_PROVIDER_METADATA_BYTES = 384 * 1024
_ID = re.compile(r"[!-~]{1,502}\Z", re.ASCII)
_BASE64URL = re.compile(r"[A-Za-z0-9_-]+={0,2}\Z", re.ASCII)


@dataclass(frozen=True, repr=False)
class UntrustedProviderEmail:
    """Bounded provider response shape, without selected-account authority."""

    text: str
    hints: UntrustedEmailThreadHints
    sender_key: str
    provider_message_key: str
    provider_thread_key: str
    provider_received_at: datetime
    provider_authenticated: bool = False
    thread_verified: bool = False
    mind_admission_authority: bool = False
    delivery_authority: bool = False


def _identifier(value: str) -> str:
    if type(value) is not str or _ID.fullmatch(value) is None or value in (".", ".."):
        raise ValueError("email_provider_identifier_invalid")
    return value


def _token(value: str) -> str:
    if (
        type(value) is not str
        or not 1 <= len(value) <= 8192
        or not value.isascii()
        or any(character.isspace() or ord(character) < 33 for character in value)
    ):
        raise ValueError("email_provider_token_invalid")
    return value


async def _get(client: httpx.AsyncClient, url: str, *, limit: int) -> bytes:
    try:
        async with client.stream("GET", url) as response:
            if (
                response.status_code != 200
                or response.headers.get("content-encoding", "identity").strip().lower()
                != "identity"
            ):
                raise ValueError("email_provider_response_invalid")
            length = response.headers.get("content-length")
            if length is not None and (
                len(length) > 10
                or not length.isascii()
                or not length.isdecimal()
                or int(length) > limit
            ):
                raise ValueError("email_provider_response_invalid")
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes(chunk_size=8192):
                size += len(chunk)
                if size > limit:
                    raise ValueError("email_provider_response_invalid")
                chunks.append(chunk)
            if size == 0:
                raise ValueError("email_provider_response_invalid")
            return b"".join(chunks)
    except httpx.HTTPError:
        raise ValueError("email_provider_transport_failed") from None


def _json_object(raw: bytes) -> dict:
    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("email_provider_response_invalid")
            result[key] = value
        return result

    def invalid_constant(_value: str) -> object:
        raise ValueError("email_provider_response_invalid")

    try:
        value = json.loads(
            raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid_constant
        )
    except (RecursionError, UnicodeError, ValueError):
        raise ValueError("email_provider_response_invalid") from None
    if type(value) is not dict:
        raise ValueError("email_provider_response_invalid")
    return value


def _gmail(raw: bytes, *, requested_id: str) -> tuple[bytes, str, datetime]:
    value = _json_object(raw)
    if value.get("id") != requested_id:
        raise ValueError("email_provider_response_invalid")
    thread_id = _identifier(value.get("threadId"))
    stamp = value.get("internalDate")
    encoded = value.get("raw")
    if (
        type(stamp) is not str
        or not stamp.isascii()
        or not 1 <= len(stamp) <= 16
        or not stamp.isdecimal()
        or type(encoded) is not str
        or len(encoded) > 4 * ((MAX_EMAIL_MESSAGE_BYTES + 2) // 3)
        or _BASE64URL.fullmatch(encoded) is None
    ):
        raise ValueError("email_provider_response_invalid")
    try:
        unpadded = encoded.rstrip("=")
        message = base64.b64decode(
            unpadded + "=" * (-len(unpadded) % 4), altchars=b"-_", validate=True
        )
        received_at = datetime.fromtimestamp(int(stamp) / 1000, UTC)
    except (binascii.Error, OverflowError, ValueError):
        raise ValueError("email_provider_response_invalid") from None
    if not 1 <= len(message) <= MAX_EMAIL_MESSAGE_BYTES:
        raise ValueError("email_provider_response_invalid")
    canonical = base64.urlsafe_b64encode(message).decode("ascii")
    if encoded not in (canonical, canonical.rstrip("=")):
        raise ValueError("email_provider_response_invalid")
    return message, thread_id, received_at


def _microsoft(raw: bytes, *, requested_id: str) -> tuple[str, str, datetime]:
    value = _json_object(raw)
    if value.get("id") != requested_id:
        raise ValueError("email_provider_response_invalid")
    thread_id = _identifier(value.get("conversationId"))
    message_id = value.get("internetMessageId")
    timestamp = value.get("receivedDateTime")
    if type(message_id) is not str or type(timestamp) is not str or len(timestamp) > 64:
        raise ValueError("email_provider_response_invalid")
    try:
        received_at = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("email_provider_response_invalid") from None
    if received_at.tzinfo is None or received_at.utcoffset() is None:
        raise ValueError("email_provider_response_invalid")
    return message_id, thread_id, received_at.astimezone(UTC)


async def read_untrusted_provider_email(
    *,
    provider: EmailProvider,
    provider_message_id: str,
    access_token: str,
    account_secret: bytes,
    transport: httpx.MockTransport,
    microsoft_id_is_immutable: bool = False,
) -> UntrustedProviderEmail:
    """Read one message through an injected mock; do not authenticate a mailbox.

    Microsoft IDs must come from a list, delta, or notification path that
    requested ``Prefer: IdType="ImmutableId"``. The flag is a caller assertion,
    not evidence that the selected account or thread is trusted.
    """

    if provider not in ("gmail", "microsoft") or type(provider) is not str:
        raise ValueError("email_provider_invalid")
    if type(microsoft_id_is_immutable) is not bool or (
        microsoft_id_is_immutable != (provider == "microsoft")
    ):
        raise ValueError("email_provider_identifier_kind_invalid")
    provider_message_id = _identifier(provider_message_id)
    access_token = _token(access_token)
    if type(transport) is not httpx.MockTransport:
        raise ValueError("email_provider_transport_invalid")
    # Validate the identity secret before any mock request or parsing.
    derive_opaque_channel_key(
        account_secret, channel="email", purpose="message", raw_identifier=provider_message_id
    )
    path_id = quote(provider_message_id, safe="")
    headers = {"Authorization": f"Bearer {access_token}", "Accept-Encoding": "identity"}
    if provider == "microsoft":
        headers["Prefer"] = 'IdType="ImmutableId"'
    async with httpx.AsyncClient(
        transport=transport, headers=headers, follow_redirects=False, trust_env=False
    ) as client:
        async with asyncio.timeout(10):
            if provider == "gmail":
                raw = await _get(
                    client,
                    f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{path_id}?format=raw",
                    limit=MAX_PROVIDER_METADATA_BYTES,
                )
                message, thread_id, received_at = _gmail(raw, requested_id=provider_message_id)
            else:
                base = f"https://graph.microsoft.com/v1.0/me/messages/{path_id}"
                raw = await _get(
                    client,
                    base + "?$select=id,conversationId,internetMessageId,receivedDateTime",
                    limit=8192,
                )
                header_id, thread_id, received_at = _microsoft(
                    raw, requested_id=provider_message_id
                )
                message = await _get(client, base + "/$value", limit=MAX_EMAIL_MESSAGE_BYTES)
    parsed = parse_untrusted_email_text(message, account_secret=account_secret)
    if provider == "microsoft" and (
        project_email_thread_hints(account_secret, message_id=header_id).message_key
        != parsed.hints.message_key
    ):
        raise ValueError("email_provider_message_identity_conflict")
    return UntrustedProviderEmail(
        text=parsed.text,
        hints=parsed.hints,
        sender_key=parsed.sender_key,
        provider_message_key=derive_opaque_channel_key(
            account_secret,
            channel="email",
            purpose="message",
            raw_identifier=f"{provider}:{provider_message_id}",
        ),
        provider_thread_key=derive_opaque_channel_key(
            account_secret,
            channel="email",
            purpose="thread",
            raw_identifier=f"{provider}:{thread_id}",
        ),
        provider_received_at=received_at,
    )
