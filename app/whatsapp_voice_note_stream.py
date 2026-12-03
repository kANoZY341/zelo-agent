"""Offline bounded async collection of WhatsApp voice-note media bytes."""

from collections.abc import AsyncIterable

from app.whatsapp_voice_note_events import UntrustedWhatsAppVoiceNoteEvent
from app.whatsapp_voice_note_media import (
    MAX_WHATSAPP_VOICE_NOTE_BYTES,
    DigestMatchedVoiceNoteMedia,
    _check_voice_note_media_metadata,
    match_whatsapp_voice_note_media,
)

MAX_WHATSAPP_VOICE_NOTE_CHUNKS = 16_384


async def match_streamed_whatsapp_voice_note_media(
    event: UntrustedWhatsAppVoiceNoteEvent,
    chunks: AsyncIterable[bytes],
    *,
    content_type: str,
    content_length: str | None = None,
) -> DigestMatchedVoiceNoteMedia:
    """Bound streaming bytes before digest matching; no Meta HTTP or auth.

    The caller owns the HTTP response and must close it on refusal. A future
    adapter must authenticate the request and response, enforce URL/redirect
    policy, and qualify decode/duration before transcription or Mind admission.
    """

    _check_voice_note_media_metadata(event, content_type)
    if content_length is not None:
        if (
            type(content_length) is not str
            or not 1 <= len(content_length) <= 8
            or not content_length.isascii()
            or not content_length.isdecimal()
        ):
            raise ValueError("whatsapp_voice_note_media_length_invalid")
        declared_length = int(content_length)
        if not 1 <= declared_length <= MAX_WHATSAPP_VOICE_NOTE_BYTES:
            raise ValueError("whatsapp_voice_note_media_length_invalid")
    else:
        declared_length = None
    if not hasattr(chunks, "__aiter__"):
        raise ValueError("whatsapp_voice_note_media_chunk_invalid")

    collected: list[bytes] = []
    total = 0
    count = 0
    async for chunk in chunks:
        count += 1
        if count > MAX_WHATSAPP_VOICE_NOTE_CHUNKS or type(chunk) is not bytes:
            raise ValueError("whatsapp_voice_note_media_chunk_invalid")
        total += len(chunk)
        if total > MAX_WHATSAPP_VOICE_NOTE_BYTES:
            raise ValueError("whatsapp_voice_note_media_size_invalid")
        if declared_length is not None and total > declared_length:
            raise ValueError("whatsapp_voice_note_media_length_mismatch")
        if chunk:
            collected.append(chunk)
    if total == 0:
        raise ValueError("whatsapp_voice_note_media_size_invalid")
    if declared_length is not None and total != declared_length:
        raise ValueError("whatsapp_voice_note_media_length_mismatch")
    return match_whatsapp_voice_note_media(event, b"".join(collected), content_type=content_type)
