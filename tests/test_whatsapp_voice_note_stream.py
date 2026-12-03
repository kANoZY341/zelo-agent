"""Bounded offline media stream collection before digest matching."""

import asyncio
import dataclasses
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.whatsapp_voice_note_events import UntrustedWhatsAppVoiceNoteEvent
from app.whatsapp_voice_note_media import MAX_WHATSAPP_VOICE_NOTE_BYTES
from app.whatsapp_voice_note_stream import match_streamed_whatsapp_voice_note_media

_AUDIO = (Path(__file__).parent / "fixtures" / "v016-silence-opus.ogg").read_bytes()
_DIGEST = bytes.fromhex("06613ee9bab6d2c78b08be7c6ce3e86678049462848f7850e8092fee27b5ff25")


def _event():
    return UntrustedWhatsAppVoiceNoteEvent(
        waba_id="123456789012",
        phone_number_id="987654321",
        sender_wa_id="15550001111",
        message_id="wamid.HBgLNTQ5MTExAA==",
        media_id="123456789012345",
        media_sha256=_DIGEST,
        mime_type="audio/ogg; codecs=opus",
        provider_timestamp=datetime.fromtimestamp(1760000000, tz=UTC),
    )


def test_streamed_chunks_match_only_after_complete_bounded_read():
    async def chunks():
        yield _AUDIO[:100]
        yield _AUDIO[100:]

    matched = asyncio.run(
        match_streamed_whatsapp_voice_note_media(
            _event(), chunks(), content_type="audio/ogg", content_length=str(len(_AUDIO))
        )
    )
    assert matched.audio == _AUDIO
    assert not matched.mind_admission_authority


@pytest.mark.parametrize("length", ["0", "-1", "12.0", " 263", str(12 * 1024 * 1024 + 1)])
def test_invalid_declared_length_refuses_before_reading(length):
    visited = 0

    async def chunks():
        nonlocal visited
        visited += 1
        yield _AUDIO

    with pytest.raises(ValueError, match="whatsapp_voice_note_media_length_invalid"):
        asyncio.run(
            match_streamed_whatsapp_voice_note_media(
                _event(), chunks(), content_type="audio/ogg", content_length=length
            )
        )
    assert visited == 0


def test_promoted_event_refuses_before_reading():
    visited = 0

    async def chunks():
        nonlocal visited
        visited += 1
        yield _AUDIO

    with pytest.raises(ValueError, match="whatsapp_voice_note_media_event_invalid"):
        asyncio.run(
            match_streamed_whatsapp_voice_note_media(
                dataclasses.replace(_event(), provider_account_approved=True),
                chunks(),
                content_type="audio/ogg",
            )
        )
    assert visited == 0


def test_bad_download_content_type_refuses_before_reading():
    visited = 0

    async def chunks():
        nonlocal visited
        visited += 1
        yield _AUDIO

    with pytest.raises(ValueError, match="whatsapp_voice_note_media_type_invalid"):
        asyncio.run(
            match_streamed_whatsapp_voice_note_media(
                _event(), chunks(), content_type="application/octet-stream"
            )
        )
    assert visited == 0


def test_oversized_stream_stops_before_consuming_later_chunks():
    visited = 0

    async def chunks():
        nonlocal visited
        visited += 1
        yield b"x" * MAX_WHATSAPP_VOICE_NOTE_BYTES
        visited += 1
        yield b"y"
        visited += 1
        yield b"should never be read"

    with pytest.raises(ValueError, match="whatsapp_voice_note_media_size_invalid"):
        asyncio.run(
            match_streamed_whatsapp_voice_note_media(_event(), chunks(), content_type="audio/ogg")
        )
    assert visited == 2


def test_stream_refuses_bytes_beyond_declared_length_early():
    visited = 0

    async def chunks():
        nonlocal visited
        visited += 1
        yield _AUDIO[:150]
        visited += 1
        yield _AUDIO[150:]
        visited += 1
        yield b"should never be read"

    with pytest.raises(ValueError, match="whatsapp_voice_note_media_length_mismatch"):
        asyncio.run(
            match_streamed_whatsapp_voice_note_media(
                _event(), chunks(), content_type="audio/ogg", content_length="200"
            )
        )
    assert visited == 2


def test_stream_refuses_short_body_after_end():
    async def chunks():
        yield _AUDIO

    with pytest.raises(ValueError, match="whatsapp_voice_note_media_length_mismatch"):
        asyncio.run(
            match_streamed_whatsapp_voice_note_media(
                _event(), chunks(), content_type="audio/ogg", content_length="264"
            )
        )


def test_stream_refuses_non_bytes_chunks():
    async def chunks():
        yield "not bytes"

    with pytest.raises(ValueError, match="whatsapp_voice_note_media_chunk_invalid"):
        asyncio.run(
            match_streamed_whatsapp_voice_note_media(_event(), chunks(), content_type="audio/ogg")
        )


def test_stream_refuses_excessive_empty_chunk_count():
    async def chunks():
        for _ in range(16_385):
            yield b""

    with pytest.raises(ValueError, match="whatsapp_voice_note_media_chunk_invalid"):
        asyncio.run(
            match_streamed_whatsapp_voice_note_media(_event(), chunks(), content_type="audio/ogg")
        )
