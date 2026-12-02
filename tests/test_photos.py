"""A post's photos: the zip they are streamed as opens in any unzipper, in
the post's order, byte for byte; a zip that can't finish never looks whole;
photos come only from x.com's image host. Nothing here reaches the network.

Run: PYTHONPATH=. .venv/Scripts/python.exe -m pytest tests
"""
from __future__ import annotations

import asyncio
import io
import os
import zipfile

import pytest

from app import insta, photos
from app import plan as planning
from app import resolve as rs

POST = {"id": "2124576956968808953", "handle": "someone", "name": "Some One", "title": "twenty pictures", "created": 1.76e9,
        "url": "https://x.com/someone/status/2124576956968808953", "videos": 0,
        "photos": [{"url": f"https://pbs.twimg.com/media/P{i}.{'png' if i == 2 else 'jpg'}?name=orig", "w": 1200, "h": 900} for i in range(12)]}


SEL = list(range(12))


def _bytes(url: str) -> bytes:
    return url.encode() + os.urandom(3000)


def _run(sel=SEL):
    async def go():
        first, rest = await photos.first_and_rest(POST, sel)
        out = bytearray(first)
        async for chunk in rest:
            out += chunk
        return bytes(out)
    return asyncio.run(go())


def test_zip_round_trips(monkeypatch):
    sent = {}

    async def fetch(url):
        await asyncio.sleep(0.001 * (hash(url) % 5))   # out of order, so the writer has to keep the post's
        sent[url] = _bytes(url)
        return sent[url]

    monkeypatch.setattr(photos, "fetch", fetch)
    z = zipfile.ZipFile(io.BytesIO(_run()))
    assert z.testzip() is None
    names = z.namelist()
    assert names == [photos.member(POST, i) for i in range(12)] == sorted(names)
    assert names[2].endswith("_03.png")
    for i, info in enumerate(z.infolist()):
        assert info.compress_type == zipfile.ZIP_STORED
        assert not info.flag_bits & 0x08            # sizes in the local header, no data descriptor
        assert z.read(info) == sent[POST["photos"][i]["url"]]


def test_zip_that_fails_part_way_is_not_whole(monkeypatch):
    async def fetch(url):
        if "P7." in url:
            raise rs.ResolveError("a photo in that post is gone")
        return _bytes(url)

    monkeypatch.setattr(photos, "fetch", fetch)
    with pytest.raises(rs.ResolveError):
        _run()


def test_first_photo_failing_is_an_error_before_any_bytes(monkeypatch):
    async def fetch(url):
        raise rs.ResolveError("x.com refused a photo (403)")

    monkeypatch.setattr(photos, "fetch", fetch)
    with pytest.raises(rs.ResolveError):
        asyncio.run(photos.first_and_rest(POST, SEL))


def test_only_the_image_host():
    with pytest.raises(rs.ResolveError):
        asyncio.run(photos.fetch("https://example.com/media/x.jpg"))
    with pytest.raises(rs.ResolveError):
        asyncio.run(photos.fetch("http://pbs.twimg.com/media/x.jpg"))


def test_names():
    o = planning.normalize({"name": "random"})
    a, b = photos.filename(POST, o, [0]), photos.filename(POST, o, [1])
    assert a != b and a.endswith("_01.jpg") and b.endswith("_02.jpg")
    assert photos.filename(POST, o, SEL).endswith(".zip")
    o = planning.normalize({"name": "pretty"})
    assert photos.filename(POST, o, [2]) == "twenty pictures (photo 03).png"
    assert photos.filename(POST, o, SEL) == "twenty pictures (12 photos).zip"
    assert photos.filename(POST, o, [1, 4, 9]) == "twenty pictures (3 of 12 photos).zip"


def test_a_few_picked_keep_their_numbers(monkeypatch):
    async def fetch(url):
        return _bytes(url)

    monkeypatch.setattr(photos, "fetch", fetch)
    z = zipfile.ZipFile(io.BytesIO(_run([1, 4, 9])))
    assert z.testzip() is None
    assert [n[-6:] for n in z.namelist()] == ["02.jpg", "05.jpg", "10.jpg"]


# ------------------------------------------------------------- instagram ---

def _cands(name, sides):
    base = f"https://instagram.fxyz1-1.fna.fbcdn.net/v/t51/{name}.webp?_nc_cat=1&oh=sig"
    return [{"url": base}] + [{"url": base.replace("?", f"?stp=dst-webp_s{s}x{s}&")} for s in sides]


IG = {"code": "DgCzCU_ztdn", "taken_at": 1795350228, "media_type": 8,
      "user": {"username": "someone", "full_name": "Some One"}, "caption": {"text": "a frog shirt"},
      "carousel_media": [
          {"media_type": 1, "original_width": 1440, "original_height": 1800, "image_versions2": {"candidates": _cands("a", [1080, 640, 320, 150])}},
          {"media_type": 2, "video_versions": [{"url": "https://instagram.fxyz1-1.fna.fbcdn.net/v.mp4"}], "image_versions2": {"candidates": _cands("v", [640])}},
          {"media_type": 1, "original_width": 1080, "original_height": 1080, "image_versions2": {"candidates": _cands("b", [150, 720])}},
      ]}


def test_instagram_post_lists_its_photos_at_original_size():
    p = insta.post(IG)
    assert (p["site"], p["id"], p["handle"], p["title"], p["videos"]) == ("instagram", "DgCzCU_ztdn", "someone", "a frog shirt", 1)
    assert [(ph["w"], ph["h"]) for ph in p["photos"]] == [(1440, 1800), (1080, 1080)]
    assert all("stp=" not in ph["url"] for ph in p["photos"])          # the original, no size asked for
    assert "s320x320" in p["photos"][0]["thumb"] and "s720x720" in p["photos"][1]["thumb"]
    d = photos.describe(p)
    assert d["extractor"] == "instagram" and d["photos"][0]["thumbnail"] == p["photos"][0]["thumb"]
    assert photos.filename(p, planning.normalize({"name": "pretty"}), [1]) == "a frog shirt (photo 02).webp"


def test_one_photo_post():
    one = {k: v for k, v in IG.items() if k != "carousel_media"} | IG["carousel_media"][0] | {"media_type": 1}
    p = insta.post(one)
    assert len(p["photos"]) == 1 and p["videos"] == 0


def test_instagram_links():
    assert insta.is_post("https://www.instagram.com/p/DgCzCU_ztdn/?jplx=YWYx")
    assert insta.is_post("https://instagram.com/someone/reel/Cop84x6u7CP/")
    assert not insta.is_post("https://www.instagram.com/someone/")


def test_a_photo_item_is_not_media():
    assert rs.entries({"id": "x", "formats": [], "thumbnails": [{"url": "https://a/b.jpg"}]}) == []


def test_instagram_image_hosts_only():
    with pytest.raises(rs.ResolveError):
        asyncio.run(photos.fetch("https://instagram.evil.example/v/a.webp"))
    with pytest.raises(rs.ResolveError):
        asyncio.run(photos.fetch("http://instagram.fxyz1-1.fna.fbcdn.net/v/a.webp"))


def test_instagram_photo_post_resolves_as_photos(monkeypatch):
    from fastapi.testclient import TestClient
    from app import main

    async def fake_resolve(url):
        return "k", {"id": "DgCzCU_ztdn", "formats": [], "photo_post": insta.post(IG)}

    monkeypatch.setattr(rs, "resolve", fake_resolve)
    client = TestClient(main.app)
    url = "https://www.instagram.com/p/DgCzCU_ztdn/"
    body = client.post("/api/resolve", json={"url": url}).json()
    assert len(body["photos"]["photos"]) == 2
    pr = client.post("/api/prepare", json={"url": url, "photos": [0], "options": {"name": "pretty"}}).json()
    assert pr["filename"] == "a frog shirt (photo 01).webp" and pr["label"] == "photo 1 of 2 · 1440x1800"
