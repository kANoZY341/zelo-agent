"""Offline sandboxed Opus decoding has bounded PCM and no channel authority."""

import dataclasses
import os
import shutil
import subprocess
from io import BytesIO
from pathlib import Path

import av
import pytest

from app import whatsapp_voice_note_decode as decoder
from app.whatsapp_voice_note_media import DigestMatchedVoiceNoteMedia, _ogg_page_crc

_AUDIO = (Path(__file__).parent / "fixtures" / "v016-silence-opus.ogg").read_bytes()


def _media(audio: bytes = _AUDIO) -> DigestMatchedVoiceNoteMedia:
    return DigestMatchedVoiceNoteMedia(audio=audio, mime_type="audio/ogg; codecs=opus")


@pytest.mark.skipif(not shutil.which("bwrap"), reason="Bubblewrap is required")
def test_sandbox_decodes_real_opus_to_bounded_inert_wav():
    decoded = decoder.decode_matched_voice_note(_media())
    assert decoded.sample_rate == 16_000
    assert decoded.sample_count == 3_200
    assert len(decoded.wav) == 6_444
    assert decoded.wav[:4] == b"RIFF"
    assert not decoded.provider_account_approved
    assert not decoded.transcription_authority
    assert not decoded.mind_admission_authority
    assert _AUDIO.hex() not in repr(decoded)


@pytest.mark.skipif(not shutil.which("bwrap"), reason="Bubblewrap is required")
def test_sandbox_refuses_audio_longer_than_its_container_duration_claim():
    final_page = _AUDIO.rfind(b"OggS")
    audio_page = _AUDIO[final_page:]
    parts = [_AUDIO[:final_page]]
    for index in range(1_501):
        page = bytearray(audio_page)
        page[5] = 4 if index == 1_500 else 0
        page[18:22] = (index + 2).to_bytes(4, "little")
        claimed_samples = 14_400_000 if index == 1_500 else min(index * 9_600, 14_390_400)
        page[6:14] = claimed_samples.to_bytes(8, "little")
        page[22:26] = _ogg_page_crc(page).to_bytes(4, "little")
        parts.append(page)
    forged_duration = b"".join(parts)
    assert len(forged_duration) < 200_000
    with av.open(BytesIO(forged_duration), format="ogg") as container:
        assert sum(frame.samples for frame in container.decode(audio=0)) > 300 * 48_000
    with pytest.raises(ValueError, match="voice_note_decode_failed"):
        decoder.decode_matched_voice_note(_media(forged_duration))


def test_decode_refuses_invalid_input_before_child_dispatch(monkeypatch):
    def unexpected(*_args, **_kwargs):
        raise AssertionError("sandbox dispatched")

    monkeypatch.setattr(decoder.subprocess, "run", unexpected)
    with pytest.raises(ValueError, match="voice_note_decode_input_invalid"):
        decoder.decode_matched_voice_note(
            dataclasses.replace(_media(), media_decode_authority=True)
        )
    with pytest.raises(ValueError, match="whatsapp_voice_note_media_header_invalid"):
        decoder.decode_matched_voice_note(_media(_AUDIO[:-1] + b"\0"))


def test_decode_fails_closed_without_bubblewrap(monkeypatch):
    monkeypatch.setattr(decoder, "_BWRAP", Path("/missing/zelo-bwrap"))
    with pytest.raises(RuntimeError, match="voice_note_decode_sandbox_unavailable"):
        decoder.decode_matched_voice_note(_media())


def test_decode_refuses_root_runtime_before_dispatch(monkeypatch):
    monkeypatch.setattr(decoder.os, "getuid", lambda: 0)

    def unexpected(*_args, **_kwargs):
        raise AssertionError("sandbox dispatched")

    monkeypatch.setattr(decoder.subprocess, "run", unexpected)
    with pytest.raises(RuntimeError, match="voice_note_decode_runtime_unavailable"):
        decoder.decode_matched_voice_note(_media())


def test_decode_returns_stable_failure_and_timeout_categories(monkeypatch):
    monkeypatch.setattr(
        decoder.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(args=[], returncode=1),
    )
    with pytest.raises(ValueError, match="voice_note_decode_failed"):
        decoder.decode_matched_voice_note(_media())

    def timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd="decoder", timeout=1)

    monkeypatch.setattr(decoder.subprocess, "run", timeout)
    with pytest.raises(RuntimeError, match="voice_note_decode_timeout"):
        decoder.decode_matched_voice_note(_media())


def test_decode_refuses_symlink_output_from_child(monkeypatch, tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("private fixture", encoding="utf-8")

    def symlink_output(command, **_kwargs):
        output_path = Path(command[command.index("--bind") + 1])
        output_path.unlink()
        output_path.symlink_to(secret)
        return subprocess.CompletedProcess(args=command, returncode=0)

    monkeypatch.setattr(decoder.subprocess, "run", symlink_output)
    with pytest.raises(ValueError, match="voice_note_decode_output_invalid"):
        decoder.decode_matched_voice_note(_media())


def test_decode_refuses_fifo_output_without_blocking(monkeypatch):
    def fifo_output(command, **_kwargs):
        output_path = Path(command[command.index("--bind") + 1])
        output_path.unlink()
        os.mkfifo(output_path)
        return subprocess.CompletedProcess(args=command, returncode=0)

    monkeypatch.setattr(decoder.subprocess, "run", fifo_output)
    with pytest.raises(ValueError, match="voice_note_decode_output_invalid"):
        decoder.decode_matched_voice_note(_media())


@pytest.mark.skipif(not shutil.which("bwrap"), reason="Bubblewrap is required")
def test_sandbox_cannot_see_host_sibling_file(monkeypatch, tmp_path):
    secret = tmp_path / "private-host-file"
    secret.write_text("private fixture", encoding="utf-8")
    probe = tmp_path / "probe.py"
    probe.write_text(
        f"from pathlib import Path\nraise SystemExit(1 if Path({str(secret)!r}).exists() else 0)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(decoder, "_WORKER", probe)
    with pytest.raises(ValueError, match="voice_note_decode_output_invalid"):
        decoder.decode_matched_voice_note(_media())
    assert os.path.exists(secret)
