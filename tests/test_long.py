"""A video too long to send Discord in its wait: the notice it gets instead,
the render behind it, how long that is kept, and the card handing a compose
back to x264. Nothing here runs ffmpeg or reaches a site.

Run: PYTHONPATH=. .venv/Scripts/python.exe -m pytest tests
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from fractions import Fraction

import httpx
import pytest

from app import card, embed, flags, shard, shot, substack
from app import resolve as rs
from test_embed_scale import DISCORDBOT, TELEGRAM
from test_substack import LONG, raw

HOST = "embed.example"
NOTE = "/@writer/note/c-5"


@pytest.fixture(autouse=True)
def reset(monkeypatch, tmp_path):
    shard.configure(1, "embed-0")
    monkeypatch.setattr(embed, "DIR", tmp_path)
    monkeypatch.setattr(embed, "GIF_DIR", tmp_path / "gif")
    (tmp_path / "gif").mkdir()
    monkeypatch.setattr(embed, "_rate", {"cpu": embed.RENDER_RATE, "gpu": embed.GPU_RATE})
    monkeypatch.setattr(embed, "NVENC", "0")


def a_note(monkeypatch, seconds: float) -> None:
    video = dict(LONG, mediaUpload=dict(LONG["mediaUpload"], duration=seconds))

    async def fetch(cid, depth):
        return substack._normalize(raw(int(cid), attachments=[video]))
    monkeypatch.setattr(substack, "fetch", fetch)


def held(monkeypatch) -> dict:
    """The render's files, made when `go` is set: the poster at once, the
    video then."""
    hold = {}

    async def make_files(s, L, post, f, meta, name):
        embed._write(embed.DIR / f"{name}.png", b"poster")
        await hold["go"].wait()
        embed._write(embed.DIR / f"{name}.mp4", b"video")
    monkeypatch.setattr(embed, "_make_files", make_files)
    return hold


def browse(test):
    """Run `test(client)` with every request and the renders they start on one loop."""
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=embed.app), base_url=f"https://{HOST}") as c:
            await test(c)
    asyncio.run(run())


# -------------------------------------------------------------- the notice ---

def test_discord_gets_a_notice_while_a_long_video_renders_and_the_video_after(monkeypatch):
    a_note(monkeypatch, 400)
    hold = held(monkeypatch)

    async def test(c):
        hold["go"] = asyncio.Event()
        r = await c.get(NOTE, headers={"User-Agent": DISCORDBOT})
        assert r.status_code == 200 and "no-store" in r.headers["cache-control"]
        assert 'og:title" content="This video is 6:40 long. It will be ready in about' in r.text
        assert "Send the link again then" in r.text and "put ?again on the link" in r.text and "?start=1:00&amp;end=" in r.text
        assert f'og:image" content="https://{HOST}/m/ss_5.png"' in r.text and "og:video" not in r.text
        # its image is the poster, there long before the video is
        r = await c.get("/m/ss_5.png")
        assert r.status_code == 200 and r.content == b"poster"
        # sent again too soon, the same
        r = await c.get(NOTE, headers={"User-Agent": DISCORDBOT})
        assert "This video is 6:40 long" in r.text
        # every other chat app gets the tags it always did
        r = await c.get(NOTE, headers={"User-Agent": TELEGRAM})
        assert f'og:video" content="https://{HOST}/m/ss_5.mp4"' in r.text and "This video is" not in r.text
        hold["go"].set()
        meta = await embed._jobs["ss_5"]
        assert meta["long"] is True
        r = await c.get(NOTE, headers={"User-Agent": DISCORDBOT})
        assert r.status_code == 302 and r.headers["location"] == f"https://{HOST}/m/ss_5.mp4"
        r = await c.get("/m/ss_5.mp4")
        assert r.content == b"video"
    browse(test)


def test_a_video_that_fits_goes_to_discord_at_once(monkeypatch):
    a_note(monkeypatch, 30)
    hold = held(monkeypatch)

    async def test(c):
        hold["go"] = asyncio.Event()
        r = await c.get(NOTE, headers={"User-Agent": DISCORDBOT})
        assert r.status_code == 302 and r.headers["location"] == f"https://{HOST}/m/ss_5.mp4"
        hold["go"].set()
        assert "long" not in await embed._jobs["ss_5"]
    browse(test)


def test_a_part_of_a_long_video_fits(monkeypatch):
    a_note(monkeypatch, 400)
    hold = held(monkeypatch)

    async def test(c):
        hold["go"] = asyncio.Event()
        r = await c.get(NOTE + "?start=1:00&end=1:30", headers={"User-Agent": DISCORDBOT})
        assert r.status_code == 302 and r.headers["location"].endswith("/ss_5.mp4")
        hold["go"].set()
        await asyncio.gather(*embed._jobs.values())
    browse(test)


def test_a_render_that_fails_before_it_knows_is_no_long_one(monkeypatch):
    async def fetch(cid, depth):
        raise rs.ResolveError("gone")
    monkeypatch.setattr(substack, "fetch", fetch)

    async def test(c):
        f = flags.parse({})
        t = embed.render("ss_9", f)
        assert await embed.is_long("ss_9", f) is False
        with pytest.raises(rs.ResolveError):
            await t
        assert await embed.is_long("ss_9", f) is False and not embed._verdicts and not embed._began
    browse(test)


def test_the_notice_says_how_long_and_what_part_plays_at_once(monkeypatch):
    m = {"id": "5", "query": "", "width": 1196, "height": 832}
    said = lambda dur: embed._notice(httpx.Request("GET", f"https://{HOST}/x", headers={"host": HOST}), m, dur).body.decode()
    # x264: about 0.75 of the quick rate, 5s for the rest
    eta = embed._eta(1196, 832, 600)
    assert eta == pytest.approx(5 + 1196 * 832 / 1e6 * 600 * 30 / (embed.RENDER_RATE * embed.LONG_SLOWER))
    assert "It will be ready in about a minute" in said(600) and "10:00 long" in said(600)
    assert "ready in about 30 seconds" in said(200)
    part = embed._fits(1196, 832, 600)
    assert embed._fit(1196, 832, part) is not None and embed._fit(1196, 832, part + 5) is None
    assert f"up to {int(part // 10 * 10) // 60}:{int(part // 10 * 10) % 60:02d} long" in said(600)
    # the card is quicker, and takes a longer part
    monkeypatch.setattr(embed, "NVENC", "1")
    assert embed._eta(1196, 832, 600) < eta and embed._fits(1196, 832, 600) > 60


# ---------------------------------------------------------- how long it is kept ---

def render_on_disk(d, name: str, age: float, **meta) -> None:
    for ext, data in (("json", json.dumps({"id": name, "ext": "mp4", **meta}).encode()), ("mp4", b"v"), ("png", b"p")):
        p = d / f"{name}.{ext}"
        p.write_bytes(data)
        os.utime(p, (time.time() - age, time.time() - age))


def test_a_long_render_outlives_the_others(tmp_path):
    two_hours = embed.RENDER_TTL + 3600
    render_on_disk(tmp_path, "1", two_hours)
    render_on_disk(tmp_path, "2", two_hours, long=True)
    render_on_disk(tmp_path, "3", embed.LONG_TTL + 3600, long=True)
    assert embed._meta("1") is None and embed._meta("2")["long"] and embed._meta("3") is None
    embed._prune()
    assert sorted(p.name for p in tmp_path.iterdir() if p.is_file()) == ["2.json", "2.mp4", "2.png"]


# ------------------------------------------------------ the card and x264 ---

def a_shot(seconds: float = 30) -> shot.Shot:
    from app.plan import Plan
    c = card.Cell(128, 136, 1036, 584, "contain", {"kind": "video", "url": "https://v.example/a.mp4"}, 32, (True,) * 4, True)
    p = Plan("shot", "mp4", "x.mp4", "x", 0)
    p.args = [str(seconds)]
    return shot.Shot({}, card.Layout(1196, 832, {}, [], [c]), p)


def composes(monkeypatch, refuse: bool) -> list:
    """_mp4 with ffmpeg left out: each compose it asks for, the card's refused if told to."""
    asked = []

    async def compose(s, dest, drawing, dur, rate, long, gpu):
        asked.append((long, gpu))
        if gpu and refuse:
            raise embed._Refused("OpenEncodeSessionEx failed: out of memory (10)")
        dest.write_bytes(b"video")

    async def probe(item, w, h, fit):
        return Fraction(30)
    monkeypatch.setattr(embed, "_compose", compose)
    monkeypatch.setattr(shot, "probe_rate", probe)
    monkeypatch.setattr(shot, "FFMPEG", sys.executable)       # the repack fails, and the file stays as composed
    monkeypatch.setattr(embed, "NVENC", "1")
    monkeypatch.setattr(embed, "_gpu_off_until", 0.0)
    return asked


def test_the_card_encodes_when_it_can(monkeypatch, tmp_path):
    asked = composes(monkeypatch, refuse=False)
    asyncio.run(embed._mp4(a_shot(), tmp_path / "1.mp4", None))
    assert asked == [(False, True)] and embed._gpu()


def test_a_compose_the_card_refuses_goes_to_x264_and_so_do_the_next(monkeypatch, tmp_path):
    asked = composes(monkeypatch, refuse=True)
    asyncio.run(embed._mp4(a_shot(), tmp_path / "1.mp4", None, True))
    assert asked == [(True, True), (True, False)] and (tmp_path / "1.mp4").read_bytes() == b"video"
    assert not embed._gpu()
    asyncio.run(embed._mp4(a_shot(), tmp_path / "2.mp4", None))
    assert asked[2:] == [(False, False)]


def test_an_expired_renders_file_is_gone_before_the_compose(monkeypatch, tmp_path):
    seen = []

    async def compose(s, dest, drawing, dur, rate, long, gpu):
        seen.append(dest.exists())
        dest.write_bytes(b"new")

    async def probe(item, w, h, fit):
        return Fraction(30)
    monkeypatch.setattr(embed, "_compose", compose)
    monkeypatch.setattr(shot, "probe_rate", probe)
    monkeypatch.setattr(shot, "FFMPEG", sys.executable)
    (tmp_path / "1.mp4").write_bytes(b"old")
    asyncio.run(embed._mp4(a_shot(), tmp_path / "1.mp4", None))
    assert seen == [False] and (tmp_path / "1.mp4").read_bytes() == b"new"
