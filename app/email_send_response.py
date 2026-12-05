"""Classify supplied Gmail or Graph send responses without delivery authority."""

import json
from dataclasses import dataclass
from typing import Literal

from app.channel_contracts import derive_opaque_channel_key
from app.email_provider_read import EmailProvider, _identifier

MAX_EMAIL_SEND_RESPONSE_BYTES = 8192
EmailSendOutcome = Literal["no_response", "http_failure", "invalid_success_shape", "accepted_shape"]


@dataclass(frozen=True, repr=False)
class UntrustedEmailSendResponse:
    """Supplied API response shape, not a verified send or delivery receipt."""

    provider: EmailProvider
    outcome: EmailSendOutcome
    http_status: int | None
    provider_message_key: str | None = None
    provider_thread_key: str | None = None
    provider_authenticated: bool = False
    transport_authority: bool = False
    delivery_confirmed: bool = False


def _object(raw: bytes) -> dict[str, object]:
    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("email_send_response_invalid")
            result[key] = value
        return result

    def invalid_constant(_value: str) -> object:
        raise ValueError("email_send_response_invalid")

    try:
        result = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=unique,
            parse_constant=invalid_constant,
        )
    except (RecursionError, UnicodeError, ValueError):
        raise ValueError("email_send_response_invalid") from None
    if type(result) is not dict:
        raise ValueError("email_send_response_invalid")
    return result


def classify_untrusted_email_send_response(
    *,
    provider: EmailProvider,
    http_status: int | None,
    raw_body: bytes | None,
    account_secret: bytes,
) -> UntrustedEmailSendResponse:
    """Classify bounded supplied bytes; caller must independently prove provenance.

    This function does not make a request, spend a send claim or establish
    provider acceptance. A future sender must never retry an uncertain send.
    """

    if type(provider) is not str or provider not in ("gmail", "microsoft"):
        raise ValueError("email_send_provider_invalid")
    derive_opaque_channel_key(
        account_secret, channel="email", purpose="message", raw_identifier="preflight"
    )
    if http_status is not None and (type(http_status) is not int or not 100 <= http_status <= 599):
        raise ValueError("email_send_status_invalid")
    if raw_body is not None and (
        type(raw_body) is not bytes or len(raw_body) > MAX_EMAIL_SEND_RESPONSE_BYTES
    ):
        raise ValueError("email_send_body_invalid")
    if http_status is None:
        if raw_body not in (None, b""):
            raise ValueError("email_send_body_invalid")
        return UntrustedEmailSendResponse(provider, "no_response", None)
    expected_status = 200 if provider == "gmail" else 202
    if http_status != expected_status:
        return UntrustedEmailSendResponse(provider, "http_failure", http_status)
    if provider == "microsoft":
        if raw_body not in (None, b""):
            return UntrustedEmailSendResponse(provider, "invalid_success_shape", http_status)
        return UntrustedEmailSendResponse(provider, "accepted_shape", http_status)
    try:
        value = _object(raw_body or b"")
        if "error" in value or "status" in value:
            raise ValueError("email_send_response_invalid")
        message_id = _identifier(value.get("id"))
        thread_id = _identifier(value.get("threadId"))
        message_key = derive_opaque_channel_key(
            account_secret,
            channel="email",
            purpose="message",
            raw_identifier=f"gmail:{message_id}",
        )
        thread_key = derive_opaque_channel_key(
            account_secret,
            channel="email",
            purpose="thread",
            raw_identifier=f"gmail:{thread_id}",
        )
    except ValueError:
        return UntrustedEmailSendResponse(provider, "invalid_success_shape", http_status)
    return UntrustedEmailSendResponse(
        provider,
        "accepted_shape",
        http_status,
        provider_message_key=message_key,
        provider_thread_key=thread_key,
    )
