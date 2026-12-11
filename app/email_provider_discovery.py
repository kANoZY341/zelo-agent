"""Private mock-only Gmail and Graph inbox page discovery."""

import asyncio
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, quote, urlsplit

import httpx

from app.channel_contracts import derive_opaque_channel_key
from app.email_provider_read import EmailProvider, _get, _identifier, _json_object, _token

MAX_DISCOVERY_PAGE_BYTES = 64 * 1024
MAX_DISCOVERY_ITEMS = 50
_GRAPH_PATH = "/v1.0/me/mailFolders/inbox/messages"
_GRAPH_BASE = f"https://graph.microsoft.com{_GRAPH_PATH}"
_GMAIL_BASE = "https://gmail.googleapis.com/gmail/v1/users/me/messages"


@dataclass(frozen=True, repr=False)
class UntrustedEmailMessageRef:
    """Raw IDs are transient read inputs, never selected mailbox evidence."""

    provider_message_id: str = field(repr=False)
    provider_thread_id: str = field(repr=False)
    provider_message_key: str
    provider_thread_key: str


@dataclass(frozen=True, repr=False)
class UntrustedEmailInboxPage:
    """One bounded page of supplied provider IDs, without mailbox authority."""

    provider: EmailProvider
    messages: tuple[UntrustedEmailMessageRef, ...]
    next_cursor: str | None = field(repr=False)
    provider_authenticated: bool = field(default=False, init=False)
    selected_account_bound: bool = field(default=False, init=False)
    thread_verified: bool = field(default=False, init=False)
    mind_admission_authority: bool = field(default=False, init=False)
    delivery_authority: bool = field(default=False, init=False)


def _graph_url(value: str) -> str:
    if (
        type(value) is not str
        or not 1 <= len(value) <= 4096
        or not value.isascii()
        or any(ord(character) < 33 or ord(character) > 126 for character in value)
    ):
        raise ValueError("email_discovery_cursor_invalid")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise ValueError("email_discovery_cursor_invalid") from None
    if (
        parsed.scheme != "https"
        or parsed.hostname != "graph.microsoft.com"
        or port is not None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or parsed.path != _GRAPH_PATH
        or not parsed.query
    ):
        raise ValueError("email_discovery_cursor_invalid")
    try:
        query = parse_qsl(
            parsed.query,
            keep_blank_values=True,
            strict_parsing=True,
            encoding="utf-8",
            errors="strict",
            max_num_fields=8,
        )
    except (UnicodeError, ValueError):
        raise ValueError("email_discovery_cursor_invalid") from None
    values = dict(query)
    if (
        len(values) != len(query)
        or not set(values) <= {"$select", "$top", "$skip", "$skiptoken"}
        or len({"$skip", "$skiptoken"} & set(values)) != 1
        or values.get("$select") != "id,conversationId"
        or values.get("$top") != "50"
        or (
            "$skip" in values and (not values["$skip"].isascii() or not values["$skip"].isdecimal())
        )
        or any(not item for item in values.values())
    ):
        raise ValueError("email_discovery_cursor_invalid")
    return value


def _gmail_cursor(value: str) -> str:
    if (
        type(value) is not str
        or not 1 <= len(value) <= 2048
        or not value.isascii()
        or any(ord(character) < 33 or ord(character) > 126 for character in value)
    ):
        raise ValueError("email_discovery_cursor_invalid")
    return value


def _request_url(provider: EmailProvider, cursor: str | None) -> str:
    if provider == "gmail":
        if cursor is None:
            return _GMAIL_BASE + "?labelIds=INBOX&maxResults=50"
        return (
            _GMAIL_BASE
            + "?labelIds=INBOX&maxResults=50&pageToken="
            + quote(_gmail_cursor(cursor), safe="")
        )
    if cursor is None:
        return _GRAPH_BASE + "?$select=id,conversationId&$top=50"
    return _graph_url(cursor)


def _items(
    value: dict[str, object], *, provider: EmailProvider, account_secret: bytes
) -> tuple[UntrustedEmailMessageRef, ...]:
    if "error" in value:
        raise ValueError("email_discovery_response_invalid")
    raw = value.get("messages", []) if provider == "gmail" else value.get("value")
    if type(raw) is not list or len(raw) > MAX_DISCOVERY_ITEMS:
        raise ValueError("email_discovery_response_invalid")
    result: list[UntrustedEmailMessageRef] = []
    seen: set[str] = set()
    for item in raw:
        if type(item) is not dict:
            raise ValueError("email_discovery_response_invalid")
        message_id = _identifier(item.get("id"))
        thread_id = _identifier(item.get("threadId" if provider == "gmail" else "conversationId"))
        if message_id in seen:
            raise ValueError("email_discovery_response_invalid")
        seen.add(message_id)
        result.append(
            UntrustedEmailMessageRef(
                provider_message_id=message_id,
                provider_thread_id=thread_id,
                provider_message_key=derive_opaque_channel_key(
                    account_secret,
                    channel="email",
                    purpose="message",
                    raw_identifier=f"{provider}:{message_id}",
                ),
                provider_thread_key=derive_opaque_channel_key(
                    account_secret,
                    channel="email",
                    purpose="thread",
                    raw_identifier=f"{provider}:{thread_id}",
                ),
            )
        )
    return tuple(result)


def _next_cursor(value: dict[str, object], provider: EmailProvider) -> str | None:
    field_name = "nextPageToken" if provider == "gmail" else "@odata.nextLink"
    if field_name not in value:
        return None
    cursor = value.get(field_name)
    if cursor is None:
        raise ValueError("email_discovery_cursor_invalid")
    if provider == "gmail":
        return _gmail_cursor(cursor)
    return _graph_url(cursor)


async def discover_untrusted_email_inbox_page(
    *,
    provider: EmailProvider,
    access_token: str,
    account_secret: bytes,
    transport: httpx.MockTransport,
    cursor: str | None = None,
) -> UntrustedEmailInboxPage:
    """Read one fixed-host inbox page; never authenticate or select a mailbox."""

    if type(provider) is not str or provider not in ("gmail", "microsoft"):
        raise ValueError("email_discovery_provider_invalid")
    access_token = _token(access_token)
    if type(transport) is not httpx.MockTransport:
        raise ValueError("email_discovery_transport_invalid")
    derive_opaque_channel_key(
        account_secret, channel="email", purpose="message", raw_identifier="preflight"
    )
    url = _request_url(provider, cursor)
    headers = {"Authorization": f"Bearer {access_token}", "Accept-Encoding": "identity"}
    if provider == "microsoft":
        headers["Prefer"] = 'IdType="ImmutableId"'
    async with httpx.AsyncClient(
        transport=transport, headers=headers, follow_redirects=False, trust_env=False
    ) as client:
        async with asyncio.timeout(10):
            raw = await _get(client, url, limit=MAX_DISCOVERY_PAGE_BYTES)
    value = _json_object(raw)
    messages = _items(value, provider=provider, account_secret=account_secret)
    next_cursor = _next_cursor(value, provider)
    if not messages and next_cursor is not None:
        raise ValueError("email_discovery_response_invalid")
    return UntrustedEmailInboxPage(
        provider=provider,
        messages=messages,
        next_cursor=next_cursor,
    )
