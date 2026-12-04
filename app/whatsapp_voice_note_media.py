"""Offline bounded media-to-webhook digest match; no provider or Mind authority."""

import hashlib
import hmac
from dataclasses import dataclass

from app.whatsapp_voice_note_events import UntrustedWhatsAppVoiceNoteEvent

# Keep this no higher than the existing local transcription adapter's bound.
MAX_WHATSAPP_VOICE_NOTE_BYTES = 12 * 1024 * 1024
MAX_WHATSAPP_VOICE_NOTE_SECONDS = 300
_SIGNED_MIME_TYPES = frozenset({"audio/ogg;codecs=opus", "audio/ogg; codecs=opus"})
_DOWNLOAD_MIME_TYPES = _SIGNED_MIME_TYPES | {"audio/ogg"}
_OGG_CRC_POLYNOMIAL = 0x04C11DB7


def _ogg_crc_table() -> tuple[int, ...]:
    values = []
    for byte in range(256):
        value = byte << 24
        for _ in range(8):
            value = (value << 1) ^ (_OGG_CRC_POLYNOMIAL if value & 0x80000000 else 0)
            value &= 0xFFFFFFFF
        values.append(value)
    return tuple(values)


_OGG_CRC_TABLE = _ogg_crc_table()


@dataclass(frozen=True, repr=False)
class DigestMatchedVoiceNoteMedia:
    """Bytes matched one signed *claim*; this is not an authenticated download."""

    audio: bytes
    mime_type: str
    provider_account_approved: bool = False
    media_decode_authority: bool = False
    mind_admission_authority: bool = False


def _has_first_ogg_opus_header(media: bytes) -> bool:
    """Cheap first-page shape check, not a complete Ogg or codec validation."""

    if len(media) < 28 or media[:4] != b"OggS" or media[4] != 0 or media[5] != 2:
        return False
    segment_count = media[26]
    header_end = 27 + segment_count
    if segment_count == 0 or header_end > len(media):
        return False
    segment_sizes = media[27:header_end]
    first_packet_size = 0
    for segment_size in segment_sizes:
        first_packet_size += segment_size
        if segment_size < 255:
            break
    else:
        return False  # First packet extends beyond this bounded first page.
    packet_end = header_end + first_packet_size
    if first_packet_size < 19 or packet_end > len(media):
        return False
    packet = media[header_end:packet_end]
    return packet[:8] == b"OpusHead" and packet[8] == 1 and packet[9] in (1, 2)


def _ogg_page_crc(page: bytes) -> int:
    checksum = 0
    for offset, byte in enumerate(page):
        if 22 <= offset < 26:
            byte = 0
        checksum = ((checksum << 8) & 0xFFFFFFFF) ^ _OGG_CRC_TABLE[(checksum >> 24) ^ byte]
    return checksum


def _preflight_ogg_opus_duration(media: bytes) -> None:
    """Refuse malformed pages and a stream claiming more than five minutes.

    Ogg granule positions are container metadata, not a decoded audio proof.
    """

    if not _has_first_ogg_opus_header(media):
        raise ValueError("whatsapp_voice_note_media_header_invalid")
    offset = 0
    sequence = 0
    serial: int | None = None
    previous_granule = 0
    pre_skip = int.from_bytes(media[27 + media[26] + 10 : 27 + media[26] + 12], "little")
    maximum_granule = pre_skip + MAX_WHATSAPP_VOICE_NOTE_SECONDS * 48_000
    while offset < len(media):
        if len(media) - offset < 27 or media[offset : offset + 4] != b"OggS":
            raise ValueError("whatsapp_voice_note_media_header_invalid")
        if media[offset + 4] != 0 or media[offset + 5] & ~7:
            raise ValueError("whatsapp_voice_note_media_header_invalid")
        segments = media[offset + 26]
        header_end = offset + 27 + segments
        if segments == 0 or header_end > len(media):
            raise ValueError("whatsapp_voice_note_media_header_invalid")
        page_end = header_end + sum(media[offset + 27 : header_end])
        if page_end > len(media):
            raise ValueError("whatsapp_voice_note_media_header_invalid")
        page = media[offset:page_end]
        expected_crc = int.from_bytes(page[22:26], "little")
        if _ogg_page_crc(page) != expected_crc:
            raise ValueError("whatsapp_voice_note_media_header_invalid")
        flags = media[offset + 5]
        page_serial = int.from_bytes(media[offset + 14 : offset + 18], "little")
        page_sequence = int.from_bytes(media[offset + 18 : offset + 22], "little")
        if (
            page_sequence != sequence
            or (sequence == 0 and flags != 2)
            or (sequence > 0 and flags & 2)
            or (serial is not None and page_serial != serial)
        ):
            raise ValueError("whatsapp_voice_note_media_header_invalid")
        serial = page_serial
        granule = int.from_bytes(media[offset + 6 : offset + 14], "little")
        if granule != 0xFFFFFFFFFFFFFFFF:
            if granule < previous_granule:
                raise ValueError("whatsapp_voice_note_media_header_invalid")
            if granule > maximum_granule:
                raise ValueError("whatsapp_voice_note_media_duration_invalid")
            previous_granule = granule
        if flags & 4:
            if page_end != len(media) or granule == 0xFFFFFFFFFFFFFFFF or granule <= pre_skip:
                raise ValueError("whatsapp_voice_note_media_header_invalid")
            return
        offset = page_end
        sequence += 1
    raise ValueError("whatsapp_voice_note_media_header_invalid")


def _check_voice_note_media_metadata(
    event: UntrustedWhatsAppVoiceNoteEvent,
    content_type: str,
) -> None:
    if (
        type(event) is not UntrustedWhatsAppVoiceNoteEvent
        or type(event.media_sha256) is not bytes
        or len(event.media_sha256) != 32
        or type(event.mime_type) is not str
        or event.mime_type not in _SIGNED_MIME_TYPES
        or event.provider_account_approved is not False
        or event.media_download_authority is not False
        or event.execution_authority is not False
        or event.delivery_authority is not False
    ):
        raise ValueError("whatsapp_voice_note_media_event_invalid")
    if (
        type(content_type) is not str
        or len(content_type) > 64
        or content_type.strip().lower() not in _DOWNLOAD_MIME_TYPES
    ):
        raise ValueError("whatsapp_voice_note_media_type_invalid")


def match_whatsapp_voice_note_media(
    event: UntrustedWhatsAppVoiceNoteEvent,
    media: bytes,
    *,
    content_type: str,
) -> DigestMatchedVoiceNoteMedia:
    """Check one already-bounded download against inert signed media metadata.

    A trusted future adapter must independently authenticate and limit the
    download *before* buffering it, verify account/replay policy, and qualify
    decoding/duration/transcription. This function performs none of those.
    """

    _check_voice_note_media_metadata(event, content_type)
    if type(media) is not bytes or not 1 <= len(media) <= MAX_WHATSAPP_VOICE_NOTE_BYTES:
        raise ValueError("whatsapp_voice_note_media_size_invalid")
    if not hmac.compare_digest(hashlib.sha256(media).digest(), event.media_sha256):
        raise ValueError("whatsapp_voice_note_media_digest_mismatch")
    _preflight_ogg_opus_duration(media)
    return DigestMatchedVoiceNoteMedia(audio=media, mime_type="audio/ogg; codecs=opus")
