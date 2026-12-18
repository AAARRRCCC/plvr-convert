"""The embed host: an x.com link with the domain swapped for this one.

    https://<this host>/<user>/status/<id>

A person opening it is sent on to the same path on x.com. A link-preview
fetcher gets the screenshot convert draws, with the post's whole text rather
than x.com's "Show more" cut. When the post or its quote has a video, Discord
is redirected to the mp4 itself, so it plays like an upload. Otherwise Discord
gets a page whose only tag is the png: redirected to a bare image, it would
hide the link from the message. Every other fetcher gets Open Graph tags
pointing at the same files.

Discord is redirected at once, without waiting on the render: ffmpeg writes a
fragmented mp4, which plays from its first fragment, and a request that
arrives mid-render is streamed the file as it grows. When the render is done
the file is repacked with its index up front, and from then on it is served
whole, with ranges, since chat apps seek in a video instead of reading it
once. Discord reads the whole file before it shows the preview and gives up
after about ten seconds, so the render is fitted to that (_fit): the bitrate
keeps the file near TARGET_MB, and a video too long to compose at the png's
2x in RENDER_SECONDS gets the encoder's quickest settings and, past what
those manage, is drawn a little smaller, down to FAST_SCALE (x264 only: the
card gains little from a smaller canvas), each video read from the smallest
of its files that fills its cell. The speed that is fitted
to is the one the last renders ran at. The video is encoded by the node's
NVIDIA card when there is one and it has a session free, else by x264.

A video too long for that is not squeezed into it. While it renders, Discord
gets the plain embed (_plain): name, text and the site's own video file. The
render runs meanwhile at full size, to LONG_MB, which is what the uplink sends whole in
Discord's wait once the file is there, and is kept for LONG_TTL. A video
longer than MAX_RENDER is not drawn: the post goes out as a plain embed,
name, text and the site's own video file.

Flags in the link's query string (v2=image, q=0, theme=light, start=0:30 ...)
change the render; flags.py lists them. Each set of flags is its own render,
kept under the post's id plus a hash of the flags, and its files are linked
with the same flags in their query string, so a file request that comes
before the render can start it.

A post whose only media is a gif, linked with the media flag, goes to Discord
as a page whose only tag is the gif: it shows the image alone, nothing around
it, and plays it as a gif because its link ends in .gif. Redirected to the
gif, Discord would show a still, since it goes by the link in the message.

A profile link, https://<this host>/<user>, gets the same treatment with an
image of the profile: its header and several of the user's own posts
(profile.py), or with top their most liked. /help and /workflows are the
guide (guide.py): an image for a chat app, a page for a browser.

A Substack note works the same on substack.<this host>, with that put in
place of substack.com:

    https://substack.<this host>/@<user>/note/c-<id>

and https://substack.<this host>/@<user> is that user's profile, with their
notes for posts (substack.py). There every path is substack.com's, so a
browser is sent on to substack.com whatever it asked for. The same paths on
this host itself, the form links took before, still work. Their renders are
named ss_<id> and su_<user>, apart from x.com's.

Renders are kept on disk for RENDER_TTL, a profile's for PROFILE_TTL. A gif
is kept in GIF_DIR until GIF_MAX_MB pushes out the one served longest ago: a
chat app saves its link to favorites, and a favorite sent again has Discord
fetch the gif itself, which it gives up on if it has to wait for a render.
Run with

    uvicorn app.embed:app
"""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import html
import json
import logging
import math
import os
import re
import shutil
import time
from urllib.parse import parse_qsl
from contextlib import asynccontextmanager
from fractions import Fraction
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response, StreamingResponse

from . import card, flags, guide, metrics, profile, shard, shot, substack, tunnel, tweet
from . import plan as planning
from . import resolve as rs
from .plan import FRAG

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(name)s %(message)s")
log = logging.getLogger("embed")
logging.getLogger("httpx").setLevel(logging.WARNING)

VERSION = os.environ.get("APP_VERSION", "dev")
DIR = Path(os.environ.get("EMBED_DIR", "/tmp/embed"))
RENDER_TTL = int(os.environ.get("RENDER_TTL", 3600))
PROFILE_TTL = int(os.environ.get("PROFILE_TTL", 600))   # a profile's latest posts go stale sooner
MAX_BYTES = int(os.environ.get("EMBED_MAX_MB", 1500)) << 20
RENDERS = int(os.environ.get("RENDERS", 2))          # ffmpeg processes at once
QUEUE = int(os.environ.get("RENDER_QUEUE", 20))      # posts waiting or rendering
MAX_RENDER = float(os.environ.get("MAX_RENDER", shot.MAX_DURATION))  # seconds: a longer video goes out as the site's own file
# How fast ffmpeg composes with the quick settings, in megapixel-frames a
# second (canvas pixels times frames), before any render has been timed:
# k3s-gpu's i7-10700K ran 460-670 on two long posts with x264, and 670-1000
# with the RTX 3070 encoding, but 350-390 with it while another job had six
# of the cores. From then on the rate is the one the last renders ran at
# (_learn), kept within RATE_SPAN of this, so on a busy node fewer videos
# count as short enough, instead of running past Discord's wait.
RENDER_RATE = float(os.environ.get("RENDER_RATE", 450))
GPU_RATE = float(os.environ.get("GPU_RATE", 550))
RATE_SPAN = (0.6, 1.4)
# seconds a compose is fitted to: Discord's ten, less reading the post,
# drawing the card and sending the last of the file
RENDER_SECONDS = float(os.environ.get("RENDER_SECONDS", 6))
# of the 2x canvas. A video that would have to be drawn smaller than
# FAST_SCALE to be composed in time is a long one, rendered at full size
# while Discord gets the plain embed. With the card encoding, any smaller is: there the time
# goes to decoding and scaling the video, which a smaller canvas barely
# shortens. MIN_SCALE, a pixel per css pixel, is only for a compose that has
# to be quick after all: its node got busy, or the card refused it
FAST_SCALE = 0.75
MIN_SCALE = 0.5
# kbit/s a megapixel of canvas needs to not look crushed: a video whose
# share of TARGET_MB is under it is a long one too
FAIR_KBPS = 500
# The encoder for a video there is time to spare on, and what share of the
# time the quick one takes: x264's PRESET against shot.QUICK, and the card's
# p4 against p1
PRESET = os.environ.get("X264_PRESET", "superfast")
SLOWER = 0.75
NV_SLOWER = 0.7
# NVENC: "auto" uses the card when the driver's device is in the container,
# "0" never. At most GPU_RENDERS sessions at once from this process: the
# card is shared (a few hundred MB of its memory each), and one it refuses
# is encoded by x264 instead, as is every compose for GPU_RETRY seconds after
NVENC = os.environ.get("NVENC", "auto")
GPU_RENDERS = int(os.environ.get("GPU_RENDERS", 2))
GPU_RETRY = 60
# Discord downloads the whole video while it builds the preview and gives up
# after about ten seconds, so the file is held to a size the house uplink
# (about 4 MB/s, measured through the tunnel) sends well inside that while
# it is still being composed: the bitrate comes from the video's length
TARGET_MB = float(os.environ.get("TARGET_MB", 16))
# A long render is whole on disk before Discord asks for it, so all of the
# wait goes to sending it. One runs at a time, at low priority, with x264's
# LONG_PRESET when the card isn't encoding (about LONG_SLOWER of QUICK's speed)
LONG_MB = float(os.environ.get("LONG_MB", 32))
LONG_PRESET = os.environ.get("LONG_X264_PRESET", "veryfast")
LONG_SLOWER = 0.75
LONG_TTL = int(os.environ.get("LONG_TTL", 86400))
MAXRATE_KBPS = 3000
MIN_KBPS = 200
# seconds between keyframes. A keyframe carries the whole card again: at 2s
# apart they took most of a long video's bits (the same 146s post at 300
# kbit/s scored VMAF 67 at 2s and 93 at 10s)
GOP_SECONDS = 10
RENDER_TIMEOUT = 900
FULL = 10_000                                        # lines of text: no cut
GIF_WIDTH = int(os.environ.get("GIF_WIDTH", 720))    # a real gif is scaled down to this, never up
GIF_DIR = Path(os.environ.get("GIF_DIR", f"{DIR}-gif"))
GIF_MAX_MB = int(os.environ.get("GIF_MAX_MB", 1800))

# Discord's unfurler sends its own UA and, for some fetches, one of these
# fixed old Firefox strings.
DISCORD = re.compile(r"Discordbot|rv:38\.0\) Gecko/20100101 Firefox/38\.0|rv:92\.0\) Gecko/20100101 Firefox/92\.0")
BOTS = re.compile(r"bot\b|bot/|crawler|spider|facebookexternalhit|whatsapp|telegram|slack|skype|embedly|iframely|mastodon|cardyb|bluesky|vkshare|pinterest|preview", re.I)
STATUS = re.compile(r"^/(?:[A-Za-z0-9_]{1,15}|i(?:/web)?)/status(?:es)?/(\d{1,20})(?:/.*)?$")
USER = re.compile(r"^/([A-Za-z0-9_]{1,15})/?$")
# substack.com's: a note, with or without its author, and a profile
NOTE = re.compile(r"^/(?:@[A-Za-z0-9_]{1,64}/)?note/c-(\d{1,20})(?:/.*)?$")
SUSER = re.compile(r"^/@([A-Za-z0-9_]{1,64})/?$")
SITES = {"x": "x.com", "substack": "substack.com"}
# top-level paths on x.com, and here, that aren't anyone's profile
RESERVED = {"help", "workflows", "me", "healthz", "metrics", "home", "explore", "search", "notifications", "messages", "settings",
            "i", "compose", "login", "logout", "signup", "tos", "privacy", "about", "jobs", "hashtag", "intent", "share"}


@asynccontextmanager
async def lifespan(app):
    DIR.mkdir(parents=True, exist_ok=True)
    GIF_DIR.mkdir(parents=True, exist_ok=True)
    shard.from_env()
    metrics.bind_jobs(lambda: len(_jobs))
    metrics.start()
    task = asyncio.create_task(tunnel.serve())
    try:
        yield
    finally:
        task.cancel()
        await shard.close()


app = FastAPI(title="embed", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

# a whole link pasted after this host, https://<this host>/https://x.com/...,
# with or without its scheme, and with the scheme's // collapsed to one / as
# some proxies leave it
PASTED = re.compile(r"^/(?:https?:/{1,2})?(?:(?:www|mobile)\.)?(?:x|twitter|substack)\.com(?=/|$)", re.I)


class _Unpaste:
    """Takes a pasted link's site off the path before anything routes it, so
    the post, the shard's forward and the onward redirect see /user/status/1."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and (m := PASTED.match(scope["path"])):
            scope = dict(scope, path=scope["path"][m.end():] or "/", pasted=True)
            scope["raw_path"] = scope["path"].encode("latin-1", "replace")
        await self.app(scope, receive, send)


app.add_middleware(_Unpaste)


# --------------------------------------------------------------- renders ---

class Busy(Exception):
    pass


class Cancelled(Exception):
    pass


_jobs: dict[str, asyncio.Task] = {}
_slots = asyncio.Semaphore(RENDERS)
_began: dict[str, float] = {}               # per running post render: when it started
_previews: dict[str, asyncio.Future] = {}  # tags and long-video decision, before the files are ready
_long_slot = asyncio.Semaphore(1)           # long composes, one at a time


def _meta(name: str, ttl: int = RENDER_TTL) -> dict | None:
    """The finished render's description, if there is a fresh one on disk; a
    gif's is never stale, and a long render's is fresh for LONG_TTL."""
    for d, limit in ((DIR, ttl), (GIF_DIR, None)):
        p = d / f"{name}.json"
        try:
            age = time.time() - p.stat().st_mtime
            m = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if limit is None or age <= (LONG_TTL if m.get("long") else limit):
            return m
    return None


def _home(ext: str) -> Path:
    """Where a render of this kind keeps its files."""
    return GIF_DIR if ext == "gif" else DIR


def _name(tid: str, f: flags.Flags) -> str:
    return tid + f.key()


def _pname(pid: str, f: flags.Flags) -> str:
    """A profile render's name, from its id (u_<handle>, or su_<handle> on
    Substack): never all digits, so never a post's."""
    return f"{pid.lower()}{f.key()}"


def _site(rid: str) -> str:
    """Which site a render's post or profile is from, by its id."""
    return "substack" if rid.startswith(("ss_", "su_")) else "x"


def render(tid: str, f: flags.Flags, post: dict | None = None) -> asyncio.Task:
    """The render of one post with these flags, started if it isn't already running."""
    name = _name(tid, f)
    fresh = name not in _jobs
    t = _start(name, lambda info: _render_job(tid, f, info, post))
    if fresh:
        _began[name] = time.time()
    return t


async def _preview(name: str, job: asyncio.Task) -> dict:
    """Share the render's layout with page and file requests. A failure
    before layout comes from the job itself, just as it does for a file."""
    ready = _previews[name]
    await asyncio.wait((ready, job), return_when=asyncio.FIRST_COMPLETED)
    return ready.result() if ready.done() else await _finished(None, lambda: job)


def render_profile(pid: str, f: flags.Flags) -> asyncio.Task:
    return _start(_pname(pid, f), lambda info: _profile_job(pid, f, info))


def _start(name: str, job) -> asyncio.Task:
    t = _jobs.get(name)
    if t is None:
        if len(_jobs) >= QUEUE:
            metrics.render_done("busy", "unknown", 0)
            raise Busy()
        metrics.POSTS.inc()
        _previews[name] = asyncio.get_running_loop().create_future()
        t = _jobs[name] = asyncio.create_task(_counted(job))

        def finished(task):
            _jobs.pop(name, None)
            _previews.pop(name, None)
            _began.pop(name, None)
            if not task.cancelled():
                task.exception()

        t.add_done_callback(finished)
    return t


def cancel(tid: str) -> int:
    """Stop every running render of a post, whatever its flags; how many."""
    hit = [t for name, t in _jobs.items() if name.split("-")[0] == tid and not t.done()]
    for t in hit:
        t.cancel()
    return len(hit)


async def media(tid: str, f: flags.Flags) -> dict:
    return await _finished(_meta(_name(tid, f)), lambda: render(tid, f))


async def profile_media(pid: str, f: flags.Flags) -> dict:
    return await _finished(_meta(_pname(pid, f), PROFILE_TTL), lambda: render_profile(pid, f))


async def _finished(m: dict | None, start) -> dict:
    """The render's description: `m` if it is already on disk, else once the
    render `start` hands back is done."""
    if m is not None:
        return m
    t = start()
    try:
        return await asyncio.shield(t)
    except asyncio.CancelledError:
        # the render was stopped, not this request
        if t.cancelled() and not _current_cancelled():
            raise Cancelled() from None
        raise


def _current_cancelled() -> bool:
    task = asyncio.current_task()
    return bool(task and task.cancelling())


async def _post(tid: str, f: flags.Flags) -> dict:
    """The post as the flags have it: read to their quote depth, from the
    quoted post with the quote flag, under the posts it answers with the
    thread flag, each video marked. A note (ss_<id>) has no translation to
    ask for, and its thread isn't drawn."""
    if _site(tid) == "substack":
        post = await substack.fetch(tid[3:], f.depth + f.quote)
    else:
        post = await tweet.fetch(tid, f.depth + f.quote, f.lang)
    if f.quote and post.get("quote"):
        post = post["quote"]
    elif f.thread and post.get("replying_to_id"):
        post = dict(post, thread=await tweet.thread(post, f.thread, f.depth, f.lang))
    return flags.apply(post, f)


def _make(post: dict, f: flags.Flags) -> shot.Shot:
    return shot.make(post, dict(planning.DEFAULTS, mode="shot", shot_stats=f.stats), f.lines or FULL, f.theme, f.start, f.end, f.media)


async def _counted(job) -> dict:
    """A render job, counted: how it ended, and how long it took."""
    t0 = time.monotonic()
    info = {"ext": "unknown"}
    outcome = "error"
    try:
        meta = await job(info)
        outcome = "ok"
        return meta
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    finally:
        metrics.render_done(outcome, info["ext"], time.monotonic() - t0)


async def _render_job(tid: str, f: flags.Flags, info: dict, post: dict | None) -> dict:
    t0 = time.time()
    name = _name(tid, f)
    if post is None:
        post = await _post(tid, f)
    gif = _lone_gif(post, f)
    long = False
    if gif:
        # A real GIF needs neither a card nor the duration probe used to
        # loop a GIF inside an MP4.
        meta = _describe(tid, post, *_gif_size(gif), "gif", f)
    else:
        s = await asyncio.to_thread(_make, post, f)
        L = s.layout
        meta = _describe(tid, post, L.width, L.height, "mp4" if L.cells else "png", f)
        # Decide once, at the assumed frame rate. Discord uses the same
        # decision when it chooses between the plain embed and the render.
        if L.cells:
            dur = float(s.plan.args[0]) if s.plan.args else 0
            long = _fit(L.width, L.height, dur, Fraction(shot.FPS), _composing, _gpu()) is None
            if long:
                meta["long"] = True
    info["ext"] = meta["ext"]
    _previews[name].set_result(meta)
    try:
        waited = time.monotonic()
        # A long compose waits its turn without booking a renderer. Otherwise
        # a burst of long posts can leave every slot waiting on one encoder.
        async with _long_slot if long else contextlib.nullcontext(), _slots:
            metrics.RENDER_WAIT_SECONDS.observe(time.monotonic() - waited)
            with metrics.running():
                if gif:
                    await _gif(gif, GIF_DIR / f"{name}.gif", f)
                else:
                    reuse = await _make_files(s, name, long)
                    if reuse:
                        meta["reuse"] = reuse
        _write(_home(meta["ext"]) / f"{name}.json", json.dumps(meta).encode())
    except asyncio.CancelledError:
        log.info("cancelled %s%s after %.1fs", tid, f.query(), time.time() - t0)
        try:
            (DIR / f"{name}.mp4").unlink(missing_ok=True)
        except OSError:
            pass   # still open for a stream; the prune takes it later
        raise
    finally:
        _whole.discard(name)
    log.info("rendered %s%s %s %dx%d in %.1fs%s", tid, f.query(), meta["ext"], meta["width"], meta["height"], time.time() - t0, ", a long one" if long else "")
    await asyncio.to_thread(_prune_gifs if meta["ext"] == "gif" else _prune)
    return meta


async def _profile_board(pid: str, f: flags.Flags) -> tuple[profile.Board, dict]:
    """The profile as the flags have it, laid out, and what its tags need."""
    handle = pid.split("_", 1)[1]
    timeline = substack.timeline if _site(pid) == "substack" else tweet.timeline
    if f.top:
        data = await timeline(handle, profile.TOP_FROM)
    else:
        data = await timeline(handle, profile.RECENT_FROM, profile.POSTS)
    u, posts = data["user"], profile.pick(data["posts"], f.top)
    b = await asyncio.to_thread(profile.layout, u, posts, f.theme, f.stats, f.lines or profile.LINES, min(1, f.depth), f.top, len(data["posts"]))
    meta = {"id": pid.lower(), "url": u["url"], "name": u["name"], "handle": u["handle"], "text": tweet.plain_text({"spans": u["bio"]}),
            "width": b.width, "height": b.height, "ext": "png", "query": f.query()}
    return b, meta


async def _profile_job(pid: str, f: flags.Flags, info: dict) -> dict:
    t0 = time.time()
    name = _pname(pid, f)
    b, meta = await _profile_board(pid, f)
    info["ext"] = "png"
    _previews[name].set_result(meta)
    async with _slots:
        with metrics.running():
            png = await asyncio.to_thread(profile.render, b)
    _write(DIR / f"{name}.png", png)
    _write(DIR / f"{name}.json", json.dumps(meta).encode())
    log.info("rendered %s%s %dx%d in %.1fs", pid, f.query(), b.width, b.height, time.time() - t0)
    await asyncio.to_thread(_prune)
    return meta


def _previous_video(dest: Path) -> dict | None:
    """An expired video can save an encode, never a fresh read of the post."""
    try:
        desc = dest.with_suffix(".json")
        if RENDER_TTL < time.time() - desc.stat().st_mtime <= LONG_TTL:
            reuse = json.loads(desc.read_bytes()).get("reuse")
            if reuse and dest.stat().st_size == reuse["size"]:
                return reuse
    except (OSError, KeyError, ValueError):
        pass
    return None


async def _make_files(s: shot.Shot, name: str, long: bool) -> dict | None:
    L = s.layout
    video = DIR / f"{name}.mp4"
    # Only X's fixed media URLs identify the underlying video. A Substack
    # upload can redirect to a different file behind the same address.
    reusable = (not long and bool(L.cells) and not _bare_video(s, float(s.plan.args[0]))
                and all(c.item["url"].startswith("https://video.twimg.com/") for c in L.cells))
    previous = _previous_video(video) if reusable else None
    # the poster is the card with each video's thumbnail drawn in: the png
    # itself for a post without video, the preview image for one with. It
    # is drawn once, and the mp4's card is that with the cells cut out
    def draw():
        card.prefetch([L])
        return card.draw(L, False)

    drawing = asyncio.create_task(asyncio.to_thread(draw))
    drawing.add_done_callback(lambda t: t.cancelled() or t.exception())

    async def poster() -> str | None:
        # written as soon as it is drawn: a request for it doesn't wait on the video
        png = await asyncio.to_thread(card.png, await drawing)
        _write(DIR / f"{name}.png", png)
        if reusable:
            # Include actual pixels (timestamps, counts, avatars, text) and
            # everything a still cannot show (tracks, placement, trim, mute).
            inputs = [s.start, s.loops, s.plan.args, [dataclasses.asdict(c) for c in L.cells]]
            h = hashlib.sha256(png)
            h.update(json.dumps(inputs, sort_keys=True).encode())
            return h.hexdigest()

    if not L.cells:
        await poster()
        return None
    if previous:
        digest = await poster()
        if digest == previous["digest"] and video.exists():
            os.utime(video)
            _whole.add(name)
            log.info("reused %s after checking the card and video inputs", name)
            return previous
        await _mp4(s, video, drawing, long)
    else:
        digest, _ = await asyncio.gather(poster(), _mp4(s, video, drawing, long))
    if digest:
        return {"digest": digest, "size": video.stat().st_size}
    return None


def _lone_gif(post: dict, f: flags.Flags) -> dict | None:
    """With the media flag, the gif that is all there is to show, if it is:
    it goes out as a real gif, which a chat app lets you save as one."""
    if not f.media:
        return None
    items, p = [], post
    while p:
        items += p["media"]
        p = p.get("quote")
    return items[0] if len(items) == 1 and items[0]["kind"] == "gif" and not items[0].get("still") else None


def _gif_size(item: dict) -> tuple[int, int]:
    w, h = item.get("w") or GIF_WIDTH, item.get("h") or GIF_WIDTH
    if w > GIF_WIDTH:
        w, h = GIF_WIDTH, round(h * GIF_WIDTH / w)
    return w, h + h % 2


async def _gif(item: dict, dest: Path, f: flags.Flags) -> None:
    """x.com's mp4 of a gif, back into a gif: its own frames at its own size
    (down to GIF_WIDTH), through a palette made from those frames, looping."""
    rs.assert_public(item["url"])
    w, _ = _gif_size(item)
    argv = [shot.FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error", "-y"]
    if f.start:
        argv += ["-ss", f"{f.start:.3f}"]
    argv += planning.PROTOCOLS + ["-i", shot._urlfor(shot._fmt(item))]
    if f.end:
        argv += ["-t", f"{f.end - f.start:.3f}"]
    tmp = dest.with_name(dest.name + ".tmp")
    argv += ["-vf", f"scale={w}:-2:flags=lanczos,split[a][b];[a]palettegen=stats_mode=diff[p];[b][p]paletteuse=dither=sierra2_4a:diff_mode=rectangle",
             "-loop", "0", "-f", "gif", str(tmp)]
    proc = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await asyncio.wait_for(proc.communicate(), RENDER_TIMEOUT)
    except (asyncio.TimeoutError, asyncio.CancelledError) as e:
        proc.kill()
        await proc.wait()
        tmp.unlink(missing_ok=True)
        if isinstance(e, asyncio.CancelledError):
            raise
        raise rs.ResolveError("the gif took too long to make")
    if proc.returncode != 0:
        tmp.unlink(missing_ok=True)
        lines = err.decode(errors="replace").strip().splitlines()
        raise rs.ResolveError("the gif couldn't be made: " + (lines[-1][:160] if lines else "unknown error"))
    tmp.replace(dest)


_composing = 0          # ffmpeg composes running in this process, the long ones aside
_composes = 0           # and how many it has started
_rate = {"cpu": RENDER_RATE, "gpu": GPU_RATE}   # megapixel-frames a second the quick settings ran at lately
_whole: set[str] = set()   # renders whose mp4 ffmpeg has finished, the rest of the render still to do
_gpu_using = 0          # composes encoding on the card
_gpu_off_until = 0.0    # time.monotonic() before which the card isn't tried again


class _Refused(Exception):
    """The card wouldn't start an encode, and nothing was written."""


def _gpu() -> bool:
    """Whether the next compose may encode on the card."""
    on = NVENC == "1" or NVENC == "auto" and os.path.exists("/dev/nvidiactl")
    return on and _gpu_using < GPU_RENDERS and time.monotonic() >= _gpu_off_until


def _bare_video(s: shot.Shot, dur: float) -> bool:
    """Only a whole video filling the canvas, with nothing else to draw."""
    if len(s.cells) != 1 or s.start or s.loops or not dur:
        return False
    c = s.cells[0]
    return (c.item["kind"] == "video" and dur == c.item.get("duration")
            and not c.radius and (c.x, c.y, c.w, c.h + c.h % 2) == (0, 0, s.layout.width, s.layout.height)
            and len(s.layout.ops) == 1 and s.layout.ops[0][0] == "poster")


def _can_copy(probe: dict, c: card.Cell, limit: int) -> bool:
    """Keep the source pixels when the file already fits the playback budget."""
    v = shot.video_stream(probe)
    try:
        return (v["codec_name"] == "h264" and v["pix_fmt"] == "yuv420p"
                and v.get("sample_aspect_ratio", "1:1") == "1:1"
                and not any(d.get("rotation") for d in v.get("side_data_list", []))
                and 5 <= Fraction(v["avg_frame_rate"]) <= shot.FPS
                and abs(v["height"] * c.w / v["width"] - c.h) <= 2
                and 0 < int(probe["format"]["size"]) < limit
                and abs(float(probe["format"]["duration"]) - c.item["duration"]) <= 0.1
                and (c.item.get("mute") or all(t["codec_name"] == "aac" for t in probe["streams"] if t["codec_type"] == "audio")))
    except (KeyError, ValueError, ZeroDivisionError):
        return False


async def _remux(item: dict, dest: Path, limit: int) -> bool:
    """Copy the selected tracks to a seekable MP4. Publish only on success so
    a failed copy can still fall back to the encoder before a stream starts."""
    tmp = dest.with_suffix(".copy.mp4")
    argv = [shot.FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error", "-xerror", "-y",
            *planning.PROTOCOLS, "-i", shot._urlfor(shot._fmt(item)), "-map", "0:v:0"]
    if not item.get("mute"):
        argv += ["-map", "0:a:0?"]
    argv += ["-map_metadata", "-1", "-map_chapters", "-1", "-c", "copy",
             "-movflags", "+faststart", "-fs", str(limit), str(tmp)]
    proc = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    try:
        if await asyncio.wait_for(proc.wait(), RENDER_SECONDS) == 0 and 0 < tmp.stat().st_size < limit:
            tmp.replace(dest)
            _whole.add(dest.stem)
            return True
    except (OSError, asyncio.TimeoutError):
        pass
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        tmp.unlink(missing_ok=True)
    return False


async def _mp4(s: shot.Shot, dest: Path, drawing: asyncio.Future, long: bool = False) -> None:
    """Compose straight into dest as a fragmented mp4, so it can be streamed
    while it grows; the json written after it is what marks it finished.
    ffmpeg is started before the card is drawn and opens the videos while it
    waits for it on stdin. A long render is composed whole, one at a time."""
    global _gpu_off_until
    dur = float(s.plan.args[0]) if s.plan.args else 0
    lead = next(c for c in s.cells if c.master)
    # Once we start replacing the video the old signature cannot certify it,
    # even if the new encode fails partway through.
    dest.with_suffix(".json").unlink(missing_ok=True)
    try:
        # an expired render's file, which a stream would take for this one's
        dest.unlink(missing_ok=True)
    except OSError:
        pass
    bare = _bare_video(s, dur)
    if bare:
        await _files(s)
    # Probe the variant the encoder normally uses. For a smaller canvas or a
    # newly discovered Substack variant, command() checks the URL again.
    item = dict(lead.item, url=shot.source(lead.item, lead.w, lead.h, lead.fit))
    if bare:
        probe = await shot.probe_video(item)
        limit = int((LONG_MB if long else TARGET_MB) * 1_000_000)
        if _can_copy(probe, lead, limit) and await _remux(item, dest, limit):
            log.info("copied %s without re-encoding", dest.stem)
            return
    else:
        probe, _ = await asyncio.gather(shot.probe_video(item), _files(s))
    rate = shot.video_rate(probe)
    _, audio = _rates(dur, LONG_MB if long else TARGET_MB)
    if (dur and dur == item.get("duration") and not item.get("mute") and not s.start and not s.loops
            and shot.audio_fits(probe, dur, audio)):
        s = dataclasses.replace(s, copy_audio_from=item["url"])
    try:
        await _compose(s, dest, drawing, dur, rate, long, _gpu())
    except _Refused as e:
        _gpu_off_until = time.monotonic() + GPU_RETRY
        log.warning("the card refused %s, x264 takes it and the next %ds: %s", dest.stem, GPU_RETRY, e)
        await _compose(s, dest, drawing, dur, rate, long, False)
    # repack with the index up front for players that seek; a stream still
    # reading the fragmented file keeps its handle, and if the swap fails
    # the fragmented file plays as it is
    packed = dest.with_name(dest.stem + ".packed.mp4")
    proc = await asyncio.create_subprocess_exec(shot.FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-i", str(dest),
                                                "-c", "copy", "-movflags", "+faststart", str(packed),
                                                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    if await proc.wait() == 0:
        try:
            packed.replace(dest)
        except OSError:
            packed.unlink(missing_ok=True)
    else:
        packed.unlink(missing_ok=True)


async def _compose(s: shot.Shot, dest: Path, drawing: asyncio.Future, dur: float, rate: Fraction, long: bool, gpu: bool) -> None:
    """One run of ffmpeg into dest, encoding on the card or with x264."""
    global _composing, _composes, _gpu_using
    if long:
        k, preset, fps = 1.0, "nvenc" if gpu else LONG_PRESET, rate
    else:
        k, preset, fps = _fit(s.layout.width, s.layout.height, dur, rate, _composing, gpu, must=True)
    small = dataclasses.replace(s, layout=shot.scaled(s.layout, k), fps=fps)
    W, H = small.layout.width, small.layout.height
    kbps, audio = _rates(dur, LONG_MB if long else TARGET_MB)
    argv = shot.command(small, preset, audio, kbps) + (["-ac", "1"] if audio < 64 else [])
    # Flush half a second of playback at a time without adding keyframes.
    # Otherwise the stream waits for the entire ten-second GOP.
    argv += ["-g", str(round(GOP_SECONDS * fps)), "-f", "mp4", "-movflags", FRAG,
             "-frag_duration", "500000", "-flush_packets", "1", str(dest)]
    if long and shutil.which("nice"):
        # behind the composes that have Discord waiting
        argv = ["nice", "-n", "10"] + argv
    proc = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    _composing += not long
    _gpu_using += gpu
    _composes += 1
    mine = _composes if _composing == 1 and not long else 0
    try:
        holes = await asyncio.to_thread(lambda im: card.png(card.punched(im, s.layout), (W, H), 1), await drawing)
        t0 = time.monotonic()
        _, err = await asyncio.wait_for(proc.communicate(holes), RENDER_TIMEOUT)
    except asyncio.TimeoutError:
        raise rs.ResolveError("the video took too long to compose")
    finally:
        _composing -= not long
        _gpu_using -= gpu
        # cancelling the task, or a card that couldn't be drawn, leaves
        # ffmpeg running unless it is killed here
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode != 0:
        lines = err.decode(errors="replace").strip().splitlines()
        why = lines[-1][:160] if lines else "unknown error"
        # the card out of sessions or memory fails as the encoder opens,
        # before the file has its first byte: nothing was streamed
        if gpu and re.search(rb"nvenc|cuda|nvidia", err, re.I) and not (dest.exists() and dest.stat().st_size):
            raise _Refused(why)
        raise rs.ResolveError("the video couldn't be composed: " + why)
    # a request streaming the file as it grew ends here, not after the repack
    _whole.add(dest.stem)
    took = time.monotonic() - t0
    did = W * H / 1e6 * dur * float(fps) / took if took else 0
    log.info("composed %s%s at %.2f of 2x, %dx%d, %s, %.5g fps, %dk: %.0fs of video in %.1fs, %.0f megapixel-frames/s", dest.stem, ", a long one," if long else "",
             k, W, H, preset, float(fps), kbps, dur, took, did)
    if mine == _composes:
        # no other compose ran beside it
        _learn(did, preset, took)


def _fit(w: int, h: int, dur: float, rate: Fraction = Fraction(shot.FPS), others: int = 0, gpu: bool = False, must: bool = False) -> tuple[float, str, Fraction] | None:
    """How a video `dur` long on a `w` by `h` canvas is composed inside
    RENDER_SECONDS: how much of the 2x canvas it is drawn at, with which
    encoder settings, at what frame rate. All of it with the slower settings
    when that fits; else the quick ones, and what those can't do in time is
    drawn smaller, down to FAST_SCALE, or not at all when the card encodes.
    None for a video too long for that, or for a fair bitrate inside
    TARGET_MB: it is a long one. With `must` there is always an answer, down
    to MIN_SCALE. `rate` is the lead video's
    own frame rate, `others` the composes already running, which share the
    node; `gpu`, whether the card encodes. A video of unknown length is
    drawn whole."""
    best, quick, slower, kind = ("nvenc", "nvenc-quick", NV_SLOWER, "gpu") if gpu else (PRESET, "quick", SLOWER, "cpu")
    if not dur:
        return 1.0, best, rate
    work = w * h / 1e6 * dur * float(rate)
    budget = _rate[kind] * RENDER_SECONDS / (1 + others)
    k = min(1.0, math.sqrt(budget / work))
    if not must and (k < (1.0 if gpu else FAST_SCALE) or _rates(dur)[0] < FAIR_KBPS * w * h / 1e6 * k * k):
        return None
    # With enough bits for motion, p1 keeps the card sharp and spends less
    # time encoding each frame. Keep p4 for bitrate-constrained renders.
    if gpu and _rates(dur)[0] >= 2 * FAIR_KBPS * w * h / 1e6:
        return 1.0, quick, rate
    if work <= budget * slower:
        return 1.0, best, rate
    return max(MIN_SCALE, k), quick, rate


def _learn(did: float, preset: str, took: float) -> None:
    """Take a compose that ran alone into the rate the next is fitted to. A
    short one is mostly ffmpeg starting, and says little. One that ran
    slower than the rate counts for twice as much as one that ran faster:
    fitted to too high a rate, the next runs past Discord's wait. The card's
    slower preset is taken as it ran: it is only slower where the encoder,
    not the scaling, sets the pace, so its rate never promises too much."""
    if took < 2 or not did:
        return
    kind = "gpu" if preset in shot.NVENC else "cpu"
    base = GPU_RATE if kind == "gpu" else RENDER_RATE
    quick = did if preset in ("quick", *shot.NVENC) else did / SLOWER
    lo, hi = (base * x for x in RATE_SPAN)
    w = 0.6 if quick < _rate[kind] else 0.3
    _rate[kind] = max(lo, min(hi, (1 - w) * _rate[kind] + w * quick))


def _rates(dur: float, mb: float = TARGET_MB) -> tuple[int, int]:
    """The video's and the sound's bitrate in kbit/s for a file near `mb`:
    the sound takes less of a long video's, and under 64 is mono."""
    if not dur:
        return MAXRATE_KBPS, 128
    total = mb * 8000 / dur
    audio = 128 if total >= 1000 else 96 if total >= 500 else 64 if total >= 300 else 48
    return int(min(MAXRATE_KBPS, max(MIN_KBPS, total - audio))), audio


async def _files(s: shot.Shot) -> None:
    """A note's uploaded video is a redirect to one of several files: ask
    which, so the render can read the smallest that fills its cell."""
    if s.post.get("site") != substack.SITE:
        return
    cells = [c for c in s.layout.cells if c.item.get("kind") == "video" and not c.item.get("variants")]
    found = await asyncio.gather(*(substack.files(c.item) for c in cells))
    for c, files in zip(cells, found):
        if files:
            # the cell is this render's own: the cached post is left alone
            c.item = dict(c.item, variants=files)


async def _tail(path: Path, job: asyncio.Task):
    """The file as ffmpeg writes it, until ffmpeg is done with it."""
    done = lambda: job.done() or path.stem in _whole
    since = _began.get(path.stem)
    while not _drawn(path, since):
        if job.done():
            if job.cancelled() or job.exception() or not path.exists():
                return
            break
        await asyncio.sleep(0.05)
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1 << 16)
            if chunk:
                yield chunk
            elif done():
                rest = f.read()
                if rest:
                    yield rest
                return
            else:
                await asyncio.sleep(0.05)


def _drawn(p: Path, since: float | None) -> bool:
    """Whether a file is there and was written by the render that began at `since`, not one before it."""
    try:
        return since is not None and p.stat().st_mtime >= since - 1
    except OSError:
        return False


def _write(p: Path, data: bytes) -> None:
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(p)


def _prune() -> None:
    """Drop renders past their TTL, a long one's being LONG_TTL, then the
    oldest until under MAX_BYTES."""
    now = time.time()
    # Only a file between the two expiry times needs its metadata read.
    # A normal render leaves two or three files, all sharing the same JSON.
    earliest, latest = sorted((RENDER_TTL, LONG_TTL))
    lifetimes = {}
    files = []
    with os.scandir(DIR) as entries:
        for entry in entries:
            stem = entry.name.partition(".")[0]
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                st = entry.stat()
            except OSError:
                continue
            age = now - st.st_mtime - 600
            if age > earliest and stem not in _jobs:
                if age <= latest and stem not in lifetimes:
                    try:
                        meta = json.loads((DIR / f"{stem}.json").read_bytes())
                        long = meta.get("long") or meta.get("reuse")
                    except (OSError, ValueError):
                        long = False
                    lifetimes[stem] = LONG_TTL if long else RENDER_TTL
                if age > lifetimes.get(stem, latest):
                    Path(entry.path).unlink(missing_ok=True)
                    continue
            files.append((st.st_mtime, st.st_size, entry.name))
    total = sum(f[1] for f in files)
    if total <= MAX_BYTES:
        return
    for _, size, name in sorted(files):
        if total <= MAX_BYTES:
            break
        stem = name.partition(".")[0]
        if stem in _jobs:
            continue
        # the json goes with its files, so a render is either whole or absent
        (DIR / f"{stem}.json").unlink(missing_ok=True)
        (DIR / name).unlink(missing_ok=True)
        total -= size


def _prune_gifs() -> None:
    """Drop the gifs served longest ago until under GIF_MAX_MB; serving one
    marks it."""
    gifs = []
    for p in GIF_DIR.glob("*.gif"):
        try:
            st = p.stat()
        except OSError:
            continue
        gifs.append((st.st_mtime, st.st_size, p))
    total = sum(g[1] for g in gifs)
    for _, size, p in sorted(gifs):
        if total <= GIF_MAX_MB << 20:
            break
        if p.stem in _jobs:
            continue
        p.with_suffix(".json").unlink(missing_ok=True)
        p.unlink(missing_ok=True)
        total -= size


# ------------------------------------------------------------------ pages ---

def _base(req: Request) -> str:
    return f"https://{req.headers.get('host') or req.url.hostname}"


def _og(req: Request, m: dict, bare: bool = False) -> str:
    """The Open Graph page; `bare` is the image and nothing else, for Discord."""
    base = _base(req)
    e = lambda s: html.escape(str(s), quote=True)
    title = f"{m['name']} (@{m['handle']})"
    png, mp4 = _file(base, m, "gif" if m["ext"] == "gif" else "png"), _file(base, m, "mp4")
    kind = "image/gif" if m["ext"] == "gif" else "image/png"
    if bare:
        return f"""<!doctype html>
<html><head><meta charset="utf-8">
<meta name="theme-color" content="#000000">
<meta name="twitter:card" content="summary_large_image">
<meta property="og:image" content="{e(png)}">
<meta property="og:image:type" content="{kind}">
<meta property="og:image:width" content="{m['width']}">
<meta property="og:image:height" content="{m['height']}">
</head><body></body></html>"""
    tags = [
        ("og:site_name", SITES[_site(m["id"])]), ("og:title", title), ("og:description", m["text"][:300]), ("og:url", m["url"]),
        ("og:image", png), ("og:image:type", kind),
        ("og:image:width", m["width"]), ("og:image:height", m["height"]),
    ]
    if m["ext"] == "mp4":
        tags += [("og:type", "video.other"), ("og:video", mp4), ("og:video:secure_url", mp4),
                 ("og:video:type", "video/mp4"), ("og:video:width", m["width"]), ("og:video:height", m["height"])]
    card_kind = "player" if m["ext"] == "mp4" else "summary_large_image"
    head = "\n".join(f'<meta property="{k}" content="{e(v)}">' for k, v in tags)
    return f"""<!doctype html>
<html><head><meta charset="utf-8">
<title>{e(title)}</title>
<meta name="theme-color" content="#000000">
<meta name="twitter:card" content="{card_kind}">
<meta name="twitter:image" content="{e(png)}">
{head}
<meta http-equiv="refresh" content="0; url={e(m['url'])}">
</head><body></body></html>"""


def _file(base: str, m: dict, ext: str) -> str:
    """A render's file link, its flags in the path: Discord's image proxy
    folds a query string into the name, and a gif whose link no longer ends
    in .gif is shown as a still.

    The proxy keeps what it fetched by link, so the link carries r=, which
    changes with the build and the render's size: a post drawn anew is a
    new link, not the old picture fitted to the new size. flags.parse
    ignores r."""
    r = hashlib.sha1(f"{VERSION} {m['width']}x{m['height']}".encode()).hexdigest()[:8]
    q = m.get("query", "")
    return f"{base}/m/q/{q[1:] + '&' if q else ''}r={r}/{m['id']}.{ext}"


def _lead(post: dict) -> dict | None:
    """The video the render's length and sound come from."""
    return tweet.lead(tweet.videos(post))


def _length(v: dict, f: flags.Flags) -> float:
    """How long the render of a post led by `v` runs, after the clip."""
    full = v.get("duration") or 0
    end = min(f.end, full) if f.end and full else f.end or full
    return max(0.0, end - min(f.start, end))


def _text(post: dict) -> str:
    text = tweet.plain_text(post)
    q = post.get("quote")
    if q:
        text += f"\n\n↘️ Quoting {q['name']} (@{q['handle']})\n{tweet.plain_text(q)}"
    return text


def _plain(req: Request, tid: str, post: dict, q: str = "") -> str:
    """A plain embed: name, text, and the video as x.com serves it. Discord
    shows no description on an embed with a video, so the text also goes in
    the oEmbed author name, which it does show."""
    e = lambda s: html.escape(str(s), quote=True)
    v = _lead(post)
    title = f"{post['name']} (@{post['handle']})"
    text = _text(post)
    tags = [
        ("og:title", title), ("og:description", text[:1000]), ("og:url", post["url"]), ("og:type", "video.other"),
        ("og:video", v["url"]), ("og:video:secure_url", v["url"]), ("og:video:type", "video/mp4"),
        ("og:video:width", v["w"]), ("og:video:height", v["h"]),
    ]
    if v.get("poster"):
        tags += [("og:image", v["poster"]), ("og:image:width", v["w"]), ("og:image:height", v["h"])]
    head = "\n".join(f'<meta property="{k}" content="{e(val)}">' for k, val in tags)
    return f"""<!doctype html>
<html><head><meta charset="utf-8">
<title>{e(title)}</title>
<meta name="theme-color" content="#000000">
<meta name="twitter:card" content="player">
<link rel="alternate" type="application/json+oembed" href="{e(_base(req))}/o/{e(tid)}.json{e(q)}">
{head}
<meta http-equiv="refresh" content="0; url={e(post['url'])}">
</head><body></body></html>"""


def _on_substack(req: Request) -> bool:
    """Whether the link was taken from substack.com: it came to substack.<this host>."""
    return _host(req).lower().startswith("substack.")


def _onward(req: Request) -> RedirectResponse:
    """The same link on the site it was taken from: substack.com for
    anything on substack.<this host>, or a note or an @ profile here; else
    x.com."""
    site = "substack.com" if _on_substack(req) or NOTE.match(req.url.path) or SUSER.match(req.url.path) else "x.com"
    return RedirectResponse(f"https://{site}{req.url.path}{flags.strip(req.query_params)}", status_code=302)


@app.get("/healthz")
async def healthz():
    return {"ok": True, "version": VERSION, "rendering": len(_jobs)}


@app.get("/o/{name}")
async def oembed(name: str, req: Request):
    m = re.fullmatch(r"((?:ss_)?\d{1,20})\.json", name)
    if not m:
        return Response(status_code=404)
    if (r := await _pass(req, "oembed", _owner_key(m.group(1)))):
        return r
    try:
        post = await _post(m.group(1), flags.parse(req.query_params))
    except rs.ResolveError as e:
        return JSONResponse({"error": str(e)}, status_code=404)
    # Discord shows about three lines of an author name and cuts it at 256
    # characters, so the line breaks go
    text = " ".join(_text(post).split())
    if len(text) > 256:
        text = text[:255].rstrip() + "…"
    return {"version": "1.0", "type": "link", "author_name": text, "author_url": post["url"]}


@app.get("/m/q/{flagged}/{name}")
async def file_flagged(flagged: str, name: str, req: Request):
    return await _serve(name, flags.parse(dict(parse_qsl(flagged, keep_blank_values=True))), req)


@app.get("/m/{name}")
async def file(name: str, req: Request):
    # the flags in the query string: the links first handed out
    return await _serve(name, flags.parse(req.query_params), req)


async def _pass(req: Request, route: str, tid: str):
    """Count a request that is not a copy's own forwarding, then hand it to the
    copy that owns the post, if that isn't this one: its answer, or None."""
    if not req.headers.get(shard.PROXIED):
        ua = req.headers.get("user-agent", "")
        metrics.file_request(route, _host(req), req.cookies, ua, bool(DISCORD.search(ua) or BOTS.search(ua)))
    return await shard.forward(req, tid)


async def _timed(gen, t0: float, what: str):
    """A stream, with the time to its first chunk counted, and logged when
    it ends: whether whoever asked took all of it, or hung up first, as
    Discord does about ten seconds in."""
    sent, whole = 0, False
    try:
        async for chunk in gen:
            if not sent:
                metrics.MP4_FIRST_BYTE.observe(time.monotonic() - t0)
            sent += len(chunk)
            yield chunk
        whole = True
    finally:
        log.info("streamed %s: %.1f MB in %.1fs, %s", what, sent / 1e6, time.monotonic() - t0, "all of it" if whole else "hung up on")


def _asker(req: Request) -> str:
    """Who a file request is from, for the log."""
    ua = req.headers.get("user-agent", "")
    return "discord" if DISCORD.search(ua) else "a bot" if BOTS.search(ua) else "a browser"


def _owner_key(rid: str) -> str:
    """The number a render's copy is picked by: a post's id, or for a profile
    (u_<handle>) or a Substack note or profile one made from its id."""
    return rid if rid.isdigit() else str(int(hashlib.sha1(rid.lower().encode()).hexdigest()[:12], 16))


async def _serve(name: str, f: flags.Flags, req: Request):
    m = re.fullmatch(r"(\d{1,20}|ss_\d{1,20}|u_[A-Za-z0-9_]{1,15}|su_[A-Za-z0-9_]{1,64})\.(mp4|png|gif)", name)
    if not m:
        return Response(status_code=404)
    tid, ext = m.groups()
    if (r := await _pass(req, "media", _owner_key(tid))):
        return r
    if tid.startswith(("u_", "su_")):
        return await _serve_profile(tid, ext, f)
    t0 = time.monotonic()
    stem = _name(tid, f)
    try:
        meta = _meta(stem)
        if ext == "mp4" and meta is None:
            job = render(tid, f)
            if (await _preview(stem, job))["ext"] == "mp4":
                what = f"{tid}{f.query()} to {_asker(req)}"
                log.info("streaming %s mid-render", what)
                return StreamingResponse(_timed(_tail(DIR / f"{stem}.mp4", job), t0, what), media_type="video/mp4", headers={"Cache-Control": "no-store"})
            return Response(status_code=404)
        if ext == "png" and meta is None:
            # a video post's png is its poster, drawn seconds in: it doesn't
            # wait for the video, which for a long one is a minute away
            job, png = render(tid, f), DIR / f"{stem}.png"
            while not job.done() and not _drawn(png, _began.get(stem)):
                await asyncio.wait((job,), timeout=0.05)
            if not job.done():
                return FileResponse(png, media_type="image/png", headers={"Cache-Control": f"public, max-age={RENDER_TTL}"})
            meta = await _finished(None, lambda: job)
        if meta is None:
            meta = await media(tid, f)
    except Busy:
        return Response(status_code=503, headers={"Retry-After": "30"})
    except Cancelled:
        return JSONResponse({"error": "the render was cancelled"}, status_code=410)
    except rs.ResolveError as e:
        return JSONResponse({"error": str(e)}, status_code=404)
    # the files each kind of render leaves: an mp4 has its poster png too
    if ext not in {"mp4": ("mp4", "png"), "png": ("png",), "gif": ("gif",)}[meta["ext"]]:
        return Response(status_code=404)
    path = _home(ext) / f"{stem}.{ext}"
    if ext == "gif":
        try:
            os.utime(path)
        except OSError:
            pass
    if ext == "mp4":
        log.info("sending %s%s to %s, %s", tid, f.query(), _asker(req), req.headers.get("range") or "whole")
    return FileResponse(path, media_type={"mp4": "video/mp4", "gif": "image/gif"}.get(ext, "image/png"),
                        headers={"Cache-Control": f"public, max-age={RENDER_TTL}"})


async def _serve_profile(pid: str, ext: str, f: flags.Flags):
    if ext != "png":
        return Response(status_code=404)
    try:
        await profile_media(pid, f)
    except Busy:
        return Response(status_code=503, headers={"Retry-After": "30"})
    except Cancelled:
        return JSONResponse({"error": "the render was cancelled"}, status_code=410)
    except rs.ResolveError as e:
        return JSONResponse({"error": str(e)}, status_code=404)
    return FileResponse(DIR / f"{_pname(pid, f)}.png", media_type="image/png", headers={"Cache-Control": f"public, max-age={PROFILE_TTL}"})


_cancelled: dict[str, tuple[float, int]] = {}
_guide_png: dict[tuple[str, str], bytes] = {}


def _host(req: Request) -> str:
    return req.headers.get("host") or req.url.hostname or ""


def _card(req: Request, title: str, text: str, image: str | None = None, color: str = "#1d9bf0") -> HTMLResponse:
    """A plain link embed: a title, a line of text, and an image if given."""
    e = lambda s: html.escape(str(s), quote=True)
    tags = [("og:site_name", _host(req)), ("og:title", title), ("og:description", text)]
    if image:
        tags.append(("og:image", image))
    head = "\n".join(f'<meta property="{k}" content="{e(v)}">' for k, v in tags)
    return HTMLResponse(f"""<!doctype html>
<html><head><meta charset="utf-8">
<title>{e(title)}</title>
<meta name="theme-color" content="{e(color)}">
<meta name="twitter:card" content="{'summary_large_image' if image else 'summary'}">
{head}
</head><body></body></html>""", headers={"Cache-Control": "no-store"})


def _guide_values(req: Request) -> dict:
    # the guide's links are x.com's, on this host itself
    host = _host(req)
    return {"host": host[len("substack."):] if _on_substack(req) else host, "posts": profile.POSTS, "top_from": profile.TOP_FROM}


def _guide(req: Request, page: guide.Page, bot: bool):
    """A guide page: an embed with its image for a chat app, the page for a
    browser, plain text for anything else."""
    v = _guide_values(req)
    if bot:
        return _card(req, page.title, page.blurb.format(**v), f"{_base(req)}/{page.path}.png?v={VERSION}", guide.PINK)
    if "text/html" in req.headers.get("accept", ""):
        return HTMLResponse(guide.page_html(page, **v), headers={"Cache-Control": "no-store"})
    return PlainTextResponse(guide.text(page, **v), headers={"Cache-Control": "no-store"})


@app.get("/help.png")
@app.get("/workflows.png")
async def guide_png(req: Request):
    page = guide.PAGES[req.url.path[1:-len(".png")]]
    key = (page.path, _host(req))
    png = _guide_png.get(key)
    if png is None:
        if len(_guide_png) > 16:
            # the host is the client's to name: forged ones mustn't pile up
            _guide_png.clear()
        png = _guide_png[key] = await asyncio.to_thread(guide.png, page, **_guide_values(req))
    return Response(png, media_type="image/png", headers={"Cache-Control": "public, max-age=3600"})


@app.get("/guide/{name}")
async def guide_file(name: str):
    if name not in guide.FILES:
        return Response(status_code=404)
    path, kind = guide.FILES[name]
    return FileResponse(path, media_type=kind, headers={"Cache-Control": "public, max-age=86400"})


async def _profile(req: Request, pid: str, f: flags.Flags, discord: bool):
    """A profile link for a chat app: its image, sent as a post's png is."""
    if (r := await shard.forward(req, _owner_key(pid))):
        return r
    try:
        meta = _meta(_pname(pid, f), PROFILE_TTL)
        if meta is None:
            meta = await _preview(_pname(pid, f), render_profile(pid, f))
    except (Busy, Cancelled):
        return _onward(req)
    except rs.ResolveError as e:
        log.info("profile %s: %s", pid, e)
        return _onward(req)
    if f.raw:
        return RedirectResponse(_file(_base(req), meta, "png"), status_code=302)
    return HTMLResponse(_og(req, meta, bare=discord))


@app.get("/me")
async def me(req: Request):
    """Leave this browser's clicks out of the counts. The cookie is per domain
    and only hides your own requests, so it needs no secret."""
    r = PlainTextResponse("this browser is now excluded from the counts\n", headers={"Cache-Control": "no-store"})
    r.set_cookie(metrics.ME_COOKIE, "1", max_age=metrics.ME_MAX_AGE, path="/", httponly=True, secure=True, samesite="lax")
    return r


@app.get("/{path:path}")
async def post(path: str, req: Request):
    ua = req.headers.get("user-agent", "")
    path = req.url.path
    # the post's render id (a tweet's id, or ss_<id> for a note) or the
    # profile's; on substack.<this host> only Substack's paths are anything
    x = not _on_substack(req)
    m, note = x and STATUS.match(path), NOTE.match(path)
    tid = m.group(1) if m else f"ss_{note.group(1)}" if note else None
    u, su = x and USER.match(path), SUSER.match(path)
    pid = f"u_{u.group(1)}" if u and u.group(1).lower() not in RESERVED else f"su_{su.group(1)}" if su else None
    discord = bool(DISCORD.search(ua))
    f = flags.parse(req.query_params)
    bot = discord or bool(BOTS.search(ua))
    if not req.headers.get(shard.PROXIED):
        kind = "other" if not (tid or pid) else "discord" if discord else "bot" if bot else "raw" if f.raw else "browser"
        metrics.request(kind, _host(req), req.cookies, ua)
    page = guide.PAGES.get("help" if f.help else "workflows" if f.workflows else path.strip("/").lower())
    if page:
        return _guide(req, page, bot)
    if x and path == "/" and not req.scope.get("pasted"):
        return HTMLResponse(guide.home_html(_host(req)))
    if pid and (bot or f.raw):
        return await _profile(req, pid, f, discord)
    if tid and (f.cancel or bot or f.raw) and (r := await shard.forward(req, _owner_key(tid))):
        return r
    if tid and f.cancel:
        n = cancel(tid)
        # a chat app's unfurler fetches a link more than once: the later
        # fetches report the cancel the first one made
        if n:
            _cancelled[tid] = (time.time(), n)
        elif time.time() - _cancelled.get(tid, (0, 0))[0] < 120:
            n = _cancelled[tid][1]
        log.info("cancel %s: %d render(s)", tid, n)
        msg = f"stopped {n} render{'s' if n != 1 else ''} of {tid}" if n else f"nothing of {tid} is rendering"
        if bot:
            return _card(req, "render cancelled" if n else "nothing to cancel", msg)
        return PlainTextResponse(msg + "\n", headers={"Cache-Control": "no-store"})
    if not tid or not (bot or f.raw):
        return _onward(req)
    try:
        meta = _meta(_name(tid, f))
        if meta is None or f.plain:
            post_ = await _post(tid, f)
            lead = _lead(post_)
            if lead and (f.plain or _length(lead, f) > MAX_RENDER):
                # too long to render: the site's own file, or a plain embed of it
                if f.raw or f.media and discord:
                    return RedirectResponse(lead["url"], status_code=302)
                return HTMLResponse(_plain(req, tid, post_, f.query()))
        if meta is None:
            # the tags and the redirect need only the size and kind, so they go
            # out while the render runs; the file requests that follow stream
            # the mp4 as it is written, or wait on the png
            meta = await _preview(_name(tid, f), render(tid, f, post_))
            if discord and meta.get("long"):
                # Discord would give up on the file long before it is done:
                # it gets the site's own video now, the render once it is done
                if f.media:
                    return RedirectResponse(lead["url"], status_code=302)
                return HTMLResponse(_plain(req, tid, post_, f.query()))
    except (Busy, Cancelled):
        return _onward(req)
    except rs.ResolveError as e:
        log.info("post %s: %s", tid, e)
        return _onward(req)
    if f.raw or discord and meta["ext"] == "mp4":
        return RedirectResponse(_file(_base(req), meta, meta["ext"]), status_code=302)
    # a png or a gif goes to Discord as a page with the image alone: it plays
    # a gif only when the link it shows ends in .gif, which a redirect's doesn't
    return HTMLResponse(_og(req, meta, bare=discord))


def _describe(tid: str, post: dict, w: int, h: int, ext: str, f: flags.Flags) -> dict:
    return {"id": tid, "url": post["url"], "name": post["name"], "handle": post["handle"], "text": tweet.plain_text(post),
            "width": w, "height": h, "ext": ext, "query": f.query()}
