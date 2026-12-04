"""Offline digest/size/header checks; no Meta download or transcription."""

import base64
import dataclasses
import hashlib
import hmac
import json
from pathlib import Path

import pytest

from app.whatsapp_voice_note_events import extract_signed_whatsapp_voice_note_event
from app.whatsapp_voice_note_media import (
    MAX_WHATSAPP_VOICE_NOTE_BYTES,
    MAX_WHATSAPP_VOICE_NOTE_SECONDS,
    _ogg_page_crc,
    match_whatsapp_voice_note_media,
)

_SECRET = bytes(range(32))
_AUDIO = (Path(__file__).parent / "fixtures" / "v016-silence-opus.ogg").read_bytes()
_AUDIO_SHA256 = bytes.fromhex("06613ee9bab6d2c78b08be7c6ce3e86678049462848f7850e8092fee27b5ff25")


def _event(digest: bytes = _AUDIO_SHA256):
    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "123456789012",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"phone_number_id": "987654321"},
                            "messages": [
                                {
                                    "from": "15550001111",
                                    "id": "wamid.HBgLNTQ5MTExAA==",
                                    "timestamp": "1760000000",
                                    "type": "audio",
                                    "audio": {
                                        "id": "123456789012345",
                                        "mime_type": "audio/ogg; codecs=opus",
                                        "sha256": base64.b64encode(digest).decode("ascii"),
                                        "voice": True,
                                    },
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    signature = "sha256=" + hmac.new(_SECRET, raw, hashlib.sha256).hexdigest()
    return extract_signed_whatsapp_voice_note_event(raw, signature, app_secret=_SECRET)


def test_matching_download_bytes_remain_inert():
    assert hashlib.sha256(_AUDIO).digest() == _AUDIO_SHA256
    assert _AUDIO[:4] == b"OggS"
    matched = match_whatsapp_voice_note_media(_event(), _AUDIO, content_type="audio/ogg")
    assert matched.audio == _AUDIO
    assert matched.mime_type == "audio/ogg; codecs=opus"
    assert not matched.provider_account_approved
    assert not matched.media_decode_authority
    assert not matched.mind_admission_authority
    assert _AUDIO.hex() not in repr(matched)


@pytest.mark.parametrize(
    ("media", "content_type", "error"),
    [
        (b"", "audio/ogg", "whatsapp_voice_note_media_size_invalid"),
        (b"x" * (12 * 1024 * 1024 + 1), "audio/ogg", "whatsapp_voice_note_media_size_invalid"),
        (_AUDIO + b"x", "audio/ogg", "whatsapp_voice_note_media_digest_mismatch"),
        (_AUDIO, "text/plain", "whatsapp_voice_note_media_type_invalid"),
    ],
)
def test_bad_downloads_fail_closed(media, content_type, error):
    with pytest.raises(ValueError, match=error):
        match_whatsapp_voice_note_media(_event(), media, content_type=content_type)


def test_matching_digest_does_not_hide_invalid_ogg_opus_header():
    corrupted = b"BAD!" + _AUDIO[4:]
    event = _event(hashlib.sha256(corrupted).digest())
    with pytest.raises(ValueError, match="whatsapp_voice_note_media_header_invalid"):
        match_whatsapp_voice_note_media(event, corrupted, content_type="audio/ogg")


def test_matching_digest_does_not_hide_wrong_codec_header():
    corrupted = _AUDIO.replace(b"OpusHead", b"VorbisHd", 1)
    event = _event(hashlib.sha256(corrupted).digest())
    with pytest.raises(ValueError, match="whatsapp_voice_note_media_header_invalid"):
        match_whatsapp_voice_note_media(event, corrupted, content_type="audio/ogg")


def test_matching_digest_does_not_hide_truncated_first_page():
    truncated = _AUDIO[:28]
    event = _event(hashlib.sha256(truncated).digest())
    with pytest.raises(ValueError, match="whatsapp_voice_note_media_header_invalid"):
        match_whatsapp_voice_note_media(event, truncated, content_type="audio/ogg")


def test_boundary_rejects_non_event_input():
    with pytest.raises(ValueError, match="whatsapp_voice_note_media_event_invalid"):
        match_whatsapp_voice_note_media(object(), _AUDIO, content_type="audio/ogg")


def test_boundary_refuses_an_event_with_promoted_authority_flag():
    promoted = dataclasses.replace(_event(), provider_account_approved=True)
    with pytest.raises(ValueError, match="whatsapp_voice_note_media_event_invalid"):
        match_whatsapp_voice_note_media(promoted, _AUDIO, content_type="audio/ogg")


def test_boundary_refuses_a_forged_generic_signed_mime_type():
    forged = dataclasses.replace(_event(), mime_type="audio/ogg")
    with pytest.raises(ValueError, match="whatsapp_voice_note_media_event_invalid"):
        match_whatsapp_voice_note_media(forged, _AUDIO, content_type="audio/ogg")


def test_voice_note_limit_matches_existing_local_transcription_adapter():
    assert MAX_WHATSAPP_VOICE_NOTE_BYTES == 12 * 1024 * 1024


def _with_final_granule(granule: int) -> bytes:
    media = bytearray(_AUDIO)
    final_page = media.rfind(b"OggS")
    media[final_page + 6 : final_page + 14] = granule.to_bytes(8, "little")
    media[final_page + 22 : final_page + 26] = _ogg_page_crc(media[final_page:]).to_bytes(
        4, "little"
    )
    return bytes(media)


def _with_final_page_bytes(offset: int, replacement: bytes) -> bytes:
    media = bytearray(_AUDIO)
    final_page = media.rfind(b"OggS")
    media[final_page + offset : final_page + offset + len(replacement)] = replacement
    media[final_page + 22 : final_page + 26] = _ogg_page_crc(media[final_page:]).to_bytes(
        4, "little"
    )
    return bytes(media)


def test_matching_digest_refuses_corrupt_page_and_trailing_bytes():
    for corrupted in (_AUDIO[:-1] + b"\0", _AUDIO + b"junk", _AUDIO[:-1]):
        with pytest.raises(ValueError, match="whatsapp_voice_note_media_header_invalid"):
            match_whatsapp_voice_note_media(
                _event(hashlib.sha256(corrupted).digest()), corrupted, content_type="audio/ogg"
            )


def test_matching_digest_refuses_oversized_duration_claim():
    assert MAX_WHATSAPP_VOICE_NOTE_SECONDS == 300
    corrupted = _with_final_granule(301 * 48_000)
    with pytest.raises(ValueError, match="whatsapp_voice_note_media_duration_invalid"):
        match_whatsapp_voice_note_media(
            _event(hashlib.sha256(corrupted).digest()), corrupted, content_type="audio/ogg"
        )


def test_matching_digest_refuses_missing_final_page():
    final_page = _AUDIO.rfind(b"OggS")
    incomplete = _AUDIO[:final_page]
    with pytest.raises(ValueError, match="whatsapp_voice_note_media_header_invalid"):
        match_whatsapp_voice_note_media(
            _event(hashlib.sha256(incomplete).digest()), incomplete, content_type="audio/ogg"
        )


def test_zero_segment_ogg_page_is_allowed_between_complete_packets():
    final_page = _AUDIO.rfind(b"OggS")
    empty = bytearray(27)
    empty[:4] = b"OggS"
    empty[4] = 0
    empty[14:18] = _AUDIO[14:18]
    empty[18:22] = (2).to_bytes(4, "little")
    empty[22:26] = _ogg_page_crc(empty).to_bytes(4, "little")
    final = bytearray(_AUDIO[final_page:])
    final[18:22] = (3).to_bytes(4, "little")
    final[22:26] = _ogg_page_crc(final).to_bytes(4, "little")
    valid = _AUDIO[:final_page] + empty + final
    result = match_whatsapp_voice_note_media(
        _event(hashlib.sha256(valid).digest()), bytes(valid), content_type="audio/ogg"
    )
    assert result.audio == valid


@pytest.mark.parametrize(
    ("offset", "replacement"),
    [(5, b"\0"), (14, b"\0\0\0\0"), (18, b"\x03\0\0\0")],
)
def test_matching_digest_refuses_missing_end_or_changed_stream_identity(offset, replacement):
    corrupted = _with_final_page_bytes(offset, replacement)
    with pytest.raises(ValueError, match="whatsapp_voice_note_media_header_invalid"):
        match_whatsapp_voice_note_media(
            _event(hashlib.sha256(corrupted).digest()), corrupted, content_type="audio/ogg"
        )
