"""
ytread: turn a YouTube video's captions into a readable markdown article.

Fetches the caption track a video already has (uploader-written if present,
else YouTube's auto-generated ASR), cleans it up, and reflows it into prose
with the video's own chapters as section headings. No audio download, no
transcription model, no API key, no cost.

The point is reading a 30-minute video essay in three minutes, or piping the
text to something that summarizes it:

    ytread <url> > essay.md
    ytread <url> | claude -p "summarize the argument"

Captions are not guaranteed to exist: an uploader can disable them, the
language may not be covered by YouTube's ASR, and a fresh upload may not have
them generated yet. Those cases exit with a specific message.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

_CACHE = os.environ.get("XDG_CACHE_HOME", os.path.join(os.path.expanduser("~"), ".cache"))
CACHE_DIR = Path(os.environ.get("YTREAD_CACHE_DIR", os.path.join(_CACHE, "ytread")))

# Caption serving formats, best first. json3 and srv1 are structured one-cue-
# per-entry, so they sidestep the rolling-window duplication that makes raw
# auto-caption VTT repeat nearly every line. VTT is the last resort.
PREFERRED_FORMATS = ("json3", "srv1", "vtt")

# Sound annotations YouTube injects into auto-captions.
SOUND_CUE = re.compile(r"\[[^\]]{0,40}\]")

# Conservative filler removal (--no-fillers). Deliberately does NOT touch
# "like" or "so", which are far more often real words than filler.
FILLER_WORDS = re.compile(r"\b(?:u+m+|u+h+|e+rh?m+|hm+)\b[,.]?\s*", re.I)
FILLER_PHRASES = re.compile(r"\b(?:you know|i mean)\b\s*,\s*", re.I)

WORDS_PER_PARAGRAPH = 90
# A section's leftover sentences would otherwise trail as a stub paragraph of a
# line or two. Anything shorter than this is folded into the previous one.
MIN_TAIL_WORDS = 25


def die(msg: str, code: int = 1) -> None:
    sys.stderr.write(f"ytread: {msg}\n")
    raise SystemExit(code)


def note(msg: str) -> None:
    """Progress/provenance goes to stderr so stdout stays pipeable."""
    sys.stderr.write(f"ytread: {msg}\n")


# ---------- fetching ----------

def fetch_info(url: str) -> dict:
    """Pull video metadata + caption track listings. No media is downloaded."""
    try:
        from yt_dlp import YoutubeDL
    except ImportError:
        die("yt-dlp is not installed. Install it with: uv tool install yt-dlp")
    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "writesubtitles": True,
        "writeautomaticsub": True,
    }
    with YoutubeDL(opts) as ydl:
        try:
            return ydl.extract_info(url, download=False)
        except Exception as exc:  # yt-dlp raises a wide variety
            die(f"could not read video: {exc}")


def pick_track(info: dict, lang: str) -> tuple[str, str, list]:
    """Choose a caption track: uploader-written first, then auto-generated.

    Returns (kind, langcode, formats). Prefers an exact language match, then
    any variant of it (en-US, en-GB), then anything at all so a non-English
    video still yields something.
    """
    for kind, tracks in (
        ("manual", info.get("subtitles") or {}),
        ("auto", info.get("automatic_captions") or {}),
    ):
        if not tracks:
            continue
        for code in (
            [lang]
            + sorted(c for c in tracks if c.split("-")[0] == lang)
            + sorted(tracks)
        ):
            if code in tracks and tracks[code]:
                return kind, code, tracks[code]
    return "", "", []


def choose_format(formats: list) -> dict | None:
    for want in PREFERRED_FORMATS:
        for fmt in formats:
            if fmt.get("ext") == want:
                return fmt
    return formats[0] if formats else None


def download_track(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read().decode("utf-8", "replace")
    except Exception as exc:
        die(f"could not download captions: {exc}")


# ---------- parsing ----------

def parse_json3(raw: str) -> list[tuple[float, str]]:
    """Parse YouTube's json3 caption format into (start_seconds, text) cues."""
    data = json.loads(raw)
    cues = []
    for ev in data.get("events", []):
        segs = ev.get("segs")
        if not segs:
            continue
        # aAppend marks a rolling-window repeat of text already emitted.
        if ev.get("aAppend"):
            continue
        text = "".join(s.get("utf8", "") for s in segs)
        text = text.replace("\n", " ").strip()
        if text:
            cues.append((ev.get("tStartMs", 0) / 1000.0, text))
    return cues


def parse_srv1(raw: str) -> list[tuple[float, str]]:
    """Parse the srv1 XML caption format (<text start=... dur=...>)."""
    root = ET.fromstring(raw)
    cues = []
    for node in root.findall("text"):
        text = html.unescape((node.text or "").replace("\n", " ")).strip()
        if text:
            cues.append((float(node.get("start", 0.0)), text))
    return cues


_VTT_TIME = re.compile(
    r"(\d{2}):(\d{2}):(\d{2})[.,](\d{3})\s*-->\s*\d{2}:\d{2}:\d{2}[.,]\d{3}"
)
_VTT_TAG = re.compile(r"<[^>]+>")


def parse_vtt(raw: str) -> list[tuple[float, str]]:
    """Parse WebVTT, undoing auto-caption rolling-window duplication.

    Auto-generated VTT scrolls: each cue repeats the tail of the previous one
    plus a few new words. Emitting cues verbatim duplicates almost every
    sentence, so a cue that merely extends the last one contributes only its
    new suffix.
    """
    cues: list[tuple[float, str]] = []
    start = None
    buf: list[str] = []
    last = ""

    def flush() -> None:
        nonlocal start, buf, last
        if start is None:
            return
        text = _VTT_TAG.sub("", " ".join(buf))
        text = html.unescape(re.sub(r"\s+", " ", text)).strip()
        if text and text != last:
            if last and text.startswith(last):
                text = text[len(last):].strip()  # rolling extension: keep the new tail
            if text:
                cues.append((start, text))
                last = _VTT_TAG.sub("", " ".join(buf)).strip()
        start, buf = None, []

    for line in raw.splitlines():
        m = _VTT_TIME.match(line.strip())
        if m:
            flush()
            h, mnt, s, ms = (int(g) for g in m.groups())
            start = h * 3600 + mnt * 60 + s + ms / 1000.0
            continue
        if start is not None and line.strip():
            buf.append(line.strip())
    flush()
    return cues


def parse_captions(raw: str, ext: str) -> list[tuple[float, str]]:
    try:
        if ext == "json3":
            return parse_json3(raw)
        if ext in ("srv1", "srv2", "srv3", "ttml"):
            return parse_srv1(raw)
        return parse_vtt(raw)
    except Exception as exc:
        die(f"could not parse {ext} captions: {exc}")


# ---------- text shaping ----------

def clean(text: str, drop_fillers: bool) -> str:
    text = SOUND_CUE.sub(" ", text)
    if drop_fillers:
        text = FILLER_PHRASES.sub("", text)
        text = FILLER_WORDS.sub("", text)
    return re.sub(r"\s+", " ", text).strip()


def reflow(text: str) -> str:
    """Group a wall of caption text into readable paragraphs.

    Uses sentence boundaries when the captions are punctuated (uploader-written
    tracks usually are). Auto-captions often are not, so it falls back to
    fixed-size word groups, which at least gives the eye somewhere to rest.
    """
    if not text:
        return ""
    sentences = re.split(r"(?<=[.!?])\s+", text)
    paragraphs: list[str] = []

    if len(sentences) > 1:
        current: list[str] = []
        count = 0
        for sentence in sentences:
            current.append(sentence)
            count += len(sentence.split())
            if count >= WORDS_PER_PARAGRAPH:
                paragraphs.append(" ".join(current))
                current, count = [], 0
        if current:
            tail = " ".join(current)
            if paragraphs and count < MIN_TAIL_WORDS:
                paragraphs[-1] = f"{paragraphs[-1]} {tail}"
            else:
                paragraphs.append(tail)
    else:
        words = text.split()
        for i in range(0, len(words), WORDS_PER_PARAGRAPH):
            paragraphs.append(" ".join(words[i:i + WORDS_PER_PARAGRAPH]))

    return "\n\n".join(p.strip() for p in paragraphs if p.strip())


def split_by_chapters(cues: list[tuple[float, str]], chapters: list) -> list[tuple[str, str]]:
    """Bucket cues into (heading, text) sections using the video's chapters."""
    if not chapters:
        return [("", " ".join(t for _, t in cues))]
    sections = []
    for chapter in chapters:
        start = chapter.get("start_time", 0)
        end = chapter.get("end_time")
        body = " ".join(
            t for ts, t in cues
            if ts >= start and (end is None or ts < end)
        )
        sections.append((chapter.get("title", "").strip(), body))
    # Anything before the first chapter starts would otherwise vanish.
    first = chapters[0].get("start_time", 0)
    intro = " ".join(t for ts, t in cues if ts < first)
    if intro.strip():
        sections.insert(0, ("", intro))
    return sections


def format_duration(seconds) -> str:
    if not seconds:
        return ""
    seconds = int(seconds)
    hours, minutes = seconds // 3600, (seconds % 3600) // 60
    return f"{hours} h {minutes} min" if hours else f"{minutes} min"


def render(info: dict, sections: list[tuple[str, str]], source: str, args) -> str:
    """Assemble the final markdown from (heading, raw text) sections."""
    title = info.get("title") or "Untitled"
    uploader = info.get("uploader") or ""
    url = info.get("webpage_url") or ""
    duration = format_duration(info.get("duration"))

    meta = " | ".join(x for x in (uploader, duration, f"[video]({url})" if url else "") if x)

    out = [f"# {title}", ""]
    if meta:
        out += [f"*{meta}*", ""]
    out += [f"> Source: {source}. Transcribed text, lightly reformatted.", ""]

    for heading, body in sections:
        body = reflow(clean(body, args.no_fillers))
        if not body:
            continue
        if heading and not args.plain:
            out += [f"## {heading}", ""]
        out += [body, ""]
    return "\n".join(out).rstrip() + "\n"


def build_markdown(info: dict, cues, kind: str, langcode: str, args) -> str:
    chapters = [] if args.plain else (info.get("chapters") or [])
    sections = split_by_chapters(cues, chapters)
    source = "uploader captions" if kind == "manual" else f"auto-captions ({langcode})"
    return render(info, sections, source, args)


# ---------- cache ----------

def cache_path(video_id: str, kind: str, lang: str, ext: str) -> Path:
    return CACHE_DIR / f"{video_id}.{kind}.{lang}.{ext}"


def load_cached(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def save_cache(path: Path, raw: str) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(raw, encoding="utf-8")
    except OSError as exc:
        note(f"could not cache captions: {exc}")


# ---------- whisper fallback ----------

def confirm_spend(info: dict, args, provider) -> None:
    """Show the estimated cost and get consent before calling a paid API.

    The local provider spends nothing, so it never prompts.
    """
    from . import whisper

    if provider.is_local:
        note(f"transcribing locally with {provider.model} on {provider.device}, no cost")
        return

    cost, length = whisper.estimate_cost(info.get("duration"), provider)
    estimate = f"about ${cost:.2f}" if cost else "an unknown amount"
    note(f"transcribing {length} via {provider.name} costs {estimate} at list price")

    if args.yes:
        return
    if not sys.stdin.isatty():
        die("refusing to spend without confirmation; pass --yes to proceed")
    try:
        answer = input("ytread: proceed? [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        die("aborted")
    if answer not in ("y", "yes"):
        die("aborted", code=0)


def run_whisper(info: dict, args) -> str:
    """Transcribe the audio instead of reading captions."""
    from . import whisper

    try:
        provider = whisper.resolve(args.provider)
    except whisper.WhisperError as exc:
        die(str(exc))

    video_id = info.get("id", "video")
    cached = CACHE_DIR / f"{video_id}.{provider.name}.json"

    sections = None
    if not args.no_cache:
        raw = load_cached(cached)
        if raw:
            try:
                sections = [tuple(s) for s in json.loads(raw)]
                note("using cached transcription (no new charge)")
            except (ValueError, TypeError):
                sections = None

    if sections is None:
        confirm_spend(info, args, provider)
        try:
            sections = whisper.transcribe_video(
                info, args.url, CACHE_DIR, args.keep_audio, note, provider
            )
        except whisper.WhisperError as exc:
            die(str(exc))
        # Cached so re-running with different formatting flags never re-bills.
        save_cache(cached, json.dumps(sections))

    return render(info, sections, f"audio transcription ({provider.name}/{provider.model})", args)


def emit(markdown: str, args) -> None:
    if args.output:
        Path(args.output).write_text(markdown, encoding="utf-8")
        note(f"wrote {args.output} ({len(markdown.split())} words)")
    else:
        sys.stdout.write(markdown)


# ---------- main ----------

def main() -> int:
    parser = argparse.ArgumentParser(
        prog="ytread",
        description="Turn a YouTube video's captions into a readable markdown article.",
    )
    parser.add_argument("url", help="YouTube video URL or ID")
    parser.add_argument("-o", "--output", help="write to a file instead of stdout")
    parser.add_argument("--lang", default="en", help="preferred caption language (default: en)")
    parser.add_argument("--plain", action="store_true", help="ignore chapters; one continuous body")
    parser.add_argument("--no-fillers", action="store_true", help="strip um/uh/you know")
    parser.add_argument("--no-cache", action="store_true", help="re-fetch even if cached")
    parser.add_argument(
        "--whisper", action="store_true",
        help="transcribe the audio instead of using captions (downloads audio, "
             "calls OpenAI, costs money)",
    )
    parser.add_argument(
        "--provider", default=None,
        help="transcription backend for --whisper: groq (default, cheap, free tier) | "
             "openai | local (free, slower, nothing leaves the machine)",
    )
    parser.add_argument("--yes", action="store_true", help="skip the cost confirmation")
    parser.add_argument(
        "--keep-audio", action="store_true", help="keep the downloaded audio file"
    )
    args = parser.parse_args()
    if args.provider is None:
        from . import whisper
        args.provider = whisper.DEFAULT_PROVIDER

    info = fetch_info(args.url)

    if args.whisper:
        markdown = run_whisper(info, args)
        emit(markdown, args)
        return 0

    kind, langcode, formats = pick_track(info, args.lang)

    if not kind:
        die(
            "no captions available for this video.\n"
            "  The uploader may have disabled them, the language may not be covered\n"
            "  by YouTube's ASR, or the upload may be too recent for auto-captions.\n"
            "  Re-run with --whisper to transcribe the audio instead (costs money)."
        )

    fmt = choose_format(formats)
    if not fmt or not fmt.get("url"):
        die(f"caption track for '{langcode}' has no downloadable format")

    ext = fmt.get("ext", "vtt")
    video_id = info.get("id", "video")
    path = cache_path(video_id, kind, langcode, ext)

    raw = None if args.no_cache else load_cached(path)
    if raw is None:
        note(f"fetching {kind} captions ({langcode}, {ext})")
        raw = download_track(fmt["url"])
        save_cache(path, raw)
    else:
        note(f"using cached {kind} captions ({langcode}, {ext})")

    cues = parse_captions(raw, ext)
    if not cues:
        die("caption track parsed to nothing; try --no-cache, or a different --lang")

    markdown = build_markdown(info, cues, kind, langcode, args)
    emit(markdown, args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
