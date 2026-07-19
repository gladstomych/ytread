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
little. `ytread` says so and points you at the fallback.

### `--whisper`

Downloads the audio and transcribes it. Opt-in, because unlike the caption
path it is slow and may cost money.

```sh
ytread <url> --whisper                    # groq by default
ytread <url> --whisper --provider local   # free, nothing leaves the machine
ytread <url> --whisper --yes              # skip the confirmation
```

| `--provider` | Cost per hour of audio | Notes |
|---|---|---|
| `groq` (default) | ~$0.04 | `whisper-large-v3-turbo`, fast, has a free tier |
| `openai` | ~$0.18 | `gpt-4o-mini-transcribe` |
| `local` | free | `faster-whisper` here, slow on CPU, no upload cap |

Prices are list rates as of writing and drift; they only drive the estimate
shown before spending. Set `YTREAD_RATE_PER_MIN` to correct it.

Paid providers print an estimate and wait for confirmation. `local` never
prompts, since it spends nothing:

```
ytread: transcribing 19 min via groq costs about $0.01 at list price
ytread: proceed? [y/N]
```

It refuses outright if stdin is not a terminal, unless `--yes` is passed.

Requires `ffmpeg`. Keys are resolved as `YTREAD_API_KEY`, then
`OPENAI_API_KEY`, then `OPENAI_API_KEY_CMD`, then `secret-tool` under the
provider's own attribute, so each provider gets its own wallet entry:

```sh
secret-tool store --label='Groq API key' service groq-api-key
```

For `local`, install the extra:

```sh
uv tool install --force --with faster-whisper ~/dev/ytread
```

How it works, and why it is small:

- Audio is re-encoded to 16 kHz mono Opus at 32 kbps. That is ample for speech
  recognition and fits roughly 105 minutes inside the 25 MB upload cap, so most
  videos upload in one request. Raw WAV would fit only ~13 minutes and force
  chunking on nearly everything.
- Long videos are split **at chapter boundaries**, so the whisper path keeps the
  same section headings the caption path produces. Only a chapter longer than
  ~105 minutes gets subdivided further.
- No timestamps are requested, so assembling chunks is plain concatenation.
  That avoids the offset arithmetic that usually makes chunked transcription
  fragile, and allows `gpt-4o-mini-transcribe`, which is cheaper than
  `whisper-1` and cannot return timestamps anyway.

Results are cached per provider in `~/.cache/ytread/<id>.<provider>.json`, so
re-running with different formatting flags never bills you twice.

Config: `YTREAD_PROVIDER`, `YTREAD_WHISPER_MODEL`, `YTREAD_RATE_PER_MIN`
(estimate only), `OPENAI_BASE_URL`, `YTREAD_LOCAL_DEVICE`,
`YTREAD_HTTP_TIMEOUT`.

## Notes

Fetching from YouTube is subject to their terms of service, whatever your
purpose. Transcript text belongs to whoever made the video; this is a tool for
reading things yourself, not for republishing them.

Sibling project: [`whisper-dictation`](https://github.com/gladstomych/whisper-dictation-linux),
which does the opposite (your speech into text).

GPL-3.0-or-later.
