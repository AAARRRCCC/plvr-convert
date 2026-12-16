"""The trimmer: its preview copy, and cuts that start on the frame picked.
Nothing here reaches the network.

Run: PYTHONPATH=. .venv/Scripts/python.exe -m pytest tests
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import main
from app import plan as planning
from app import resolve as rs


def _f(fid, h, w, vc="h264", ac="aac", proto="https", ext="mp4", url=None):
    return {"format_id": fid, "url": url or f"https://cdn.example.com/{fid}.{ext}", "protocol": proto, "ext": ext,
            "vcodec": vc, "acodec": ac, "height": h, "width": w}


def _info(*fmts) -> dict:
    return {"id": "1", "title": "t", "uploader": "u", "duration": 60, "extractor_key": "Youtube",
            "webpage_url": "https://example.com/v", "formats": list(fmts)}


VIDEO = _info(
    _f("18", 360, 640),                                   # progressive h264 360p
    _f("135", 480, 854, ac="none"),                       # h264 480p, no sound
    _f("137", 1080, 1920, ac="none"),
    _f("248", 1080, 1920, vc="vp9", ac="none", ext="webm"),
    _f("140", None, None, vc="none", ext="m4a"),
)

YOUTUBE = _info(
    *VIDEO["formats"],
    _f("231", 480, 854, ac="none", proto="m3u8_native"),
    _f("270", 1080, 1920, ac="none", proto="m3u8_native"),
    dict(_f("233", None, None, vc="none", ac=None, proto="m3u8_native"), source_preference=0),
    dict(_f("234", None, None, vc="none", ac=None, proto="m3u8_native"), source_preference=1),
)


def test_youtube_retries_with_independent_inputs_before_changing_container():
    p = planning.make(YOUTUBE, planning.normalize({}))
    assert [f.id for f in p.inputs] == ["137", "140"]
    alt, mkv = p.fallbacks
    assert alt.ext == p.ext == "mp4" and mkv.ext == "mkv"
    assert [f.id for f in alt.inputs] == ["270", "234"]
    assert "aac_adtstoasc" in alt.args and "aac_adtstoasc" not in p.args
    assert "delay_moov" in alt.args[alt.args.index("-movflags") + 1]


def test_youtube_retry_keeps_clip_and_quality_cap():
    p = planning.make(YOUTUBE, planning.normalize({"start": 83, "end": 92, "quality": "480"}))
    alt = p.fallbacks[0]
    assert [f.id for f in alt.inputs] == ["231", "234"]
    assert planning.build_inputs(alt, 83).count("83.0000") == 2
    assert alt.args[alt.args.index("-t") + 1] == "9.0000"
    assert "libx264" in alt.args and "aac_adtstoasc" not in alt.args


def test_youtube_retry_needs_both_tracks_and_does_not_apply_to_other_sites():
    video_only_hls = _info(*YOUTUBE["formats"][:-2])
    for info in (video_only_hls, dict(YOUTUBE, extractor_key="Other")):
        p = planning.make(info, planning.normalize({}))
        assert [alt.ext for alt in p.fallbacks] == ["mkv"]


@pytest.mark.parametrize("errors,expected", [
    (["Sign in to confirm you're not a bot"], None),
    (["Sign in to confirm you're not a bot"] * 2, "verification"),
    (["Private video. Sign in"], "login"),
])
def test_youtube_verification_retries_only_once(monkeypatch, errors, expected):
    calls = []

    def extract(self, url, download):
        calls.append(url)
        if len(calls) <= len(errors):
            raise rs.yt_dlp.utils.DownloadError("ERROR: [youtube] id: " + errors[len(calls) - 1])
        return VIDEO

    monkeypatch.setattr(rs.yt_dlp.YoutubeDL, "extract_info", extract)
    monkeypatch.setattr(rs.time, "sleep", lambda _: None)
    url = "https://youtu.be/example"
    if expected:
        with pytest.raises(rs.ResolveError, match=expected):
            rs._extract(url)
        assert calls == [url] * len(errors)
    else:
        assert rs._extract(url)["id"] == VIDEO["id"]
        assert calls == [url, url]


def test_youtube_audio_retry_keeps_the_requested_format():
    p = planning.make(YOUTUBE, planning.normalize({"mode": "audio", "aformat": "m4a"}))
    alt = p.fallbacks[0]
    assert alt.ext == "m4a" and alt.inputs[0].id == "234"
    assert "aac_adtstoasc" in alt.args and "-frag_duration" in alt.args
    p = planning.make(YOUTUBE, planning.normalize({"mode": "audio", "aformat": "opus"}))
    assert p.fallbacks[0].ext == "opus" and "libopus" in p.fallbacks[0].args


def test_youtube_refused_preview_returns_whole_mp4_with_audio(monkeypatch):
    async def resolve(url):
        return "k", YOUTUBE

    async def refused(f, byte_range):
        assert f.id == "18" and byte_range == "bytes=0-"
        raise main.tunnel.UpstreamRefused("the site refused the file (403)")

    async def remux(p, start):
        assert [f.id for f in p.inputs] == ["231", "234"]
        assert "aac_adtstoasc" in p.args and start is None

        async def rest():
            yield b"body"
        return main.stream.Started(b"header", rest())

    monkeypatch.setattr(rs, "resolve", resolve)
    monkeypatch.setattr(main.tunnel, "fetch", refused)
    monkeypatch.setattr(main.stream, "ffmpeg", remux)
    c = TestClient(main.app)
    payload = main.tokens.sign({"u": "https://example.com/v", "pv": 1})
    r = c.get("/api/preview/preview.mp4?t=" + payload, headers={"Range": "bytes=0-"})
    assert r.status_code == 200 and r.content == b"headerbody"
    assert r.headers["content-type"] == "video/mp4" and "content-range" not in r.headers


def test_preview_prefers_sound_then_the_size_nearest_480():
    p = planning.preview(VIDEO)
    assert p.method == "proxy" and p.src.id == "18"
    silent = _info(*[f for f in VIDEO["formats"] if f["format_id"] != "18"])
    assert planning.preview(silent).src.id == "135"


def test_preview_of_a_playlist_only_site_is_copied_whole():
    hls = _info(_f("hls-720", 720, 1280, proto="m3u8_native", url="https://cdn.example.com/720.m3u8"),
                _f("hls-360", 360, 640, proto="m3u8_native", url="https://cdn.example.com/360.m3u8"))
    p = planning.preview(hls)
    assert p.method == "ffmpeg" and p.inputs[0].id == "hls-360"
    assert p.args[p.args.index("-c") + 1] == "copy"


def test_preview_refuses_what_a_browser_cannot_play():
    with pytest.raises(rs.ResolveError):
        planning.preview(_info(_f("h", 1080, 1920, vc="hevc")))


def _args(o):
    return planning.make(VIDEO, planning.normalize(o))


def test_a_part_that_starts_late_is_reencoded():
    p = _args({"start": 5, "end": 9})
    assert p.args[p.args.index("-c:v") + 1] == "libx264"
    assert p.args[p.args.index("-c:a") + 1] == "aac"
    assert p.args[p.args.index("-t") + 1] == "4.0000"
    assert "cut exactly" in p.label
    argv = planning.build_inputs(p, 5.0)
    assert argv.count("-ss") == 2  # video and audio both start there


def test_a_part_that_only_ends_early_is_reencoded_too():
    p = _args({"end": 9})
    assert p.args[p.args.index("-c:v") + 1] == "libx264"
    assert p.args[p.args.index("-t") + 1] == "9.0000"


def test_the_whole_video_is_still_copied():
    p = _args({})
    assert p.args[p.args.index("-c:v") + 1] == "copy" and "-t" not in p.args


def test_preview_matches_the_frame_rate_before_it_wants_sound():
    v60 = _info({**_f("18", 360, 640), "fps": 30}, {**_f("298", 720, 1280, ac="none"), "fps": 60},
                {**_f("135", 480, 854, ac="none"), "fps": 30})
    assert planning.preview(v60).src.id == "298"


def test_a_webm_part_is_reencoded_as_vp9():
    p = _args({"start": 5, "vcodec": "vp9", "container": "webm"})
    assert p.ext == "webm"
    assert p.args[p.args.index("-c:v") + 1] == "libvpx-vp9"
    assert p.args[p.args.index("-c:a") + 1] == "libopus"


def test_a_muted_part_that_starts_late_is_reencoded():
    p = _args({"start": 5, "mode": "mute"})
    assert p.args[p.args.index("-c:v") + 1] == "libx264" and "-an" in p.args


def test_preview_endpoint_signs_a_link(monkeypatch):
    async def fake_resolve(url):
        return "k", VIDEO
    monkeypatch.setattr(rs, "resolve", fake_resolve)

    async def fake_rate(f):  # the site gave no frame rate: the header is read
        return 29.97
    monkeypatch.setattr(main.stream, "frame_rate", fake_rate)
    c = TestClient(main.app)
    r = c.post("/api/preview", json={"url": "https://example.com/v"})
    assert r.status_code == 200
    j = r.json()
    assert j["method"] == "proxy" and j["url"].startswith("/api/preview/preview.mp4?t=")
    assert j["fps"] == 29.97
    assert c.get("/api/preview/preview.mp4?t=nonsense").status_code == 403


def test_sound_cut_out_of_a_video_is_converted_and_an_audio_file_copied():
    tiktok = _info(_f("h264_540p", 1024, 576))
    p = planning.make(tiktok, planning.normalize({"mode": "audio", "aformat": "m4a", "start": 5}))
    assert p.args[p.args.index("-c:a") + 1] == "aac" and "converted" in p.label
    p = _args({"mode": "audio", "aformat": "m4a", "start": 5})
    assert p.args[p.args.index("-c:a") + 1] == "copy"


def test_preview_takes_a_plain_mp4_that_named_no_codec_over_a_playlist():
    x = _info(_f("hls-720", 720, 1280, proto="m3u8_native", url="https://cdn.example.com/720.m3u8"),
              _f("http-832", 480, 852, vc=None, ac=None))
    p = planning.preview(x)
    assert p.method == "proxy" and p.src.id == "http-832"
