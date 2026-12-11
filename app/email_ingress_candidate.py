"""Private mock-only profile and message read to untrusted email envelope."""

import hashlib
from dataclasses import dataclass, field

import httpx

from app.channel_contracts import ChannelTextIngress, derive_opaque_channel_key
from app.email_mailbox_identity import (
    UntrustedEmailMailboxIdentity,
    read_untrusted_email_mailbox_identity,
)
from app.email_provider_read import (
    EmailProvider,
    _identifier,
    _token,
    read_untrusted_provider_email,
)
from app.email_thread_hints import UntrustedEmailThreadHints


@dataclass(frozen=True, repr=False)
class UntrustedEmailIngressCandidate:
    """One coherent mock read result; no selected-account or Mind authority."""

    mailbox: UntrustedEmailMailboxIdentity
    ingress: ChannelTextIngress
    hints: UntrustedEmailThreadHints
    provider_authenticated: bool = field(default=False, init=False)
    selected_account_bound: bool = field(default=False, init=False)
    thread_verified: bool = field(default=False, init=False)
    mind_admission_authority: bool = field(default=False, init=False)
    delivery_authority: bool = field(default=False, init=False)


async def read_untrusted_email_ingress_candidate(
    *,
    provider: EmailProvider,
    provider_message_id: str,
    access_token: str,
    account_secret: bytes,
    transport: httpx.MockTransport,
    microsoft_id_is_immutable: bool = False,
) -> UntrustedEmailIngressCandidate:
    """Compose fixed-host mock reads under one token and identity secret.

    The returned envelope may only be recorded as an unverified observation.
    It cannot establish OAuth ownership, selected account, sender identity,
    provider thread continuity, or permission to submit a Mind turn.
    """

    if type(provider) is not str or provider not in ("gmail", "microsoft"):
        raise ValueError("email_ingress_provider_invalid")
    if type(microsoft_id_is_immutable) is not bool or (
        microsoft_id_is_immutable != (provider == "microsoft")
    ):
        raise ValueError("email_ingress_identifier_kind_invalid")
    _identifier(provider_message_id)
    _token(access_token)
    if type(transport) is not httpx.MockTransport:
        raise ValueError("email_ingress_transport_invalid")
    derive_opaque_channel_key(
        account_secret, channel="email", purpose="account", raw_identifier="preflight"
    )

    mailbox = await read_untrusted_email_mailbox_identity(
        provider=provider,
        access_token=access_token,
        account_secret=account_secret,
        transport=transport,
    )
    message = await read_untrusted_provider_email(
        provider=provider,
        provider_message_id=provider_message_id,
        access_token=access_token,
        account_secret=account_secret,
        transport=transport,
        microsoft_id_is_immutable=microsoft_id_is_immutable,
    )
    ingress = ChannelTextIngress(
        channel="email",
        account_key=mailbox.account_key,
        sender_key=message.sender_key,
        thread_key=message.provider_thread_key,
        message_key=message.provider_message_key,
        text=message.text,
        text_sha256=hashlib.sha256(message.text.encode("utf-8")).hexdigest(),
        provider_received_at=message.provider_received_at,
    )
    return UntrustedEmailIngressCandidate(mailbox=mailbox, ingress=ingress, hints=message.hints)
