"""Pure signed WhatsApp voice-note shape; no media fetch or channel authority."""

import base64
import binascii
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.whatsapp_signature import verify_whatsapp_webhook_signature
from app.whatsapp_text_events import (
    _ACCOUNT_ID,
    _MESSAGE_ID,
    _SENDER_ID,
    _object,
    _only_item,
    _provider_id,
    _reject_duplicate_keys,
    _reject_json_constant,
    _utc_claim,
)

_VOICE_MIME_TYPES = frozenset({"audio/ogg; codecs=opus", "audio/ogg;codecs=opus"})


@dataclass(frozen=True, repr=False)
class UntrustedWhatsAppVoiceNoteEvent:
    """Signed provider claims only; the media ID grants no download authority."""

    waba_id: str
    phone_number_id: str
    sender_wa_id: str
    message_id: str
    media_id: str
    media_sha256: bytes
    mime_type: str
    provider_timestamp: datetime
    provider_account_approved: bool = False
    media_download_authority: bool = False
    execution_authority: bool = False
    delivery_authority: bool = False


def _digest(value: Any) -> bytes:
    if type(value) is not str or len(value) != 44:
        raise ValueError("whatsapp_voice_note_payload_unsupported")
    try:
        decoded = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("whatsapp_voice_note_payload_unsupported") from None
    if len(decoded) != 32 or base64.b64encode(decoded).decode("ascii") != value:
        raise ValueError("whatsapp_voice_note_payload_unsupported")
    return decoded


def _extract(root: dict[str, Any]) -> UntrustedWhatsAppVoiceNoteEvent | None:
    if root.get("object") != "whatsapp_business_account":
        raise ValueError("whatsapp_voice_note_payload_unsupported")
    entry = _object(_only_item(root.get("entry")))
    waba_id = _provider_id(entry.get("id"), _ACCOUNT_ID)
    change = _object(_only_item(entry.get("changes")))
    if change.get("field") != "messages":
        raise ValueError("whatsapp_voice_note_payload_unsupported")
    value = _object(change.get("value"))
    if value.get("messaging_product") != "whatsapp":
        raise ValueError("whatsapp_voice_note_payload_unsupported")
    metadata = _object(value.get("metadata"))
    phone_number_id = _provider_id(metadata.get("phone_number_id"), _ACCOUNT_ID)

    messages = value.get("messages")
    statuses = value.get("statuses")
    if statuses is not None and (not isinstance(statuses, list) or not statuses):
        raise ValueError("whatsapp_voice_note_payload_unsupported")
    if messages is None:
        if statuses is not None:
            return None
        raise ValueError("whatsapp_voice_note_payload_unsupported")
    if statuses is not None or value.get("errors"):
        raise ValueError("whatsapp_voice_note_payload_unsupported")
    message = _object(_only_item(messages))
    if set(message) != {"from", "id", "timestamp", "type", "audio"}:
        raise ValueError("whatsapp_voice_note_payload_unsupported")
    if message.get("type") != "audio":
        raise ValueError("whatsapp_voice_note_payload_unsupported")
    sender = _provider_id(message.get("from"), _SENDER_ID)
    message_id = _provider_id(message.get("id"), _MESSAGE_ID)
    provider_timestamp = _utc_claim(message.get("timestamp"))
    audio = _object(message.get("audio"))
    if set(audio) != {"id", "mime_type", "sha256", "voice"} or audio.get("voice") is not True:
        raise ValueError("whatsapp_voice_note_payload_unsupported")
    media_id = _provider_id(audio.get("id"), _ACCOUNT_ID)
    mime_type = audio.get("mime_type")
    if type(mime_type) is not str or mime_type not in _VOICE_MIME_TYPES:
        raise ValueError("whatsapp_voice_note_payload_unsupported")
    media_sha256 = _digest(audio.get("sha256"))

    contacts = value.get("contacts")
    if contacts is not None:
        contact = _object(_only_item(contacts))
        if _provider_id(contact.get("wa_id"), _SENDER_ID) != sender:
            raise ValueError("whatsapp_voice_note_payload_unsupported")

    return UntrustedWhatsAppVoiceNoteEvent(
        waba_id=waba_id,
        phone_number_id=phone_number_id,
        sender_wa_id=sender,
        message_id=message_id,
        media_id=media_id,
        media_sha256=media_sha256,
        mime_type=mime_type,
        provider_timestamp=provider_timestamp,
    )


def extract_signed_whatsapp_voice_note_event(
    raw_body: bytes, signature_header: str, *, app_secret: bytes
) -> UntrustedWhatsAppVoiceNoteEvent | None:
    """Verify exact webhook bytes and extract one inert voice-note metadata event.

    This does not prove account ownership, message freshness or media content.
    No caller-provided flag can skip signature verification. A separate live
    adapter must qualify account binding, replay, media download, digest,
    duration, transcription and admission before a Mind turn is possible.
    """

    if not verify_whatsapp_webhook_signature(raw_body, signature_header, app_secret=app_secret):
        raise ValueError("whatsapp_voice_note_signature_invalid")
    try:
        root = json.loads(
            raw_body.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeError, json.JSONDecodeError, RecursionError, ValueError):
        raise ValueError("whatsapp_voice_note_payload_invalid") from None
    try:
        return _extract(_object(root))
    except ValueError:
        raise ValueError("whatsapp_voice_note_payload_unsupported") from None
