"""
Audio-transcription fallback for videos with no usable caption track.

Only reached via --whisper. The caption path costs nothing and takes seconds;
this one downloads audio and runs a speech model, so it stays opt-in and asks
before spending anything.

Three providers, selected with --provider:

  groq    OpenAI-compatible API, whisper-large-v3-turbo. Cheap, fast, and has
          a free tier generous enough for occasional use. The default.
  openai  gpt-4o-mini-transcribe. Same wire format, roughly 5x the price.
  local   faster-whisper on this machine. Free, nothing leaves the box, no
          upload cap and so no chunking, but slow on CPU. Needs the extra:
          uv tool install --with faster-whisper ytread

Design notes:

* Audio is transcoded to 16 kHz mono Opus at 32 kbps. Ample for speech
  recognition, and roughly 105 minutes fits inside the 25 MB upload cap, so
  most videos go up in a single request. Raw WAV would fit only ~13 minutes
  and force chunking on nearly everything.
* Splitting happens at chapter boundaries when the video has chapters, so the
  transcribed output keeps the section headings the caption path produces.
  Only an unusually long chapter needs a further time-based split.
* No timestamps are requested, so assembling results is plain concatenation.
  That removes the offset arithmetic that normally makes chunked transcription
  fragile, and it allows cheaper models that cannot return timestamps at all.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import __version__


@dataclass
class Provider:
    name: str
    model: str
    base_url: str = ""
    secret_attrs: tuple[str, ...] = ()
    rate_per_min: float = 0.0      # list price, estimate only
    device: str = "cpu"

    @property
    def is_local(self) -> bool:
        return self.name == "local"


# Rates are list prices as of writing and drift; they only drive the estimate
# shown before spending. Override with YTREAD_RATE_PER_MIN.
PROVIDERS = {
    "groq": Provider(
        name="groq",
        model="whisper-large-v3-turbo",
        base_url="https://api.groq.com/openai/v1",
        secret_attrs=("service", "groq-api-key"),
        rate_per_min=0.04 / 60,
    ),
    "openai": Provider(
        name="openai",
        model="gpt-4o-mini-transcribe",
        base_url="https://api.openai.com/v1",
        secret_attrs=("service", "openai-api-key"),
        rate_per_min=0.003,
    ),
    "local": Provider(name="local", model="small", device="cpu"),
}

DEFAULT_PROVIDER = os.environ.get("YTREAD_PROVIDER", "groq")


def resolve(name: str) -> Provider:
    """Look up a provider preset and apply any environment overrides."""
    try:
        base = PROVIDERS[name]
    except KeyError:
        raise WhisperError(
            f"unknown provider '{name}'. Choose from: {', '.join(PROVIDERS)}"
        ) from None

    provider = Provider(**base.__dict__)
    provider.model = os.environ.get("YTREAD_WHISPER_MODEL", provider.model)
    if not provider.is_local:
        provider.base_url = os.environ.get("OPENAI_BASE_URL", provider.base_url).rstrip("/")
        attrs = os.environ.get("WHISPER_SECRET_TOOL_ATTRS")
        if attrs:
            provider.secret_attrs = tuple(attrs.split())
    else:
        provider.device = os.environ.get("YTREAD_LOCAL_DEVICE", provider.device)
    rate = os.environ.get("YTREAD_RATE_PER_MIN")
    if rate:
        provider.rate_per_min = float(rate)
    return provider


# OpenAI-compatible endpoints do not reject oversized uploads, they silently
# truncate, so guard the size here rather than trusting an HTTP error.
MAX_UPLOAD_BYTES = 24 * 1024 * 1024
BYTES_PER_SEC = 32_000 / 8  # 32 kbps Opus
MAX_SEGMENT_SEC = MAX_UPLOAD_BYTES / BYTES_PER_SEC

# Chapters shorter than this are folded into the previous segment. Videos with
# many brief chapters would otherwise become one request each, which is slow,
# wasteful, and can produce slices too short to transcribe at all.
MIN_SEGMENT_SEC = 60.0

HTTP_TIMEOUT = int(os.environ.get("YTREAD_HTTP_TIMEOUT", "600"))
MAX_ATTEMPTS = 5
RETRY_BACKOFF_S = 2.0
# Providers rate limit per minute (Groq's free tier allows 20 requests/min), so
# a heavily chaptered video can outrun the limit. Recovering needs a wait on
# the order of the window itself, not a couple of seconds, and the server tells
# us how long to wait via Retry-After.
MAX_RETRY_WAIT_S = 90.0


class WhisperError(Exception):
    """A failure specific enough to show the user verbatim."""


# ---------- API key ----------

def _run_key_cmd(cmd: str) -> str | None:
    try:
        out = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=15)
    except subprocess.TimeoutExpired:
        return None
    return out.stdout.strip() or None if out.returncode == 0 else None


def _secret_tool_lookup(attrs: tuple[str, ...]) -> str | None:
    if not shutil.which("secret-tool") or not attrs:
        return None
    try:
        out = subprocess.run(
            ["secret-tool", "lookup", *attrs],
            capture_output=True, text=True, timeout=30,
        )
    except subprocess.TimeoutExpired:
        return None
    return out.stdout.strip() or None if out.returncode == 0 else None


def get_api_key(provider: Provider) -> str:
    """Resolve the key: env var, then key command, then secret store.

    Prefer the last two. An exported key is readable by every process you run.
    """
    key = os.environ.get("YTREAD_API_KEY") or os.environ.get("OPENAI_API_KEY")
    if key:
        return key
    cmd = os.environ.get("OPENAI_API_KEY_CMD", "")
    if cmd:
        key = _run_key_cmd(cmd)
        if key:
            return key
    key = _secret_tool_lookup(provider.secret_attrs)
    if key:
        return key
    attrs = " ".join(provider.secret_attrs)
    raise WhisperError(
        f"no API key found for provider '{provider.name}'.\n"
        f"  Set YTREAD_API_KEY, or store one once with:\n"
        f"    secret-tool store --label='{provider.name} API key' {attrs}"
    )


# ---------- audio ----------

def require_ffmpeg() -> None:
    if not shutil.which("ffmpeg"):
        raise WhisperError(
            "ffmpeg not found. Install it (Fedora: sudo dnf install ffmpeg-free)."
        )


def download_audio(url: str, dest_dir: Path) -> Path:
    """Download the best audio-only stream. Returns the downloaded file."""
    from yt_dlp import YoutubeDL

    dest_dir.mkdir(parents=True, exist_ok=True)
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,  # keep the progress bar out of piped output
        "format": "bestaudio/best",
        "outtmpl": str(dest_dir / "%(id)s.source.%(ext)s"),
    }
    with YoutubeDL(opts) as ydl:
        try:
            info = ydl.extract_info(url, download=True)
            return Path(ydl.prepare_filename(info))
        except Exception as exc:
            raise WhisperError(f"audio download failed: {exc}") from exc


def transcode(src: Path, dst: Path, start: float = 0.0, duration: float | None = None) -> Path:
    """Re-encode a slice of audio to 16 kHz mono Opus, sized for upload."""
    cmd = ["ffmpeg", "-nostdin", "-y", "-loglevel", "error"]
    if start:
        cmd += ["-ss", str(start)]
    cmd += ["-i", str(src)]
    if duration is not None:
        cmd += ["-t", str(duration)]
    cmd += [
        "-vn", "-ac", "1", "-ar", "16000",
        "-c:a", "libopus", "-b:a", "32k", "-application", "voip",
        str(dst),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0 or not dst.exists():
        raise WhisperError(f"ffmpeg failed: {result.stderr.strip()[:400]}")
    return dst


def plan_segments(info: dict, provider: Provider) -> list[tuple[str, float, float | None]]:
    """Work out (title, start, duration) slices to transcribe.

    Chapters become segments so the output keeps its headings. A chapter longer
    than the upload cap allows is subdivided, and a video without chapters is
    sliced purely by size. The local provider has no cap, so it only ever
    splits on chapters.
    """
    duration = info.get("duration") or 0
    chapters = info.get("chapters") or []

    raw: list[tuple[str, float, float | None]] = []
    if chapters:
        for chapter in chapters:
            start = float(chapter.get("start_time") or 0)
            end = chapter.get("end_time")
            length = (float(end) - start) if end else (duration - start if duration else None)
            raw.append((str(chapter.get("title") or "").strip(), start, length))
    else:
        raw.append(("", 0.0, duration or None))

    # Fold away chapters too short to be worth their own request.
    merged: list[tuple[str, float, float | None]] = []
    for title, start, length in raw:
        if (
            merged
            and length is not None
            and length < MIN_SEGMENT_SEC
            and merged[-1][2] is not None
        ):
            prev_title, prev_start, prev_len = merged[-1]
            merged[-1] = (prev_title, prev_start, prev_len + length)
        else:
            merged.append((title, start, length))
    raw = merged

    if provider.is_local:
        return raw

    out: list[tuple[str, float, float | None]] = []
    for title, start, length in raw:
        if length is None or length <= MAX_SEGMENT_SEC:
            out.append((title, start, length))
            continue
        offset = 0.0
        part = 1
        while offset < length:
            chunk = min(MAX_SEGMENT_SEC, length - offset)
            out.append((f"{title} (part {part})" if title else "", start + offset, chunk))
            offset += chunk
            part += 1
    return out


# ---------- transcription ----------

def _retry_wait(exc: urllib.error.HTTPError, attempt: int) -> float:
    """How long to wait before retrying, preferring the server's own advice.

    Retry-After may be seconds or an HTTP date; only the numeric form is worth
    honouring here. Falls back to linear backoff, and is capped so a bad header
    cannot stall the run indefinitely.
    """
    raw = exc.headers.get("retry-after") if exc.headers else None
    if raw:
        try:
            return min(float(raw.strip()) + 1.0, MAX_RETRY_WAIT_S)
        except ValueError:
            pass
    return min(RETRY_BACKOFF_S * attempt, MAX_RETRY_WAIT_S)


def transcribe_remote(path: Path, provider: Provider, api_key: str, note=None) -> str:
    """POST one audio file to an OpenAI-compatible endpoint, return its text.

    Hand-rolled multipart so no vendor SDK is needed. response_format=text
    means the body is the transcript and no timestamps come back, which is what
    a reading-oriented transcript wants.
    """
    audio = path.read_bytes()
    if len(audio) > MAX_UPLOAD_BYTES:
        raise WhisperError(
            f"segment is {len(audio) / 1024 / 1024:.1f} MB, above the upload cap"
        )

    fields = {"model": provider.model, "response_format": "text", "temperature": "0"}

    boundary = f"----ytread-{uuid.uuid4().hex}"
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode()
        )
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
        f'filename="audio.ogg"\r\nContent-Type: audio/ogg\r\n\r\n'.encode()
    )
    parts.append(audio)
    parts.append(f"\r\n--{boundary}--\r\n".encode())

    req = urllib.request.Request(
        f"{provider.base_url}/audio/transcriptions",
        data=b"".join(parts),
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            # Some providers sit behind Cloudflare, which blocks urllib's
            # default Python-urllib/x.y agent outright (403, error code 1010).
            "User-Agent": f"ytread/{__version__}",
        },
    )

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                return resp.read().decode("utf-8").strip()
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace").strip()
            transient = exc.code == 429 or 500 <= exc.code < 600
            if transient and attempt < MAX_ATTEMPTS:
                wait = _retry_wait(exc, attempt)
                if note:
                    reason = "rate limited" if exc.code == 429 else f"error {exc.code}"
                    note(f"  {provider.name} {reason}, waiting {wait:.0f}s "
                         f"(attempt {attempt}/{MAX_ATTEMPTS})")
                time.sleep(wait)
                continue
            raise WhisperError(_http_message(exc.code, body, provider)) from exc
        except urllib.error.URLError as exc:
            raise WhisperError(f"cannot reach {provider.name}: {exc.reason}") from exc
    raise WhisperError("transcription failed after retries")


def _http_message(code: int, body: str, provider: Provider) -> str:
    detail = body
    err_code = ""
    try:
        err = json.loads(body).get("error", {})
        detail = err.get("message") or body
        err_code = err.get("code") or err.get("type") or ""
    except (ValueError, AttributeError):
        pass
    if code == 401:
        return f"{provider.name} rejected the API key (401)"
    if err_code == "insufficient_quota":
        return f"{provider.name} quota exceeded, check billing"
    if code == 429:
        return f"{provider.name} rate limited, try again shortly"
    if code == 404 or err_code in ("model_not_found", "invalid_model"):
        return f"{provider.name} does not know model '{provider.model}'"
    return f"{provider.name} error {code}: {detail[:300]}"


_local_model = None


def transcribe_local(path: Path, provider: Provider) -> str:
    """Transcribe with faster-whisper on this machine. Free, but slow on CPU."""
    global _local_model
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        raise WhisperError(
            "faster-whisper is not installed (needed for --provider local).\n"
            "  uv tool install --force --with faster-whisper ~/dev/ytread"
        ) from None

    if _local_model is None:
        _local_model = WhisperModel(
            provider.model,
            device=provider.device,
            compute_type="int8" if provider.device == "cpu" else "float16",
        )
    segments, _ = _local_model.transcribe(
        str(path), beam_size=1, vad_filter=True, without_timestamps=True
    )
    return "".join(seg.text for seg in segments).strip()


# ---------- orchestration ----------

def estimate_cost(duration_s: float | None, provider: Provider) -> tuple[float, str]:
    if not duration_s:
        return 0.0, "unknown length"
    minutes = duration_s / 60.0
    return minutes * provider.rate_per_min, f"{minutes:.0f} min"


def transcribe_video(info: dict, url: str, cache_dir: Path, keep_audio: bool,
                     note, provider: Provider) -> list[tuple[str, str]]:
    """Download, slice, transcribe. Returns [(heading, text)] sections."""
    require_ffmpeg()
    api_key = "" if provider.is_local else get_api_key(provider)

    work = cache_dir / "audio"
    source = download_audio(url, work)
    segments = plan_segments(info, provider)
    note(f"transcribing {len(segments)} segment(s) via {provider.name} ({provider.model})")

    sections: list[tuple[str, str]] = []
    encoded = work / f"{info.get('id', 'video')}.chunk.ogg"
    try:
        for index, (title, start, length) in enumerate(segments, 1):
            encoded.unlink(missing_ok=True)
            transcode(source, encoded, start, length)
            size_mb = encoded.stat().st_size / 1024 / 1024
            note(f"  [{index}/{len(segments)}] {title or 'body'} ({size_mb:.1f} MB)")
            if provider.is_local:
                text = transcribe_local(encoded, provider)
            else:
                text = transcribe_remote(encoded, provider, api_key, note)
            if text:
                sections.append((title, text))
    finally:
        encoded.unlink(missing_ok=True)
        if not keep_audio:
            source.unlink(missing_ok=True)
        elif source.exists():
            note(f"kept audio at {source}")

    if not sections:
        raise WhisperError("transcription returned no text")
    return sections
