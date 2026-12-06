"""Offline Twilio voice webhook signature and conservative inbound call shape."""

import base64
import binascii
import hashlib
import hmac
import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlsplit

MAX_TWILIO_FORM_BYTES = 8192
_BAD_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})")
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}\Z", re.ASCII)
_SID_ACCOUNT = re.compile(r"AC[0-9a-fA-F]{32}\Z", re.ASCII)
_SID_CALL = re.compile(r"CA[0-9a-fA-F]{32}\Z", re.ASCII)
_E164 = re.compile(r"\+[1-9][0-9]{1,14}\Z", re.ASCII)
_STATUSES = frozenset(
    {"ringing", "in-progress", "completed", "busy", "failed", "no-answer", "canceled"}
)


@dataclass(frozen=True, repr=False)
class SignedTwilioVoiceClaim:
    """Signed Twilio form claims, not a bound or fresh phone call."""

    account_key: str
    call_key: str
    caller_key: str
    called_key: str
    event_key: str
    status: str
    provider_authenticated: bool = False
    call_bound: bool = False
    mind_admission_authority: bool = False
    transport_authority: bool = False


def _public_url(value: str) -> str:
    if type(value) is not str or not 1 <= len(value) <= 2048:
        raise ValueError("twilio_voice_url_invalid")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise ValueError("twilio_voice_url_invalid") from None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or not parsed.path.startswith("/")
        or any(ord(char) < 33 or ord(char) > 126 for char in value)
        or port is not None
    ):
        raise ValueError("twilio_voice_url_invalid")
    return value


def _form(raw_body: bytes) -> dict[str, str]:
    if type(raw_body) is not bytes or not 1 <= len(raw_body) <= MAX_TWILIO_FORM_BYTES:
        raise ValueError("twilio_voice_form_invalid")
    try:
        encoded = raw_body.decode("ascii")
        if _BAD_PERCENT.search(encoded):
            raise ValueError("twilio_voice_form_invalid")
        pairs = parse_qsl(
            encoded,
            keep_blank_values=True,
            strict_parsing=True,
            encoding="utf-8",
            errors="strict",
            max_num_fields=64,
        )
    except (UnicodeError, ValueError):
        raise ValueError("twilio_voice_form_invalid") from None
    if not pairs:
        raise ValueError("twilio_voice_form_invalid")
    result: dict[str, str] = {}
    for name, value in pairs:
        if (
            _NAME.fullmatch(name) is None
            or name in result
            or len(value.encode("utf-8")) > 1024
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
        ):
            raise ValueError("twilio_voice_form_invalid")
        result[name] = value
    return result


def verify_twilio_voice_form(
    *, public_url: str, raw_body: bytes, signature: str, auth_token: bytes
) -> dict[str, str]:
    """Verify exact configured URL and all form fields with Twilio's HMAC-SHA1."""

    public_url = _public_url(public_url)
    fields = _form(raw_body)
    if type(auth_token) is not bytes or not 1 <= len(auth_token) <= 256 or b"\x00" in auth_token:
        raise ValueError("twilio_voice_auth_token_invalid")
    if type(signature) is not str or len(signature) != 28 or not signature.isascii():
        raise ValueError("twilio_voice_signature_invalid")
    try:
        supplied = base64.b64decode(signature, validate=True)
    except binascii.Error:
        raise ValueError("twilio_voice_signature_invalid") from None
    if (
        len(supplied) != hashlib.sha1().digest_size
        or base64.b64encode(supplied).decode() != signature
    ):
        raise ValueError("twilio_voice_signature_invalid")
    material = public_url + "".join(name + fields[name] for name in sorted(fields))
    expected = hmac.new(auth_token, material.encode("utf-8"), hashlib.sha1).digest()
    if not hmac.compare_digest(supplied, expected):
        raise ValueError("twilio_voice_signature_invalid")
    return fields


def _opaque(secret: bytes, *, purpose: str, value: str) -> str:
    if type(secret) is not bytes or len(secret) < 32 or not any(secret):
        raise ValueError("twilio_voice_identity_secret_invalid")
    return hmac.new(
        secret, f"zelo-twilio-voice-v1\x00{purpose}\x00{value}".encode(), hashlib.sha256
    ).hexdigest()


def derive_twilio_account_number_keys(
    *, account_sid: str, called_number: str, identity_secret: bytes
) -> tuple[str, str]:
    """Key trusted configuration values; this does not prove account control."""

    if (
        type(account_sid) is not str
        or _SID_ACCOUNT.fullmatch(account_sid) is None
        or type(called_number) is not str
        or _E164.fullmatch(called_number) is None
    ):
        raise ValueError("twilio_voice_account_number_invalid")
    return (
        _opaque(identity_secret, purpose="account", value=account_sid),
        _opaque(identity_secret, purpose="called", value=f"{account_sid}:{called_number}"),
    )


def project_signed_twilio_voice_call(
    *,
    public_url: str,
    raw_body: bytes,
    signature: str,
    auth_token: bytes,
    identity_secret: bytes,
) -> SignedTwilioVoiceClaim:
    """Project one signed inbound E.164 call without freshness or authority."""

    if (
        type(identity_secret) is not bytes
        or len(identity_secret) < 32
        or not any(identity_secret)
        or (type(auth_token) is bytes and hmac.compare_digest(identity_secret, auth_token))
    ):
        raise ValueError("twilio_voice_identity_secret_invalid")
    fields = verify_twilio_voice_form(
        public_url=public_url, raw_body=raw_body, signature=signature, auth_token=auth_token
    )
    account = fields.get("AccountSid")
    call = fields.get("CallSid")
    caller = fields.get("From")
    called = fields.get("To")
    status = fields.get("CallStatus")
    if (
        type(account) is not str
        or _SID_ACCOUNT.fullmatch(account) is None
        or type(call) is not str
        or _SID_CALL.fullmatch(call) is None
        or type(caller) is not str
        or _E164.fullmatch(caller) is None
        or type(called) is not str
        or _E164.fullmatch(called) is None
        or fields.get("Direction") != "inbound"
        or status not in _STATUSES
    ):
        raise ValueError("twilio_voice_call_shape_invalid")
    account_key, called_key = derive_twilio_account_number_keys(
        account_sid=account, called_number=called, identity_secret=identity_secret
    )
    return SignedTwilioVoiceClaim(
        account_key=account_key,
        call_key=_opaque(identity_secret, purpose="call", value=f"{account}:{call}"),
        caller_key=_opaque(identity_secret, purpose="caller", value=f"{account}:{caller}"),
        called_key=called_key,
        event_key=_opaque(
            identity_secret,
            purpose="event",
            value=hashlib.sha256(public_url.encode("ascii") + b"\x00" + raw_body).hexdigest(),
        ),
        status=status,
    )
