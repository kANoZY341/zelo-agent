"""Fixed-host Gmail and Microsoft mailbox reads for a trusted Core caller."""

import asyncio
import hashlib
from dataclasses import dataclass, field
from urllib.parse import quote

import httpx

from app.channel_contracts import ChannelTextIngress, derive_opaque_channel_key
from app.email_address import email_address
from app.email_provider_read import (
    MAX_PROVIDER_METADATA_BYTES,
    EmailProvider,
    _get,
    _gmail,
    _identifier,
    _json_object,
    _microsoft,
    _token,
)
from app.email_text_message import MAX_EMAIL_MESSAGE_BYTES, parse_untrusted_email_text
from app.email_thread_hints import project_email_thread_hints


@dataclass(frozen=True, repr=False)
class ConnectedEmailIngress:
    """Provider-read facts; authority still depends on Core selection and binding."""

    ingress: ChannelTextIngress
    provider: EmailProvider
    provider_message_id: str = field(repr=False)
    provider_thread_id: str = field(repr=False)
    mailbox_address: str = field(repr=False)
    sender_address: str = field(repr=False)
    header_message_id: str = field(repr=False)
    subject: str | None = field(repr=False)
    references: str | None = field(repr=False)


async def read_connected_email_ingress(
    *,
    provider: EmailProvider,
    provider_message_id: str,
    access_token: str,
    account_secret: bytes,
    microsoft_id_is_immutable: bool = False,
) -> ConnectedEmailIngress:
    """Read profile and one message under the same token from fixed HTTPS hosts.

    The bearer token must come from Core-held account configuration. There is
    no caller-controlled URL, HTTP transport, redirect, proxy or API route.
    A successful read alone does not select a mailbox or thread for Mind.
    """

    if type(provider) is not str or provider not in ("gmail", "microsoft"):
        raise ValueError("email_connected_provider_invalid")
    if type(microsoft_id_is_immutable) is not bool or (
        microsoft_id_is_immutable != (provider == "microsoft")
    ):
        raise ValueError("email_connected_identifier_kind_invalid")
    message_id = _identifier(provider_message_id)
    token = _token(access_token)
    derive_opaque_channel_key(
        account_secret, channel="email", purpose="account", raw_identifier="preflight"
    )
    headers = {"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"}
    if provider == "microsoft":
        headers["Prefer"] = 'IdType="ImmutableId"'
    async with httpx.AsyncClient(
        headers=headers, follow_redirects=False, trust_env=False, timeout=10
    ) as client:
        async with asyncio.timeout(20):
            if provider == "gmail":
                profile_raw = await _get(
                    client, "https://gmail.googleapis.com/gmail/v1/users/me/profile", limit=8192
                )
            else:
                profile_raw = await _get(
                    client, "https://graph.microsoft.com/v1.0/me?$select=id,mail", limit=8192
                )
            profile = _json_object(profile_raw)
            if "error" in profile:
                raise ValueError("email_connected_profile_invalid")
            if provider == "gmail":
                mailbox_address = email_address(profile.get("emailAddress"))
                account_id = mailbox_address
            else:
                account_id = _identifier(profile.get("id"))
                mailbox_address = email_address(profile.get("mail"))
            account_key = derive_opaque_channel_key(
                account_secret,
                channel="email",
                purpose="account",
                raw_identifier=f"{provider}:{account_id}",
            )
            path_id = quote(message_id, safe="")
            if provider == "gmail":
                raw = await _get(
                    client,
                    f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{path_id}?format=raw",
                    limit=MAX_PROVIDER_METADATA_BYTES,
                )
                message, thread_id, received_at = _gmail(raw, requested_id=message_id)
            else:
                base = f"https://graph.microsoft.com/v1.0/me/messages/{path_id}"
                raw = await _get(
                    client,
                    base + "?$select=id,conversationId,internetMessageId,receivedDateTime",
                    limit=8192,
                )
                header_id, thread_id, received_at = _microsoft(raw, requested_id=message_id)
                message = await _get(client, base + "/$value", limit=MAX_EMAIL_MESSAGE_BYTES)
    parsed = parse_untrusted_email_text(message, account_secret=account_secret)
    if provider == "microsoft" and (
        project_email_thread_hints(account_secret, message_id=header_id).message_key
        != parsed.hints.message_key
    ):
        raise ValueError("email_connected_message_identity_conflict")
    ingress = ChannelTextIngress(
        channel="email",
        account_key=account_key,
        sender_key=parsed.sender_key,
        thread_key=derive_opaque_channel_key(
            account_secret,
            channel="email",
            purpose="thread",
            raw_identifier=f"{provider}:{thread_id}",
        ),
        message_key=derive_opaque_channel_key(
            account_secret,
            channel="email",
            purpose="message",
            raw_identifier=f"{provider}:{message_id}",
        ),
        text=parsed.text,
        text_sha256=hashlib.sha256(parsed.text.encode("utf-8")).hexdigest(),
        provider_received_at=received_at,
    )
    return ConnectedEmailIngress(
        ingress=ingress,
        provider=provider,
        provider_message_id=message_id,
        provider_thread_id=thread_id,
        mailbox_address=mailbox_address,
        sender_address=parsed.sender_address,
        header_message_id=parsed.message_id,
        subject=parsed.subject,
        references=parsed.references,
    )
