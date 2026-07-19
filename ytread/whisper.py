"""
Audio-transcription fallback for videos with no usable caption track.

Only reached via --whisper. The normal path costs nothing and takes seconds;
this one downloads audio, re-encodes it, and pays OpenAI per minute, so it
stays strictly opt-in and asks before spending.

Design notes:

* Audio is transcoded to 16 kHz mono Opus at 32 kbps. That is well above what
  speech recognition needs and gives roughly 104 minutes inside OpenAI's 25 MB
  upload cap, so most videos go up in a single request. (Raw WAV would fit only
  ~13 minutes and force chunking on nearly everything.)
* Splitting happens at chapter boundaries when the video has chapters, which
  keeps the section headings the caption path produces. Only an unusually long
  chapter needs a further time-based split.
* No timestamps are requested, so assembling results is plain concatenation.
  That removes the offset arithmetic that normally makes chunked transcription
  fragile, and it lets us use gpt-4o-mini-transcribe, which is cheaper than
  whisper-1 but cannot return timestamps at all.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

MODEL = os.environ.get("YTREAD_WHISPER_MODEL", "gpt-4o-mini-transcribe")
BASE_URL = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")

# Approximate list price per minute of audio, only used to show an estimate
# before spending. Override if it drifts.
RATE_PER_MIN = float(os.environ.get("YTREAD_RATE_PER_MIN", "0.003"))

# OpenAI rejects nothing above 25 MB, it silently truncates, so guard it here
# with headroom rather than trusting an HTTP error.
MAX_UPLOAD_BYTES = 24 * 1024 * 1024
BYTES_PER_SEC = 32_000 / 8  # 32 kbps Opus
MAX_SEGMENT_SEC = MAX_UPLOAD_BYTES / BYTES_PER_SEC

HTTP_TIMEOUT = int(os.environ.get("YTREAD_HTTP_TIMEOUT", "600"))
MAX_ATTEMPTS = 3
RETRY_BACKOFF_S = 2.0

# Key attributes match whisper-dictation, so a key already in KWallet is reused.
SECRET_TOOL_ATTRS = os.environ.get(
    "WHISPER_SECRET_TOOL_ATTRS", "service openai-api-key"
).split()


class WhisperError(Exception):
    """A failure specific enough to show the user verbatim."""


# ---------- API key ----------

def _run_key_cmd(cmd: str) -> str | None:
    try:
        out = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=15)
    except subprocess.TimeoutExpired:
        return None
    return out.stdout.strip() or None if out.returncode == 0 else None


def _secret_tool_lookup() -> str | None:
    if not shutil.which("secret-tool"):
        return None
    try:
        out = subprocess.run(
            ["secret-tool", "lookup", *SECRET_TOOL_ATTRS],
            capture_output=True, text=True, timeout=30,
        )
    except subprocess.TimeoutExpired:
        return None
    return out.stdout.strip() or None if out.returncode == 0 else None


def get_api_key() -> str:
    """Resolve the key: env var, then key command, then secret store.

    Prefer the last two. An exported key is readable by every process you run.
    """
    key = os.environ.get("OPENAI_API_KEY")
    if key:
        return key
    cmd = os.environ.get("OPENAI_API_KEY_CMD", "")
    if cmd:
        key = _run_key_cmd(cmd)
        if key:
            return key
    key = _secret_tool_lookup()
    if key:
        return key
    raise WhisperError(
        "no OpenAI API key found.\n"
        "  Set OPENAI_API_KEY, or OPENAI_API_KEY_CMD, or store one once with:\n"
        "    secret-tool store --label='OpenAI API key' service openai-api-key"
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


def plan_segments(info: dict) -> list[tuple[str, float, float | None]]:
    """Work out (title, start, duration) slices to transcribe.

    Chapters become segments so the output keeps its headings. A chapter longer
    than the upload cap allows is subdivided, and a video without chapters is
    sliced purely by size.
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

    # Subdivide anything that would breach the upload cap.
    out: list[tuple[str, float, float | None]] = []
    for title, start, length in raw:
        if length is None or length <= MAX_SEGMENT_SEC:
            out.append((title, start, length))
            continue
        offset = 0.0
        part = 1
        while offset < length:
            chunk = min(MAX_SEGMENT_SEC, length - offset)
            label = f"{title} (part {part})" if title else ""
            out.append((label, start + offset, chunk))
            offset += chunk
            part += 1
    return out


# ---------- transcription ----------

def transcribe_file(path: Path, api_key: str, prompt: str = "") -> str:
    """POST one audio file to OpenAI and return its text.

    Hand-rolled multipart so the tool needs no OpenAI SDK. response_format=text
    means the body is the transcript, and no timestamps come back, which is
    exactly what a reading-oriented transcript wants.
    """
    audio = path.read_bytes()
    if len(audio) > MAX_UPLOAD_BYTES:
        raise WhisperError(
            f"segment is {len(audio) / 1024 / 1024:.1f} MB, above the 25 MB upload cap"
        )

    fields = {"model": MODEL, "response_format": "text", "temperature": "0"}
    if prompt:
        fields["prompt"] = prompt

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
        f"{BASE_URL}/audio/transcriptions",
        data=b"".join(parts),
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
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
                time.sleep(RETRY_BACKOFF_S * attempt)
                continue
            raise WhisperError(_http_message(exc.code, body)) from exc
        except urllib.error.URLError as exc:
            raise WhisperError(f"cannot reach OpenAI: {exc.reason}") from exc
    raise WhisperError("transcription failed after retries")


def _http_message(code: int, body: str) -> str:
    detail = body
    err_code = ""
    try:
        err = json.loads(body).get("error", {})
        detail = err.get("message") or body
        err_code = err.get("code") or err.get("type") or ""
    except (ValueError, AttributeError):
        pass
    if code == 401:
        return "OpenAI rejected the API key (401)"
    if err_code == "insufficient_quota":
        return "OpenAI quota exceeded, check billing"
    if code == 429:
        return "OpenAI rate limited, try again shortly"
    return f"OpenAI error {code}: {detail[:300]}"


# ---------- orchestration ----------

def estimate_cost(duration_s: float | None) -> tuple[float, str]:
    if not duration_s:
        return 0.0, "unknown length"
    minutes = duration_s / 60.0
    return minutes * RATE_PER_MIN, f"{minutes:.0f} min"


def transcribe_video(info: dict, url: str, cache_dir: Path, keep_audio: bool,
                     note) -> list[tuple[str, str]]:
    """Download, slice, transcribe. Returns [(heading, text)] sections."""
    require_ffmpeg()
    api_key = get_api_key()

    work = cache_dir / "audio"
    source = download_audio(url, work)
    segments = plan_segments(info)
    note(f"transcribing {len(segments)} segment(s) with {MODEL}")

    sections: list[tuple[str, str]] = []
    encoded = work / f"{info.get('id', 'video')}.chunk.ogg"
    try:
        for index, (title, start, length) in enumerate(segments, 1):
            encoded.unlink(missing_ok=True)
            transcode(source, encoded, start, length)
            size_mb = encoded.stat().st_size / 1024 / 1024
            note(f"  [{index}/{len(segments)}] {title or 'body'} ({size_mb:.1f} MB)")
            text = transcribe_file(encoded, api_key)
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
