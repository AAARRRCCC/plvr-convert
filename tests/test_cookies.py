"""A format's cookies reach the site as a Cookie header (TikTok's CDN 403s without
them). Nothing here reaches the network.

Run: PYTHONPATH=. .venv/Scripts/python.exe -m pytest tests
"""
from __future__ import annotations

from app import plan as planning
from app import resolve as rs

COOKIES = ('ttwid=1%7Cabc; Domain=.tiktok.com; Path=/; Secure; Expires=1828328416; '
           'tt_csrf_token=kQGz; Domain=.tiktok.com; Path=/; Secure; '
           'tt_chain_token="v4cY/q=="; Domain=.tiktok.com; Path=/; Secure')


def _tiktok() -> dict:
    return {
        "id": "7716676599034203414", "title": "t", "uploader": "u", "duration": 20,
        "extractor_key": "TikTok", "webpage_url": "https://www.tiktok.com/@u/video/7716676599034203414",
        "formats": [{
            "format_id": "h264_540p", "url": "https://v16-webapp-prime.tiktok.com/video/x.mp4",
            "protocol": "https", "ext": "mp4", "vcodec": "h264", "acodec": "aac",
            "width": 576, "height": 1024,
            "http_headers": {"User-Agent": "UA", "Referer": "https://www.tiktok.com/", "Accept-Encoding": "gzip"},
            "cookies": COOKIES,
        }],
    }


def test_cookies_become_a_header():
    f = rs.formats(_tiktok())[0]
    assert f.headers["Cookie"] == 'ttwid=1%7Cabc; tt_csrf_token=kQGz; tt_chain_token=v4cY/q=='
    assert f.headers["Referer"] == "https://www.tiktok.com/"
    assert "Accept-Encoding" not in f.headers


def test_no_cookies_no_header():
    info = _tiktok()
    del info["formats"][0]["cookies"]
    assert "Cookie" not in rs.formats(info)[0].headers


def test_ffmpeg_gets_the_cookie():
    f = rs.formats(_tiktok())[0]
    args = planning._in_args(f, None, f.url)
    hdr = args[args.index("-headers") + 1]
    assert "Cookie: ttwid=1%7Cabc; tt_csrf_token=kQGz; tt_chain_token=v4cY/q==\r\n" in hdr
