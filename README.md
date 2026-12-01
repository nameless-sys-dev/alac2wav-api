# Lossless ALAC ↔ WAV Audio Service

A serverless FastAPI service deployed on [Modal](https://modal.com) for bit-exact, bidirectional conversion between Apple Lossless (`ALAC` in `.m4a`) and uncompressed integer `PCM WAV`, complete with MP4/iTunes metadata sidecar round-tripping and cryptographic PCM verification.

## Features

- **Bit-Exact Audio Processing:** Preserves original sample rates, channel layouts, and integer bit depths without dithering, resampling, or silent bit-depth truncation.
  - **ALAC → WAV:** Converts 16-, 20-, and 24-bit ALAC streams into 16-bit (`pcm_s16le`) or 24-bit (`pcm_s24le`) WAV (20-bit ALAC is losslessly padded into 24-bit WAV).
  - **WAV → ALAC:** Encodes uncompressed 8-, 16-, 20-, or 24-bit integer PCM WAV inputs (up to 8 channels) into `.m4a` ALAC. Rejects 32-bit integer and floating-point WAV inputs rather than truncating precision.
- **Metadata & Multi-Artwork Round-Tripping:**
  - Exports all MP4/iTunes tags (including binary and `MP4FreeForm` atoms via Base64) to `tags.json` and extracts every embedded cover image (`cover-01.<ext>`, `cover-02.<ext>`, etc.) without re-encoding.
  - Re-embeds `tags.json` and JPEG/PNG cover artwork when encoding WAV back to ALAC.
- **End-to-End ALAC Verification:**
  - Validates MP4/M4A container atoms via `ffprobe` and `mutagen`, checks stream parameters, decodes every frame strictly (`-err_detect explode -xerror`), and verifies bit-exact PCM SHA-256 checksums.
  - Runs automatically before returning files from `/wav-to-alac` and is exposed directly via `/verify-alac`.
- **Large File Support:** Streams uploads up to 1 GiB in 4 MiB chunks and supports RF64 WAV and ZIP64 archives for outputs exceeding 4 GiB.

## Repository Structure

```text
.
├── .github/
│   └── workflows/
│       └── ci.yml        # GitHub Actions workflow for offline pytest runs
├── .gitignore
├── .python-version       # Pins Python 3.12 for uv
├── pyproject.toml        # Project dependencies and pytest configuration
├── uv.lock               # Locked dependency graph for reproducible installs
├── app.py                # Modal + FastAPI application
└── tests/
    ├── __init__.py
    ├── conftest.py       # Local FastAPI test client & synthetic WAV/image fixtures
    └── test_api.py       # Offline unit and round-trip verification tests
```

## Requirements & Setup

### Prerequisites

- [uv](https://docs.astral.sh/uv/) (manages Python 3.12 and virtual environments automatically)
- `ffmpeg` and `ffprobe` on your `PATH` (for running media conversion tests locally)
- A [Modal](https://modal.com) account (for cloud deployment)

### Local Installation

Clone the repository and sync dependencies from `uv.lock`:

```bash
uv sync
```

If you modify dependencies in `pyproject.toml`, update the lockfile with:

```bash
uv lock
```

### Modal Development & Deployment

Authenticate with Modal once:

```bash
uv run modal setup
```

Run an ephemeral development server:

```bash
uv run modal serve app.py
```

Deploy to production:

```bash
uv run modal deploy app.py
```

> **Note on Modal Image Builds:** The container image uses `ubuntu:24.04` with Python 3.12, `.uv_pip_install(...)`, and fast `ffmpeg`/`ffprobe` provisioning (either via regional Ubuntu mirrors with IPv4 forced or static `portable-ffmpeg` binaries) to avoid slow `apt` stalls during image builds.

## Testing & Continuous Integration

### Running Offline Unit Tests Locally

The test suite unwraps the local FastAPI app directly from `@modal.asgi_app()` and generates synthetic PCM WAV, PNG, JPEG, and M4A fixtures in memory—no Modal credentials or internet access are required:

```bash
uv run pytest -v
```

The test suite in `tests/test_api.py` covers:
- OpenAPI route registration and input validation (`413` size limits for audio and `tags.json`, `415` empty or non-ALAC uploads).
- Bit-exact `WAV → ALAC → WAV` round-trips across 8-, 16-, and 24-bit depths and up to 8 channels.
- `MP4/iTunes` metadata (`tags.json`), `MP4FreeForm` atoms, and multi-cover (`cover-01.png`, `cover-02.jpg`) preservation.
- Standalone and reference-WAV verification via `/verify-alac`, including detection of mismatched audio and corrupted bitstreams.
- Rejection of unsupported inputs (32-bit integer WAV, >8-channel WAV, and non-JPEG/PNG cover artwork).

### GitHub Actions CI

`.github/workflows/ci.yml` runs on pushes to `main` and all pull requests:
1. Verifies `ffmpeg` and `ffprobe` are available on the `ubuntu-latest` runner (skipping `apt-get` when pre-installed, with a fast IPv4 mirror fallback if missing).
2. Installs Python 3.12 and locked dependencies via `uv sync --locked`.
3. Executes `uv run pytest -v`.

## API Reference

### 1. Convert ALAC to WAV (`POST /convert`)

Converts a single-stream ALAC `.m4a` file into a `ZIP_STORED` archive (`converted.zip`) containing `audio.wav`, optional `tags.json`, and optional `cover-NN.<ext>` files.

**Request (`multipart/form-data`):**

- `file` *(required)*: Source `.m4a` file containing a single 16-, 20-, or 24-bit ALAC stream.

**Example:**

```bash
curl -X POST "https://<your-modal-url>/convert" \
  -F "file=@track.m4a" \
  -o converted.zip
```

**Response Headers:**

- `X-Source-Bit-Depth`: Original ALAC bit depth (`16`, `20`, or `24`)
- `X-WAV-Bit-Depth`: Output PCM WAV bit depth (`16` or `24`)
- `X-Audio-Sample-Rate`: Sample rate in Hz
- `X-Audio-Channels`: Number of audio channels

---

### 2. Convert WAV to ALAC (`POST /wav-to-alac`)

Converts an uncompressed integer PCM WAV file into a verified `audio.m4a` file, optionally embedding metadata and cover artwork exported from `/convert`.

**Request (`multipart/form-data`):**

- `file` *(required)*: Source 8-, 16-, 20-, or 24-bit integer PCM `.wav` file (1–8 channels).
- `tags` *(optional)*: `tags.json` sidecar file (`MP4/iTunes` format).
- `covers` *(optional, repeatable)*: One or more JPEG or PNG cover image files.

**Example:**

```bash
curl -X POST "https://<your-modal-url>/wav-to-alac" \
  -F "file=@audio.wav" \
  -F "tags=@tags.json" \
  -F "covers=@cover-01.jpg" \
  -o audio.m4a
```

**Response Headers:**

- `X-ALAC-Verified`: `true` once structural and PCM round-trip verification succeeds
- `X-Verified-PCM-SHA256`: SHA-256 digest of the verified decoded PCM stream
- `X-Source-Bit-Depth`: Input WAV bit depth (`8`, `16`, `20`, or `24`)
- `X-ALAC-Bit-Depth`: Encoded ALAC bit depth (`16`, `20`, or `24`)
- `X-Audio-Sample-Rate`: Sample rate in Hz
- `X-Audio-Channels`: Number of audio channels
- `X-Audio-Samples`: Total samples per channel

---

### 3. Verify ALAC File (`POST /verify-alac`)

Inspects an `.m4a` ALAC file for container integrity, valid stream metadata, error-free frame decoding, and optional bit-exact PCM equality against a reference WAV file.

**Request (`multipart/form-data`):**

- `file` *(required)*: `.m4a` file to verify.
- `reference_wav` *(optional)*: Original PCM `.wav` file to confirm identical decoded PCM SHA-256 hashes.

**Example:**

```bash
curl -X POST "https://<your-modal-url>/verify-alac" \
  -F "file=@audio.m4a" \
  -F "reference_wav=@audio.wav"
```

## HTTP Status Codes

| Status | Meaning |
| --- | --- |
| `200` | Conversion or verification succeeded. |
| `413` | Uploaded payload exceeds configured limits (`MAX_UPLOAD_BYTES`, `MAX_METADATA_BYTES`, or `MAX_COVER_BYTES`). |
| `415` | Empty upload, unreadable container, or unsupported audio codec. |
| `422` | Unsupported bit depth/channel count, multiple audio streams, invalid metadata/artwork, or decoding/verification failure. |
| `500` | Output ALAC failed post-encode structural or bit-exact PCM verification. |
| `504` | Media inspection, encoding, or decoding exceeded configured timeouts. |

## Configuration

Key operational constants at the top of `app.py`:

| Constant / Setting | Default | Description |
| --- | --- | --- |
| `MAX_UPLOAD_BYTES` | `1 << 30` (1 GiB) | Maximum allowed audio upload size per request. |
| `MAX_METADATA_BYTES` | `16 << 20` (16 MiB) | Maximum allowed size for optional `tags.json` uploads. |
| `MAX_COVER_BYTES` | `32 << 20` (32 MiB) | Maximum allowed size per optional cover image upload. |
| `PROBE_TIMEOUT_SECONDS` | `15` | Timeout for `ffprobe` container/stream inspection. |
| `DECODE_TIMEOUT_SECONDS` | `110` | Timeout for `ffmpeg` ALAC decoding and checksum verification passes. |
| `ENCODE_TIMEOUT_SECONDS` | `110` | Timeout for `ffmpeg` WAV-to-ALAC encoding passes. |
| `COPY_CHUNK_BYTES` | `4 << 20` (4 MiB) | Stream chunk size when spooling uploads to disk. |
| `ALAC_MAX_CHANNELS` | `8` | Maximum supported audio channel count for ALAC encoding. |
| `cpu` / `memory` | `2` vCPU / `2048` MiB | Modal container compute allocation (`timeout=240`s). |
| `max_inputs` | `1` | Isolates each request to its own container to avoid CPU contention. |
| `min_containers` / `max_containers` | `0` / `20` | Autoscaling bounds (`scaledown_window=300`s). |