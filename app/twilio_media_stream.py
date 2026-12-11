"""Bounded Twilio bidirectional Media Streams protocol for a bound call session.

The caller must issue a one-use session token only after verifying the signed
voice webhook and selected account. A WebSocket start message is not itself
provider authentication.
"""

import base64
import binascii
import json
import re
from dataclasses import dataclass
from html import escape
from urllib.parse import urlsplit

_SID_ACCOUNT = re.compile(r"AC[0-9a-fA-F]{32}\Z", re.ASCII)
_SID_CALL = re.compile(r"CA[0-9a-fA-F]{32}\Z", re.ASCII)
_SID_STREAM = re.compile(r"MZ[0-9a-fA-F]{32}\Z", re.ASCII)
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43,128}\Z", re.ASCII)
_SEQUENCE = re.compile(r"[1-9][0-9]{0,11}\Z", re.ASCII)
MAX_MESSAGE_BYTES = 8192
MAX_AUDIO_BYTES = 4096


def render_twilio_stream_twiml(*, stream_url: str, session_token: str) -> bytes:
    """Return a minimal TwiML response for an already authorized inbound call."""

    if type(stream_url) is not str:
        raise ValueError("twilio_stream_url_invalid")
    try:
        parsed = urlsplit(stream_url)
        port = parsed.port
    except ValueError:
        raise ValueError("twilio_stream_url_invalid") from None
    if (
        type(stream_url) is not str
        or not 1 <= len(stream_url) <= 2048
        or parsed.scheme != "wss"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or port is not None
        or parsed.query
        or parsed.fragment
        or not parsed.path.startswith("/")
        or any(ord(char) < 33 or ord(char) > 126 for char in stream_url)
    ):
        raise ValueError("twilio_stream_url_invalid")
    if type(session_token) is not str or _TOKEN.fullmatch(session_token) is None:
        raise ValueError("twilio_stream_token_invalid")
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Response><Connect><Stream url="'
        + escape(stream_url, quote=True)
        + '"><Parameter name="zelo_session" value="'
        + session_token
        + '"/></Stream></Connect></Response>'
    ).encode("utf-8")


@dataclass(frozen=True, repr=False)
class TwilioMediaEvent:
    kind: str
    sequence: int
    stream_sid: str | None = None
    account_sid: str | None = None
    call_sid: str | None = None
    session_token: str | None = None
    audio: bytes | None = None


def parse_twilio_media_event(raw: bytes) -> TwilioMediaEvent:
    """Parse one bounded wire message; audio remains transient in memory."""

    if type(raw) is not bytes or not 1 <= len(raw) <= MAX_MESSAGE_BYTES:
        raise ValueError("twilio_media_message_invalid")
    try:
        value = json.loads(raw, object_pairs_hook=_unique_object)
    except (UnicodeError, ValueError, RecursionError):
        raise ValueError("twilio_media_message_invalid") from None
    if type(value) is not dict:
        raise ValueError("twilio_media_message_invalid")
    kind = value.get("event")
    if type(kind) is not str or kind not in {"connected", "start", "media", "stop"}:
        raise ValueError("twilio_media_message_invalid")
    if kind == "connected":
        if value != {"event": "connected", "protocol": "Call", "version": "1.0.0"}:
            raise ValueError("twilio_media_message_invalid")
        return TwilioMediaEvent(kind=kind, sequence=0)
    sequence = value.get("sequenceNumber")
    if type(sequence) is not str or _SEQUENCE.fullmatch(sequence) is None:
        raise ValueError("twilio_media_message_invalid")
    field = value.get(kind)
    sid = value.get("streamSid")
    if type(field) is not dict or type(sid) is not str or _SID_STREAM.fullmatch(sid) is None:
        raise ValueError("twilio_media_message_invalid")
    if kind == "start":
        account = field.get("accountSid")
        call = field.get("callSid")
        parameters = field.get("customParameters")
        fmt = field.get("mediaFormat")
        if (
            field.get("streamSid") != sid
            or type(account) is not str
            or _SID_ACCOUNT.fullmatch(account) is None
            or type(call) is not str
            or _SID_CALL.fullmatch(call) is None
            or type(parameters) is not dict
            or set(parameters) != {"zelo_session"}
            or type(parameters["zelo_session"]) is not str
            or _TOKEN.fullmatch(parameters["zelo_session"]) is None
            or fmt != {"encoding": "audio/x-mulaw", "sampleRate": 8000, "channels": 1}
            or field.get("tracks") != ["inbound"]
        ):
            raise ValueError("twilio_media_start_invalid")
        return TwilioMediaEvent(
            kind=kind,
            sequence=int(sequence),
            stream_sid=sid,
            account_sid=account,
            call_sid=call,
            session_token=parameters["zelo_session"],
        )
    if kind == "media":
        payload = field.get("payload")
        if field.get("track") != "inbound" or type(payload) is not str or len(payload) > 5464:
            raise ValueError("twilio_media_payload_invalid")
        try:
            audio = base64.b64decode(payload, validate=True)
        except (ValueError, binascii.Error):
            raise ValueError("twilio_media_payload_invalid") from None
        if not 1 <= len(audio) <= MAX_AUDIO_BYTES or base64.b64encode(audio).decode() != payload:
            raise ValueError("twilio_media_payload_invalid")
        return TwilioMediaEvent(kind=kind, sequence=int(sequence), stream_sid=sid, audio=audio)
    if field.get("accountSid") is not None or field.get("callSid") is not None:
        # Twilio's stop event has account/call identifiers. They are checked by
        # the session state against the already bound start identifiers.
        account = field.get("accountSid")
        call = field.get("callSid")
        if (
            type(account) is not str
            or _SID_ACCOUNT.fullmatch(account) is None
            or type(call) is not str
            or _SID_CALL.fullmatch(call) is None
        ):
            raise ValueError("twilio_media_stop_invalid")
        return TwilioMediaEvent(
            kind=kind, sequence=int(sequence), stream_sid=sid, account_sid=account, call_sid=call
        )
    raise ValueError("twilio_media_stop_invalid")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("twilio_media_message_invalid")
        value[key] = item
    return value


class TwilioMediaSession:
    """Connection-local protocol guard after Core has claimed a one-use token."""

    def __init__(self, *, account_sid: str, call_sid: str, session_token: str) -> None:
        if (
            type(account_sid) is not str
            or _SID_ACCOUNT.fullmatch(account_sid) is None
            or type(call_sid) is not str
            or _SID_CALL.fullmatch(call_sid) is None
            or type(session_token) is not str
            or _TOKEN.fullmatch(session_token) is None
        ):
            raise ValueError("twilio_media_session_invalid")
        self._account_sid = account_sid
        self._call_sid = call_sid
        self._session_token = session_token
        self._stream_sid: str | None = None
        self._sequence = 0
        self._phase = "new"

    def accept(self, raw: bytes) -> bytes | None:
        """Return inbound μ-law bytes only for a current, correctly ordered stream."""

        event = parse_twilio_media_event(raw)
        if self._phase == "new" and event.kind == "connected":
            self._phase = "connected"
            return None
        if self._phase == "connected" and event.kind == "start":
            if (
                event.sequence != 1
                or event.account_sid != self._account_sid
                or event.call_sid != self._call_sid
                or event.session_token != self._session_token
            ):
                raise PermissionError("twilio_media_binding_invalid")
            self._stream_sid = event.stream_sid
            self._sequence = 1
            self._phase = "active"
            return None
        if self._phase == "active" and event.kind in {"media", "stop"}:
            if event.sequence != self._sequence + 1 or event.stream_sid != self._stream_sid:
                raise ValueError("twilio_media_sequence_invalid")
            if event.kind == "stop" and (
                event.account_sid != self._account_sid or event.call_sid != self._call_sid
            ):
                raise PermissionError("twilio_media_binding_invalid")
            self._sequence = event.sequence
            if event.kind == "stop":
                self._phase = "stopped"
            return event.audio
        raise ValueError("twilio_media_order_invalid")

    def outbound_audio(self, mulaw: bytes) -> bytes:
        """Encode one raw μ-law/8 kHz chunk for the currently bound stream."""

        if self._phase != "active" or self._stream_sid is None:
            raise PermissionError("twilio_media_not_active")
        if type(mulaw) is not bytes or not 1 <= len(mulaw) <= MAX_AUDIO_BYTES:
            raise ValueError("twilio_media_audio_invalid")
        if mulaw.startswith((b"RIFF", b"OggS", b"ID3")):
            raise ValueError("twilio_media_audio_header_invalid")
        return json.dumps(
            {
                "event": "media",
                "streamSid": self._stream_sid,
                "media": {"payload": base64.b64encode(mulaw).decode("ascii")},
            },
            separators=(",", ":"),
        ).encode("ascii")

    def clear_outbound(self) -> bytes:
        """Request Twilio to discard buffered playback on interruption."""

        if self._phase != "active" or self._stream_sid is None:
            raise PermissionError("twilio_media_not_active")
        return json.dumps(
            {"event": "clear", "streamSid": self._stream_sid}, separators=(",", ":")
        ).encode("ascii")
