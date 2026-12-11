"""A signed selected call issues one bounded media token and claims it once."""

import asyncio
import base64
import hashlib
import hmac
import json
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.auth import OperatorPrincipal
from app.models import TwilioMediaSessionClaimRecord, TwilioMediaSessionIssueRecord
from app.twilio_media_sessions import TwilioMediaSessionStore
from app.twilio_operator_accounts import TwilioOperatorAccountStore, twilio_auth_token_identity
from app.twilio_voice_shape import derive_twilio_account_number_keys

URL = "https://calls.example.test/voice"
STREAM_URL = "wss://calls.example.test/media"
AUTH_TOKEN = b"offline-test-token"
IDENTITY = b"i" * 32
ACCOUNT = "AC" + "a" * 32
CALL = "CA" + "b" * 32
STREAM = "MZ" + "c" * 32
CALLED = "+18005551212"
NOW = datetime(2026, 12, 11, 12, tzinfo=UTC)
OPERATOR = OperatorPrincipal()


def _signed(status: str = "ringing") -> tuple[bytes, str]:
    fields = {
        "AccountSid": ACCOUNT,
        "CallSid": CALL,
        "From": "+14158675310",
        "To": CALLED,
        "Direction": "inbound",
        "CallStatus": status,
    }
    body = urlencode(fields).encode()
    material = URL + "".join(name + fields[name] for name in sorted(fields))
    signature = base64.b64encode(hmac.new(AUTH_TOKEN, material.encode(), hashlib.sha1).digest())
    return body, signature.decode()


def _selected(database) -> str:
    account_key, called_key = derive_twilio_account_number_keys(
        account_sid=ACCOUNT, called_number=CALLED, identity_secret=IDENTITY
    )
    TwilioOperatorAccountStore(database).select(
        account_key=account_key,
        called_key=called_key,
        auth_token_identity=twilio_auth_token_identity(AUTH_TOKEN, IDENTITY),
        principal=OPERATOR,
    )
    return account_key


def _store(database, now=NOW):
    return TwilioMediaSessionStore(
        database, auth_token=AUTH_TOKEN, identity_secret=IDENTITY, clock=lambda: now
    )


def _issue(store, status="ringing"):
    body, signature = _signed(status)
    return store.issue(
        public_url=URL,
        stream_url=STREAM_URL,
        raw_body=body,
        signature=signature,
        principal=OPERATOR,
    )


def _connected() -> bytes:
    return b'{"event":"connected","protocol":"Call","version":"1.0.0"}'


def _start(token: str, *, account=ACCOUNT, call=CALL) -> bytes:
    return json.dumps(
        {
            "event": "start",
            "sequenceNumber": "1",
            "streamSid": STREAM,
            "start": {
                "streamSid": STREAM,
                "accountSid": account,
                "callSid": call,
                "tracks": ["inbound"],
                "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000, "channels": 1},
                "customParameters": {"zelo_session": token},
            },
        }
    ).encode()


def _token(twiml: bytes) -> str:
    match = re.search(rb'<Parameter name="zelo_session" value="([A-Za-z0-9_-]+)"/>', twiml)
    assert match is not None
    return match.group(1).decode()


def test_signed_selected_call_issues_and_claims_once(database):
    _selected(database)
    store = _store(database)
    issued = _issue(store)
    token = _token(issued.twiml)
    assert issued.expires_at == NOW + timedelta(minutes=2)
    with database.read() as session:
        row = session.get(TwilioMediaSessionIssueRecord, (issued.account_key, issued.call_key))
        assert row is not None and row.token_digest != token
        assert session.scalar(select(func.count()).select_from(TwilioMediaSessionClaimRecord)) == 0
    guard = store.claim_start(_connected(), _start(token))
    assert (
        guard.accept(
            json.dumps(
                {
                    "event": "media",
                    "sequenceNumber": "2",
                    "streamSid": STREAM,
                    "media": {"track": "inbound", "payload": "/w=="},
                }
            ).encode()
        )
        == b"\xff"
    )
    with pytest.raises(PermissionError, match="twilio_media_session_unavailable"):
        store.claim_start(_connected(), _start(token))
    with pytest.raises(PermissionError, match="twilio_media_call_replayed"):
        _issue(store)


def test_wrong_token_call_and_expiry_do_not_consume_claim(database):
    _selected(database)
    issued = _issue(_store(database))
    token = _token(issued.twiml)
    with pytest.raises(PermissionError, match="twilio_media_session_unavailable"):
        _store(database).claim_start(_connected(), _start("x" * 43))
    with pytest.raises(PermissionError, match="twilio_media_session_unavailable"):
        _store(database).claim_start(_connected(), _start(token, call="CA" + "d" * 32))
    with pytest.raises(PermissionError, match="twilio_media_session_unavailable"):
        _store(database, NOW + timedelta(minutes=2)).claim_start(_connected(), _start(token))
    out_of_order = json.loads(_start(token))
    out_of_order["sequenceNumber"] = "2"
    with pytest.raises(ValueError, match="twilio_media_start_required"):
        _store(database).claim_start(_connected(), json.dumps(out_of_order).encode())
    with pytest.raises(ValueError, match="twilio_media_start_required"):
        _store(database).claim_start(_start(token), _start(token))
    assert _store(database).claim_start(_connected(), _start(token)) is not None


def test_revocation_and_unsigned_or_terminal_call_refused(database):
    account_key = _selected(database)
    store = _store(database)
    with pytest.raises(PermissionError, match="twilio_media_call_not_active"):
        _issue(store, "completed")
    body, _ = _signed()
    with pytest.raises(ValueError, match="twilio_voice_signature_invalid"):
        store.issue(
            public_url=URL,
            stream_url=STREAM_URL,
            raw_body=body,
            signature="A" * 28,
            principal=OPERATOR,
        )
    issued = _issue(store)
    TwilioOperatorAccountStore(database).revoke(account_key=account_key, principal=OPERATOR)
    with pytest.raises(PermissionError, match="twilio_media_session_unavailable"):
        store.claim_start(_connected(), _start(_token(issued.twiml)))


def test_issue_and_claim_tables_are_append_only(database):
    _selected(database)
    issued = _issue(_store(database))
    token = _token(issued.twiml)
    _store(database).claim_start(_connected(), _start(token))
    for statement in (
        "DELETE FROM twilio_media_session_issues",
        "UPDATE twilio_media_session_issues SET token_digest='" + "a" * 64 + "'",
        "DELETE FROM twilio_media_session_claims",
        "UPDATE twilio_media_session_claims SET call_key='" + "a" * 64 + "'",
    ):
        with pytest.raises(IntegrityError):
            with database.transaction() as session:
                session.execute(text(statement))


def test_live_call_resource_gate_binds_selected_call_before_issue(database):
    account_key = _selected(database)
    seen = []

    def handler(request):
        seen.append(request)
        assert request.method == "GET"
        assert str(request.url) == (
            f"https://api.twilio.com/2010-04-01/Accounts/{ACCOUNT}/Calls/{CALL}.json"
        )
        assert request.headers["authorization"].startswith("Basic ")
        return httpx.Response(
            200,
            json={
                "sid": CALL,
                "account_sid": ACCOUNT,
                "from": "+14158675310",
                "to": CALLED,
                "direction": "inbound",
                "status": "in-progress",
            },
        )

    store = _store(database)
    body, signature = _signed()
    arguments = dict(
        public_url=URL,
        stream_url=STREAM_URL,
        raw_body=body,
        signature=signature,
        principal=OPERATOR,
        _transport=httpx.MockTransport(handler),
    )
    issued = asyncio.run(store.issue_live(**arguments))
    assert issued.account_key == account_key
    assert len(seen) == 1
    with pytest.raises(PermissionError, match="twilio_media_call_replayed"):
        asyncio.run(store.issue_live(**arguments))
    assert len(seen) == 1


def test_live_call_resource_mismatch_spends_no_issue(database):
    _selected(database)
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "sid": CALL,
                "account_sid": ACCOUNT,
                "from": "+14158675310",
                "to": "+18005550000",
                "direction": "inbound",
                "status": "in-progress",
            },
        )

    body, signature = _signed()
    with pytest.raises(PermissionError, match="twilio_call_resource_mismatch"):
        asyncio.run(
            _store(database).issue_live(
                public_url=URL,
                stream_url=STREAM_URL,
                raw_body=body,
                signature=signature,
                principal=OPERATOR,
                _transport=httpx.MockTransport(handler),
            )
        )
    assert len(seen) == 1
    with database.read() as session:
        assert session.scalar(select(func.count()).select_from(TwilioMediaSessionIssueRecord)) == 0


def test_unselected_call_never_reaches_twilio_api(database):
    seen = []
    body, signature = _signed()
    with pytest.raises(PermissionError, match="twilio_media_account_unavailable"):
        asyncio.run(
            _store(database).issue_live(
                public_url=URL,
                stream_url=STREAM_URL,
                raw_body=body,
                signature=signature,
                principal=OPERATOR,
                _transport=httpx.MockTransport(
                    lambda request: seen.append(request) or httpx.Response(200)
                ),
            )
        )
    assert seen == []
