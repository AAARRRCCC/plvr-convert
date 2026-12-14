"""The screenshot mode: a post from x.com drawn as it looks on the page. With a
video anywhere in it the result is an mp4 in which the video plays inside the
card (the post's own first video carries the sound; any others loop, muted);
without one it is a png.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import math
import os
import subprocess
import time
from dataclasses import dataclass, field
from fractions import Fraction
from typing import AsyncIterator

from . import card, tweet
from .plan import FRAG, PROTOCOLS, Plan, filename, shell
from .resolve import Fmt, ResolveError, assert_public
from .stream import CHUNK, FFMPEG, FIRST_BYTE_TIMEOUT, Started, _kill, _rest, _urlfor

log = logging.getLogger("convert.shot")

MAX_DURATION = 600   # x.com's own cap is ten minutes for most accounts
GIF_LOOP = 10        # seconds a leading gif is looped to: a chat app plays the video once
FPS = 30
# how far a video's file may be stretched before a bigger one is read: a long
# video's cell at 0.63 of 2x is 750x422, which 640x360 fills at 1.17
SLACK = 1.25
# ffmpeg runs a filter graph on one thread unless told otherwise, and scaling
# each video to its cell is most of the graph's work: 4 took a 96s post's
# graph from 2.2s to 1.3s, and more did no better beside the encoder
FILTER_THREADS = int(os.environ.get("FILTER_THREADS", 4))
FFPROBE = os.environ.get("FFPROBE", "ffprobe")
# x264 presets by name, and "quick": ultrafast with its two cheapest tools
# back on, CABAC and the deblocking filter. On two long posts at 300-400
# kbit/s it scored within a point of superfast (VMAF 77.9 to 78.0, 92.4 to
# 92.8) in three quarters of the time; ultrafast as it comes scored 2-3 lower
QUICK = ["-preset", "ultrafast", "-coder", "cabac", "-deblock", "0:0"]
# and the two that encode on an NVIDIA card (h264_nvenc), which leaves the
# CPU to the decoding and scaling: those then set the pace, about 1.5 ms a
# frame on k3s-gpu, where x264 with QUICK took 2.6-3.5. "nvenc" is the
# card's preset p4; "nvenc-quick" is p1, which on a 1.7 megapixel canvas ran
# 590 frames a second to p4's 405 and scored the same (VMAF 96.6, 96.8).
# Slower presets, lookahead and adaptive quantisation cost time and scored
# no better
NVENC = {"nvenc": "p4", "nvenc-quick": "p1"}


@dataclass
class Shot:
    post: dict
    layout: card.Layout
    plan: Plan
    start: float = 0.0   # where the lead video is read from
    loops: int = 0       # extra plays of the lead video, -1 for no end
    fps: Fraction = field(default_factory=lambda: Fraction(FPS))   # frames a second of the mp4
    copy_audio_from: str | None = None  # only the exact variant checked by ffprobe

    @property
    def cells(self):
        return self.layout.cells


def describe(post: dict) -> dict:
    """What the page shows once the link is read, in the shape of resolve.describe."""
    vids = tweet.videos(post)
    thumb = post["media"][0].get("poster") or post["media"][0].get("url") if post["media"] else None
    if not thumb and post.get("quote") and post["quote"]["media"]:
        m = post["quote"]["media"][0]
        thumb = m.get("poster") or m.get("url")
    text = tweet.plain_text(post)
    return {
        "id": post["id"], "kind": "post",
        "title": text or f"a post by @{post['handle']}",
        "uploader": f"{post['name']} @{post['handle']}",
        "duration": max((m.get("duration") or 0) for m in vids) if vids else None,
        "thumbnail": thumb or post.get("avatar"),
        "extractor": "twitter", "url": post["url"],
        "heights": [], "codecs": [], "has_video": bool(vids), "has_audio": any(m["kind"] == "video" for m in vids), "live": False,
        "quoted": bool(post.get("quote")), "photos": sum(1 for m in post["media"] if m["kind"] == "photo"),
    }


def make(post: dict, o: dict, max_lines: int = card.MAX_LINES, theme: str = "dark",
         start: float = 0.0, end: float | None = None, media_only: bool = False) -> Shot:
    """The layout and plan; `start` and `end` clip the lead video, whose
    length the whole render takes."""
    L = card.layout(post, theme, o["shot_stats"], max_lines=max_lines, media_only=media_only)
    info = {"title": tweet.plain_text(post)[:80] or post["handle"], "id": post["id"], "extractor_key": "twitter"}
    size = f"{L.width}×{L.height}"
    if L.cells:
        master = next(c for c in L.cells if c.master)
        full = master.item.get("duration") or 0
        loops = 0
        if master.item["kind"] == "gif":
            # x.com gives a gif no length, and one played once is over in a
            # moment: it goes round whole times to about GIF_LOOP, or, when
            # its length can't be read, round and round with GIF_LOOP the cut
            full = full or _probe(master.item)
            if full:
                loops = max(1, math.ceil(GIF_LOOP / full)) - 1
                full *= loops + 1
            else:
                loops, full = -1, GIF_LOOP
        start = min(start, full) if full else start
        stop = min(end, full) if end and full else end or full
        dur = min(MAX_DURATION, max(0.0, stop - start)) or None
        others = len(L.cells) - 1
        label = f"screenshot · mp4 · {size}" + (f" · {others} more video{'s' if others > 1 else ''}, muted" if others else "")
        p = Plan("shot", "mp4", filename(info, o, "mp4", None, None, "screenshot"), label, 0)
        p.args = [str(dur or 0)]
        return Shot(post, L, p, start, loops)
    p = Plan("shot", "png", filename(info, o, "png", None, None, "screenshot"), f"screenshot · png · {size}", 0)
    return Shot(post, L, p)


def _probe(item: dict) -> float:
    """A video's length read from the file itself, 0 if it can't be."""
    try:
        assert_public(item["url"])
        out = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", *PROTOCOLS, _urlfor(_fmt(item))],
                             capture_output=True, text=True, timeout=15).stdout
        return max(0.0, float(out.strip() or 0))
    except (OSError, subprocess.SubprocessError, ValueError, ResolveError) as e:
        log.info("probe %s: %s", item["url"][-40:], type(e).__name__)
        return 0.0


def scaled(L: card.Layout, k: float) -> card.Layout:
    """The canvas and its video cells at k of their size, for an mp4 drawn
    smaller than the png. Geometry only: the card is drawn from the full
    layout and scaled down (card.png's size). Each cell grows to whole even
    pixels, so its video still fills the hole left for it at this size."""
    if k >= 1:
        return L
    cells = []
    for c in L.cells:
        x, y = int(c.x * k), int(c.y * k)
        w, h = math.ceil((c.x + c.w) * k) - x, math.ceil((c.y + c.h) * k) - y
        cells.append(dataclasses.replace(c, x=x, y=y, w=w + w % 2, h=h + h % 2, radius=round(c.radius * k)))
    return card.Layout(round(L.width * k / 2) * 2, round(L.height * k / 2) * 2, L.theme, [], cells)


def source(item: dict, w: int, h: int, fit: str) -> str:
    """Which of a video's files to read for a cell w x h: the smallest
    stretched no more than SLACK to fill it, else the largest. On a small
    canvas, decoding a file bigger than its cell is most of the cost."""
    files = [v for v in item.get("variants") or [] if v.get("w") and v.get("h")]
    if not files:
        return item["url"]
    fill = min if fit == "contain" else max
    fits = [v for v in files if fill(w / v["w"], h / v["h"]) <= SLACK]
    return (min(fits, key=lambda v: v["w"] * v["h"]) if fits else max(files, key=lambda v: v["w"] * v["h"]))["url"]


def _fmt(item: dict) -> Fmt:
    return Fmt(id="shot", url=item["url"], ext="mp4", protocol="https", kind="progressive", vcodec="h264", acodec="aac",
               height=item.get("h") or 0, width=item.get("w") or 0, fps=0, tbr=0, abr=0, size=0, hdr=False, lang_pref=0, lang=None)


def _even(c: card.Cell, W: int, H: int) -> tuple[int, int, int, int]:
    """A cell's rectangle (x, y, w, h) grown to even edges: yuv420p keeps one
    colour sample for every 2x2 pixels, so a piece of the frame starts and
    ends on an even one."""
    x, y = c.x - c.x % 2, c.y - c.y % 2
    x1, y1 = min(W, c.x + c.w + (c.x + c.w) % 2), min(H, c.y + c.h + (c.y + c.h) % 2)
    return x, y, x1 - x, y1 - y


def _around(W: int, H: int, rects: list[tuple[int, int, int, int]]) -> list[tuple[int, int, int, int]]:
    """The canvas outside `rects`, as rectangles: a row between every top and
    bottom edge, cut where a rect crosses it, and rows cut alike joined."""
    ys = sorted({0, H, *(v for _, y, _, h in rects for v in (y, y + h) if 0 < v < H)})
    rows: list[tuple[int, int, list[tuple[int, int]]]] = []
    for y0, y1 in zip(ys, ys[1:]):
        spans, at = [], 0
        for a, b in sorted((x, x + w) for x, y, w, h in rects if y <= y0 and y + h >= y1):
            if a > at:
                spans.append((at, a))
            at = max(at, b)
        if at < W:
            spans.append((at, W))
        if rows and rows[-1][2] == spans:
            rows[-1] = (rows[-1][0], y1, spans)
        else:
            rows.append((y0, y1, spans))
    return [(a, y0, b - a, y1 - y0) for y0, y1, spans in rows for a, b in spans]


def _corner_rows(c: card.Cell, h: int) -> list[tuple[int, int]]:
    """The rows of a cell h tall that the card's rounded corners reach into,
    as (first row, how many): with a little over the radius, for a card
    drawn smaller, whose edge is a pixel or two soft."""
    top, bottom = c.corners[0] or c.corners[1], c.corners[2] or c.corners[3]
    if not c.radius or not (top or bottom):
        return []
    r = c.radius + 2 + c.radius % 2
    if h <= 2 * r:
        return [(0, h)]
    return [(0, r)] * top + [(h - r, r)] * bottom


def _graph(L: card.Layout, fps: Fraction = Fraction(FPS)) -> tuple[list[str], str, int]:
    """The ffmpeg filter graph. Only the videos change from frame to frame,
    so the frame is put together from pieces, side by side, with nothing
    blended but the cells' rounded corners: the card around the cells is cut
    into rectangles once, each video is scaled to its cell and gets the rows
    of the card that hold its corners laid over it, and xstack copies every
    piece to its place. The videos are inputs 0 on, the card the one after
    them. Returns (filter parts, output label, master index)."""
    W, H = L.width, L.height
    rects = [_even(c, W, H) for c in L.cells]
    still = _around(W, H, rects)
    rows = [_corner_rows(c, r[3]) for c, r in zip(L.cells, rects)]
    cuts = len(still) + sum(len(r) for r in rows)
    parts = []
    if cuts:
        parts.append(f"[{len(L.cells)}:v]" + (f"split={cuts}" if cuts > 1 else "null") + "".join(f"[c{i}]" for i in range(cuts)))
    pieces = []
    for i, (x, y, w, h) in enumerate(still):
        parts.append(f"[c{i}]crop={w}:{h}:{x}:{y}:exact=1,format=yuv420p[s{i}]")
        pieces.append((f"s{i}", x, y))
    cut = len(still)
    master = 0
    for n, (c, (x, y, w, h)) in enumerate(zip(L.cells, rects)):
        if c.fit == "cover":
            sc = f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}"
        else:
            sc = f"scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black"
        # fps first: a 60fps video is scaled one frame in two
        parts.append(f"[{n}:v]fps={fps},{sc},setsar=1,format=yuv420p[v{n}]")
        last = f"v{n}"
        for j, (top, tall) in enumerate(rows[n]):
            parts.append(f"[c{cut}]crop={w}:{tall}:{x}:{y + top}:exact=1[k{n}_{j}]")
            parts.append(f"[{last}][k{n}_{j}]overlay=0:{top}:format=yuv420[v{n}_{j}]")
            last = f"v{n}_{j}"
            cut += 1
        pieces.append((last, x, y))
        if c.master:
            master = n
    if len(pieces) == 1:
        parts.append(f"[{pieces[0][0]}]null[out]")
    else:
        parts.append("".join(f"[{p}]" for p, _, _ in pieces) + f"xstack=inputs={len(pieces)}:layout={'|'.join(f'{x}_{y}' for _, x, y in pieces)}[out]")
    return parts, "out", master


def frame_rate(num: int, den: int) -> Fraction:
    """The mp4's frame rate for a lead video at num/den: its own up to FPS,
    half of a faster one (60 to 30, 50 to 25), so every frame kept is one of
    the video's and none is drawn twice; FPS when the rate makes no sense."""
    if num <= 0 or den <= 0:
        return Fraction(FPS)
    r = Fraction(num, den)
    while r > FPS * 1.1:
        r /= 2
    return min(r, Fraction(FPS)).limit_denominator(1001) if r >= 5 else Fraction(FPS)


async def probe_video(item: dict, timeout: float = 2.0) -> dict:
    """Read the selected file once for both timing and stream-copy decisions."""
    proc = None
    try:
        f = _fmt(item)
        await asyncio.to_thread(assert_public, f.url)
        proc = await asyncio.create_subprocess_exec(
            FFPROBE, "-v", "error", "-show_entries",
            "stream=codec_type,codec_name,avg_frame_rate,pix_fmt,width,height,sample_aspect_ratio,"
            "profile,channels,start_time,duration,bit_rate:stream_side_data=rotation:format=size,duration",
            "-of", "json", *PROTOCOLS, _urlfor(f),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        return json.loads(out) if proc.returncode == 0 else {}
    except (OSError, ValueError, asyncio.TimeoutError, ResolveError) as e:
        log.info("probe video %s: %s", str(item.get("url"))[-40:], type(e).__name__)
        return {}
    finally:
        if proc and proc.returncode is None:
            proc.kill()
            await proc.wait()


def video_stream(probe: dict) -> dict:
    return next((s for s in probe.get("streams", []) if s.get("codec_type") == "video"), {})


def video_rate(probe: dict) -> Fraction:
    num, _, den = video_stream(probe).get("avg_frame_rate", "").partition("/")
    try:
        return frame_rate(int(num), int(den or 1))
    except ValueError:
        return Fraction(FPS)


def audio_fits(probe: dict, duration: float, kbps: int) -> bool:
    """Copy only a single, aligned AAC-LC track that fits the audio budget."""
    tracks = [s for s in probe.get("streams", []) if s.get("codec_type") == "audio"]
    if len(tracks) != 1 or kbps < 64:
        return False
    a = tracks[0]
    try:
        return (a["codec_name"] == "aac" and a["profile"] == "LC" and a["channels"] in (1, 2)
                and 0 < int(a["bit_rate"]) <= kbps * 1000
                and all(float(t["start_time"]) == 0 and abs(float(t["duration"]) - duration) <= 0.05
                        for t in (a, video_stream(probe))))
    except (KeyError, ValueError, TypeError):
        return False


def encoder(preset: str, kbps: int | None = None) -> list[str]:
    """The video encoder's arguments: `preset` is one of x264's, "quick"
    (QUICK) or one of NVENC's; `kbps` holds the video to that bitrate. Each
    aims at a quality, crf 21 or the card's nearest to it, and the bitrate is
    a ceiling on that. NVENC is given it as the target too: with a ceiling
    alone it ran 30-40% over a low one."""
    if preset in NVENC:
        rate = ["-b:v", f"{kbps}k", "-maxrate", f"{kbps}k", "-bufsize", f"{kbps * 2}k"] if kbps else ["-b:v", "0"]
        return ["-c:v", "h264_nvenc", "-preset", NVENC[preset], "-tune", "hq", "-rc", "vbr", "-cq", "22", *rate, "-profile:v", "high"]
    rate = ["-maxrate", f"{kbps}k", "-bufsize", f"{kbps * 2}k"] if kbps else []
    return ["-c:v", "libx264", *(QUICK if preset == "quick" else ["-preset", preset]), "-crf", "21", *rate, "-profile:v", "high", "-level", "5.1"]


def command(shot: Shot, preset: str = "veryfast", audio: int = 160, kbps: int | None = None) -> list[str]:
    """ffmpeg reading each video through the tunnel and then the card png on
    stdin, everything up to the output: the caller adds where it goes. The
    card is the last input, so ffmpeg opens the videos before it waits for
    it. `preset` and `kbps` are the video encoder's (encoder); `audio` is the
    sound's bitrate, in kbit/s."""
    L, p = shot.layout, shot.plan
    dur = float(p.args[0]) if p.args else 0
    argv = [FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-filter_complex_threads", str(FILTER_THREADS)]
    copy_audio = False
    for c in L.cells:
        f = _fmt(dict(c.item, url=source(c.item, c.w, c.h, c.fit)))
        assert_public(f.url)
        if not c.master:
            # the render ends at its length, or with no length known when
            # every video has: one going round for good would never let it
            if dur:
                argv += ["-stream_loop", "-1"]
        else:
            copy_audio = f.url == shot.copy_audio_from and not shot.start and not shot.loops
            if shot.loops:
                argv += ["-stream_loop", str(shot.loops)]
            if shot.start:
                argv += ["-ss", f"{shot.start:.3f}"]
        argv += PROTOCOLS + ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5", "-i", _urlfor(f)]
    argv += ["-f", "png_pipe", "-i", "pipe:0"]
    parts, out, master = _graph(L, shot.fps)
    argv += ["-filter_complex", ";".join(parts), "-map", f"[{out}]"]
    if not any(c.master and c.item.get("mute") for c in L.cells):
        argv += ["-map", f"{master}:a?"]
    argv += [*encoder(preset, kbps), "-r", str(shot.fps)]
    argv += ["-c:a", "copy"] if copy_audio else ["-c:a", "aac", "-b:a", f"{audio}k"]
    argv += ["-shortest"]
    if dur:
        argv += ["-t", f"{dur:.3f}"]
    return argv


async def start(shot: Shot) -> Started:
    L, p = shot.layout, shot.plan
    t0 = time.time()
    png = await asyncio.to_thread(card.render, L, bool(L.cells))
    log.info("card drawn %dx%d in %.1fs (%d video cells)", L.width, L.height, time.time() - t0, len(L.cells))
    if not L.cells:
        async def nothing() -> AsyncIterator[bytes]:
            return
            yield b""
        return Started(png, nothing(), 200, {"content-length": str(len(png))})

    argv = command(shot) + ["-f", "mp4", "-movflags", FRAG, "pipe:1"]
    proc = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=CHUNK * 4)
    err: list[bytes] = []

    async def feed():
        try:
            proc.stdin.write(png)
            await proc.stdin.drain()
            proc.stdin.close()
        except (BrokenPipeError, ConnectionResetError):
            pass

    async def drain():
        while True:
            line = await proc.stderr.readline()
            if not line:
                return
            if len(err) < 40:
                err.append(line)

    asyncio.create_task(feed())
    drainer = asyncio.create_task(drain())
    try:
        first = await asyncio.wait_for(proc.stdout.read(CHUNK), FIRST_BYTE_TIMEOUT)
    except asyncio.TimeoutError:
        first = b""
    if first:
        log.info("shot ffmpeg started in %.1fs: %s", time.time() - t0, p.label)
        return Started(first, _rest(proc, drainer, err, p))
    await _kill(proc)
    await drainer
    msg = b"".join(err).decode(errors="replace").strip()
    log.warning("shot ffmpeg produced nothing: %s | %s", msg.splitlines()[-1][:200] if msg else "no output", shell(argv))
    raise ResolveError("the video couldn't be composed: " + ((msg.splitlines()[-1][:160]) if msg else "unknown error"))
