# convert.plvr.net

A self-hosted video downloader and remuxer modelled on cobalt: yt-dlp reads
the site, ffmpeg muxes the streams as they download, nothing is written to
disk and nothing is kept.

- **any major site**: whatever yt-dlp supports (YouTube included, with deno for
  the JavaScript challenges).
- **video**: pick a quality cap and a codec; separate video and audio streams are
  merged as they download, a single progressive file is passed through unmodified.
- **audio**: best as-is (m4a/opus/mp3), or converted to mp3/m4a/opus/ogg/wav
  with tags and cover art.
- **mute**, **gif**, and **clip** (start/end) modes.
- **screenshot**: an x.com post rendered as on the page. mp4 if the post or
  a quote has a video, png otherwise. Quote depth 0-3.
- **filename styles** like cobalt's: pretty, basic, classic, nerdy.
- multi-item posts (carousels, threads) show a picker.
- **photos**: every photo of an x.com post at its original size (from fxtwitter,
  since yt-dlp reads only videos). Pick the ones you want, or none for all of
  them: one comes as itself, more in one zip. A post of only photos opens this
  way in any mode, and the photos mode reads the photos of a post that has a video too.
- **remux**: your own file (pick, drop or paste it) to mp4, mkv, webm, gif,
  mp3, m4a, opus or wav. It runs in the browser on ffmpeg.wasm, so the file
  never reaches the server; streams are copied when the container takes them.

## The embed host

`app/embed.py` is a second app in the same image: put its domain in place of
`x.com` in a post link and chat apps show the screenshot instead of x.com's
own preview. Discord is redirected to the mp4 at once and streamed it while
it renders, so it plays like an upload; other link-preview fetchers get Open
Graph tags; a browser goes on to x.com. Run it with `uvicorn app.embed:app`.

For `?media` with one whole video, the server can copy the tracks straight
into a seekable MP4. It checks the size, timing, aspect ratio and codecs
first. A muted video drops its audio track. Clips, grids, videos that need
padding and failed copies go through the regular encoder.

The server renders videos up to `MAX_RENDER` (10 min). Discord gives up about
10s into reading a video, so a render is fitted to `RENDER_SECONDS` (6) of
work at `RENDER_RATE` megapixel-frames a second (`GPU_RATE` on the card), a
figure each render corrects from its own time. The video is encoded by the
node's NVIDIA card (NVENC) when the container has one and it has a session
free (`NVENC`, `GPU_RENDERS`), else by x264 with `X264_PRESET`; an encode the
card refuses goes to x264. A video that fits is drawn at the png's 2x, with
quicker encoder settings as it gets longer, and on x264 a little smaller,
down to 0.75 of 2x. The file aims at `TARGET_MB` (16), what the uplink
carries in that wait, with a keyframe every 10s so the bits go to the video
and not to the card around it. Each video is read at its own frame rate,
from the smallest of its files that fills its cell (Mux's `medium.mp4` for a
Substack upload).

Full cards copy aligned AAC-LC audio when it fits the budget. The video
encoder still draws the whole card. It sends half-second fragments as it
works so the first frames can arrive before the next keyframe.

After `RENDER_TTL`, a new request still reads the post and redraws the card.
For X videos with fixed media URLs, the server can reuse the MP4 if the
redrawn PNG and all video inputs match. These files stay eligible for
revalidation up to `LONG_TTL`, subject to the same disk limit.
Run `python tools/bench_embed.py` with the dev dependencies to measure
cold renders, expired cards and queue latency separately.

For a longer render, Discord gets the site's own video while the full card
renders in the background. Long renders run one at a time at low priority.
Only the active one holds a render slot, so a burst leaves room for shorter
posts. The full-size result targets `LONG_MB` (32) and stays in the cache for
`LONG_TTL` (a day). Other chat apps get the usual tags and wait on the file.

Substack notes work the same way (`app/substack.py`) on the embed domain's
`substack.` subdomain: put `substack.<embed domain>` in place of
`substack.com` in `/@<user>/note/c-<id>`, or `/@<user>` for the profile with
their latest notes. A note is drawn as substack.com shows it on its own page
(`app/notecard.py`), with its date in `NOTE_TZ`. The flags apply as on x.com,
except `lang` and `thread`. The same paths on the embed domain itself, the older form,
still work.

A profile link (`/<user>`) unfurls as an image of the profile: its header and
the user's 6 latest posts in two columns (`app/profile.py`). `/help` and
`/workflows` are the guide (`app/guide.py`): every flag, and the combinations
that aren't obvious, as an image for a chat app and a page for a browser.

Flags in the link change the render (`app/flags.py`). x.com's own `s=20`,
`t=...` and anything else unknown are ignored and passed on to x.com.

| flag | values | |
|---|---|---|
| `v1`..`v9` | `image`, `mute`, `sound`, `hide`, `video` | one video, counted from the top post down through its quotes, only those there (with no video in the top post, `v1` is the quote's): `image` is its still, `sound` makes it the one heard and timed |
| `v` | the same | every video; a numbered flag wins |
| `q` | `0`-`3` | quote depth (default 1) |
| `quote` | | start from the quoted post, leaving the top one out |
| `thread` | a number | a reply under the posts it answers, joined as x.com draws a conversation: bare, up to 8; a number, that many. Their videos are stills |
| `lang` | `es`, `ja`, `fr`, ... | translate the text (fxtwitter's translation), with "Translated from ..." under it |
| `stats` | `0` | no reply/repost/like row |
| `theme` | `dark`, `dim`, `light` | |
| `lines` | a number | cut the text there, with "Show more" |
| `media` | | the media alone, stacked edge to edge: no name, text or stats (a video over `MAX_RENDER` goes to Discord as the site's own file; a lone gif comes out as the gif itself, which Discord shows alone under the link) |
| `start`, `end` | `90`, `1:30`, `1m30s` | clip the lead video; a part short enough plays at once where the whole video would get the notice |
| `plain` | | a video post goes out as the site's own file |
| `raw` | | anyone, a browser too, is sent to the rendered file (the site's own file for a video over `MAX_RENDER`) |
| `cancel` | | stops every running render of the post, ffmpeg included |
| `top` | | on a profile: the most liked of their last 60 timeline entries, not the latest |
| `help` | | the guide instead of the post (`/help` too) |
| `workflows` | | the guide's combos page instead of the post (`/workflows` too) |

e.g. `/<user>/status/<id>?s=20&v2=image` keeps a quoted video as a still.
Env: `EMBED_DIR` (where renders are kept, default `/tmp/embed`), `RENDER_TTL`,
`EMBED_MAX_MB`, `RENDERS`, `RENDER_QUEUE`, `MAX_RENDER`, `RENDER_RATE`, `GPU_RATE`, `RENDER_SECONDS`, `X264_PRESET`, `NVENC`, `GPU_RENDERS`,
`LONG_MB`, `LONG_TTL`, `LONG_X264_PRESET`,
`TARGET_MB`, `PROFILE_TTL`, `PROFILE_POSTS`, `NOTE_TZ` (default `America/New_York`).

## Run it

```sh
pip install -r requirements.txt   # needs ffmpeg on PATH, deno for YouTube, fonts for screenshots (see Dockerfile)
python tools/vendor_ffmpeg.py     # ffmpeg.wasm for remux, into static/vendor (the image build does this itself)
uvicorn app.main:app --port 8080
```

Env: `TOKEN_SECRET` (download links are signed; random per process if unset),
`MAX_STREAMS` / `MAX_STREAMS_PER_IP` / `RESOLVES_PER_MIN`, `COOKIES_FILE`
(a Netscape cookie jar for sites that need a login), `YTDLP_PROXY`,
`YTDLP_REMOTE_EJS=0` to stop yt-dlp fetching its newest YouTube solver scripts.

## How it ships

Pushing to `main` builds `ghcr.io/aaarrrccc/plvr-convert:<12-char sha>`. The
cluster repo (`cluster-sec`, `k8s/convert/`) pins that tag; bumping it there
deploys the new image. yt-dlp is pinned in `requirements.txt`; when a site stops
working, bump it, push, then bump the tag.
