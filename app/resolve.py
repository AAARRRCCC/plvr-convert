"""Run yt-dlp on a link and return a plain description of the media.

Everything the site knows about a link comes from one extract_info call; the
result is cached briefly so the download step does not need a second one.
"""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
import os
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import httpcore
import httpx
import yt_dlp
from yt_dlp.cookies import LenientSimpleCookie

log = logging.getLogger("convert.resolve")

MAX_PICKER = 24
CACHE_TTL = 15 * 60
CACHE_MAX = 200
EXTRACT_TIMEOUT = 90

AUDIO_EXTS = {"m4a", "mp3", "opus", "ogg", "oga", "wav", "aac", "flac", "weba"}


class ResolveError(Exception):
    """A message that is safe and useful to show the person who pasted the link."""


class _Logger:
    def debug(self, msg):  # yt-dlp routes info through debug too
        pass

    def warning(self, msg):
        log.debug("yt-dlp: %s", msg)

    def error(self, msg):
        log.debug("yt-dlp: %s", msg)


MAX_REDIRECTS = 5


def assert_public(url: str) -> None:
    """Refuse anything that points inside the network. yt-dlp's generic extractor
    will fetch whatever it is given, so this is the SSRF check at the app layer;
    the cluster NetworkPolicy is the enforced boundary."""
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ResolveError("that doesn't look like a link")
    public_addresses(p.hostname)


# One answer for a name that doesn't exist and a name that points inside the
# network. Two answers told anyone which names the home network has (cluster DNS
# forwards to the router), one link at a time.
UNREACHABLE = "that address isn't reachable from here"


def public_addresses(host: str) -> list[str]:
    """What `host` resolves to, refused unless every address is public."""
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise ResolveError(UNREACHABLE) from None
    out: list[str] = []
    for _fam, _t, _p, _c, sa in infos:
        if not _is_public(sa[0]):
            raise ResolveError(UNREACHABLE)
        if sa[0] not in out:
            out.append(sa[0])
    return out


def _is_public(addr: str) -> bool:
    try:
        return ipaddress.ip_address(addr).is_global
    except ValueError:
        return False


# yt-dlp opens its own connections and follows redirects itself, so
# assert_public on the pasted link says nothing about the next hop (2026-12-16
# pentest: a public redirector 302'd /api/resolve to 127.0.0.1:8080). Each of
# its handlers (urllib, requests, websockets) looks the host up with
# socket.getaddrinfo on the thread that runs extract_info, so on that thread
# the lookup only ever answers with public addresses. A hop anywhere else fails
# before a socket opens, and the socket can only go to an address that passed,
# so a name that answers differently the second time gains nothing. Off every
# other thread the lookup is untouched. YTDLP_PROXY would move the lookups to
# the proxy and around this; the cluster NetworkPolicy still holds there.
_getaddrinfo = socket.getaddrinfo
_guarded = threading.local()


def _public_getaddrinfo(host, *args, **kwargs):
    if not getattr(_guarded, "on", False):
        return _getaddrinfo(host, *args, **kwargs)
    # A name that doesn't exist fails the same way as one that points inside,
    # or a redirect hop would still tell the two apart.
    try:
        infos = _getaddrinfo(host, *args, **kwargs)
    except socket.gaierror:
        infos = []
    if not infos or not all(_is_public(sa[0]) for *_, sa in infos):
        raise socket.gaierror(socket.EAI_NONAME, "not a public address")
    return infos


socket.getaddrinfo = _public_getaddrinfo


# assert_public checks the link someone pasted; these check every connection
# httpx opens, so a redirect hop is checked too, and the socket goes to the
# address that was checked, not to a second lookup that could answer differently.

class _Public(httpcore.AsyncNetworkBackend):
    def __init__(self, inner: httpcore.AsyncNetworkBackend):
        self.inner = inner

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        err: Exception | None = None
        for ip in await asyncio.to_thread(public_addresses, host):
            try:
                return await self.inner.connect_tcp(ip, port, timeout=timeout, local_address=local_address, socket_options=socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                err = e
        raise err or ResolveError(UNREACHABLE)

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise ResolveError(UNREACHABLE)

    async def sleep(self, seconds: float) -> None:
        await self.inner.sleep(seconds)


class _PublicSync(httpcore.NetworkBackend):
    def __init__(self, inner: httpcore.NetworkBackend):
        self.inner = inner

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        err: Exception | None = None
        for ip in public_addresses(host):
            try:
                return self.inner.connect_tcp(ip, port, timeout=timeout, local_address=local_address, socket_options=socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                err = e
        raise err or ResolveError(UNREACHABLE)

    def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise ResolveError(UNREACHABLE)

    def sleep(self, seconds: float) -> None:
        self.inner.sleep(seconds)


def public_transport(**kw) -> httpx.AsyncHTTPTransport:
    """An httpx transport that only connects to public addresses."""
    t = httpx.AsyncHTTPTransport(**kw)
    t._pool._network_backend = _Public(t._pool._network_backend)
    return t


def public_transport_sync(**kw) -> httpx.HTTPTransport:
    t = httpx.HTTPTransport(**kw)
    t._pool._network_backend = _PublicSync(t._pool._network_backend)
    return t


def ydl_opts() -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "skip_download": True,
        "noplaylist": True,
        "playlist_items": f"1:{MAX_PICKER}",
        "socket_timeout": 15,
        "retries": 2,
        "extractor_retries": 1,
        "geo_bypass": True,
        "logger": _Logger(),
        "cachedir": os.environ.get("YTDLP_CACHE", "/tmp/yt-dlp-cache"),
        # The extra formats are useless for streaming and slow the listing down.
        "extractor_args": {"youtube": {"skip": ["translated_subs"]}},
    }
    if os.environ.get("YTDLP_REMOTE_EJS", "1") == "1":
        # Let yt-dlp fetch its newest YouTube challenge-solver scripts (checksum
        # verified) so a stale image keeps working between rebuilds.
        opts["remote_components"] = ["ejs:github"]
    cookies = os.environ.get("COOKIES_FILE")
    if cookies and os.path.exists(cookies):
        opts["cookiefile"] = cookies
    proxy = os.environ.get("YTDLP_PROXY")
    if proxy:
        opts["proxy"] = proxy
    return opts


# ---------------------------------------------------------------- formats ---

VIDEO_FAMILY = (("avc", "h264"), ("h264", "h264"), ("vp9", "vp9"), ("vp09", "vp9"),
                ("av01", "av1"), ("av1", "av1"), ("hev", "h265"), ("hvc", "h265"), ("h265", "h265"))
AUDIO_FAMILY = (("mp4a", "aac"), ("aac", "aac"), ("opus", "opus"), ("mp3", "mp3"),
                ("vorbis", "vorbis"), ("flac", "flac"), ("ec-3", "eac3"), ("ac-3", "ac3"))


def _family(codec: str | None, table) -> str | None:
    if not codec or codec == "none":
        return None
    c = codec.lower()
    for prefix, fam in table:
        if c.startswith(prefix):
            return fam
    return "other"


@dataclass
class Fmt:
    id: str
    url: str
    ext: str
    protocol: str
    kind: str  # video | audio | progressive
    vcodec: str | None
    acodec: str | None
    height: int
    width: int
    fps: float
    tbr: float
    abr: float
    size: int
    hdr: bool
    lang_pref: int
    lang: str | None
    headers: dict[str, str] = field(default_factory=dict)
    chunk: int = 0  # read in ranged pieces this big; the site throttles a plain GET
    source_pref: int = 0

    @property
    def direct(self) -> bool:
        """A plain file over HTTP, which can be passed through unmodified."""
        return self.protocol in ("http", "https")

    @property
    def p(self) -> int:
        """The "1080" of 1080p: the short side, so a vertical 1080x1920 reel is
        1080p, as YouTube and cobalt count it. The height when the width is unknown."""
        return min(self.width, self.height) if self.width and self.height else self.height


def _is_gif_url(url: str) -> bool:
    u = urlparse(url)
    host = (u.hostname or "").lower()
    path = u.path.lower()
    if host.endswith("twimg.com") and "/tweet_video/" in path:
        return True
    if host.endswith(("tenor.com", "giphy.com")):
        return True
    return path.endswith((".gif", ".gifv"))


def is_gif(info: dict, fs: list[Fmt] | None = None) -> bool:
    """Whether this media item is an animated GIF (a .gif file, or a silent
    loop served as video like x.com's tweet_video or Tenor/Giphy)."""
    ext_key = (info.get("extractor_key") or info.get("extractor") or "").lower()
    if ext_key in ("giphy", "tenor"):
        return True
    if (info.get("ext") or "").lower() == "gif":
        return True
    page = info.get("webpage_url") or info.get("original_url") or ""
    if page and urlparse(page).path.lower().endswith((".gif", ".gifv")):
        return True
    fs = formats(info) if fs is None else fs
    return any(f.ext == "gif" or _is_gif_url(f.url) for f in fs)


def _cookie_header(cookies: str | None) -> str:
    """yt-dlp keeps the cookies a format needs out of http_headers, as a
    Set-Cookie style string ("a=1; Domain=..; Path=/; b=2; ..."). TikTok's CDN
    answers 403 without the ones its page set (tt_chain_token)."""
    if not cookies:
        return ""
    jar = LenientSimpleCookie()
    jar.load(cookies)
    return "; ".join(f"{k}={m.value}" for k, m in jar.items())


def formats(info: dict) -> list[Fmt]:
    out: list[Fmt] = []
    extractor = (info.get("extractor_key") or info.get("extractor") or "").lower()
    for f in info.get("formats") or [info]:
        url = f.get("url")
        if not url:
            continue
        proto = (f.get("protocol") or urlparse(url).scheme or "").lower()
        ext = (f.get("ext") or "").lower()
        note = (f.get("format_note") or "").lower()
        if proto.startswith("http_dash") or proto == "mhtml" or ext in ("mhtml", "json", "sb") or "storyboard" in note:
            continue
        if proto.startswith("m3u8"):
            proto = "m3u8"
        elif proto not in ("http", "https"):
            continue  # rtmp, mms, f4m, dash manifests: ffmpeg could try, yt-dlp knows better; skip
        vc, ac = f.get("vcodec"), f.get("acodec")
        vfam, afam = _family(vc, VIDEO_FAMILY), _family(ac, AUDIO_FAMILY)
        # yt-dlp says "none" when it knows a stream is absent and None when it
        # doesn't know; for the unknowns, guess from the extension (and treat
        # silent GIF loops like Twitter tweet_video / Tenor / .gif as audio-less).
        has_v = vc != "none" if vc is not None else ext not in AUDIO_EXTS
        has_a = (ac != "none") if ac is not None else (ext != "gif" and not _is_gif_url(url))
        if not has_v and not has_a:
            continue
        kind = "progressive" if has_v and has_a else ("video" if has_v else "audio")
        if extractor == "instagram" and kind == "progressive" and vc is None and ext == "mp4":
            # Instagram's plain mp4s (its video_versions, which yt-dlp lists with no
            # codec or size) are always h264; its labelled dash streams are vp9.
            vfam = "h264"
        # YouTube's low/high HLS audio renditions omit CODECS and bitrate.
        # Both carry ADTS AAC. yt-dlp ranks the high one by source_preference.
        if extractor == "youtube" and proto == "m3u8" and kind == "audio" and not afam:
            if str(f.get("format_id")).split("-")[0] in ("233", "234"):
                afam = "aac"
        if has_v and vfam is None:
            vfam = "other"
        if has_a and afam is None:
            afam = "other"
        headers = {k: v for k, v in (f.get("http_headers") or {}).items()
                   if k.lower() not in ("accept-encoding", "host", "content-length")}
        jar = _cookie_header(f.get("cookies"))
        if jar:
            headers["Cookie"] = jar
        out.append(Fmt(
            id=str(f.get("format_id") or ""), url=url, ext=ext or ("m4a" if kind == "audio" else "mp4"),
            protocol=proto, kind=kind, vcodec=vfam if has_v else None, acodec=afam if has_a else None,
            height=int(f.get("height") or 0), width=int(f.get("width") or 0), fps=float(f.get("fps") or 0),
            tbr=float(f.get("tbr") or f.get("vbr") or 0), abr=float(f.get("abr") or (f.get("tbr") if kind == "audio" else 0) or 0),
            size=int(f.get("filesize") or f.get("filesize_approx") or 0),
            hdr=(f.get("dynamic_range") or "SDR").upper() != "SDR",
            lang_pref=int(f.get("language_preference") if f.get("language_preference") is not None else 0),
            lang=f.get("language"), headers=headers,
            chunk=int((f.get("downloader_options") or {}).get("http_chunk_size") or 0),
            source_pref=int(f.get("source_preference") or 0),
        ))
    return out


# ------------------------------------------------------------------ media ---

def describe(info: dict) -> dict:
    """What the page shows for one piece of media."""
    fs = formats(info)
    gif = is_gif(info, fs)
    vid_fs = [f for f in fs if f.kind != "audio"]
    heights = sorted({f.p for f in vid_fs if f.p}, reverse=True)
    vcodecs = sorted({f.vcodec for f in fs if f.vcodec and f.vcodec != "other"})
    max_w = max((f.width for f in vid_fs if f.width), default=None)
    max_h = max((f.height for f in vid_fs if f.height), default=None)
    max_fps = max((f.fps for f in vid_fs if f.fps), default=None)
    thumb = info.get("thumbnail")
    if not thumb and info.get("thumbnails"):
        thumb = info["thumbnails"][-1].get("url")
    return {
        "id": info.get("id"),
        "title": info.get("title") or info.get("id") or "untitled",
        "uploader": info.get("uploader") or info.get("channel") or info.get("creator"),
        "duration": info.get("duration"),
        "thumbnail": thumb,
        "extractor": (info.get("extractor_key") or info.get("extractor") or "").lower(),
        "url": info.get("webpage_url") or info.get("original_url"),
        "heights": heights,
        "codecs": vcodecs,
        "has_video": bool(vid_fs),
        "has_audio": any(f.kind != "video" for f in fs),
        "is_gif": gif,
        "width": max_w,
        "height": max_h,
        "fps": round(max_fps) if max_fps else None,
        "live": bool(info.get("is_live")),
    }


# ------------------------------------------------------------------ cache ---

_cache: dict[str, tuple[float, dict]] = {}
_lock = threading.Lock()


def cache_key(url: str) -> str:
    return hashlib.sha1(url.encode()).hexdigest()[:20]


def _put(key: str, info: dict) -> None:
    with _lock:
        now = time.time()
        for k in [k for k, (t, _) in _cache.items() if now - t > CACHE_TTL]:
            del _cache[k]
        while len(_cache) >= CACHE_MAX:
            del _cache[next(iter(_cache))]
        _cache[key] = (now, info)


def cached(key: str) -> dict | None:
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] <= CACHE_TTL:
            return hit[1]
    return None


def _extract(url: str) -> dict:
    _guarded.on = True
    try:
        return _ydl_extract(url)
    finally:
        _guarded.on = False


def _ydl_extract(url: str) -> dict:
    from . import insta
    with yt_dlp.YoutubeDL(ydl_opts()) as ydl:
        ig = insta.attach(ydl) if insta.is_post(url) else None
        for attempt in range(2):
            try:
                info = ydl.extract_info(url, download=False)
                break
            except yt_dlp.utils.DownloadError as e:
                msg = str(e).lower()
                # YouTube sometimes asks for verification on a public video
                # and serves it on the next request. Don't retry private videos.
                if "[youtube]" not in msg or "not a bot" not in msg:
                    raise ResolveError(_friendly(str(e))) from None
                if attempt:
                    raise ResolveError("YouTube is asking for verification, try again later") from None
                log.info("YouTube requested verification, retrying once")
                time.sleep(1)
    if not info:
        raise ResolveError("nothing found at that link")
    info = ydl.sanitize_info(info)
    if ig and ig.product:
        info["photo_post"] = insta.post(ig.product)
    return info


def _friendly(msg: str) -> str:
    m = msg.lower()
    if "not a public address" in m:
        return UNREACHABLE
    if "unsupported url" in m:
        return "that site isn't supported, or the link isn't a video page"
    if "private video" in m or "login required" in m or "sign in" in m:
        return "that video needs a login to see"
    if "not available" in m or "unavailable" in m or "removed" in m or "404" in m:
        return "that video isn't available"
    if "age" in m and "restrict" in m:
        return "that video is age restricted"
    if "live" in m:
        return "live streams can't be downloaded"
    if "geo" in m or "not available in your country" in m:
        return "that video is blocked in the cluster's country"
    if "rate" in m and "limit" in m or "429" in m:
        return "the site is rate limiting the cluster right now, try again in a minute"
    if "timed out" in m or "timeout" in m:
        return "the site took too long to answer"
    # Anything else stays in the log. yt-dlp's own text named the host, port
    # and errno of each connection it tried, which made this a port scanner
    # for whatever the server could reach.
    log.info("unrecognised yt-dlp error: %s", msg.strip().split("\n")[0][:300])
    return "couldn't read that link"


async def resolve(url: str) -> tuple[str, dict]:
    """Return (cache key, info) for a link, extracting if needed."""
    assert_public(url)
    key = cache_key(url)
    info = cached(key)
    if info is None:
        t0 = time.time()
        try:
            info = await asyncio.wait_for(asyncio.to_thread(_extract, url), EXTRACT_TIMEOUT)
        except asyncio.TimeoutError:
            raise ResolveError("the site took too long to answer") from None
        log.info("resolve %s %.1fs %s", (info.get("extractor_key") or "?").lower(), time.time() - t0, info.get("_type", "video"))
        _put(key, info)
    return key, info


def entries(info: dict) -> list[dict]:
    """The single item, or the items of a small collection (a carousel, a thread)."""
    if info.get("_type") == "playlist":
        return [e for e in (info.get("entries") or []) if e and (e.get("formats") or e.get("url"))][:MAX_PICKER]
    return [info] if info.get("formats") or info.get("url") else []   # an Instagram photo reads as an item without either


def pick(info: dict, item: int | None) -> dict:
    es = entries(info)
    if not es:
        raise ResolveError("nothing downloadable at that link")
    if len(es) == 1 and item in (None, 0):
        return es[0]
    if item is None or not 0 <= item < len(es):
        raise ResolveError("pick which one you want")
    return es[item]


def extractor_names() -> list[str]:
    names = set()
    for ie in yt_dlp.list_extractors():
        if not ie.working() or ie.IE_NAME == "generic":
            continue
        names.add(ie.IE_NAME.split(":")[0])
    return sorted(names, key=str.lower)
