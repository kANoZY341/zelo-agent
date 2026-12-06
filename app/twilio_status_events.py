"""Signed Twilio call-progress callback shape without live call authority."""

import re
from calendar import day_abbr
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime

from app.twilio_operator_accounts import twilio_auth_token_identity
from app.twilio_voice_shape import project_signed_twilio_voice_call, verify_twilio_voice_form

_SEQUENCE = re.compile(r"0|[1-9][0-9]{0,6}\Z", re.ASCII)
_TIMESTAMP = re.compile(
    r"(Mon|Tue|Wed|Thu|Fri|Sat|Sun), "
    r"(0?[1-9]|[12][0-9]|3[01]) "
    r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) "
    r"[0-9]{4} [0-9]{2}:[0-9]{2}:[0-9]{2} \+0000\Z",
    re.ASCII,
)


@dataclass(frozen=True, repr=False)
class SignedTwilioStatusClaim:
    """An ordered event claim, not proof of an active or completed call."""

    account_key: str
    call_key: str
    called_key: str
    event_key: str
    auth_token_identity: str
    sequence_number: int
    status: str
    provider_timestamp: datetime
    provider_authenticated: bool = False
    call_bound: bool = False
    call_state_authority: bool = False


def project_signed_twilio_status_callback(
    *,
    public_url: str,
    raw_body: bytes,
    signature: str,
    auth_token: bytes,
    identity_secret: bytes,
) -> SignedTwilioStatusClaim:
    """Check signature and conservative progress fields; retain only opaque IDs.

    Twilio may deliver callbacks out of order. A later append-only ledger must
    compare sequence numbers within a bound call; this shape does not do so.
    """

    call = project_signed_twilio_voice_call(
        public_url=public_url,
        raw_body=raw_body,
        signature=signature,
        auth_token=auth_token,
        identity_secret=identity_secret,
    )
    # The call projector intentionally does not retain raw callback fields.
    # Re-verify these bounded bytes rather than expanding its public result.
    fields = verify_twilio_voice_form(
        public_url=public_url, raw_body=raw_body, signature=signature, auth_token=auth_token
    )
    sequence = fields.get("SequenceNumber")
    timestamp = fields.get("Timestamp")
    if (
        fields.get("CallbackSource") != "call-progress-events"
        or type(sequence) is not str
        or _SEQUENCE.fullmatch(sequence) is None
        or type(timestamp) is not str
        or _TIMESTAMP.fullmatch(timestamp) is None
    ):
        raise ValueError("twilio_status_callback_shape_invalid")
    try:
        provider_timestamp = parsedate_to_datetime(timestamp)
    except (IndexError, OverflowError, TypeError, ValueError):
        raise ValueError("twilio_status_callback_shape_invalid") from None
    if provider_timestamp.tzinfo is None or provider_timestamp.utcoffset() != timedelta(0):
        raise ValueError("twilio_status_callback_shape_invalid")
    if day_abbr[provider_timestamp.weekday()] != timestamp[:3]:
        raise ValueError("twilio_status_callback_shape_invalid")
    return SignedTwilioStatusClaim(
        account_key=call.account_key,
        call_key=call.call_key,
        called_key=call.called_key,
        event_key=call.event_key,
        auth_token_identity=twilio_auth_token_identity(auth_token, identity_secret),
        sequence_number=int(sequence),
        status=call.status,
        provider_timestamp=provider_timestamp.astimezone(UTC),
    )
