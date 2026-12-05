"""Decode one Ogg/Opus file inside the caller's disposable Linux sandbox."""

import sys
import wave

SAMPLE_RATE = 16_000
MAX_SECONDS = 300
MAX_SAMPLES = SAMPLE_RATE * MAX_SECONDS
MAX_WAV_BYTES = 44 + MAX_SAMPLES * 2


def _limit_resources() -> None:
    import resource

    resource.setrlimit(resource.RLIMIT_AS, (768 * 1024 * 1024, 768 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_CPU, (20, 20))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_WAV_BYTES, MAX_WAV_BYTES))
    resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
    resource.setrlimit(resource.RLIMIT_NPROC, (0, 0))


def _decode() -> None:
    _limit_resources()
    import av

    with av.open("/input.ogg", mode="r", format="ogg") as container:
        if len(container.streams) != 1 or container.streams[0].type != "audio":
            raise ValueError("voice_note_stream_invalid")
        stream = container.streams[0]
        if stream.codec_context.name != "opus":
            raise ValueError("voice_note_codec_invalid")
        resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
        sample_count = 0
        with wave.open("/output.wav", "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(SAMPLE_RATE)
            for decoded in container.decode(stream):
                for frame in resampler.resample(decoded):
                    sample_count += frame.samples
                    if sample_count > MAX_SAMPLES:
                        raise ValueError("voice_note_duration_invalid")
                    output.writeframesraw(bytes(frame.planes[0])[: frame.samples * 2])
            for frame in resampler.resample(None):
                sample_count += frame.samples
                if sample_count > MAX_SAMPLES:
                    raise ValueError("voice_note_duration_invalid")
                output.writeframesraw(bytes(frame.planes[0])[: frame.samples * 2])
        if sample_count == 0:
            raise ValueError("voice_note_audio_empty")


if __name__ == "__main__":
    try:
        _decode()
    except Exception:
        # The parent receives only a stable category; never echo media or paths.
        sys.exit(1)
