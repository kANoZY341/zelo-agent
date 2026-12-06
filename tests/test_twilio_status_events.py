"""Call-progress callbacks stay signed, bounded, opaque and non-authoritative."""

import base64
import hashlib
import hmac
from datetime import UTC, datetime
from urllib.parse import urlencode

import pytest

from app.twilio_status_events import project_signed_twilio_status_callback
from app.twilio_voice_shape import project_signed_twilio_voice_call

URL = "https://example.com/zelo/call-status"
TOKEN = b"offline-test-token"
IDENTITY = b"i" * 32
FIELDS = {
    "AccountSid": "AC" + "a" * 32,
    "CallSid": "CA" + "b" * 32,
    "From": "+14158675310",
    "To": "+18005551212",
    "Direction": "inbound",
    "CallStatus": "ringing",
    "CallbackSource": "call-progress-events",
    "SequenceNumber": "0",
    "Timestamp": "Sun, 06 Dec 2026 12:00:00 +0000",
}


def signed(fields=FIELDS):
    body = urlencode(fields).encode("ascii")
    material = URL + "".join(name + fields[name] for name in sorted(fields))
    signature = base64.b64encode(hmac.new(TOKEN, material.encode(), hashlib.sha1).digest())
    return body, signature.decode("ascii")


def project(fields=FIELDS):
    body, signature = signed(fields)
    return project_signed_twilio_status_callback(
        public_url=URL,
        raw_body=body,
        signature=signature,
        auth_token=TOKEN,
        identity_secret=IDENTITY,
    )


def test_signed_progress_is_opaque_and_not_a_call_state():
    event = project()
    body, signature = signed()
    call = project_signed_twilio_voice_call(
        public_url=URL,
        raw_body=body,
        signature=signature,
        auth_token=TOKEN,
        identity_secret=IDENTITY,
    )
    assert (event.account_key, event.call_key, event.called_key, event.event_key) == (
        call.account_key,
        call.call_key,
        call.called_key,
        call.event_key,
    )
    assert event.sequence_number == 0 and event.status == "ringing"
    assert event.provider_timestamp == datetime(2026, 12, 6, 12, tzinfo=UTC)
    assert len(event.auth_token_identity) == 64
    assert not event.provider_authenticated and not event.call_bound
    assert not event.call_state_authority
    assert FIELDS["From"] not in repr(event)
    assert TOKEN.decode() not in repr(event)


def test_out_of_order_sequences_are_claims_only():
    later = project({**FIELDS, "SequenceNumber": "2", "CallStatus": "completed"})
    earlier = project({**FIELDS, "SequenceNumber": "1", "CallStatus": "in-progress"})
    assert later.call_key == earlier.call_key
    assert later.sequence_number == 2 and earlier.sequence_number == 1
    assert not later.call_state_authority and not earlier.call_state_authority


@pytest.mark.parametrize(
    "changes",
    [
        {"CallbackSource": "other"},
        {"CallbackSource": ""},
        {"SequenceNumber": "-1"},
        {"SequenceNumber": "01"},
        {"SequenceNumber": "10000000"},
        {"Timestamp": "yesterday"},
        {"Timestamp": "Sun, 06 Dec 2026 12:00:00 -0500"},
        {"Timestamp": "Sun, 06 Dec 2026 12:00:00 -0000"},
        {"Timestamp": "Mon, 06 Dec 2026 12:00:00 +0000"},
        {"Timestamp": "Sun, 06 Dec 2026 12:00:00 +0000 extra"},
        {"Timestamp": "Mon, 01 Jan 0001 00:00:00 +0000"},
        {"Timestamp": "Sun, 31 Dec 1899 23:59:59 +0000"},
        {"Direction": "outbound-api"},
    ],
)
def test_invalid_progress_shape_refused(changes):
    with pytest.raises(ValueError):
        project({**FIELDS, **changes})


def test_changed_body_with_old_signature_refused():
    body, signature = signed()
    changed = body.replace(b"SequenceNumber=0", b"SequenceNumber=1")
    with pytest.raises(ValueError, match="twilio_voice_signature_invalid"):
        project_signed_twilio_status_callback(
            public_url=URL,
            raw_body=changed,
            signature=signature,
            auth_token=TOKEN,
            identity_secret=IDENTITY,
        )
