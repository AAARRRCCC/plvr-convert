"""A video too long to send Discord in its wait: the plain embed it gets instead,
the render behind it, how long that is kept, and the card handing a compose
back to x264. Nothing here runs ffmpeg or reaches a site.

Run: PYTHONPATH=. .venv/Scripts/python.exe -m pytest tests
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time

import httpx
import pytest

from app import card, embed, flags, shard, shot, substack
from app import resolve as rs
from test_embed_scale import DISCORDBOT, TELEGRAM
from test_embed_links import post, stamped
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

    async def make_files(s, name, long):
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


# --------------------------------------------------------- the plain embed ---

def test_discord_gets_the_plain_embed_while_a_long_video_renders_and_the_video_after(monkeypatch):
    a_note(monkeypatch, 400)
    hold = held(monkeypatch)

    async def test(c):
        hold["go"] = asyncio.Event()
        r = await c.get(NOTE, headers={"User-Agent": DISCORDBOT})
        assert r.status_code == 200 and "This video is" not in r.text
        assert 'og:video" content="https://' in r.text and f"https://{HOST}/m/" not in r.text
        # sent again too soon, the same
        r = await c.get(NOTE, headers={"User-Agent": DISCORDBOT})
        assert r.status_code == 200 and f"https://{HOST}/m/" not in r.text
        # every other chat app gets the tags it always did
        r = await c.get(NOTE, headers={"User-Agent": TELEGRAM})
        assert re.search('og:video" content="' + stamped(f"https://{HOST}/m/ss_5.mp4") + '"', r.text)
        hold["go"].set()
        meta = await embed._jobs["ss_5"]
        assert meta["long"] is True
        r = await c.get(NOTE, headers={"User-Agent": DISCORDBOT})
        assert r.status_code == 302 and re.fullmatch(stamped(f"https://{HOST}/m/ss_5.mp4"), r.headers["location"])
        r = await c.get("/m/ss_5.mp4")
        assert r.content == b"video"
    browse(test)


def test_a_video_that_fits_goes_to_discord_at_once(monkeypatch):
    a_note(monkeypatch, 30)
    hold = held(monkeypatch)

    async def test(c):
        hold["go"] = asyncio.Event()
        r = await c.get(NOTE, headers={"User-Agent": DISCORDBOT})
        assert r.status_code == 302 and re.fullmatch(stamped(f"https://{HOST}/m/ss_5.mp4"), r.headers["location"])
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


def test_a_render_that_fails_before_layout_releases_preview_waiters(monkeypatch):
    async def fetch(cid, depth):
        raise rs.ResolveError("gone")
    monkeypatch.setattr(substack, "fetch", fetch)

    async def test(c):
        f = flags.parse({})
        t = embed.render("ss_9", f)
        with pytest.raises(rs.ResolveError, match="gone"):
            await embed._preview("ss_9", t)
        with pytest.raises(rs.ResolveError):
            await t
        assert not embed._previews and not embed._began
    browse(test)


def test_waiting_long_videos_leave_a_slot_for_short_posts(monkeypatch):
    a_note(monkeypatch, 400)
    monkeypatch.setattr(embed, "_slots", asyncio.Semaphore(2))
    monkeypatch.setattr(embed, "_long_slot", asyncio.Semaphore(1))
    release = asyncio.Event()
    started = []

    async def files(s, name, long):
        started.append(name)
        if long:
            await release.wait()

    monkeypatch.setattr(embed, "_make_files", files)

    async def run():
        f = flags.Flags()
        first = embed.render("ss_1", f)
        await embed._preview("ss_1", first)
        second = embed.render("ss_2", f)
        await embed._preview("ss_2", second)
        try:
            short = embed.render("ss_3", flags.Flags(end=3))
            assert "long" not in await asyncio.wait_for(short, 3)
            assert started == ["ss_1", embed._name("ss_3", flags.Flags(end=3))]
        finally:
            release.set()
            await asyncio.gather(first, second)
        assert started[-1] == "ss_2"
    asyncio.run(run())


def test_page_and_stream_share_one_layout_and_one_source_read(monkeypatch):
    a_note(monkeypatch, 30)
    hold = held(monkeypatch)
    reads, layouts = [], []
    fetch, layout = substack.fetch, card.layout

    async def read(*args):
        reads.append(args)
        return await fetch(*args)

    def measure(*args, **kw):
        layouts.append(args)
        return layout(*args, **kw)

    monkeypatch.setattr(substack, "fetch", read)
    monkeypatch.setattr(card, "layout", measure)

    async def test(c):
        hold["go"] = asyncio.Event()
        old = embed.DIR / "ss_5.mp4"
        old.write_bytes(b"expired")
        os.utime(old, (100, 100))
        page = await c.get(NOTE, headers={"User-Agent": DISCORDBOT})
        assert page.status_code == 302
        job = embed._jobs["ss_5"]
        stream = asyncio.create_task(c.get(page.headers["location"]))
        assert (await c.get("/m/ss_5.png")).content == b"poster"
        hold["go"].set()
        assert (await stream).content == b"video"
        await job
        assert len(reads) == len(layouts) == 1
    browse(test)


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


def test_prune_reads_only_ambiguous_ages_and_still_enforces_size(tmp_path, monkeypatch):
    render_on_disk(tmp_path, "1", 100)
    render_on_disk(tmp_path, "2", 10)
    render_on_disk(tmp_path, "3", embed.LONG_TTL + 3600)
    monkeypatch.setattr(json, "loads", lambda *a: pytest.fail("unnecessary metadata read"))
    monkeypatch.setattr(embed, "MAX_BYTES", sum(p.stat().st_size for p in tmp_path.glob("2.*")))
    embed._prune()
    assert sorted(p.name for p in tmp_path.iterdir() if p.is_file()) == ["2.json", "2.mp4", "2.png"]


def test_expired_card_rechecks_pixels_video_and_file_before_reuse(tmp_path, monkeypatch):
    item = dict(kind="video", url="https://video.twimg.com/first.mp4", duration=10, w=1280, h=720)
    current = post(7, media=[item])
    reads, encodes = [], []

    async def read(tid, f):
        reads.append(tid)
        return current

    async def compose(s, dest, drawing, long):
        encodes.append(dest)
        dest.write_bytes(b"complete")

    monkeypatch.setattr(embed, "_post", read)
    monkeypatch.setattr(embed, "_mp4", compose)

    def expire():
        age = time.time() - embed.RENDER_TTL - 900
        for p in tmp_path.glob("7.*"):
            os.utime(p, (age, age))
        embed._prune()
        assert embed._meta("7") is None

    async def run():
        f = flags.Flags()
        await embed.media("7", f)
        expire()
        await embed.media("7", f)
        assert len(reads) == 2 and len(encodes) == 1
        expire()
        current["likes"] = 45
        await embed.media("7", f)
        assert len(encodes) == 2
        expire()
        item["url"] = "https://video.twimg.com/second.mp4"
        await embed.media("7", f)
        assert len(encodes) == 3
        expire()
        (tmp_path / "7.mp4").write_bytes(b"partial")
        await embed.media("7", f)
        assert len(encodes) == 4
        expire()
        item["url"] = "https://elsewhere.example/mutable.mp4"
        await embed.media("7", f)
        assert "reuse" not in embed._meta("7")
    asyncio.run(run())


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

    async def probe(item):
        return {}
    monkeypatch.setattr(embed, "_compose", compose)
    monkeypatch.setattr(shot, "probe_video", probe)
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

    async def probe(item):
        return {}
    monkeypatch.setattr(embed, "_compose", compose)
    monkeypatch.setattr(shot, "probe_video", probe)
    monkeypatch.setattr(shot, "FFMPEG", sys.executable)
    (tmp_path / "1.mp4").write_bytes(b"old")
    asyncio.run(embed._mp4(a_shot(), tmp_path / "1.mp4", None))
    assert seen == [False] and (tmp_path / "1.mp4").read_bytes() == b"new"
