"""The embed app's links: the guide pages, profile links, a lone gif sent to
Discord, and the timeline read behind a profile. Nothing here reaches x.com:
the post and timeline readers are swapped for fakes.

Run: PYTHONPATH=. .venv/Scripts/python.exe -m pytest tests
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from app import card, embed, flags, guide, profile, shard, shot, tweet
from app import resolve as rs
from test_embed_scale import BROWSER, DISCORDBOT, TELEGRAM, Live


STAMP = r"r=[0-9a-f]{8}"


def stamped(url: str) -> str:
    """A pattern for a render's link: `url` with the r= that every one carries."""
    base, _, name = url.rpartition("/")
    if "/m/q/" in base:
        return re.escape(base) + f"(?:&|&amp;){STAMP}/" + re.escape(name)
    return re.escape(base + "/q/") + f"{STAMP}/" + re.escape(name)

HOST = "embed.example"


@pytest.fixture(autouse=True)
def reset(monkeypatch, tmp_path):
    shard.configure(1, "embed-0")
    monkeypatch.setattr(embed, "DIR", tmp_path)
    monkeypatch.setattr(embed, "GIF_DIR", tmp_path / "gif")
    (tmp_path / "gif").mkdir()


def client() -> TestClient:
    return TestClient(embed.app, base_url=f"https://{HOST}")


def post(i: int, likes: int = 0, media: list | None = None) -> dict:
    return {"id": str(i), "url": f"https://x.com/someone/status/{i}", "name": "Someone", "handle": "someone", "avatar": None,
            "verified": False, "verified_type": None, "spans": [{"text": f"post {i}", "link": False}], "translated": None,
            "created": 1_700_000_000.0 + i, "replies": 0, "reposts": 0, "likes": likes, "views": None, "bookmarks": 0,
            "replying_to": None, "media": media or [], "quote": None}


# ------------------------------------------------------------------ guide ---

def test_homepage():
    r = client().get("/", follow_redirects=False)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert f"To embed a post in Discord, replace x.com in the link with {HOST}." in re.sub(r"<[^>]+>", "", r.text)


def test_homepage_keeps_guide_flags_and_substack_redirect():
    c = client()
    for flag in ("help", "workflows"):
        r = c.get(f"/?{flag}", headers={"Accept": "text/html"}, follow_redirects=False)
        assert guide.PAGES[flag].heading in r.text
    r = c.get(f"https://substack.{HOST}/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "https://substack.com/"


def test_guide_for_a_chat_app():
    c = client()
    for path, page in (("/help", "help"), ("/someone/status/5?help", "help"), ("/workflows", "workflows"),
                       ("/someone?top&workflows", "workflows")):
        r = c.get(path, headers={"User-Agent": DISCORDBOT})
        assert f'og:image" content="https://{HOST}/{page}.png?v=' in r.text, path
        assert f'theme-color" content="{guide.PINK}"' in r.text


def test_guide_for_a_browser_and_for_curl():
    c = client()
    r = c.get("/workflows", headers={"User-Agent": BROWSER, "Accept": "text/html,*/*"})
    assert r.headers["content-type"].startswith("text/html") and f'href="/help"' in r.text
    r = c.get("/help", headers={"User-Agent": "curl/8.0", "Accept": "*/*"})
    assert r.headers["content-type"].startswith("text/plain") and f"{HOST}/workflows" in r.text


def test_guide_images_and_font():
    c = client()
    for page in ("help", "workflows"):
        r = c.get(f"/{page}.png")
        assert r.status_code == 200 and r.content.startswith(b"\x89PNG\r\n\x1a\n")
    assert c.get("/guide/silkscreen.ttf").headers["content-type"] == "font/ttf"
    assert c.get("/guide/teto.png").content.startswith(b"\x89PNG")
    assert c.get("/guide/guide.py").status_code == 404


def test_every_flag_is_in_the_help():
    words = {w for i in guide.HELP.items for w in re.findall(r"[a-z]+\d*", i.chip)}
    # the help names quote by its other name, inner
    if "inner" in words:
        words.add("quote")
    assert {n for n in flags.NAMES if not re.fullmatch(r"v\d", n)} <= words


# ---------------------------------------------------------------- profile ---

USER = {"name": "Someone", "handle": "someone", "url": "https://x.com/someone", "avatar": None, "banner": None,
        "bio": [{"text": "hello", "link": False}], "verified": False, "followers": 5, "following": 2, "posts": 9}


@pytest.fixture
def timeline(monkeypatch):
    calls = []

    async def fake(handle, scan, want=None):
        calls.append((handle, scan, want))
        if handle.lower() == "nobody":
            raise rs.ResolveError("that account doesn't exist")
        return {"user": USER, "posts": [post(i, likes=i * 3 % 7) for i in range(9, 0, -1)]}
    monkeypatch.setattr(tweet, "timeline", fake)
    return calls


def test_profile_for_discord_is_its_image(timeline):
    with Live(embed.app) as live:
        r = httpx.get(f"{live.url}/Someone", headers={"User-Agent": DISCORDBOT, "Host": HOST})
        img = re.search(r'og:image" content="([^"]+)"', r.text).group(1)
        assert re.fullmatch(stamped(f"https://{HOST}/m/u_someone.png"), img)
        assert "og:title" not in r.text          # Discord's page is the image alone
        png = httpx.get(live.url + urlsplit(img).path, timeout=30)
    assert png.status_code == 200 and png.headers["content-type"] == "image/png"
    assert timeline[0] == ("Someone", profile.RECENT_FROM, profile.POSTS)


def test_profile_top_and_other_fetchers(timeline):
    r = client().get("/someone?top&theme=light", headers={"User-Agent": TELEGRAM})
    assert re.search(stamped(f"https://{HOST}/m/q/theme=light&amp;top=1/u_someone.png"), r.text)
    assert 'og:title" content="Someone (@someone)"' in r.text and 'og:url" content="https://x.com/someone"' in r.text
    assert ("someone", profile.TOP_FROM, None) in timeline


def test_profile_link_in_a_browser_goes_to_x():
    r = client().get("/someone?s=20", headers={"User-Agent": BROWSER}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "https://x.com/someone?s=20"


def test_a_whole_link_pasted_after_the_host():
    c = client()
    for path, onward in (("/https://x.com/someone/status/5?s=20", "https://x.com/someone/status/5?s=20"),
                         ("/https:/x.com/someone/status/5", "https://x.com/someone/status/5"),
                         ("/x.com/someone/status/5", "https://x.com/someone/status/5"),
                         ("/https://mobile.twitter.com/someone", "https://x.com/someone"),
                         ("/www.x.com/someone", "https://x.com/someone"),
                         ("/https://x.com", "https://x.com/"),
                         ("/https://substack.com/@writer/note/c-5", "https://substack.com/@writer/note/c-5")):
        r = c.get(path, headers={"User-Agent": BROWSER}, follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"] == onward, path


def test_a_pasted_profile_link_renders_for_a_chat_app(timeline):
    r = client().get("/https://x.com/someone?top", headers={"User-Agent": TELEGRAM})
    assert re.search(stamped(f"https://{HOST}/m/q/top=1/u_someone.png"), r.text)


def test_reserved_and_missing_profiles_go_to_x(timeline):
    c = client()
    for path in ("/home", "/explore", "/nobody"):
        r = c.get(path, headers={"User-Agent": DISCORDBOT}, follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"] == f"https://x.com{path}", path
    assert {h for h, *_ in timeline} == {"nobody"}


def test_profile_owner_key():
    assert embed._owner_key("123") == "123"
    assert embed._owner_key("u_Someone") == embed._owner_key("u_someone")
    assert embed._owner_key("u_someone").isdigit() and embed._owner_key("u_someone") != embed._owner_key("u_other")


def test_board_keeps_its_columns_even():
    posts = [post(i) for i in range(6)]
    b = profile.layout(USER, posts)
    xs = [x for x, _, _ in b.posts]
    assert len(b.posts) == 6 and set(xs) == {0, xs[-1]} and xs.count(0) == 3
    assert b.height >= max(y + L.height for _, y, L in b.posts) and b.height % 2 == 0


def test_a_grid_fills_the_column_when_an_arrangement_fits():
    # a landscape and a portrait: stacked they'd stand too tall and shrink to
    # a strip in the middle of the column, so they go side by side
    items = [{"kind": "photo", "url": "a", "w": 1024, "h": 739}, {"kind": "photo", "url": "b", "w": 554, "h": 692}]
    boxes, h = card.media_boxes(items, 0, 0, 514, (True,) * 4)
    assert {round(b[2]) for b in boxes} == {0} and round(boxes[-1][1] + boxes[-1][3]) == 514
    # two very tall ones fit no way: shrunk to centre
    items = [dict(it, w=300, h=1000) for it in items]
    boxes, h = card.media_boxes(items, 0, 0, 514, (True,) * 4)
    assert boxes[0][1] > 0 and h == pytest.approx(514 * card.GRID_MAX)


# ----------------------------------------------------------------- thread ---

def test_the_thread_flag():
    assert flags.parse({"thread": ""}).thread == flags.MAX_THREAD
    assert [flags.parse({"thread": v}).thread for v in ("2", "99", "0", "no")] == [2, flags.MAX_THREAD, 0, 0]
    assert flags.parse({"thread": "2"}).query() == "?thread=2" and flags.parse({}).thread == 0


def reply(i: int, to: int | None, handle: str = "someone", media: list | None = None) -> dict:
    """Post i, a reply to post `to` by someone else."""
    to = None if to is None else str(to)
    return dict(post(i, media=media), handle=handle, replying_to=to and "other", replying_to_id=to)


@pytest.fixture
def chain(monkeypatch):
    """Posts 1 <- 2 <- 3 <- 4 <- 5, each answering the one before; 0 is gone."""
    posts = {str(i): reply(i, i - 1 if i > 1 else 0) for i in range(1, 6)}
    asked = []

    async def fetch(tid, depth, lang=None):
        asked.append(tid)
        if tid not in posts:
            raise tweet.Missing("that post doesn't exist, or was deleted")
        return posts[tid]
    monkeypatch.setattr(tweet, "fetch", fetch)
    return posts, asked


def test_a_thread_is_read_up_from_the_reply(chain):
    posts, asked = chain
    got = asyncio.run(tweet.thread(posts["5"], 2, 1))
    assert [p["id"] for p in got] == ["3", "4"] and asked == ["4", "3"]
    # up to a post that's gone (1 answers 0), or where the conversation starts
    asked.clear()
    assert [p["id"] for p in asyncio.run(tweet.thread(posts["5"], 8, 1))] == ["1", "2", "3", "4"] and asked[-1] == "0"
    assert asyncio.run(tweet.thread(reply(9, None), 8, 1)) == []


def test_the_embed_draws_a_reply_under_its_thread(chain):
    posts, asked = chain
    f = flags.parse({"thread": "2"})
    p = asyncio.run(embed._post("5", f))
    assert [q["id"] for q in p["thread"]] == ["3", "4"] and "thread" not in posts["5"]   # the cached post is left alone
    assert embed._name("5", f) != embed._name("5", flags.parse({}))
    assert "thread" not in asyncio.run(embed._post("5", flags.parse({})))


def test_a_thread_is_joined_like_a_conversation():
    video = {"kind": "video", "url": "v", "poster": None, "w": 1280, "h": 720, "duration": 10.0}
    thread = [reply(1, 0, media=[dict(video)]), reply(2, 1)]
    L = card.layout(dict(reply(3, 2, media=[dict(video)]), thread=thread))
    said = [op[1] for op in L.ops if op[0] == "text" and op[1].startswith("Replying to")]
    # only the top one says whom it answers: the others have it right above
    assert said == ["Replying to @other"]
    joins = [op for op in L.ops if op[0] == "box" and op[3] == 2 * card.S]
    assert len(joins) == 2
    # a video above is its still: the render's one is the reply's
    assert len(L.cells) == 1 and L.cells[0].y > joins[-1][2]
    alone = card.layout(reply(3, 2, media=[dict(video)]))
    assert L.height > alone.height and len(alone.cells) == 1


def test_top_picks_the_most_liked():
    posts = [post(i, likes=l) for i, l in enumerate([5, 50, 1, 40, 30, 2, 20, 10])]
    assert [p["likes"] for p in profile.pick(posts, True)] == [50, 40, 30, 20, 10, 5]
    assert [p["likes"] for p in profile.pick(posts, False)] == [5, 50, 1, 40, 30, 2]


def test_timeline_reads_pages_and_keeps_own_posts(monkeypatch):
    def raw(i, author="Pager", **kw):
        return {"id": str(i), "author": {"screen_name": author, "name": author}, "text": f"t{i}", "created_timestamp": 1_700_000_000 + i, **kw}
    pages = {None: ([raw(5), raw(4, reposted_by={"screen_name": "Pager"}), raw(3, author="else")], "c2"),
             "c2": ([raw(2), raw(1)], "c3"),
             "c3": ([raw(0)], None)}
    asked = []

    async def api(url, what):
        if "/2/profile/" not in url:
            return {"code": 200, "user": {"screen_name": "Pager", "name": "Pager", "avatar_url": "https://pbs.twimg.com/a_normal.jpg"}}
        cursor = parse_qs(urlsplit(url).query).get("cursor", [None])[0]
        asked.append(cursor)
        results, bottom = pages[cursor]
        return {"code": 200, "results": results, "cursor": {"bottom": bottom}}
    monkeypatch.setattr(tweet, "_api", api)
    got = asyncio.run(tweet.timeline("Pager", 100, want=2))
    assert [p["id"] for p in got["posts"]] == ["5", "2", "1"] and asked == [None, "c2"]
    assert got["user"]["avatar"] == "https://pbs.twimg.com/a_400x400.jpg"
    asked.clear()
    got = asyncio.run(tweet.timeline("pager", 3))          # three entries read: one page
    assert [p["id"] for p in got["posts"]] == ["5"] and asked == [None]


def test_timeline_asks_again_after_a_false_404(monkeypatch):
    misses = {"profile": 2, "statuses": 1}

    async def api(url, what):
        kind = "statuses" if "/2/profile/" in url else "profile"
        if misses[kind]:
            misses[kind] -= 1
            raise tweet.Missing("that account doesn't exist, or was deleted")
        if kind == "profile":
            return {"code": 200, "user": {"screen_name": "Flaky", "name": "Flaky"}}
        return {"code": 200, "results": [{"id": "1", "author": {"screen_name": "Flaky"}, "text": "hi"}], "cursor": {}}
    monkeypatch.setattr(tweet, "_api", api)
    got = asyncio.run(tweet.timeline("Flaky", 20))
    assert [p["id"] for p in got["posts"]] == ["1"] and misses == {"profile": 0, "statuses": 0}


def test_a_timeline_post_reads_like_a_single_one():
    # the timeline's reply is an object and its retweets are reposts
    p = tweet._normalize({"id": "1", "author": {"screen_name": "a"}, "text": "hi", "reposts": 7,
                          "replying_to": {"screen_name": "b", "status": "2", "url": "https://x.com/b/status/2"}})
    assert p["replying_to"] == "b" and p["reposts"] == 7
    p = tweet._normalize({"id": "1", "author": {"screen_name": "a"}, "text": "hi", "retweets": 3, "replying_to": "c"})
    assert p["replying_to"] == "c" and p["reposts"] == 3


def test_private_account(monkeypatch):
    async def api(url, what):
        return {"code": 200, "user": {"screen_name": "Locked", "protected": True}}
    monkeypatch.setattr(tweet, "_api", api)
    with pytest.raises(rs.ResolveError, match="private"):
        asyncio.run(tweet.timeline("Locked", 20))


# -------------------------------------------------------------------- gif ---

GIF = {"kind": "gif", "w": 480, "h": 270, "url": "https://video.twimg.com/tweet_video/x.mp4", "poster": None, "duration": 0.0}


@pytest.fixture
def gif_post(monkeypatch):
    async def fake(tid, f):
        return flags.apply(post(int(tid), media=[dict(GIF)]), f)
    monkeypatch.setattr(embed, "_post", fake)
    started = []

    async def make_gif(item, dest, f):
        started.append(f.query())
        dest.write_bytes(b"GIF89a")
    monkeypatch.setattr(embed, "_gif", make_gif)
    monkeypatch.setattr(shot, "_probe", lambda item: pytest.fail("a standalone GIF needs no duration probe"))
    return started


def test_lone_gif_goes_to_discord_as_the_gif_alone(gif_post):
    r = client().get("/someone/status/1?s=20&media", headers={"User-Agent": DISCORDBOT}, follow_redirects=False)
    # a page, not a redirect: Discord plays an image as a gif only when the
    # link it shows ends in .gif
    assert r.status_code == 200
    assert re.search('og:image" content="' + stamped(f"https://{HOST}/m/q/media=1/1.gif") + '"', r.text) and 'content="image/gif"' in r.text
    assert "og:title" not in r.text
    assert gif_post == ["?media=1"]


def test_lone_gif_for_other_fetchers_is_the_real_gif(gif_post):
    r = client().get("/someone/status/1?media", headers={"User-Agent": TELEGRAM})
    assert re.search(stamped(f"https://{HOST}/m/q/media=1/1.gif"), r.text) and 'content="image/gif"' in r.text


def _gif_render(d, tid: str, size: int = 6, served: float | None = None) -> str:
    f = flags.parse({"media": ""})
    name = embed._name(tid, f)
    (d / f"{name}.json").write_text(json.dumps({"id": tid, "ext": "gif", "query": f.query()}))
    (d / f"{name}.gif").write_bytes(b"GIF89a".ljust(size, b"."))
    if served is not None:
        os.utime(d / f"{name}.gif", (served, served))
    return name


def test_gif_render_serves_only_its_gif(tmp_path):
    _gif_render(tmp_path / "gif", "7")
    c = client()
    r = c.get("/m/q/media=1/7.gif")
    assert r.status_code == 200 and r.headers["content-type"] == "image/gif" and r.content == b"GIF89a"
    assert c.get("/m/q/media=1/7.png").status_code == 404
    assert c.get("/m/q/media=1/7.mp4").status_code == 404


def test_gif_outlives_the_render_ttl(tmp_path, monkeypatch):
    # a favorite sends Discord to the gif itself, maybe days later: it must
    # not wait on a render
    name = _gif_render(tmp_path / "gif", "7", served=1_000)
    os.utime(tmp_path / "gif" / f"{name}.json", (1_000, 1_000))
    monkeypatch.setattr(embed, "render", lambda tid, f: pytest.fail("rendered again"))
    r = client().get("/m/q/media=1/7.gif")
    assert r.status_code == 200 and r.content.startswith(b"GIF89a")
    # serving it marks it as recently wanted
    assert (tmp_path / "gif" / f"{name}.gif").stat().st_mtime > 1_000


def test_gifs_over_the_cap_go_least_recently_served_first(tmp_path, monkeypatch):
    monkeypatch.setattr(embed, "GIF_MAX_MB", 2)
    d = tmp_path / "gif"
    old, mid, new = (_gif_render(d, tid, 1 << 20, served=t) for tid, t in (("1", 1_000), ("2", 2_000), ("3", 3_000)))
    embed._prune_gifs()
    assert not (d / f"{old}.gif").exists() and not (d / f"{old}.json").exists()
    assert (d / f"{mid}.gif").exists() and (d / f"{new}.gif").exists()


def test_a_long_video_drawn_small_reads_a_smaller_file():
    base = "https://video.twimg.com/ext_tw_video/1/pu/"
    m = {"type": "video", "width": 1280, "height": 720, "duration": 95, "variants": [
        {"url": base + "pl/a.m3u8", "bitrate": 0, "content_type": "application/x-mpegURL"},
        {"url": base + "vid/480x270/s.mp4?tag=10", "bitrate": 256000, "content_type": "video/mp4"},
        {"url": base + "vid/640x360/m.mp4?tag=10", "bitrate": 832000, "content_type": "video/mp4"},
        {"url": base + "vid/1280x720/h.mp4?tag=10", "bitrate": 2176000, "content_type": "video/mp4"},
        {"url": base + "vid/1920x1080/x.mp4?tag=10", "bitrate": 5000000, "content_type": "video/mp4"}]}
    item = tweet._media({"media": {"all": [m]}})[0]
    assert item["url"].endswith("h.mp4?tag=10")
    assert [v["w"] for v in item["variants"]] == [480, 640, 1280]       # 1080p is over MAX_SIDE
    assert shot.source(item, 1036, 584, "contain").endswith("h.mp4?tag=10")   # a full-size cell
    assert shot.source(item, 750, 422, "contain").endswith("m.mp4?tag=10")    # a 95s video's cell, at 0.63
