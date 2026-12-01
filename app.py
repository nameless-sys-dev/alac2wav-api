import base64
import json
import logging
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import modal


MAX_UPLOAD_BYTES = 1 << 30       # 1 GiB; adjust for your deployment.
MAX_METADATA_BYTES = 16 << 20    # 16 MiB cap for optional tags.json uploads.
MAX_COVER_BYTES = 32 << 20       # 32 MiB cap per optional cover image upload.
PROBE_TIMEOUT_SECONDS = 15
DECODE_TIMEOUT_SECONDS = 110
ENCODE_TIMEOUT_SECONDS = 110
COPY_CHUNK_BYTES = 4 << 20
ALAC_MAX_CHANNELS = 8
EMPTY_PCM_SHA256 = (
    "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
)

image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("ffmpeg")  # Includes ffprobe.
    .uv_pip_install(
        "fastapi>=0.115,<1",
        "python-multipart>=0.0.20,<1",
        "mutagen==1.47.0",
    )
)

app = modal.App("alac-wav-converter")


@app.function(
    image=image,
    cpu=2,
    memory=2048,
    timeout=240,
    min_containers=0,       # Set to 1 to avoid cold starts; incurs idle cost.
    max_containers=20,
    scaledown_window=300,
)
@modal.concurrent(max_inputs=1)  # Scale horizontally; avoid CPU contention.
@modal.asgi_app()
def api():
    # Imported here so only the Modal package is required locally.
    import io
    from typing import Annotated

    from fastapi import FastAPI, File, HTTPException, UploadFile
    from fastapi.responses import FileResponse
    from mutagen import MutagenError
    from mutagen.mp4 import AtomDataType, MP4, MP4Cover, MP4FreeForm
    from pydantic import BaseModel, BeforeValidator
    from starlette.background import BackgroundTask

    logger = logging.getLogger("alac-wav-converter")

    web = FastAPI(
        title="ALAC <-> WAV Lossless Converter & Verifier",
        version="2.0.0",
        description=(
            "Convert ALAC M4A to lossless PCM WAV (with MP4 tag/artwork "
            "extraction), convert lossless PCM WAV to verified ALAC M4A "
            "(with optional MP4 tag/artwork embedding), and verify ALAC files."
        ),
    )

    class ErrorBody(BaseModel):
        # FastAPI validation errors use a list; application errors use a string.
        detail: str | list[dict[str, Any]]

    def str_to_upload_file(value: str, filename: str = "upload.bin") -> UploadFile:
        # Starlette decodes multipart fields lacking a `filename` as latin-1 str.
        try:
            raw = value.encode("latin-1")
        except UnicodeEncodeError:
            raw = value.encode("utf-8")
        return UploadFile(filename=filename, file=io.BytesIO(raw))

    def coerce_optional_upload(value: Any) -> Any:
        if value is None or value == "":
            return None
        if isinstance(value, str):
            return str_to_upload_file(value)
        return value

    def coerce_upload_list(value: Any) -> Any:
        if value is None or value == "":
            return []
        if not isinstance(value, list):
            value = [value]
        uploads: list[Any] = []
        for item in value:
            if item is None or item == "":
                continue
            if isinstance(item, str):
                uploads.append(str_to_upload_file(item))
            else:
                uploads.append(item)
        return uploads

    OptionalUploadFile = Annotated[
        UploadFile | None,
        BeforeValidator(
            coerce_optional_upload,
            json_schema_input_type=UploadFile,
        ),
    ]
    OptionalUploadFileList = Annotated[
        list[UploadFile],
        BeforeValidator(
            coerce_upload_list,
            json_schema_input_type=list[UploadFile],
        ),
    ]

    class VerificationReport(BaseModel):
        valid: bool
        codec: str
        bit_depth: int
        sample_rate: int
        channels: int
        samples_per_channel: int
        pcm_sha256: str
        has_tags: bool
        cover_count: int
        reference_wav_matched: bool | None = None

    @dataclass(frozen=True)
    class AlacStreamInfo:
        index: int
        bit_depth: int
        sample_rate: int
        channels: int
        nb_samples: int

    @dataclass(frozen=True)
    class WavStreamInfo:
        index: int
        codec_name: str
        source_bit_depth: int
        alac_bit_depth: int
        alac_sample_fmt: str
        verify_pcm_codec: str
        sample_rate: int
        channels: int

    @dataclass(frozen=True)
    class AlacVerificationResult:
        stream: AlacStreamInfo
        pcm_sha256: str
        has_tags: bool
        cover_count: int

    def integer(value: Any) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    def run_command(
        argv: list[str],
        timeout_seconds: int,
        error_status: int,
        error_message: str,
    ) -> bytes:
        # No shell: filenames and metadata cannot become shell commands.
        try:
            result = subprocess.run(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            # subprocess.run kills and waits for the child on timeout.
            raise HTTPException(
                status_code=504,
                detail="Media processing timed out; no partial result is returned.",
            ) from exc

        if result.returncode != 0:
            logger.warning(
                "%s\n%s",
                error_message,
                result.stderr.decode("utf-8", errors="replace")[-2000:],
            )
            raise HTTPException(
                status_code=error_status,
                detail=error_message,
            )

        return result.stdout

    def save_upload(
        upload: UploadFile,
        destination: Path,
        max_bytes: int | None = None,
        empty_message: str = "The upload is empty.",
    ) -> int:
        limit = MAX_UPLOAD_BYTES if max_bytes is None else max_bytes
        size = 0
        try:
            upload.file.seek(0)
            with destination.open("wb") as output:
                while chunk := upload.file.read(COPY_CHUNK_BYTES):
                    size += len(chunk)
                    if size > limit:
                        raise HTTPException(
                            status_code=413,
                            detail=f"File exceeds {limit} bytes.",
                        )
                    output.write(chunk)

            if size == 0:
                raise HTTPException(status_code=415, detail=empty_message)
            return size
        finally:
            # Release FastAPI's spooled upload before processing.
            upload.file.close()

    def json_tag_value(value: Any) -> Any:
        """Export tag values without discarding binary/freeform payloads."""
        if isinstance(value, MP4FreeForm):
            result: dict[str, Any] = {
                "type": "mp4_freeform",
                "dataformat": int(value.dataformat),
                "version": int(value.version),
                "base64": base64.b64encode(bytes(value)).decode("ascii"),
            }

            # Keep the original bytes above; add a readable view for UTF-8 tags.
            if int(value.dataformat) == 1:
                try:
                    result["text"] = bytes(value).decode("utf-8")
                except UnicodeDecodeError:
                    pass

            return result

        if isinstance(value, (bytes, bytearray)):
            return {
                "type": "binary",
                "base64": base64.b64encode(bytes(value)).decode("ascii"),
            }

        if isinstance(value, (list, tuple)):
            return [json_tag_value(item) for item in value]

        if value is None or isinstance(value, (str, int, float, bool)):
            return value

        raise TypeError(f"Unsupported tag value type: {type(value).__name__}")

    def restore_tag_value(key: str, value: Any) -> Any:
        """Reconstruct Mutagen MP4 tag values from exported JSON structures."""
        if isinstance(value, dict):
            kind = value.get("type")
            if kind == "mp4_freeform":
                b64 = value.get("base64")
                if not isinstance(b64, str):
                    raise ValueError("Freeform tag is missing base64 payload.")
                raw = base64.b64decode(b64, validate=True)
                dataformat = AtomDataType(
                    integer(value.get("dataformat", int(AtomDataType.UTF8)))
                )
                return MP4FreeForm(raw, dataformat=dataformat)

            if kind == "binary":
                b64 = value.get("base64")
                if not isinstance(b64, str):
                    raise ValueError("Binary tag is missing base64 payload.")
                return base64.b64decode(b64, validate=True)

            raise ValueError(f"Unsupported structured tag type: {kind!r}")

        if isinstance(value, list):
            # Mutagen expects (number, total) tuples for track/disc atoms.
            if key in ("trkn", "disk"):
                tuples = []
                for item in value:
                    if not isinstance(item, (list, tuple)) or len(item) != 2:
                        raise ValueError(
                            f"Tag '{key}' items must be 2-element integer pairs."
                        )
                    tuples.append((int(item[0]), int(item[1])))
                return tuples
            return [restore_tag_value(key, item) for item in value]

        if isinstance(value, (str, int, float, bool)):
            return value

        raise ValueError(f"Unsupported tag JSON value for '{key}'.")

    def image_extension(data: bytes) -> str:
        # Inspect signatures without decoding or re-encoding the image.
        if data.startswith(b"\xff\xd8"):
            return ".jpg"
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return ".png"
        if data.startswith((b"GIF87a", b"GIF89a")):
            return ".gif"
        if data.startswith(b"BM"):
            return ".bmp"
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return ".webp"
        return ".bin"  # Preserve unknown artwork bytes unchanged.

    def extract_sidecars(source: Path, directory: Path) -> list[Path]:
        try:
            media = MP4(str(source))
            tags = media.tags or {}
            files = []

            # covr contains artwork, which is exported separately.
            exported_tags = {
                key: json_tag_value(value)
                for key, value in tags.items()
                if key != "covr"
            }

            if exported_tags:
                tags_path = directory / "tags.json"
                tags_path.write_text(
                    json.dumps(
                        {
                            "tag_format": "MP4/iTunes",
                            "tags": exported_tags,
                        },
                        ensure_ascii=False,
                        allow_nan=False,
                        indent=2,
                    ) + "\n",
                    encoding="utf-8",
                )
                files.append(tags_path)

            # Export every embedded cover, not just the first.
            for number, cover in enumerate(tags.get("covr", []), start=1):
                data = bytes(cover)
                path = directory / (
                    f"cover-{number:02d}{image_extension(data)}"
                )
                path.write_bytes(data)
                files.append(path)

            return files

        except (MutagenError, TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=422,
                detail="Cannot safely extract the MP4 tags or artwork.",
            ) from exc

    def apply_sidecars(
        m4a_path: Path,
        tags_path: Path | None,
        cover_paths: list[Path],
    ) -> None:
        """Embed optional MP4/iTunes tags and JPEG/PNG covers into an M4A."""
        if tags_path is None and not cover_paths:
            return

        try:
            media = MP4(str(m4a_path))
            if media.tags is None:
                media.add_tags()

            if tags_path is not None:
                payload = json.loads(tags_path.read_text(encoding="utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("tags.json root must be a JSON object.")

                tag_format = payload.get("tag_format")
                if tag_format not in (None, "MP4/iTunes"):
                    raise ValueError(
                        f"Unsupported tag_format: {tag_format!r}."
                    )

                raw_tags = payload.get("tags")
                if not isinstance(raw_tags, dict):
                    raise ValueError("tags.json must contain a 'tags' object.")

                for key, raw_value in raw_tags.items():
                    if not isinstance(key, str) or key == "covr":
                        continue
                    media.tags[key] = restore_tag_value(key, raw_value)

            if cover_paths:
                covers: list[MP4Cover] = []
                for cover_path in cover_paths:
                    data = cover_path.read_bytes()
                    ext = image_extension(data)
                    if ext == ".jpg":
                        fmt = MP4Cover.FORMAT_JPEG
                    elif ext == ".png":
                        fmt = MP4Cover.FORMAT_PNG
                    else:
                        raise HTTPException(
                            status_code=422,
                            detail=(
                                "Cover artwork must be valid JPEG or PNG "
                                "for MP4/M4A embedding."
                            ),
                        )
                    covers.append(MP4Cover(data, imageformat=fmt))
                media.tags["covr"] = covers

            media.save()

        except HTTPException:
            raise
        except (MutagenError, json.JSONDecodeError, TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=422,
                detail="Invalid MP4 tags JSON or cover artwork.",
            ) from exc

    def probe_alac_stream(
        source: Path,
        invalid_container_status: int = 415,
        invalid_stream_status: int = 422,
    ) -> AlacStreamInfo:
        """Inspect and validate an MP4/M4A container holding a single ALAC stream."""
        probe = json.loads(
            run_command(
                [
                    "ffprobe",
                    "-v", "error",
                    "-protocol_whitelist", "file",
                    "-f", "mov",
                    "-ignore_editlist", "1",
                    "-select_streams", "a",
                    "-show_entries",
                    (
                        "stream=index,codec_name,sample_rate,channels,"
                        "bits_per_raw_sample,nb_samples,duration_ts"
                    ),
                    "-of", "json",
                    str(source),
                ],
                PROBE_TIMEOUT_SECONDS,
                invalid_container_status,
                "Input is not a readable MP4/M4A file.",
            )
        )

        streams = probe.get("streams", [])
        if not streams:
            raise HTTPException(
                status_code=invalid_container_status,
                detail="No audio stream was found.",
            )
        if len(streams) != 1:
            raise HTTPException(
                status_code=invalid_stream_status,
                detail="Exactly one audio stream is required.",
            )

        stream = streams[0]
        if stream.get("codec_name") != "alac":
            raise HTTPException(
                status_code=invalid_container_status,
                detail="The audio codec must be ALAC.",
            )

        # Use the ALAC-declared precision, not sample_fmt.
        # In particular, 24-bit ALAC normally decodes as s32p.
        source_bits = integer(stream.get("bits_per_raw_sample"))
        if source_bits not in (16, 20, 24):
            raise HTTPException(
                status_code=invalid_stream_status,
                detail=(
                    f"ALAC bit depth is {source_bits or 'unknown'}. "
                    "Lossless 16/24-bit output requires "
                    "16-, 20-, or 24-bit ALAC; refusing to truncate or guess."
                ),
            )

        sample_rate = integer(stream.get("sample_rate"))
        channels = integer(stream.get("channels"))
        if sample_rate <= 0 or channels <= 0:
            raise HTTPException(
                status_code=invalid_stream_status,
                detail="The ALAC sample rate or channel count is invalid.",
            )

        # FFmpeg 6.1+ omits nb_samples when -ignore_editlist 1 is active,
        # while duration_ts reports the track duration in sample units.
        nb_samples = integer(stream.get("nb_samples"))
        if nb_samples <= 0:
            nb_samples = integer(stream.get("duration_ts"))

        return AlacStreamInfo(
            index=integer(stream.get("index")),
            bit_depth=source_bits,
            sample_rate=sample_rate,
            channels=channels,
            nb_samples=nb_samples,
        )

    def probe_wav_stream(source: Path) -> WavStreamInfo:
        """Inspect and validate a RIFF/RF64 WAV file holding lossless integer PCM."""
        probe = json.loads(
            run_command(
                [
                    "ffprobe",
                    "-v", "error",
                    "-protocol_whitelist", "file",
                    "-f", "wav",
                    "-select_streams", "a",
                    "-show_entries",
                    (
                        "stream=index,codec_name,sample_rate,channels,"
                        "bits_per_sample,bits_per_raw_sample"
                    ),
                    "-of", "json",
                    str(source),
                ],
                PROBE_TIMEOUT_SECONDS,
                415,
                "Input is not a readable WAV file.",
            )
        )

        streams = probe.get("streams", [])
        if not streams:
            raise HTTPException(
                status_code=415,
                detail="No audio stream was found in the WAV file.",
            )
        if len(streams) != 1:
            raise HTTPException(
                status_code=422,
                detail="Exactly one audio stream is required.",
            )

        stream = streams[0]
        codec_name = stream.get("codec_name") or ""
        raw_bits = integer(stream.get("bits_per_raw_sample"))
        container_bits = integer(stream.get("bits_per_sample"))
        effective_bits = raw_bits or container_bits

        if codec_name == "pcm_u8":
            # 8-bit unsigned PCM maps losslessly to 16-bit signed ALAC.
            source_bits = 8
            alac_bits = 16
            alac_sample_fmt = "s16p"
            verify_pcm_codec = "pcm_s16le"
        elif codec_name == "pcm_s16le":
            source_bits = 16
            alac_bits = 16
            alac_sample_fmt = "s16p"
            verify_pcm_codec = "pcm_s16le"
        elif codec_name == "pcm_s24le":
            source_bits = 24
            alac_bits = 24
            alac_sample_fmt = "s32p"
            verify_pcm_codec = "pcm_s24le"
        elif codec_name == "pcm_s32le":
            if effective_bits == 16:
                source_bits = 16
                alac_bits = 16
                alac_sample_fmt = "s16p"
                verify_pcm_codec = "pcm_s16le"
            elif effective_bits in (20, 24):
                source_bits = effective_bits
                alac_bits = effective_bits
                alac_sample_fmt = "s32p"
                verify_pcm_codec = "pcm_s24le"
            else:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        "32-bit integer WAV cannot be losslessly converted to "
                        "24-bit ALAC without truncating low bits; refusing to truncate."
                    ),
                )
        else:
            raise HTTPException(
                status_code=415,
                detail=(
                    f"Unsupported WAV audio codec '{codec_name or 'unknown'}'. "
                    "Uncompressed 8-, 16-, 20-, or 24-bit integer PCM WAV is required."
                ),
            )

        sample_rate = integer(stream.get("sample_rate"))
        channels = integer(stream.get("channels"))
        if sample_rate <= 0 or channels <= 0:
            raise HTTPException(
                status_code=422,
                detail="The WAV sample rate or channel count is invalid.",
            )
        if channels > ALAC_MAX_CHANNELS:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"WAV has {channels} channels, exceeding the ALAC "
                    f"maximum of {ALAC_MAX_CHANNELS} channels."
                ),
            )

        return WavStreamInfo(
            index=integer(stream.get("index")),
            codec_name=codec_name,
            source_bit_depth=source_bits,
            alac_bit_depth=alac_bits,
            alac_sample_fmt=alac_sample_fmt,
            verify_pcm_codec=verify_pcm_codec,
            sample_rate=sample_rate,
            channels=channels,
        )

    def compute_pcm_sha256(
        input_path: Path,
        input_format: str,
        extra_input_args: list[str],
        stream_index: int,
        pcm_codec: str,
        error_status: int,
        error_message: str,
    ) -> str:
        """
        Decode an audio stream strictly in-memory to canonical little-endian
        integer PCM and compute a SHA-256 checksum over all decoded samples.
        """
        stdout = run_command(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel", "error",
                "-nostdin",
                "-xerror",
                "-filter_threads", "1",

                # Input options.
                "-protocol_whitelist", "file",
                "-f", input_format,
                *extra_input_args,
                "-err_detect", "explode",
                "-threads:a", "1",
                "-i", str(input_path),

                # Only the target audio stream.
                "-map", f"0:{stream_index}",
                "-vn",
                "-sn",
                "-dn",

                # Canonical integer PCM without dithering or resampling.
                "-c:a", pcm_codec,
                "-threads:a", "1",
                "-af", "aresample=dither_method=none",

                # Hash raw PCM sample bytes directly to stdout.
                "-f", "hash",
                "-hash", "sha256",
                "-",
            ],
            DECODE_TIMEOUT_SECONDS,
            error_status,
            error_message,
        )

        text = stdout.decode("utf-8", errors="replace").strip()
        prefix = "SHA256="
        if not text.startswith(prefix) or len(text) != len(prefix) + 64:
            raise HTTPException(
                status_code=500,
                detail="Unexpected PCM checksum output during ALAC verification.",
            )
        return text[len(prefix):].lower()

    def verify_alac_file(
        m4a_path: Path,
        expected_wav: WavStreamInfo | None = None,
        expected_pcm_sha256: str | None = None,
        failure_status: int = 500,
    ) -> AlacVerificationResult:
        """
        Verify an ALAC M4A file at both the container/metadata level and the
        bit-exact decoded PCM stream level.
        """
        if not m4a_path.is_file() or m4a_path.stat().st_size == 0:
            raise HTTPException(
                status_code=failure_status,
                detail="Output ALAC file is missing or empty.",
            )

        # 1. Verify container and stream headers via ffprobe.
        alac_info = probe_alac_stream(
            m4a_path,
            invalid_container_status=failure_status,
            invalid_stream_status=failure_status,
        )

        if expected_wav is not None:
            if alac_info.bit_depth != expected_wav.alac_bit_depth:
                raise HTTPException(
                    status_code=failure_status,
                    detail=(
                        f"ALAC verification failed: expected {expected_wav.alac_bit_depth}-bit "
                        f"ALAC, got {alac_info.bit_depth}-bit."
                    ),
                )
            if alac_info.sample_rate != expected_wav.sample_rate:
                raise HTTPException(
                    status_code=failure_status,
                    detail=(
                        f"ALAC verification failed: expected {expected_wav.sample_rate} Hz, "
                        f"got {alac_info.sample_rate} Hz."
                    ),
                )
            if alac_info.channels != expected_wav.channels:
                raise HTTPException(
                    status_code=failure_status,
                    detail=(
                        f"ALAC verification failed: expected {expected_wav.channels} channels, "
                        f"got {alac_info.channels}."
                    ),
                )

        # 2. Verify MP4 atom structure with Mutagen.
        try:
            media = MP4(str(m4a_path))
            tags = media.tags or {}
            cover_count = len(tags.get("covr", []))
            has_tags = any(key != "covr" for key in tags)
        except MutagenError as exc:
            raise HTTPException(
                status_code=failure_status,
                detail="ALAC verification failed: MP4 container atoms are unreadable.",
            ) from exc

        # 3. Strictly decode every ALAC frame and compute the decoded PCM SHA-256.
        verify_codec = (
            expected_wav.verify_pcm_codec
            if expected_wav is not None
            else ("pcm_s16le" if alac_info.bit_depth == 16 else "pcm_s24le")
        )
        alac_pcm_sha256 = compute_pcm_sha256(
            input_path=m4a_path,
            input_format="mov",
            extra_input_args=["-ignore_editlist", "1"],
            stream_index=alac_info.index,
            pcm_codec=verify_codec,
            error_status=failure_status,
            error_message="ALAC verification decoding failed; bitstream is corrupt.",
        )

        if alac_pcm_sha256 == EMPTY_PCM_SHA256:
            raise HTTPException(
                status_code=422 if expected_wav is not None else failure_status,
                detail="Audio stream contains zero samples.",
            )

        # 4. If a source/reference PCM checksum is provided, require bit-exact equality.
        if (
            expected_pcm_sha256 is not None
            and alac_pcm_sha256 != expected_pcm_sha256
        ):
            raise HTTPException(
                status_code=failure_status,
                detail=(
                    "ALAC verification failed: decoded ALAC PCM samples do not "
                    "match the source WAV samples bit-for-bit."
                ),
            )

        return AlacVerificationResult(
            stream=alac_info,
            pcm_sha256=alac_pcm_sha256,
            has_tags=has_tags,
            cover_count=cover_count,
        )

    alac_to_wav_headers = {
        "X-Source-Bit-Depth": {
            "schema": {"type": "integer", "enum": [16, 20, 24]},
        },
        "X-WAV-Bit-Depth": {
            "schema": {"type": "integer", "enum": [16, 24]},
        },
        "X-Audio-Sample-Rate": {
            "schema": {"type": "integer", "minimum": 1},
        },
        "X-Audio-Channels": {
            "schema": {"type": "integer", "minimum": 1},
        },
    }

    wav_to_alac_headers = {
        "X-Source-Bit-Depth": {
            "schema": {"type": "integer", "enum": [8, 16, 20, 24]},
        },
        "X-ALAC-Bit-Depth": {
            "schema": {"type": "integer", "enum": [16, 20, 24]},
        },
        "X-Audio-Sample-Rate": {
            "schema": {"type": "integer", "minimum": 1},
        },
        "X-Audio-Channels": {
            "schema": {"type": "integer", "minimum": 1, "maximum": 8},
        },
        "X-Audio-Samples": {
            "schema": {"type": "integer", "minimum": 1},
        },
        "X-Verified-PCM-SHA256": {
            "schema": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        },
        "X-ALAC-Verified": {
            "schema": {"type": "string", "enum": ["true"]},
        },
    }

    convert_error_descriptions = {
        413: "Uploaded file exceeds the configured size limit.",
        415: "Input is not a readable MP4/M4A containing ALAC audio.",
        422: (
            "Invalid request, unsupported depth, multiple audio streams, "
            "invalid metadata, or an ALAC decoding error."
        ),
        504: "Media inspection or decoding timed out.",
    }

    wav_to_alac_error_descriptions = {
        413: "Uploaded file exceeds the configured size limit.",
        415: "Input is not a readable uncompressed integer PCM WAV file.",
        422: (
            "Unsupported bit depth (e.g. 32-bit/float), unsupported channel "
            "count, empty audio, invalid tags/artwork, or encoding error."
        ),
        500: "Output ALAC failed post-encode structural or bit-exact PCM verification.",
        504: "Media inspection, encoding, or verification timed out.",
    }

    verify_error_descriptions = {
        413: "Uploaded file exceeds the configured size limit.",
        415: "Input is not a readable ALAC M4A (or reference WAV) file.",
        422: (
            "ALAC stream is corrupt, invalid, empty, or does not match the "
            "provided reference WAV bit-for-bit."
        ),
        504: "Media inspection or verification timed out.",
    }

    @web.post(
        "/convert",
        operation_id="convertAlac",
        summary="Convert ALAC M4A to WAV and extract tags/artwork",
        response_class=FileResponse,
        response_model=None,
        responses={
            200: {
                "description": (
                    "ZIP containing audio.wav, optional tags.json, "
                    "and optional cover-NN image files."
                ),
                "headers": alac_to_wav_headers,
                "content": {
                    "application/zip": {
                        "schema": {"type": "string", "format": "binary"}
                    }
                },
            },
            **{
                status: {
                    "description": description,
                    "model": ErrorBody,
                }
                for status, description in convert_error_descriptions.items()
            },
        },
    )
    def convert(file: UploadFile = File(...)):
        # Do not use a 'with TemporaryDirectory()' block here: the directory
        # must survive until FileResponse finishes sending the archive.
        temporary = tempfile.TemporaryDirectory(
            prefix="alac-",
            ignore_cleanup_errors=True,
        )
        directory = Path(temporary.name)

        try:
            source = directory / "input.m4a"
            save_upload(file, source)

            stream = probe_alac_stream(source)
            wav_bits = 16 if stream.bit_depth == 16 else 24
            codec = "pcm_s16le" if wav_bits == 16 else "pcm_s24le"
            sample_format = "s16" if wav_bits == 16 else "s32"

            sidecars = extract_sidecars(source, directory)
            wav_path = directory / "audio.wav"

            run_command(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel", "error",
                    "-nostdin",
                    "-y",
                    "-xerror",
                    "-filter_threads", "1",

                    # Input options.
                    "-protocol_whitelist", "file",
                    "-f", "mov",
                    "-ignore_editlist", "1",
                    "-err_detect", "explode",
                    "-threads:a", "1",
                    "-i", str(source),

                    # Only the verified ALAC stream.
                    "-map", f"0:{stream.index}",
                    "-map_metadata", "-1",
                    "-map_chapters", "-1",

                    # Integer PCM at the source resolution or a wider one.
                    "-c:a", codec,
                    "-sample_fmt", sample_format,
                    "-threads:a", "1",

                    # At the unchanged rate/layout, this only handles
                    # planar-to-packed PCM conversion. Dither is disabled.
                    "-af", "aresample=dither_method=none",

                    # No -ar or -ac: preserve sample rate and channel count.
                    "-bitexact",
                    "-rf64", "auto",
                    "-f", "wav",
                    str(wav_path),
                ],
                DECODE_TIMEOUT_SECONDS,
                422,
                "ALAC decoding failed; no partial audio is returned.",
            )

            source.unlink()

            archive_path = directory / "converted.zip"
            members = [wav_path, *sidecars]

            # No DEFLATE compression: fast packaging, low CPU overhead.
            # ZIP64 and RF64 handle outputs exceeding ordinary 4 GiB limits.
            with zipfile.ZipFile(
                archive_path,
                mode="w",
                compression=zipfile.ZIP_STORED,
                allowZip64=True,
            ) as archive:
                for member in members:
                    archive.write(member, arcname=member.name)

            # Keep only the archive while the client downloads it.
            for member in members:
                member.unlink()

            return FileResponse(
                path=archive_path,
                media_type="application/zip",
                filename="converted.zip",
                headers={
                    "X-Source-Bit-Depth": str(stream.bit_depth),
                    "X-WAV-Bit-Depth": str(wav_bits),
                    "X-Audio-Sample-Rate": str(stream.sample_rate),
                    "X-Audio-Channels": str(stream.channels),
                },
                # The bound method also keeps TemporaryDirectory alive.
                background=BackgroundTask(temporary.cleanup),
            )

        except Exception:
            temporary.cleanup()
            raise

    @web.post(
        "/wav-to-alac",
        operation_id="convertWavToAlac",
        summary="Convert PCM WAV to lossless ALAC M4A and verify the output",
        response_class=FileResponse,
        response_model=None,
        responses={
            200: {
                "description": (
                    "Verified lossless ALAC M4A file (audio.m4a) with optional "
                    "embedded MP4 tags and cover artwork."
                ),
                "headers": wav_to_alac_headers,
                "content": {
                    "audio/mp4": {
                        "schema": {"type": "string", "format": "binary"}
                    }
                },
            },
            **{
                status: {
                    "description": description,
                    "model": ErrorBody,
                }
                for status, description in wav_to_alac_error_descriptions.items()
            },
        },
    )
    def wav_to_alac(
        file: UploadFile = File(...),
        tags: OptionalUploadFile = File(default=None),
        covers: OptionalUploadFileList = File(default=[]),
    ):
        temporary = tempfile.TemporaryDirectory(
            prefix="wav-to-alac-",
            ignore_cleanup_errors=True,
        )
        directory = Path(temporary.name)

        try:
            source_wav = directory / "input.wav"
            save_upload(file, source_wav)

            tags_path: Path | None = None
            if tags is not None:
                if tags.filename:
                    tags_path = directory / "tags.json"
                    save_upload(
                        tags,
                        tags_path,
                        max_bytes=MAX_METADATA_BYTES,
                        empty_message="The uploaded tags.json file is empty.",
                    )
                else:
                    tags.file.close()

            cover_paths: list[Path] = []
            for idx, cover in enumerate(covers or [], start=1):
                if cover.filename:
                    cover_path = directory / f"cover-{idx:02d}.bin"
                    save_upload(
                        cover,
                        cover_path,
                        max_bytes=MAX_COVER_BYTES,
                        empty_message=f"Uploaded cover #{idx} is empty.",
                    )
                    cover_paths.append(cover_path)
                else:
                    cover.file.close()

            wav_info = probe_wav_stream(source_wav)

            # Compute the canonical source PCM SHA-256 before encoding so we
            # can verify bit-for-bit lossless reconstruction on the output ALAC.
            source_pcm_sha256 = compute_pcm_sha256(
                input_path=source_wav,
                input_format="wav",
                extra_input_args=[],
                stream_index=wav_info.index,
                pcm_codec=wav_info.verify_pcm_codec,
                error_status=422,
                error_message="WAV audio stream is corrupt or unreadable.",
            )

            m4a_path = directory / "audio.m4a"
            run_command(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel", "error",
                    "-nostdin",
                    "-y",
                    "-xerror",
                    "-filter_threads", "1",

                    # Input options.
                    "-protocol_whitelist", "file",
                    "-f", "wav",
                    "-err_detect", "explode",
                    "-threads:a", "1",
                    "-i", str(source_wav),

                    # Only the verified PCM audio stream.
                    "-map", f"0:{wav_info.index}",
                    "-map_metadata", "-1",
                    "-map_chapters", "-1",

                    # Lossless ALAC at the exact source precision.
                    "-c:a", "alac",
                    "-sample_fmt", wav_info.alac_sample_fmt,
                    "-threads:a", "1",

                    # Packed-to-planar conversion without resampling or dither.
                    "-af", "aresample=dither_method=none",

                    # Preserve exact sample rate and channel count.
                    "-bitexact",
                    "-movflags", "+faststart",
                    "-f", "mp4",
                    str(m4a_path),
                ],
                ENCODE_TIMEOUT_SECONDS,
                422,
                "ALAC encoding failed; no partial audio is returned.",
            )

            # Embed optional MP4 tags and cover artwork before final verification
            # so the returned M4A is verified in its exact final state.
            apply_sidecars(m4a_path, tags_path, cover_paths)

            verification = verify_alac_file(
                m4a_path=m4a_path,
                expected_wav=wav_info,
                expected_pcm_sha256=source_pcm_sha256,
                failure_status=500,
            )

            # Remove temporary inputs so only audio.m4a remains during download.
            source_wav.unlink(missing_ok=True)
            if tags_path is not None:
                tags_path.unlink(missing_ok=True)
            for cover_path in cover_paths:
                cover_path.unlink(missing_ok=True)

            return FileResponse(
                path=m4a_path,
                media_type="audio/mp4",
                filename="audio.m4a",
                headers={
                    "X-Source-Bit-Depth": str(wav_info.source_bit_depth),
                    "X-ALAC-Bit-Depth": str(verification.stream.bit_depth),
                    "X-Audio-Sample-Rate": str(verification.stream.sample_rate),
                    "X-Audio-Channels": str(verification.stream.channels),
                    "X-Audio-Samples": str(verification.stream.nb_samples),
                    "X-Verified-PCM-SHA256": verification.pcm_sha256,
                    "X-ALAC-Verified": "true",
                },
                background=BackgroundTask(temporary.cleanup),
            )

        except Exception:
            temporary.cleanup()
            raise

    @web.post(
        "/verify-alac",
        operation_id="verifyAlac",
        summary="Verify an ALAC M4A file (and optionally compare against a reference WAV)",
        response_model=VerificationReport,
        responses={
            **{
                status: {
                    "description": description,
                    "model": ErrorBody,
                }
                for status, description in verify_error_descriptions.items()
            },
        },
    )
    def verify_alac(
        file: UploadFile = File(...),
        reference_wav: OptionalUploadFile = File(default=None),
    ) -> VerificationReport:
        with tempfile.TemporaryDirectory(
            prefix="verify-alac-",
            ignore_cleanup_errors=True,
        ) as temp_dir:
            directory = Path(temp_dir)
            m4a_path = directory / "candidate.m4a"
            save_upload(file, m4a_path)

            expected_wav: WavStreamInfo | None = None
            expected_sha256: str | None = None

            if reference_wav is not None:
                if reference_wav.filename:
                    ref_path = directory / "reference.wav"
                    save_upload(reference_wav, ref_path)
                    expected_wav = probe_wav_stream(ref_path)
                    expected_sha256 = compute_pcm_sha256(
                        input_path=ref_path,
                        input_format="wav",
                        extra_input_args=[],
                        stream_index=expected_wav.index,
                        pcm_codec=expected_wav.verify_pcm_codec,
                        error_status=422,
                        error_message="Reference WAV audio stream is corrupt or unreadable.",
                    )
                else:
                    reference_wav.file.close()

            result = verify_alac_file(
                m4a_path=m4a_path,
                expected_wav=expected_wav,
                expected_pcm_sha256=expected_sha256,
                failure_status=422,
            )

            return VerificationReport(
                valid=True,
                codec="alac",
                bit_depth=result.stream.bit_depth,
                sample_rate=result.stream.sample_rate,
                channels=result.stream.channels,
                samples_per_channel=result.stream.nb_samples,
                pcm_sha256=result.pcm_sha256,
                has_tags=result.has_tags,
                cover_count=result.cover_count,
                reference_wav_matched=(
                    True if expected_wav is not None else None
                ),
            )

    return web