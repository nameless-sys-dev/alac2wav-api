import io
import json
import subprocess
import wave
import zipfile
from pathlib import Path

import pytest
from mutagen.mp4 import MP4

import app as app_module
from tests.conftest import (
    HAS_FFMPEG,
    make_jpeg_bytes,
    make_pcm_wav_bytes,
    make_png_bytes,
    transcode_wav_to_aac_m4a,
)

requires_ffmpeg = pytest.mark.skipif(
    not HAS_FFMPEG,
    reason="ffmpeg and ffprobe are required for media transcoding tests",
)


# ---------------------------------------------------------------------------
# Fast offline validation tests (no external binaries required)
# ---------------------------------------------------------------------------


def test_openapi_routes_registered(client):
    resp = client.get("/openapi.json")
    assert resp.status_code == 200
    paths = resp.json()["paths"]
    assert "/convert" in paths
    assert "/wav-to-alac" in paths
    assert "/verify-alac" in paths


@pytest.mark.parametrize(
    ("endpoint", "filename"),
    [
        ("/convert", "empty.m4a"),
        ("/wav-to-alac", "empty.wav"),
        ("/verify-alac", "empty.m4a"),
    ],
)
def test_rejects_empty_uploads_with_415(client, endpoint, filename):
    resp = client.post(
        endpoint,
        files={"file": (filename, b"", "application/octet-stream")},
    )
    assert resp.status_code == 415
    assert "empty" in resp.json()["detail"].lower()


def test_rejects_oversized_upload_with_413(client, monkeypatch):
    monkeypatch.setattr(app_module, "MAX_UPLOAD_BYTES", 64)
    resp = client.post(
        "/wav-to-alac",
        files={"file": ("big.wav", b"0" * 128, "audio/wav")},
    )
    assert resp.status_code == 413


def test_rejects_oversized_tags_json_with_413(client, monkeypatch):
    monkeypatch.setattr(app_module, "MAX_METADATA_BYTES", 32)
    wav_bytes = make_pcm_wav_bytes(duration_seconds=0.02)
    resp = client.post(
        "/wav-to-alac",
        files={
            "file": ("audio.wav", wav_bytes, "audio/wav"),
            "tags": ("tags.json", b"{" + b" " * 64 + b"}", "application/json"),
        },
    )
    assert resp.status_code == 413


# ---------------------------------------------------------------------------
# Lossless WAV <-> ALAC round-trip, metadata, and verification tests
# ---------------------------------------------------------------------------


@requires_ffmpeg
@pytest.mark.parametrize(
    ("sample_width", "expected_source_bits", "expected_alac_bits", "channels", "rate"),
    [
        (1, "8", "16", 1, 22050),    # 8-bit unsigned PCM -> 16-bit lossless ALAC
        (2, "16", "16", 2, 44100),   # 16-bit stereo -> 16-bit ALAC
        (3, "24", "24", 2, 48000),   # 24-bit stereo -> 24-bit ALAC
        (2, "16", "16", 8, 48000),   # Max 8 channels supported by ALAC
    ],
)
def test_wav_to_alac_and_back_is_bit_exact(
    client,
    sample_width,
    expected_source_bits,
    expected_alac_bits,
    channels,
    rate,
):
    original_wav = make_pcm_wav_bytes(
        sample_rate=rate,
        channels=channels,
        sample_width_bytes=sample_width,
        duration_seconds=0.05,
    )

    # 1. Encode WAV -> verified ALAC M4A
    encode_resp = client.post(
        "/wav-to-alac",
        files={"file": ("input.wav", original_wav, "audio/wav")},
    )
    assert encode_resp.status_code == 200
    assert encode_resp.headers["X-Source-Bit-Depth"] == expected_source_bits
    assert encode_resp.headers["X-ALAC-Bit-Depth"] == expected_alac_bits
    assert encode_resp.headers["X-Audio-Sample-Rate"] == str(rate)
    assert encode_resp.headers["X-Audio-Channels"] == str(channels)
    assert encode_resp.headers["X-ALAC-Verified"] == "true"
    encoded_sha = encode_resp.headers["X-Verified-PCM-SHA256"]
    assert len(encoded_sha) == 64

    m4a_bytes = encode_resp.content

    # 2. Verify ALAC standalone and against the original reference WAV
    verify_resp = client.post(
        "/verify-alac",
        files={
            "file": ("audio.m4a", m4a_bytes, "audio/mp4"),
            "reference_wav": ("ref.wav", original_wav, "audio/wav"),
        },
    )
    assert verify_resp.status_code == 200
    report = verify_resp.json()
    assert report["valid"] is True
    assert report["codec"] == "alac"
    assert report["bit_depth"] == int(expected_alac_bits)
    assert report["sample_rate"] == rate
    assert report["channels"] == channels
    assert report["pcm_sha256"] == encoded_sha
    assert report["reference_wav_matched"] is True

    # 3. Decode ALAC M4A -> WAV ZIP
    decode_resp = client.post(
        "/convert",
        files={"file": ("audio.m4a", m4a_bytes, "audio/mp4")},
    )
    assert decode_resp.status_code == 200
    assert decode_resp.headers["X-Source-Bit-Depth"] == expected_alac_bits
    assert decode_resp.headers["X-WAV-Bit-Depth"] == expected_alac_bits

    with zipfile.ZipFile(io.BytesIO(decode_resp.content)) as zf:
        assert zf.namelist() == ["audio.wav"]
        roundtrip_wav = zf.read("audio.wav")

    # For 16-bit and 24-bit sources, raw PCM frames must match byte-for-byte.
    if sample_width in (2, 3):
        with (
            wave.open(io.BytesIO(original_wav), "rb") as w_orig,
            wave.open(io.BytesIO(roundtrip_wav), "rb") as w_rt,
        ):
            assert w_rt.getnchannels() == w_orig.getnchannels()
            assert w_rt.getsampwidth() == w_orig.getsampwidth()
            assert w_rt.getframerate() == w_orig.getframerate()
            assert w_rt.readframes(w_rt.getnframes()) == w_orig.readframes(
                w_orig.getnframes()
            )


@requires_ffmpeg
def test_tags_and_multiple_covers_roundtrip(client):
    wav_bytes = make_pcm_wav_bytes(sample_width_bytes=2, duration_seconds=0.05)
    png_bytes = make_png_bytes()
    jpg_bytes = make_jpeg_bytes()

    tags_payload = {
        "tag_format": "MP4/iTunes",
        "tags": {
            "\xa9nam": ["Lossless Track"],
            "\xa9ART": ["Test Artist"],
            "trkn": [[3, 12]],
            "disk": [[1, 1]],
            "----:com.apple.iTunes:CUSTOM_TAG": [
                {
                    "type": "mp4_freeform",
                    "dataformat": 1,
                    "version": 0,
                    "base64": "Y3VzdG9tLXZhbHVl",  # b"custom-value"
                }
            ],
        },
    }

    encode_resp = client.post(
        "/wav-to-alac",
        files=[
            ("file", ("track.wav", wav_bytes, "audio/wav")),
            ("tags", ("tags.json", json.dumps(tags_payload).encode(), "application/json")),
            ("covers", ("front.png", png_bytes, "image/png")),
            ("covers", ("back.jpg", jpg_bytes, "image/jpeg")),
        ],
    )
    assert encode_resp.status_code == 200
    m4a_bytes = encode_resp.content

    # Confirm /verify-alac reports embedded tags and both covers.
    verify_resp = client.post(
        "/verify-alac",
        files={"file": ("track.m4a", m4a_bytes, "audio/mp4")},
    )
    assert verify_resp.status_code == 200
    report = verify_resp.json()
    assert report["has_tags"] is True
    assert report["cover_count"] == 2

    # Confirm /convert extracts audio.wav, tags.json, cover-01.png, and cover-02.jpg.
    decode_resp = client.post(
        "/convert",
        files={"file": ("track.m4a", m4a_bytes, "audio/mp4")},
    )
    assert decode_resp.status_code == 200

    with zipfile.ZipFile(io.BytesIO(decode_resp.content)) as zf:
        names = set(zf.namelist())
        assert names == {"audio.wav", "tags.json", "cover-01.png", "cover-02.jpg"}
        assert zf.read("cover-01.png") == png_bytes
        assert zf.read("cover-02.jpg") == jpg_bytes

        extracted = json.loads(zf.read("tags.json").decode("utf-8"))
        assert extracted["tag_format"] == "MP4/iTunes"
        assert extracted["tags"]["\xa9nam"] == ["Lossless Track"]
        assert extracted["tags"]["\xa9ART"] == ["Test Artist"]
        assert extracted["tags"]["trkn"] == [[3, 12]]
        assert (
            extracted["tags"]["----:com.apple.iTunes:CUSTOM_TAG"][0]["text"]
            == "custom-value"
        )


# ---------------------------------------------------------------------------
# Error handling and edge-case tests
# ---------------------------------------------------------------------------


@requires_ffmpeg
def test_rejects_32bit_integer_wav_without_truncating(client):
    wav_32 = make_pcm_wav_bytes(sample_width_bytes=4, duration_seconds=0.03)
    resp = client.post(
        "/wav-to-alac",
        files={"file": ("int32.wav", wav_32, "audio/wav")},
    )
    assert resp.status_code == 422
    assert "32-bit" in resp.json()["detail"]


@requires_ffmpeg
def test_rejects_more_than_8_channels(client):
    wav_10ch = make_pcm_wav_bytes(
        sample_width_bytes=2,
        channels=10,
        duration_seconds=0.02,
    )
    resp = client.post(
        "/wav-to-alac",
        files={"file": ("10ch.wav", wav_10ch, "audio/wav")},
    )
    assert resp.status_code == 422
    assert "8 channels" in resp.json()["detail"]


@requires_ffmpeg
def test_rejects_non_jpeg_png_cover_art(client):
    wav_bytes = make_pcm_wav_bytes(sample_width_bytes=2, duration_seconds=0.02)
    gif_header = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
    resp = client.post(
        "/wav-to-alac",
        files=[
            ("file", ("audio.wav", wav_bytes, "audio/wav")),
            ("covers", ("cover.gif", gif_header, "image/gif")),
        ],
    )
    assert resp.status_code == 422
    assert "JPEG or PNG" in resp.json()["detail"]


@requires_ffmpeg
def test_rejects_aac_in_m4a_container(client, tmp_path):
    wav_bytes = make_pcm_wav_bytes(sample_width_bytes=2, duration_seconds=0.05)
    aac_m4a = transcode_wav_to_aac_m4a(wav_bytes, tmp_path)

    resp = client.post(
        "/convert",
        files={"file": ("lossy.m4a", aac_m4a, "audio/mp4")},
    )
    assert resp.status_code == 415
    assert "ALAC" in resp.json()["detail"]


@requires_ffmpeg
def test_verify_alac_detects_mismatched_reference_wav(client):
    wav_a = make_pcm_wav_bytes(frequency_hz=440.0, duration_seconds=0.05)
    wav_b = make_pcm_wav_bytes(frequency_hz=880.0, duration_seconds=0.05)

    encode_resp = client.post(
        "/wav-to-alac",
        files={"file": ("a.wav", wav_a, "audio/wav")},
    )
    assert encode_resp.status_code == 200

    verify_resp = client.post(
        "/verify-alac",
        files={
            "file": ("a.m4a", encode_resp.content, "audio/mp4"),
            "reference_wav": ("b.wav", wav_b, "audio/wav"),
        },
    )
    assert verify_resp.status_code == 422
    assert "bit-for-bit" in verify_resp.json()["detail"]


@requires_ffmpeg
def test_verify_alac_detects_corrupted_bitstream(client, tmp_path):
    wav_bytes = make_pcm_wav_bytes(duration_seconds=0.1)
    encode_resp = client.post(
        "/wav-to-alac",
        files={"file": ("clean.wav", wav_bytes, "audio/wav")},
    )
    assert encode_resp.status_code == 200

    # Corrupt bytes inside the mdat payload while keeping MP4 headers intact.
    corrupted = bytearray(encode_resp.content)
    mdat_idx = corrupted.find(b"mdat")
    assert mdat_idx != -1
    for i in range(mdat_idx + 16, min(len(corrupted) - 4, mdat_idx + 80)):
        corrupted[i] ^= 0xFF

    # Ensure Mutagen can still parse the container so the failure comes from ALAC decoding.
    probe_file = tmp_path / "corrupt.m4a"
    probe_file.write_bytes(corrupted)
    assert MP4(str(probe_file)) is not None

    verify_resp = client.post(
        "/verify-alac",
        files={"file": ("corrupt.m4a", bytes(corrupted), "audio/mp4")},
    )
    assert verify_resp.status_code == 422