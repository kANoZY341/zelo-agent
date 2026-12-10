"""Private mock-only Gmail and Graph mailbox identity read candidate."""

import asyncio
import re
from dataclasses import dataclass, field

import httpx

from app.channel_contracts import derive_opaque_channel_key
from app.email_provider_read import EmailProvider, _get, _identifier, _json_object, _token

_ADDRESS = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\Z", re.ASCII)


def _address(value: object) -> str:
    if type(value) is not str or not 3 <= len(value) <= 254 or _ADDRESS.fullmatch(value) is None:
        raise ValueError("email_mailbox_address_invalid")
    local, domain = value.split("@", 1)
    labels = domain.split(".")
    if (
        local.startswith(".")
        or local.endswith(".")
        or ".." in local
        or len(labels) < 2
        or any(
            not 1 <= len(label) <= 63 or label.startswith("-") or label.endswith("-")
            for label in labels
        )
    ):
        raise ValueError("email_mailbox_address_invalid")
    return value


@dataclass(frozen=True, repr=False)
class UntrustedEmailMailboxIdentity:
    """Supplied profile facts, not verified OAuth account ownership."""

    provider: EmailProvider
    account_key: str
    address_key: str
    provider_authenticated: bool = field(default=False, init=False)
    selected_account_bound: bool = field(default=False, init=False)
    mailbox_authority: bool = field(default=False, init=False)
    send_authority: bool = field(default=False, init=False)


async def read_untrusted_email_mailbox_identity(
    *,
    provider: EmailProvider,
    access_token: str,
    account_secret: bytes,
    transport: httpx.MockTransport,
) -> UntrustedEmailMailboxIdentity:
    """Read one fixed-host profile through an injected mock, without authority."""

    if type(provider) is not str or provider not in ("gmail", "microsoft"):
        raise ValueError("email_mailbox_provider_invalid")
    access_token = _token(access_token)
    if type(transport) is not httpx.MockTransport:
        raise ValueError("email_mailbox_transport_invalid")
    derive_opaque_channel_key(
        account_secret, channel="email", purpose="account", raw_identifier="preflight"
    )
    url = (
        "https://gmail.googleapis.com/gmail/v1/users/me/profile"
        if provider == "gmail"
        else "https://graph.microsoft.com/v1.0/me?$select=id,mail"
    )
    async with httpx.AsyncClient(
        transport=transport,
        headers={"Authorization": f"Bearer {access_token}", "Accept-Encoding": "identity"},
        follow_redirects=False,
        trust_env=False,
    ) as client:
        async with asyncio.timeout(10):
            raw = await _get(client, url, limit=8192)
    value = _json_object(raw)
    if "error" in value:
        raise ValueError("email_mailbox_response_invalid")
    if provider == "gmail":
        address = _address(value.get("emailAddress"))
        identifier = address
    else:
        identifier = _identifier(value.get("id"))
        address = _address(value.get("mail"))
    return UntrustedEmailMailboxIdentity(
        provider=provider,
        account_key=derive_opaque_channel_key(
            account_secret,
            channel="email",
            purpose="account",
            raw_identifier=f"{provider}:{identifier}",
        ),
        address_key=derive_opaque_channel_key(
            account_secret,
            channel="email",
            purpose="recipient",
            raw_identifier=f"{provider}:{address}",
        ),
    )
