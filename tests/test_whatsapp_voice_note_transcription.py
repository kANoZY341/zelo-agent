"""Local voice-note STT handoff returns only bounded untrusted text."""

import asyncio
import dataclasses
import json
import shutil
import wave
from io import BytesIO
from pathlib import Path

import httpx
import pytest

import voice_service.app as voice_module
from app.whatsapp_voice_note_decode import BoundedDecodedVoiceNote, decode_matched_voice_note
from app.whatsapp_voice_note_media import DigestMatchedVoiceNoteMedia
from app.whatsapp_voice_note_transcription import (
    MAX_STT_RESPONSE_BYTES,
    transcribe_decoded_voice_note,
)

TOKEN = "local-voice-token-" + "x" * 32
_OGG = (Path(__file__).parent / "fixtures" / "v016-silence-opus.ogg").read_bytes()


def _decoded() -> BoundedDecodedVoiceNote:
    output = BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16_000)
        wav.writeframes(b"\0" * 6_400)
    return BoundedDecodedVoiceNote(wav=output.getvalue(), sample_rate=16_000, sample_count=3_200)


def _run(decoded=None, *, transport, token=TOKEN, port=8765):
    return asyncio.run(
        transcribe_decoded_voice_note(
            _decoded() if decoded is None else decoded,
            token=token,
            port=port,
            _transport=transport,
        )
    )


@pytest.mark.skipif(not shutil.which("bwrap"), reason="Bubblewrap is required")
def test_real_decoder_hands_wav_to_existing_local_adapter(monkeypatch):
    monkeypatch.setenv("ZELO_VOICE_TOKEN", TOKEN)
    calls = []

    class StubTranscriber:
        def transcribe(self, audio, content_type):
            calls.append((audio, content_type))
            return {
                "text": "  hello from voice  ",
                "language": "en",
                "language_probability": 0.95,
                "model": "small",
                "provider_extra": "must not pass through",
                "mind_admission_authority": True,
            }

    monkeypatch.setattr(voice_module, "get_transcriber", StubTranscriber)
    decoded = decode_matched_voice_note(DigestMatchedVoiceNoteMedia(_OGG, "audio/ogg; codecs=opus"))
    transcript = _run(decoded, transport=httpx.ASGITransport(app=voice_module.app))
    assert transcript is not None
    assert transcript.text == "hello from voice"
    assert not transcript.provider_account_approved
    assert not transcript.thread_bound
    assert not transcript.mind_admission_authority
    assert not transcript.task_authority
    assert "provider_extra" not in dataclasses.asdict(transcript)
    assert calls == [(decoded.wav, "audio/wav")]


def test_handoff_uses_only_loopback_and_does_not_follow_redirects():
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(302, headers={"Location": "https://example.com/collect"})

    with pytest.raises(RuntimeError, match="voice_note_transcription_failed"):
        _run(transport=httpx.MockTransport(respond))
    assert len(requests) == 1
    assert str(requests[0].url) == "http://127.0.0.1:8765/transcribe"
    assert requests[0].headers["authorization"] == f"Bearer {TOKEN}"
    assert requests[0].headers["content-type"] == "audio/wav"
    assert requests[0].headers["accept-encoding"] == "identity"
    assert requests[0].content == _decoded().wav


def test_known_no_speech_result_does_not_create_a_transcript():
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(422, json={"detail": "voice_no_speech_detected"})
    )
    assert _run(transport=transport) is None


def test_handoff_refuses_forged_input_before_network():
    def unexpected(_request):
        raise AssertionError("network dispatched")

    transport = httpx.MockTransport(unexpected)
    with pytest.raises(ValueError, match="voice_note_transcription_input_invalid"):
        _run(dataclasses.replace(_decoded(), mind_admission_authority=True), transport=transport)
    with pytest.raises(ValueError, match="voice_note_transcription_input_invalid"):
        _run(dataclasses.replace(_decoded(), sample_count=3_201), transport=transport)
    with pytest.raises(ValueError, match="voice_note_transcription_configuration_invalid"):
        _run(transport=transport, token="short")
    with pytest.raises(ValueError, match="voice_note_transcription_configuration_invalid"):
        _run(transport=transport, port=0)


@pytest.mark.parametrize("raw_text", ["x" * 16_385, "界" * 6_000, "bad\x00text", "\ud800"])
def test_handoff_refuses_unbounded_or_invalid_transcript(raw_text):
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(
            200,
            content=json.dumps({"text": raw_text}, ensure_ascii=True).encode("ascii"),
            headers={"Content-Type": "application/json"},
        )
    )
    with pytest.raises(ValueError, match="voice_note_transcription_response_invalid"):
        _run(transport=transport)


def test_handoff_bounds_decompressed_response_before_buffering():
    class OversizedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"x" * (MAX_STT_RESPONSE_BYTES + 1)

    transport = httpx.MockTransport(
        lambda _request: httpx.Response(
            200, headers={"Content-Type": "application/json"}, stream=OversizedStream()
        )
    )
    with pytest.raises(ValueError, match="voice_note_transcription_response_invalid"):
        _run(transport=transport)


def test_handoff_rejects_large_declared_response_without_reading_it():
    class UnreadStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            raise AssertionError("oversized body was read")
            yield b""  # pragma: no cover

    transport = httpx.MockTransport(
        lambda _request: httpx.Response(
            200,
            headers={
                "Content-Type": "application/json",
                "Content-Length": str(MAX_STT_RESPONSE_BYTES + 1),
            },
            stream=UnreadStream(),
        )
    )
    with pytest.raises(ValueError, match="voice_note_transcription_response_invalid"):
        _run(transport=transport)


def test_handoff_rejects_compressed_response_before_reading_it():
    class UnreadStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            raise AssertionError("compressed body was read")
            yield b""  # pragma: no cover

    transport = httpx.MockTransport(
        lambda _request: httpx.Response(
            200,
            headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
            stream=UnreadStream(),
        )
    )
    with pytest.raises(ValueError, match="voice_note_transcription_response_invalid"):
        _run(transport=transport)


def test_handoff_refuses_non_utf8_json_wire_encoding():
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(
            200,
            content='{"text":"hello"}'.encode("utf-16"),
            headers={"Content-Type": "application/json"},
        )
    )
    with pytest.raises(ValueError, match="voice_note_transcription_response_invalid"):
        _run(transport=transport)


def test_handoff_uses_stable_timeout_and_failure_categories():
    def timeout(request):
        raise httpx.ReadTimeout("private detail", request=request)

    with pytest.raises(RuntimeError, match="voice_note_transcription_timeout"):
        _run(transport=httpx.MockTransport(timeout))
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(503, json={"detail": "private detail"})
    )
    with pytest.raises(RuntimeError, match="voice_note_transcription_failed") as exc:
        _run(transport=transport)
    assert "private detail" not in str(exc.value)
