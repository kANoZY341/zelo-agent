"""Account-free protocol checks for Twilio's bidirectional Media Stream."""

import base64
import json

import pytest

from app.twilio_media_stream import TwilioMediaSession, render_twilio_stream_twiml

ACCOUNT = "AC" + "a" * 32
CALL = "CA" + "b" * 32
STREAM = "MZ" + "c" * 32
TOKEN = "t" * 43


def _wire(event: str, sequence: int | None = None, **details: object) -> bytes:
    value: dict[str, object] = {"event": event}
    if sequence is not None:
        value["sequenceNumber"] = str(sequence)
        value["streamSid"] = STREAM
        value[event] = details
    else:
        value.update(details)
    return json.dumps(value).encode()


def _start(*, token: str = TOKEN, account: str = ACCOUNT, call: str = CALL) -> bytes:
    return _wire(
        "start",
        1,
        streamSid=STREAM,
        accountSid=account,
        callSid=call,
        tracks=["inbound"],
        mediaFormat={"encoding": "audio/x-mulaw", "sampleRate": 8000, "channels": 1},
        customParameters={"zelo_session": token},
    )


def _connected() -> bytes:
    return _wire("connected", protocol="Call", version="1.0.0")


def test_twiml_requires_fixed_wss_url_and_escapes_xml():
    twiml = render_twilio_stream_twiml(
        stream_url="wss://calls.example.test/stream&x", session_token=TOKEN
    )
    assert b'<Stream url="wss://calls.example.test/stream&amp;x">' in twiml
    assert b'<Parameter name="zelo_session" value="' + TOKEN.encode() + b'"/>' in twiml
    for url in (
        "ws://calls.example.test/stream",
        "wss://user@calls.example.test/stream",
        "wss://calls.example.test:443/stream",
        "wss://calls.example.test/stream?x=1",
        "wss://calls.example.test/stream#x",
    ):
        with pytest.raises(ValueError, match="twilio_stream_url_invalid"):
            render_twilio_stream_twiml(stream_url=url, session_token=TOKEN)


def test_inbound_audio_requires_bound_ordered_start_and_stop():
    session = TwilioMediaSession(account_sid=ACCOUNT, call_sid=CALL, session_token=TOKEN)
    with pytest.raises(PermissionError, match="twilio_media_not_active"):
        session.outbound_audio(b"\xff")
    assert session.accept(_connected()) is None
    assert session.accept(_start()) is None
    audio = b"\xff" * 160
    assert (
        session.accept(_wire("media", 2, track="inbound", payload=base64.b64encode(audio).decode()))
        == audio
    )
    assert json.loads(session.outbound_audio(audio)) == {
        "event": "media",
        "streamSid": STREAM,
        "media": {"payload": base64.b64encode(audio).decode()},
    }
    assert json.loads(session.clear_outbound()) == {"event": "clear", "streamSid": STREAM}
    assert session.accept(_wire("stop", 3, accountSid=ACCOUNT, callSid=CALL)) is None
    with pytest.raises(PermissionError, match="twilio_media_not_active"):
        session.clear_outbound()
    with pytest.raises(ValueError, match="twilio_media_order_invalid"):
        session.accept(_wire("media", 4, track="inbound", payload=base64.b64encode(audio).decode()))


@pytest.mark.parametrize(
    "changes", [{"token": "x" * 43}, {"account": "AC" + "d" * 32}, {"call": "CA" + "e" * 32}]
)
def test_start_must_match_authorized_session(changes):
    session = TwilioMediaSession(account_sid=ACCOUNT, call_sid=CALL, session_token=TOKEN)
    session.accept(_connected())
    with pytest.raises(PermissionError, match="twilio_media_binding_invalid"):
        session.accept(_start(**changes))


def test_replay_gap_and_non_inbound_media_refused():
    session = TwilioMediaSession(account_sid=ACCOUNT, call_sid=CALL, session_token=TOKEN)
    session.accept(_connected())
    session.accept(_start())
    with pytest.raises(ValueError, match="twilio_media_sequence_invalid"):
        session.accept(_wire("media", 3, track="inbound", payload="/w=="))
    with pytest.raises(ValueError, match="twilio_media_payload_invalid"):
        session.accept(_wire("media", 2, track="outbound", payload="/w=="))
    assert session.accept(_wire("media", 2, track="inbound", payload="/w==")) == b"\xff"
    with pytest.raises(ValueError, match="twilio_media_sequence_invalid"):
        session.accept(_wire("media", 2, track="inbound", payload="/w=="))


def test_duplicate_json_fields_and_oversize_audio_refused():
    session = TwilioMediaSession(account_sid=ACCOUNT, call_sid=CALL, session_token=TOKEN)
    with pytest.raises(ValueError, match="twilio_media_message_invalid"):
        session.accept(b'{"event":"connected","event":"media"}')
    with pytest.raises(ValueError, match="twilio_media_message_invalid"):
        session.accept(b'{"event":{}}')
    with pytest.raises(ValueError, match="twilio_media_message_invalid"):
        session.accept(b"x" * 8193)
    session.accept(_connected())
    session.accept(_start())
    with pytest.raises(ValueError, match="twilio_media_payload_invalid"):
        session.accept(
            _wire("media", 2, track="inbound", payload=base64.b64encode(b"\xff" * 4097).decode())
        )
