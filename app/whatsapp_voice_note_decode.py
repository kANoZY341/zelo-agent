"""Private sandboxed voice-note decode preflight; no provider or Mind authority."""

import os
import stat
import subprocess
import sys
import wave
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from app.whatsapp_voice_note_media import (
    MAX_WHATSAPP_VOICE_NOTE_BYTES,
    DigestMatchedVoiceNoteMedia,
    _preflight_ogg_opus_duration,
)
from voice_service.opus_decode_worker import MAX_SAMPLES, MAX_WAV_BYTES, SAMPLE_RATE

_BWRAP = Path("/usr/bin/bwrap")
_WORKER = Path(__file__).resolve().parents[1] / "voice_service" / "opus_decode_worker.py"
_DECODE_TIMEOUT_SECONDS = 30


@dataclass(frozen=True, repr=False)
class BoundedDecodedVoiceNote:
    wav: bytes
    sample_rate: int
    sample_count: int
    provider_account_approved: bool = False
    transcription_authority: bool = False
    mind_admission_authority: bool = False


def _sandbox_command(
    venv: Path, base_prefix: Path, input_path: Path, output_path: Path
) -> list[str]:
    command = [
        str(_BWRAP),
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--setenv",
        "PYTHONDONTWRITEBYTECODE",
        "1",
        "--ro-bind",
        "/usr",
        "/usr",
    ]
    for library in ("/lib", "/lib64"):
        path = Path(library)
        if path.is_symlink():
            command += ["--symlink", os.readlink(path), library]
        elif path.is_dir():
            command += ["--ro-bind", library, library]
    if not base_prefix.is_relative_to("/usr"):
        command += ["--ro-bind", str(base_prefix), str(base_prefix)]
    command += [
        "--ro-bind",
        str(venv),
        "/venv",
        "--ro-bind",
        str(_WORKER),
        "/worker.py",
        "--ro-bind",
        str(input_path),
        "/input.ogg",
        "--bind",
        str(output_path),
        "/output.wav",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--chdir",
        "/",
        "--",
        "/venv/bin/python",
        "-I",
        "/worker.py",
    ]
    return command


def _validate_wav(raw: bytes) -> int:
    if len(raw) < 44 or len(raw) > MAX_WAV_BYTES:
        raise ValueError("voice_note_decode_output_invalid")
    try:
        with wave.open(BytesIO(raw), "rb") as audio:
            if (
                audio.getnchannels() != 1
                or audio.getsampwidth() != 2
                or audio.getframerate() != SAMPLE_RATE
                or not 1 <= audio.getnframes() <= MAX_SAMPLES
            ):
                raise ValueError("voice_note_decode_output_invalid")
            samples = audio.getnframes()
            if len(audio.readframes(samples)) != samples * 2:
                raise ValueError("voice_note_decode_output_invalid")
    except (EOFError, wave.Error):
        raise ValueError("voice_note_decode_output_invalid") from None
    if len(raw) != 44 + samples * 2:
        raise ValueError("voice_note_decode_output_invalid")
    return samples


def decode_matched_voice_note(media: DigestMatchedVoiceNoteMedia) -> BoundedDecodedVoiceNote:
    """Decode one inert, bounded Ogg/Opus object with no host filesystem or network view."""

    if (
        type(media) is not DigestMatchedVoiceNoteMedia
        or type(media.audio) is not bytes
        or not 1 <= len(media.audio) <= MAX_WHATSAPP_VOICE_NOTE_BYTES
        or media.mime_type != "audio/ogg; codecs=opus"
        or media.provider_account_approved is not False
        or media.media_decode_authority is not False
        or media.mind_admission_authority is not False
    ):
        raise ValueError("voice_note_decode_input_invalid")
    _preflight_ogg_opus_duration(media.audio)
    if sys.platform != "linux" or not _BWRAP.is_file() or not os.access(_BWRAP, os.X_OK):
        raise RuntimeError("voice_note_decode_sandbox_unavailable")
    if os.getuid() == 0 or os.geteuid() == 0:
        raise RuntimeError("voice_note_decode_runtime_unavailable")
    venv = Path(sys.prefix).resolve()
    base_prefix = Path(sys.base_prefix).resolve()
    if (
        venv == base_prefix
        or base_prefix == Path("/")
        or not base_prefix.is_dir()
        or not (venv / "bin" / "python").is_file()
    ):
        raise RuntimeError("voice_note_decode_runtime_unavailable")

    with TemporaryDirectory(prefix="zelo-voice-note-") as private_dir:
        directory = Path(private_dir)
        input_path = directory / "input.ogg"
        input_path.write_bytes(media.audio)
        output_path = directory / "output.wav"
        descriptor = os.open(output_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        try:
            completed = subprocess.run(
                _sandbox_command(venv, base_prefix, input_path, output_path),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=_DECODE_TIMEOUT_SECONDS,
                check=False,
                close_fds=True,
                env={"PATH": "/usr/bin:/bin"},
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError("voice_note_decode_timeout") from None
        except OSError:
            raise RuntimeError("voice_note_decode_sandbox_unavailable") from None
        if completed.returncode != 0:
            raise ValueError("voice_note_decode_failed")
        try:
            descriptor = os.open(
                output_path,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            )
            with os.fdopen(descriptor, "rb") as output:
                details = os.fstat(output.fileno())
                if not stat.S_ISREG(details.st_mode) or not 44 <= details.st_size <= MAX_WAV_BYTES:
                    raise ValueError("voice_note_decode_output_invalid")
                wav = output.read(MAX_WAV_BYTES + 1)
        except OSError:
            raise ValueError("voice_note_decode_output_invalid") from None
    samples = _validate_wav(wav)
    return BoundedDecodedVoiceNote(wav=wav, sample_rate=SAMPLE_RATE, sample_count=samples)
