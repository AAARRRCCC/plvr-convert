"""The photos of an Instagram post.

yt-dlp reads only a post's videos: a post of one photo stops it with "There is
no video in this post", and a carousel's photos stop it at the first photo,
taking the carousel's videos down too. So an Instagram link is read with
yt-dlp's own extractor told to let a photo through without formats, and the
post it read on the way is kept, which lists every photo at its original size.
One read answers both: the videos for yt-dlp, the photos for the photos page.
"""
from __future__ import annotations

import re
import time
from urllib.parse import urlparse

from yt_dlp.extractor.instagram import InstagramIE as _InstagramIE

_POST = re.compile(r"^https?://(?:www\.)?instagram\.com/(?:[A-Za-z0-9_.]+/)?(?:p|reels?|tv)/([A-Za-z0-9_-]+)", re.I)
_SIDE = re.compile(r"_[sp](\d+)x(\d+)")
THUMB = 320   # the smallest size the page draws a tile at


def is_post(url: str) -> bool:
    return bool(_POST.match(url.strip()))


class InstagramIE(_InstagramIE):
    """yt-dlp's Instagram extractor, keeping the post it read. The name files
    it under yt-dlp's "Instagram" key, in place of the stock one."""

    product: dict | None = None

    def _extract_product(self, product_info, *args, **kwargs):
        self.product = product_info[0] if isinstance(product_info, list) else product_info
        return super()._extract_product(product_info, *args, **kwargs)


def attach(ydl) -> InstagramIE:
    """Read Instagram links through a keeping extractor, a photo passing as an
    item without formats instead of failing the read."""
    ie = InstagramIE()
    ydl.add_info_extractor(ie)
    ydl.params["ignore_no_formats_error"] = True
    return ie


def _size(c: dict) -> int:
    """A candidate's long side: from its width and height, else from the
    s1080x1080 in its url, else the original (no size asked for) as the largest."""
    if c.get("width") and c.get("height"):
        return max(int(c["width"]), int(c["height"]))
    m = _SIDE.search(urlparse(c["url"]).query)
    return max(int(m.group(1)), int(m.group(2))) if m else 1 << 30


def _is_video(m: dict) -> bool:
    return bool(m.get("video_versions") or m.get("video_dash_manifest")) or m.get("media_type") == 2


def post(product: dict) -> dict:
    """The post in the shape photos.py serves: every photo at its original
    size, a small copy for the tile, and how many videos it has."""
    items = [m for m in product.get("carousel_media") or [product] if isinstance(m, dict)]
    photos = []
    for m in items:
        if _is_video(m):
            continue
        cs = sorted((c for c in ((m.get("image_versions2") or {}).get("candidates") or [])
                     if isinstance(c, dict) and urlparse(str(c.get("url") or "")).scheme == "https"), key=_size)
        if not cs:
            continue
        small = next((c for c in cs if _size(c) >= THUMB), cs[-1])
        photos.append({"url": cs[-1]["url"], "thumb": small["url"], "large": cs[-1]["url"],
                       "w": int(m.get("original_width") or cs[-1].get("width") or 0),
                       "h": int(m.get("original_height") or cs[-1].get("height") or 0)})
    user = product.get("user") or {}
    handle = str(user.get("username") or "")
    code = str(product.get("code") or "")
    text = str((product.get("caption") or {}).get("text") or "").strip()
    return {
        "site": "instagram",
        "id": code,
        "handle": handle,
        "name": str(user.get("full_name") or handle),
        "title": text or f"a post by @{handle or '?'}",
        "created": float(product.get("taken_at") or time.time()),
        "url": f"https://www.instagram.com/p/{code}/",
        "photos": photos,
        "videos": sum(1 for m in items if _is_video(m)),
    }
