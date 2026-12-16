"""Decide, for one media item and a set of preferences, whether to pass the
URL through unmodified or run ffmpeg, and with which arguments. The choices
here are the ones cobalt makes: copy streams, never re-encode video, mux while
downloading, transcode audio only when asked.
"""
from __future__ import annotations

import re
import secrets
import shlex
from dataclasses import dataclass, field
from typing import Any

from .resolve import Fmt, ResolveError, formats, is_gif

# --------------------------------------------------------------- options ---

MODES = ("auto", "audio", "mute", "gif", "shot")
QUALITIES = ("max", "2160", "1440", "1080", "720", "480", "360", "240", "144")
VCODECS = ("h264", "vp9", "av1")
CONTAINERS = ("auto", "mp4", "webm", "mkv")
AFORMATS = ("best", "mp3", "m4a", "opus", "ogg", "wav")
ABITRATES = ("320", "256", "192", "128", "96", "64")
NAMES = ("random", "custom", "pretty", "basic", "classic", "nerdy")

DEFAULTS = {
    "mode": "auto", "quality": "max", "vcodec": "h264", "container": "auto",
    "aformat": "best", "abitrate": "320", "name": "random", "custom_name": "", "random_name": "",
    "metadata": True, "cover": True, "direct": False,
    "start": None, "end": None, "gif_fps": 30, "gif_width": 800,
    "shot_depth": 1, "shot_stats": True,
}


def normalize(raw: dict | None) -> dict:
    """Whitelist every option; anything odd becomes the default."""
    raw = raw or {}
    o = dict(DEFAULTS)

    def choose(k, allowed):
        v = str(raw.get(k, o[k]))
        o[k] = v if v in allowed else DEFAULTS[k]

    choose("mode", MODES)
    choose("quality", QUALITIES)
    choose("vcodec", VCODECS)
    choose("container", CONTAINERS)
    choose("aformat", AFORMATS)
    choose("abitrate", ABITRATES)
    choose("name", NAMES)
    o["custom_name"] = str(raw.get("custom_name") or "")[:150]
    random_name = str(raw.get("random_name") or "")
    o["random_name"] = random_name if re.fullmatch(r"[a-f0-9]{24}", random_name) else secrets.token_hex(12)
    for k in ("metadata", "cover", "direct", "shot_stats"):
        o[k] = bool(raw.get(k, o[k]))
    try:
        o["shot_depth"] = min(3, max(0, int(raw.get("shot_depth", 1))))
    except (TypeError, ValueError):
        o["shot_depth"] = 1
    for k in ("start", "end"):
        v = raw.get(k)
        try:
            o[k] = None if v in (None, "", False) else max(0.0, float(v))
        except (TypeError, ValueError):
            o[k] = None
    if o["start"] is not None and o["end"] is not None and o["end"] <= o["start"]:
        o["end"] = None
    gf = raw.get("gif_fps", DEFAULTS["gif_fps"])
    if str(gf) == "native":
        o["gif_fps"] = "native"
    else:
        try:
            o["gif_fps"] = min(30, max(5, int(gf)))
        except (TypeError, ValueError):
            o["gif_fps"] = DEFAULTS["gif_fps"]
    gw = raw.get("gif_width", DEFAULTS["gif_width"])
    if str(gw) == "native":
        o["gif_width"] = "native"
    else:
        try:
            o["gif_width"] = min(960, max(160, int(gw)))
        except (TypeError, ValueError):
            o["gif_width"] = DEFAULTS["gif_width"]
    return o


# ------------------------------------------------------------------ plan ---

MIME = {
    "mp4": "video/mp4", "webm": "video/webm", "mkv": "video/x-matroska", "mov": "video/quicktime",
    "m4a": "audio/mp4", "mp3": "audio/mpeg", "opus": "audio/ogg", "ogg": "audio/ogg", "wav": "audio/wav",
    "flac": "audio/flac", "gif": "image/gif", "ts": "video/mp2t", "3gp": "video/3gpp", "png": "image/png",
}
MUXER = {"mp4": "mp4", "webm": "webm", "mkv": "matroska", "m4a": "ipod", "mp3": "mp3", "opus": "opus",
         "ogg": "ogg", "wav": "wav", "gif": "gif"}
FRAG = "frag_keyframe+empty_moov+default_base_moof"  # a streamable mp4: the header goes first, no seeking back


@dataclass
class Plan:
    method: str                       # proxy | ffmpeg | shot
    ext: str
    filename: str
    label: str                        # "1080p · h264 · merged", for the page
    size: int = 0                     # estimate, 0 when unknown
    src: Fmt | None = None            # proxy: the upstream file
    inputs: list[Fmt] = field(default_factory=list)
    args: list[str] = field(default_factory=list)   # ffmpeg: everything after the inputs
    cover: str | None = None          # a thumbnail to attach, audio only
    tags: dict = field(default_factory=dict)        # mp3: written by app.id3 ahead of the stream
    fallbacks: list = field(default_factory=list)   # plans to try if this one fails on start
    in_args: list[str] = field(default_factory=list)  # ffmpeg: before each input's -i, after its -ss

    @property
    def mime(self) -> str:
        return MIME.get(self.ext, "application/octet-stream")

    def describe(self) -> dict:
        return {"method": self.method, "ext": self.ext, "filename": self.filename, "label": self.label, "size": self.size}


def _ordered_codecs(pref: str) -> list[str]:
    rest = [c for c in ("h264", "vp9", "av1", "h265", "other") if c != pref]
    return [pref] + rest


def _best_video(fs: list[Fmt], o: dict) -> Fmt | None:
    """The preferred codec at the highest quality it has under the cap, as
    cobalt does: picking h264 means a file an iPhone plays, even where vp9 goes
    higher. Another codec only when the preferred one isn't there at all. The cap
    is on the short side (Fmt.p), so a vertical 1080x1920 video is 1080p."""
    cap = 10 ** 6 if o["quality"] == "max" else int(o["quality"])
    vids = [f for f in fs if f.kind != "audio"]
    if not vids:
        return None
    under = [f for f in vids if f.p <= cap] or [min(vids, key=lambda f: f.p)]
    for codec in _ordered_codecs(o["vcodec"]):
        at = [f for f in under if f.vcodec == codec]
        if at:
            # sdr over hdr, a plain file over a playlist, then the highest bitrate
            return max(at, key=lambda f: (f.p, not f.hdr, f.direct, f.kind == "video", f.tbr, f.fps))
    return max(under, key=lambda f: (f.p, not f.hdr, f.direct, f.tbr))


def _best_audio(fs: list[Fmt], want: str | None) -> Fmt | None:
    """Best audio-only stream; the original language is preferred over dubs, then
    the codec the container supports, then bitrate."""
    auds = [f for f in fs if f.kind == "audio"]
    if not auds:
        return None
    # a known codec first (an HLS variant that reports none is less likely to work), then
    # the original track (yt-dlp marks dubs with a lower preference), then the
    # codec the container supports, a plain file over a playlist, then bitrate
    return max(auds, key=lambda f: (f.acodec != "other", f.lang_pref > 0, f.acodec == want if want else 0,
                                    f.direct, f.abr or f.tbr, f.source_pref))


def _container(o: dict, v: Fmt, a: Fmt | None) -> str:
    if o["container"] != "auto":
        c = o["container"]
        if c == "webm" and v.vcodec in ("h264", "h265", "other"):
            return "mp4" if v.vcodec != "other" else "mkv"
        return c
    if v.vcodec in ("vp9", "av1") and (a is None or a.acodec in ("opus", "vorbis", None)) and v.ext == "webm":
        return "webm"
    if v.vcodec in ("h264", "av1", "h265") or v.ext in ("mp4", "m4v", "mov"):
        return "mp4"
    if v.vcodec == "vp9":
        return "webm" if (a is None or a.acodec == "opus") else "mp4"
    return "mkv"


# What ffmpeg may open for an input whose bytes come from outside. Whatever the
# extension says, ffmpeg probes the content, so any input can turn out to be an
# HLS playlist naming its own segment and key URLs: nothing local is on the list.
PROTOCOLS = ["-protocol_whitelist", "http,https,tcp,tls,crypto"]


def _in_args(f: Fmt, start: float | None, url: str, extra: list[str] = ()) -> list[str]:
    """One -i and what goes before it. `url` is what ffmpeg should open: the
    loopback tunnel for a plain file, the upstream URL itself for an HLS playlist."""
    args: list[str] = list(PROTOCOLS)
    if f.protocol != "m3u8":
        args += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
    if f.headers and url == f.url:
        ua = f.headers.get("User-Agent")
        if ua:
            args += ["-user_agent", ua]
        hdr = "".join(f"{k}: {v}\r\n" for k, v in f.headers.items() if k != "User-Agent")
        if hdr:
            args += ["-headers", hdr]
    if start:
        args += ["-ss", f"{start:.4f}"]
    args += [*extra, "-i", url]
    return args


def build_inputs(plan: Plan, start: float | None, urlfor=lambda f: f.url) -> list[str]:
    args: list[str] = []
    for f in plan.inputs:
        args += _in_args(f, start, urlfor(f), plan.in_args)
    if plan.cover and not plan.tags:  # an mp3 cover goes into the tag instead, see app.id3
        args += PROTOCOLS + ["-i", plan.cover]
    return args


def make(info: dict, o: dict) -> Plan:
    if info.get("is_live"):
        raise ResolveError("live streams can't be downloaded")
    fs = formats(info)
    if not fs:
        raise ResolveError("no downloadable streams at that link")
    plan = _make(info, fs, o)
    # YouTube can list direct files whose first read returns 403. Changing
    # containers retries the same URLs. Try independent HLS inputs first.
    hls = _youtube_hls(info, fs, plan)
    if hls:
        opts = dict(o, container=plan.ext, aformat=plan.ext)
        alt = _make(info, hls, opts)
        if alt.ext == plan.ext:
            plan.fallbacks[0:0] = [alt, *(p for p in alt.fallbacks if p.ext == plan.ext)]
    return plan


def _youtube_hls(info: dict, fs: list[Fmt], plan: Plan) -> list[Fmt]:
    if (info.get("extractor_key") or info.get("extractor") or "").lower() != "youtube":
        return []
    inputs = [plan.src] if plan.src else plan.inputs
    if not any(f.direct for f in inputs):
        return []
    hls = [f for f in fs if f.protocol == "m3u8"]
    # Never turn a video into audio only, or drop its soundtrack on retry.
    if any(f.kind != "audio" for f in inputs) and not any(f.kind != "audio" for f in hls):
        return []
    if any(f.kind != "video" for f in inputs) and not any(f.kind != "video" for f in hls):
        return []
    return hls


def _make(info: dict, fs: list[Fmt], o: dict) -> Plan:
    clip = o["start"] is not None or o["end"] is not None
    meta = _meta_args(info) if o["metadata"] else ["-map_metadata", "-1"]
    dur = ["-t", f"{o['end'] - (o['start'] or 0):.4f}"] if o["end"] is not None else []
    mode = o["mode"]
    if mode == "audio" or not any(f.kind != "audio" for f in fs):
        return _audio(info, fs, o, meta, dur, clip)
    if mode == "gif":
        return _gif(info, fs, o, dur)
    if mode == "auto" and is_gif(info, fs):
        return _gif(info, fs, o, dur, force_native=True)
    v = _best_video(fs, o)
    assert v is not None
    if mode == "mute":
        return _mute(info, fs, o, v, meta, dur, clip)
    return _video(info, fs, o, v, meta, dur, clip)


def _video(info, fs, o, v: Fmt, meta, dur, clip) -> Plan:
    a = None  # a progressive stream brings its own audio
    if v.kind == "video":
        want = "opus" if _container(o, v, None) == "webm" else "aac"
        a = _best_audio(fs, want)
        if a is None:
            # no separate audio anywhere: take it from a progressive stream
            prog = [f for f in fs if f.kind == "progressive"]
            if prog:
                a = max(prog, key=lambda f: (f.direct, f.abr or f.tbr))
    ext = _container(o, v, a)
    qual = f"{v.p}p" if v.p else "video"
    size = v.size + (a.size if a and a is not v else 0)

    # the pass-through case: one plain file that is already what was asked for
    if (v.kind == "progressive" or a is None) and v.direct and not clip and (o["container"] == "auto" or o["container"] == v.ext or (o["container"] == "mp4" and v.ext in ("mp4", "m4v"))):
        ext = v.ext if v.ext in MIME else "mp4"
        return Plan("proxy", ext, filename(info, o, ext, qual, v.vcodec), f"{qual} · {v.vcodec} · direct", size, src=v)

    inputs = [v] + ([a] if a is not None else [])
    maps = ["-map", "0:v:0", "-map", ("1:a:0" if a is not None else "0:a:0?")]
    acodec = ["-c:a", "copy"]
    # "other" is an HLS variant that reported no codec; copy it, and fall back to mkv if the muxer refuses
    if a is not None and ext == "mp4" and a.acodec not in ("aac", "mp3", "ac3", "eac3", "opus", "other"):
        acodec = ["-c:a", "aac", "-b:a", "192k"]
    if a is not None and ext == "webm" and a.acodec not in ("opus", "vorbis"):
        acodec = ["-c:a", "libopus", "-b:a", "160k"]
    if _cuts_in(o):
        vc, ac = _encoders(ext)
        plan = Plan("ffmpeg", ext, filename(info, o, ext, qual, _encoded(ext)), f"{qual} · {_encoded(ext)} · cut exactly", 0, inputs=inputs,
                    args=maps + vc + ac + dur + meta + _out(ext))
        if ext != "mkv":
            vc, ac = _encoders("mkv")
            plan.fallbacks.append(Plan("ffmpeg", "mkv", filename(info, o, "mkv", qual, "h264"), f"{qual} · h264 · cut exactly (mkv)", 0, inputs=inputs,
                                       args=maps + vc + ac + dur + meta + _out("mkv")))
        return plan
    args = maps + ["-c:v", "copy"] + acodec + dur + meta + _out(ext, a or v)
    plan = Plan("ffmpeg", ext, filename(info, o, ext, qual, v.vcodec), f"{qual} · {v.vcodec} · {'remuxed' if len(inputs) == 1 else 'merged'}", size, inputs=inputs, args=args)
    if ext != "mkv":
        # mkv takes any codec pair; the last resort when the chosen container refuses
        alt = Plan("ffmpeg", "mkv", filename(info, o, "mkv", qual, v.vcodec), f"{qual} · {v.vcodec} · merged (mkv)", size, inputs=inputs,
                   args=maps + ["-c:v", "copy", "-c:a", "copy"] + dur + meta + _out("mkv"))
        plan.fallbacks.append(alt)
    return plan


def _cuts_in(o: dict) -> bool:
    """Any part of a video is re-encoded, so it holds exactly the frames from
    the start up to, not including, the end. A copy can only start on a
    keyframe, and some sites put those 8s apart (TikTok): the file began
    seconds early. A copy's end ran over too, by the frames that depend on
    one past the cut (2 frames on a TikTok)."""
    return bool(o["start"]) or o["end"] is not None


def _encoded(ext: str) -> str:
    return "vp9" if ext == "webm" else "h264"


def _encoders(ext: str) -> tuple[list[str], list[str]]:
    """The video and audio encoders of a re-encoded cut, for that container."""
    if ext == "webm":
        return (["-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-row-mt", "1", "-crf", "32", "-b:v", "0"],
                ["-c:a", "libopus", "-b:a", "160k"])
    return (["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"],
            ["-c:a", "aac", "-b:a", "192k"])


def _mute(info, fs, o, v: Fmt, meta, dur, clip) -> Plan:
    qual = f"{v.p}p" if v.p else "video"
    ext = _container(o, v, None)
    if v.kind == "video" and v.direct and not clip and (o["container"] == "auto" or o["container"] == v.ext):
        ext = v.ext if v.ext in MIME else "mp4"
        return Plan("proxy", ext, filename(info, o, ext, qual, v.vcodec, "mute"), f"{qual} · {v.vcodec} · no audio · direct", v.size, src=v)
    if _cuts_in(o):
        vc, _ = _encoders(ext)
        plan = Plan("ffmpeg", ext, filename(info, o, ext, qual, _encoded(ext), "mute"), f"{qual} · {_encoded(ext)} · no audio · cut exactly", 0, inputs=[v],
                    args=["-map", "0:v:0", "-an", *vc] + dur + meta + _out(ext))
        if ext != "mkv":
            vc, _ = _encoders("mkv")
            plan.fallbacks.append(Plan("ffmpeg", "mkv", filename(info, o, "mkv", qual, "h264", "mute"), f"{qual} · h264 · no audio · cut exactly (mkv)", 0,
                                       inputs=[v], args=["-map", "0:v:0", "-an", *vc] + dur + meta + _out("mkv")))
        return plan
    args = ["-map", "0:v:0", "-an", "-c:v", "copy"] + dur + meta + _out(ext)
    plan = Plan("ffmpeg", ext, filename(info, o, ext, qual, v.vcodec, "mute"), f"{qual} · {v.vcodec} · no audio", v.size, inputs=[v], args=args)
    if ext != "mkv":
        plan.fallbacks.append(Plan("ffmpeg", "mkv", filename(info, o, "mkv", qual, v.vcodec, "mute"), f"{qual} · {v.vcodec} · no audio (mkv)", v.size, inputs=[v],
                                   args=["-map", "0:v:0", "-an", "-c:v", "copy"] + dur + meta + _out("mkv")))
    return plan


def _audio(info, fs, o, meta, dur, clip) -> Plan:
    a = _best_audio(fs, {"m4a": "aac", "opus": "opus", "mp3": "mp3", "ogg": "vorbis"}.get(o["aformat"]))
    src_is_audio = a is not None
    if a is None:
        prog = [f for f in fs if f.kind == "progressive"]
        if not prog:
            raise ResolveError("there's no audio at that link")
        a = max(prog, key=lambda f: (f.direct, f.abr or f.tbr))
    fmt = o["aformat"]
    codec = a.acodec
    if fmt == "best":
        fmt = {"aac": "m4a", "opus": "opus", "mp3": "mp3", "vorbis": "ogg", "flac": "flac"}.get(codec or "", "m4a")
    unknown = codec == "other" and fmt == "m4a"  # an HLS track that didn't say; almost always aac
    copy = unknown or (fmt == "m4a" and codec == "aac") or (fmt == "opus" and codec == "opus") or (fmt == "mp3" and codec == "mp3") or (fmt == "ogg" and codec in ("vorbis", "opus")) or (fmt == "flac" and codec == "flac")
    if copy and (not src_is_audio or not a.direct) and _cuts_in(o):
        # sound copied out of a video starts at the video's keyframe before the
        # cut. HLS also seeks by segment. A plain audio file seeks by packet.
        copy = unknown = False
    br = o["abitrate"] + "k"
    label = f"{fmt} · {'copied' if copy else 'converted'}"

    # the pass-through case: an audio file already in the asked-for container, when no
    # tags are wanted (tags mean ffmpeg has to rewrite it)
    if copy and src_is_audio and a.direct and not clip and not o["metadata"] and a.ext == fmt:
        return Plan("proxy", fmt, filename(info, o, fmt, None, None, "audio"), label + " · direct", a.size, src=a)

    if copy:
        codec_args = ["-c:a", "copy"]
    else:
        codec_args = {"mp3": ["-c:a", "libmp3lame", "-b:a", br], "m4a": ["-c:a", "aac", "-b:a", br], "opus": ["-c:a", "libopus", "-b:a", br],
                      "ogg": ["-c:a", "libvorbis", "-b:a", br], "wav": ["-c:a", "pcm_s16le"], "flac": ["-c:a", "flac"]}[fmt]
    ext = fmt
    out = _out(ext, a if copy else None)
    args = ["-map", "0:a:0", "-vn"] + codec_args + dur + meta
    cover = None
    thumb = info.get("thumbnail")
    plan = Plan("ffmpeg", ext, filename(info, o, ext, None, None, "audio"), label, a.size if copy else 0, inputs=[a], args=args)
    if fmt == "mp3" and o["metadata"]:
        # ffmpeg can't tag an mp3 it can't seek in (a pipe), so this code builds the tag:
        # it is built in the stream layer and sent ahead of untagged audio
        plan.tags = _meta_dict(info)
        plan.cover = thumb if o["cover"] else None
        plan.args = ["-map", "0:a:0", "-vn"] + codec_args + dur + ["-map_metadata", "-1", "-id3v2_version", "0"] + _out(ext)
    elif fmt == "m4a" and o["cover"] and o["metadata"] and thumb:
        cover = thumb
        plan.cover = cover
        plan.args = ["-map", "0:a:0", "-map", "1:v:0", "-c:v", "mjpeg", "-vf", "scale='min(600,iw)':-2", "-disposition:v:0", "attached_pic"] + codec_args + dur + meta + out
        # the thumbnail may fail to fetch or decode; the audio is then sent without it
        plan.fallbacks.append(Plan("ffmpeg", ext, plan.filename, label, plan.size, inputs=[a],
                                   args=["-map", "0:a:0", "-vn"] + codec_args + dur + meta + out))
    else:
        plan.args = args + out
    if unknown:
        # if it wasn't aac after all, the muxer refuses; convert instead
        plan.fallbacks.append(Plan("ffmpeg", ext, plan.filename, f"{fmt} · converted", 0, inputs=[a],
                                   args=["-map", "0:a:0", "-vn", "-c:a", "aac", "-b:a", br] + dur + meta + _out(ext)))
    return plan


def _gif(info, fs, o, dur, *, force_native: bool = False) -> Plan:
    w = "native" if force_native else o["gif_width"]
    fps = "native" if force_native else o["gif_fps"]
    if w == "native":
        v = _best_video(fs, dict(o, quality="max"))
    else:
        cap = "480" if w <= 480 else ("720" if w <= 720 else "1080")
        q = o["quality"]
        target_q = cap if q == "max" or int(q) > int(cap) else q
        v = _best_video(fs, dict(o, quality=target_q))
    assert v is not None
    clip = o["start"] is not None or o["end"] is not None
    if v.ext == "gif" and v.direct and w == "native" and fps == "native" and not clip:
        return Plan("proxy", "gif", filename(info, o, "gif", "native", None, "gif"), "gif · native · direct", v.size, src=v)
    if not dur and (info.get("duration") or 0) > 60:
        dur = ["-t", "30"]  # a gif of a whole video is nobody's wish; take the first half minute
    filters: list[str] = []
    if fps != "native":
        filters.append(f"fps={fps}")
    if w != "native":
        filters.append(f"scale='min({w},iw)':-2:flags=lanczos")
    chain = ",".join(filters) or "null"
    # The palette comes from a first read of the video and the frames from a
    # second. palettegen gives its palette only at the end, so split from one
    # read held every frame until then: 1.5 GB for a 20s 576x1024 TikTok at
    # 30fps, past the pod's limit. Two reads peak near 160 MB, in the same time.
    # The duration goes on both inputs so the palette read stops there too.
    fc = (f"[0:v:0]{chain},palettegen=stats_mode=diff[p];[1:v:0]{chain}[b];"
          "[b][p]paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle[g]")
    args = ["-filter_complex", fc, "-map", "[g]", "-an", "-loop", "0", "-f", "gif", "pipe:1"]
    w_tag = "native" if w == "native" else f"{w}w"
    w_lbl = "native" if w == "native" else f"{w}px"
    fps_lbl = "native fps" if fps == "native" else f"{fps}fps"
    label = "gif · native" if (w == "native" and fps == "native") else f"gif · {w_lbl} · {fps_lbl}"
    return Plan("ffmpeg", "gif", filename(info, o, "gif", w_tag, None, "gif"), label, 0, inputs=[v, v], args=args, in_args=dur)


PREVIEW_P = 480  # the trimmer's player is about 300px tall; 480p stays sharp on a 2x screen


def preview(info: dict) -> Plan:
    """A copy of the video small enough to scrub in the page's trimmer: a
    plain h264 (or vp9, av1) file the browser plays itself, passed through
    so the player's seeks become ranged reads. With none, the smallest h264
    stream copied into an mp4, which the page reads whole before trimming."""
    every = formats(info)
    fs = [f for f in every if f.kind != "audio" and f.vcodec in ("h264", "vp9", "av1")]
    # x.com lists its plain mp4s without a codec; a plain mp4 is almost always h264
    fs += [f for f in every if f.kind != "audio" and f.vcodec == "other" and f.direct and f.ext in ("mp4", "m4v")]
    if not fs:
        raise ResolveError("this one can't be previewed; type the times instead")

    top = max(f.fps for f in fs)

    def fit(f: Fmt):
        # h264 plays everywhere; the download's frame rate, so the frame shown
        # at a handle is a frame of the file (YouTube's small copies of a 60fps
        # video are 30fps); sound helps find the part; then the nearest to
        # PREVIEW_P, a bigger one over a smaller one when equally near
        return (f.vcodec == "h264", not f.fps or f.fps >= top - 1, f.kind == "progressive", -abs(f.p - PREVIEW_P), f.p)

    plain = [f for f in fs if f.direct and f.ext in ("mp4", "m4v", "webm") and not f.hdr]
    if plain:
        f = max(plain, key=fit)
        plan = Plan("proxy", f.ext if f.ext != "m4v" else "mp4", "preview." + f.ext, f"preview · {f.p}p · {f.vcodec}", f.size, src=f, inputs=[f])
        hls = _youtube_hls(info, every, plan)
        if plan.ext == "mp4" and any(v.vcodec == "h264" for v in hls):
            plan.fallbacks.append(_preview_hls(hls, fit))
        return plan
    return _preview_hls(every, fit)


def _preview_hls(fs, fit) -> Plan:
    h264 = [f for f in fs if f.vcodec == "h264"]
    if not h264:
        raise ResolveError("this one can't be previewed; type the times instead")
    f = max(h264, key=fit)
    a = _best_audio(fs, "aac") if f.kind == "video" else None
    maps = ["-map", "0:v:0", "-map", "1:a:0" if a else "0:a:0?"]
    return Plan("ffmpeg", "mp4", "preview.mp4", f"preview · {f.p}p · copied", 0, inputs=[f, a] if a else [f],
                args=maps + ["-c", "copy"] + _out("mp4", a or f))


def _out(ext: str, copied_audio: Fmt | None = None) -> list[str]:
    args = []
    flags = FRAG
    # ADTS supplies the AAC configuration in the first packet. Let FFmpeg
    # read it before writing the MP4 header, and bound audio-only fragments
    # too (there are no video keyframes to flush them).
    if ext in ("mp4", "m4a") and copied_audio and copied_audio.protocol == "m3u8" and copied_audio.acodec == "aac":
        args += ["-bsf:a", "aac_adtstoasc"]
        flags = "frag_keyframe+delay_moov+default_base_moof"
        if ext == "m4a":
            args += ["-frag_duration", "1000000"]
    args += ["-f", MUXER.get(ext, ext)]
    if ext in ("mp4", "m4a", "mov"):
        args += ["-movflags", flags]
    if ext == "mp4":
        args += ["-strict", "-2"]  # opus in mp4 is fine but ffmpeg wants to be asked
    return args + ["pipe:1"]


def _meta_dict(info: dict) -> dict:
    m = {"title": info.get("title"), "artist": info.get("uploader") or info.get("channel"),
         "comment": info.get("webpage_url"), "album": info.get("album") or info.get("playlist_title")}
    date = info.get("upload_date")
    if date and len(date) == 8:
        m["date"] = f"{date[:4]}-{date[4:6]}-{date[6:]}"
    return {k: v for k, v in m.items() if v}


def _meta_args(info: dict) -> list[str]:
    args: list[str] = []
    for k, v in _meta_dict(info).items():
        if v:
            args += ["-metadata", f"{k}={str(v)[:500]}"]
    return args


# -------------------------------------------------------------- filename ---

_BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def clean(s: str, n: int = 110) -> str:
    s = _BAD.sub("", s).strip(" ._")
    s = re.sub(r"\s+", " ", s)
    return (s[:n].rstrip() or "file")


def filename(info: dict, o: dict, ext: str, qual: str | None, codec: str | None, tag: str | None = None) -> str:
    style = o["name"]
    title = clean(info.get("title") or info.get("id") or "video")
    site = clean((info.get("extractor_key") or info.get("extractor") or "site").lower(), 30)
    vid = clean(str(info.get("id") or ""), 40)
    bits = [b for b in (qual, codec, tag) if b]
    if style == "random" or (style == "custom" and not o.get("custom_name", "").strip()):
        name = o.get("random_name") or secrets.token_hex(12)
    elif style == "custom":
        name = clean(o["custom_name"], 150)
        if name.lower().endswith("." + ext.lower()):
            name = name[:-(len(ext) + 1)]
    elif style == "classic":
        name = "_".join(x for x in (site, vid or None, *bits) if x)
    elif style == "basic":
        name = title
    elif style == "nerdy":
        name = f"{title} ({', '.join([*bits, site, vid])})" if (bits or vid) else title
    else:
        name = f"{title} ({', '.join(bits)})" if bits else title
    return f"{clean(name, 150)}.{ext}"


def shell(argv: list[str]) -> str:
    """For the log: the ffmpeg command with the urls trimmed."""
    return " ".join(shlex.quote(a[:60] + "…" if a.startswith("http") else a) for a in argv)
