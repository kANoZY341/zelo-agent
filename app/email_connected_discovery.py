"""Fixed-host Gmail and Microsoft inbox discovery for connected Core accounts."""

import asyncio

import httpx

from app.channel_contracts import derive_opaque_channel_key
from app.email_provider_discovery import (
    MAX_DISCOVERY_PAGE_BYTES,
    UntrustedEmailInboxPage,
    _items,
    _next_cursor,
    _request_url,
)
from app.email_provider_read import EmailProvider, _get, _json_object, _token


async def discover_connected_email_inbox_page(
    *,
    provider: EmailProvider,
    access_token: str,
    account_secret: bytes,
    cursor: str | None = None,
) -> UntrustedEmailInboxPage:
    """List one bounded inbox page from a fixed provider host.

    IDs remain transient and untrusted. Microsoft IDs are requested with
    ``Prefer: IdType="ImmutableId"`` for subsequent connected reads.
    """

    if type(provider) is not str or provider not in ("gmail", "microsoft"):
        raise ValueError("email_discovery_provider_invalid")
    token = _token(access_token)
    derive_opaque_channel_key(
        account_secret, channel="email", purpose="message", raw_identifier="preflight"
    )
    url = _request_url(provider, cursor)
    headers = {"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"}
    if provider == "microsoft":
        headers["Prefer"] = 'IdType="ImmutableId"'
    async with httpx.AsyncClient(
        headers=headers, follow_redirects=False, trust_env=False, timeout=10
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
