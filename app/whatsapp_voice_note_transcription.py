"""Private local STT handoff for inert, decoded WhatsApp voice-note audio."""

import asyncio
import json
from dataclasses import dataclass

import httpx

from app.channel_contracts import CHANNEL_TEXT_BYTES
from app.whatsapp_voice_note_decode import (
    MAX_WAV_BYTES,
    SAMPLE_RATE,
    BoundedDecodedVoiceNote,
    _validate_wav,
)

MAX_STT_RESPONSE_BYTES = 32_768
STT_DEADLINE_SECONDS = 180


@dataclass(frozen=True, repr=False)
class UntrustedVoiceNoteTranscript:
    text: str
    provider_account_approved: bool = False
    thread_bound: bool = False
    mind_admission_authority: bool = False
    task_authority: bool = False


def _validate_input(decoded: BoundedDecodedVoiceNote, token: str, port: int) -> None:
    if (
        type(decoded) is not BoundedDecodedVoiceNote
        or type(decoded.wav) is not bytes
        or not 44 <= len(decoded.wav) <= MAX_WAV_BYTES
        or type(decoded.sample_rate) is not int
        or decoded.sample_rate != SAMPLE_RATE
        or type(decoded.sample_count) is not int
        or decoded.provider_account_approved is not False
        or decoded.transcription_authority is not False
        or decoded.mind_admission_authority is not False
    ):
        raise ValueError("voice_note_transcription_input_invalid")
    try:
        samples = _validate_wav(decoded.wav)
    except ValueError:
        raise ValueError("voice_note_transcription_input_invalid") from None
    if samples != decoded.sample_count:
        raise ValueError("voice_note_transcription_input_invalid")
    if (
        type(token) is not str
        or not 32 <= len(token) <= 512
        or not token.isascii()
        or any(character.isspace() for character in token)
        or type(port) is not int
        or not 1 <= port <= 65_535
    ):
        raise ValueError("voice_note_transcription_configuration_invalid")


def _json_object(raw: bytes) -> dict[str, object]:
    try:
        result = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        raise ValueError("voice_note_transcription_response_invalid") from None
    if type(result) is not dict:
        raise ValueError("voice_note_transcription_response_invalid")
    return result


def _project_transcript(payload: dict[str, object]) -> UntrustedVoiceNoteTranscript:
    raw_text = payload.get("text")
    if type(raw_text) is not str or len(raw_text) > CHANNEL_TEXT_BYTES:
        raise ValueError("voice_note_transcription_response_invalid")
    text = raw_text.strip()
    if not text or "\x00" in text:
        raise ValueError("voice_note_transcription_response_invalid")
    try:
        encoded = text.encode("utf-8")
    except UnicodeError:
        raise ValueError("voice_note_transcription_response_invalid") from None
    if len(encoded) > CHANNEL_TEXT_BYTES:
        raise ValueError("voice_note_transcription_response_invalid")
    return UntrustedVoiceNoteTranscript(text=text)


async def transcribe_decoded_voice_note(
    decoded: BoundedDecodedVoiceNote,
    *,
    token: str,
    port: int = 8765,
    _transport: httpx.AsyncBaseTransport | None = None,
) -> UntrustedVoiceNoteTranscript | None:
    """Send bounded PCM to the loopback speech adapter; never create a Mind turn."""

    _validate_input(decoded, token, port)
    timeout = httpx.Timeout(connect=2.0, read=float(STT_DEADLINE_SECONDS), write=30.0, pool=2.0)
    try:
        async with asyncio.timeout(STT_DEADLINE_SECONDS):
            async with httpx.AsyncClient(
                timeout=timeout,
                follow_redirects=False,
                trust_env=False,
                transport=_transport,
            ) as client:
                async with client.stream(
                    "POST",
                    f"http://127.0.0.1:{port}/transcribe",
                    content=decoded.wav,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "audio/wav",
                        "X-Audio-Type": "audio/wav",
                        "Accept-Encoding": "identity",
                    },
                ) as response:
                    if response.status_code not in (200, 422):
                        raise RuntimeError("voice_note_transcription_failed")
                    media_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
                    if media_type != "application/json":
                        raise ValueError("voice_note_transcription_response_invalid")
                    encoding = response.headers.get("content-encoding", "identity").strip().lower()
                    if encoding != "identity":
                        raise ValueError("voice_note_transcription_response_invalid")
                    declared = response.headers.get("content-length")
                    if declared is not None:
                        if (
                            len(declared) > 8
                            or not declared.isascii()
                            or not declared.isdecimal()
                            or int(declared) > MAX_STT_RESPONSE_BYTES
                        ):
                            raise ValueError("voice_note_transcription_response_invalid")
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(chunk) > MAX_STT_RESPONSE_BYTES - len(body):
                            raise ValueError("voice_note_transcription_response_invalid")
                        body.extend(chunk)
                    payload = _json_object(bytes(body))
                    if response.status_code == 422:
                        if payload == {"detail": "voice_no_speech_detected"}:
                            return None
                        raise RuntimeError("voice_note_transcription_failed")
                    return _project_transcript(payload)
    except (TimeoutError, httpx.TimeoutException):
        raise RuntimeError("voice_note_transcription_timeout") from None
    except httpx.RequestError:
        raise RuntimeError("voice_note_transcription_unavailable") from None
