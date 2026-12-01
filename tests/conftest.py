import math
import shutil
import struct
import subprocess
import wave
import zlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app as app_module

HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def _extract_fastapi_app():
    """Return the local FastAPI instance without invoking Modal cloud."""
    fn = app_module.api
    if hasattr(fn, "get_raw_f"):
        return fn.get_raw_f()()
    if hasattr(fn, "local"):
        return fn.local()
    return fn()


@pytest.fixture(scope="session")
def fastapi_app():
    return _extract_fastapi_app()


@pytest.fixture()
def client(fastapi_app):
    with TestClient(fastapi_app) as test_client:
        yield test_client


def make_pcm_wav_bytes(
    *,
    sample_rate: int = 44100,
    channels: int = 2,
    sample_width_bytes: int = 2,
    duration_seconds: float = 0.1,
    frequency_hz: float = 440.0,
) -> bytes:
    """
    Generate a valid uncompressed integer PCM WAV file in memory.
    sample_width_bytes: 1 (8-bit unsigned), 2 (16-bit signed), 3 (24-bit signed), 4 (32-bit signed).
    """
    import io

    num_frames = int(sample_rate * duration_seconds)
    buf = io.BytesIO()

    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sample_width_bytes)
        wf.setframerate(sample_rate)

        frames = bytearray()
        for n in range(num_frames):
            t = n / sample_rate
            for ch in range(channels):
                # Slight per-channel frequency offset so channels are distinct.
                val = math.sin(2.0 * math.pi * (frequency_hz + ch * 55.0) * t)
                if sample_width_bytes == 1:
                    # 8-bit WAV PCM is unsigned [0, 255].
                    u8 = int(round((val * 0.8 + 1.0) * 127.5))
                    frames.append(max(0, min(255, u8)))
                elif sample_width_bytes == 2:
                    s16 = int(round(val * 0.8 * 32767))
                    frames.extend(struct.pack("<h", s16))
                elif sample_width_bytes == 3:
                    s24 = int(round(val * 0.8 * 8388607))
                    frames.extend(struct.pack("<i", s24)[:3])
                elif sample_width_bytes == 4:
                    s32 = int(round(val * 0.8 * 2147483647))
                    frames.extend(struct.pack("<i", s32))
                else:
                    raise ValueError(f"Unsupported sample width: {sample_width_bytes}")

        wf.writeframes(bytes(frames))

    return buf.getvalue()


def make_png_bytes() -> bytes:
    """Build a valid 1x1 RGB PNG image in pure Python."""
    raw_scanline = b"\x00\xff\x00\x00"  # filter=0, RGB=(255, 0, 0)
    compressed = zlib.compress(raw_scanline)

    def png_chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", ihdr)
        + png_chunk(b"IDAT", compressed)
        + png_chunk(b"IEND", b"")
    )


def make_jpeg_bytes() -> bytes:
    """Build minimal valid JFIF JPEG bytes in pure Python."""
    return (
        b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
        b"\xff\xd9"
    )


def transcode_wav_to_aac_m4a(wav_bytes: bytes, tmp_path: Path) -> bytes:
    """Create a non-ALAC (AAC) M4A file locally for negative testing."""
    wav_file = tmp_path / "src.wav"
    m4a_file = tmp_path / "aac.m4a"
    wav_file.write_bytes(wav_bytes)
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(wav_file),
            "-c:a",
            "aac",
            "-f",
            "mp4",
            str(m4a_file),
        ],
        check=True,
    )
    return m4a_file.read_bytes()