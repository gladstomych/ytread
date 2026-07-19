# ytread

Turn a YouTube video's captions into a readable markdown article.

Read a 30-minute video essay in three minutes instead of sitting through it,
or pipe the text into something that summarizes it.

```sh
ytread <url> > essay.md
ytread <url> | claude -p "summarize the argument"
```

## How it works

Videos already carry a caption track: uploader-written if you're lucky,
YouTube's auto-generated ASR otherwise. `ytread` fetches that track and
reshapes it into prose, using the video's own chapters as section headings.

No audio download, no transcription model, no API key, no cost. One
dependency (`yt-dlp`), and a run takes a couple of seconds.

The interesting work is not the fetch, it's the cleanup: undoing the
rolling-window duplication in auto-caption VTT, stripping timing tags and
`[Music]` annotations, and reflowing one-line-per-cue text into paragraphs.

## Install

```sh
uv tool install ~/dev/ytread
```

## Use

```sh
ytread https://www.youtube.com/watch?v=...      # markdown to stdout
ytread <url> -o essay.md                        # to a file
ytread <url> --no-fillers                       # strip um / uh / you know
ytread <url> --plain                            # ignore chapters
ytread <url> --lang de                          # prefer a language
ytread <url> --no-cache                         # re-fetch
```

Provenance is printed to stderr (stdout stays pipeable), so you know how far
to trust the text:

```
ytread: fetching auto captions (en, json3)
```

- **uploader captions** are human-written. Trust them.
- **auto-captions** are ASR, so expect occasional wrong words and thin
  punctuation. Fine for summarizing or skimming; verify before quoting.

Caption tracks are cached in `~/.cache/ytread/`, so re-running with different
formatting flags costs nothing.

## When there are no captions

Not every video has them. An uploader can disable captions, YouTube's ASR does
not cover every language (Cantonese, for instance, is poorly served), a very
recent upload may not have generated them yet, and music-heavy videos produce
little. `ytread` exits with a message saying so.

Transcribing the audio instead (`--whisper`) is stubbed out and deliberately
unimplemented: captions cover almost every speech-heavy video, and adding it
would drag in audio download, ffmpeg, chunking, an API key, and per-minute
billing to serve a rare case. It is maybe 40 lines to add if the gap turns out
to bite in practice.

## Notes

Fetching from YouTube is subject to their terms of service, whatever your
purpose. Transcript text belongs to whoever made the video; this is a tool for
reading things yourself, not for republishing them.

Sibling project: [`whisper-dictation`](https://github.com/gladstomych/whisper-dictation-linux),
which does the opposite (your speech into text).

GPL-3.0-or-later.
