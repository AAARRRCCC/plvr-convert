"""Stream copying a lone media-only video, with the probe and ffmpeg offline."""
import asyncio
from fractions import Fraction
from pathlib import Path

import pytest

from app import embed, flags, shot
from test_embed_links import post


def video(**kw):
    item = dict(kind="video", url="https://v.example/test.mp4", duration=45, w=1280, h=720)
    return embed._make(post(1, media=[item]), flags.Flags(**kw))


def probe():
    return {"streams": [dict(codec_type="video", codec_name="h264", pix_fmt="yuv420p", width=1280,
                             height=720, avg_frame_rate="30000/1001"), dict(codec_type="audio", codec_name="aac")],
            "format": {"duration": "45.01", "size": "12000000"}}


def test_only_whole_bare_videos_can_skip_composition():
    s = video(media=True)
    assert s.cells[0].h + 1 == s.layout.height
    assert embed._bare_video(s, 45)
    assert not embed._bare_video(video(), 45)
    assert not embed._bare_video(video(media=True, start=5), 40)
    assert not embed._bare_video(video(media=True, end=10), 10)
    s.layout.ops.append(("image", "second"))
    assert not embed._bare_video(s, 45)


@pytest.mark.parametrize("change", [dict(codec_name="hevc"), dict(pix_fmt="yuv420p10le"),
                                    dict(height=1200), dict(avg_frame_rate="60/1"), dict(avg_frame_rate="0/0"),
                                    dict(side_data_list=[{"rotation": 90}]), dict(sample_aspect_ratio="4:3")])
def test_incompatible_tracks_use_the_encoder(change):
    data = probe()
    data["streams"][0].update(change)
    assert not embed._can_copy(data, video(media=True).cells[0], 16_000_000)


def test_copy_requires_a_known_size_duration_and_compatible_audio():
    c = video(media=True).cells[0]
    data = probe()
    assert embed._can_copy(data, c, 16_000_000)
    assert not embed._can_copy(data, c, 10_000_000)
    assert not embed._can_copy({}, c, 16_000_000)
    data["streams"][1]["codec_name"] = "opus"
    assert not embed._can_copy(data, c, 16_000_000)
    c.item["mute"] = True
    assert embed._can_copy(data, c, 16_000_000)
    data["format"]["duration"] = "46"
    assert not embed._can_copy(data, c, 16_000_000)


@pytest.mark.parametrize("mute,success", [(True, True), (False, True), (False, False)])
def test_remux_publishes_only_complete_files_or_falls_back(monkeypatch, tmp_path, mute, success):
    s = video(media=True)
    s.cells[0].item["mute"] = mute
    dest = tmp_path / "bare.mp4"
    calls = []

    async def read(item):
        return probe()

    async def run(*argv, **kwargs):
        calls.append(argv)

        class Process:
            returncode = 0 if success else 1

            async def wait(self):
                if "-i" in argv and "-fs" in argv:
                    assert not dest.exists()
                    Path(argv[-1]).write_bytes(b"copied" if success else b"partial")
                return self.returncode
        return Process()

    async def compose(s, path, drawing, dur, rate, long, gpu):
        assert not success and not path.exists() and not path.with_suffix(".copy.mp4").exists()
        assert rate == Fraction(30000, 1001)
        path.write_bytes(b"encoded")

    monkeypatch.setattr(embed, "_whole", set())
    monkeypatch.setattr(embed, "_compose", compose)
    monkeypatch.setattr(shot, "probe_video", read)
    monkeypatch.setattr(shot, "_urlfor", lambda f: "http://127.0.0.1:8081/in/test")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", run)
    asyncio.run(embed._mp4(s, dest, None))
    assert len(calls) == (1 if success else 2)
    argv = calls[0]
    assert "copy" in argv and "+faststart" in argv and "-filter_complex" not in argv
    assert ("0:a:0?" in argv) == (not mute)
    assert argv[argv.index("-i") + 1] == "http://127.0.0.1:8081/in/test"
    assert "-protocol_whitelist" in argv
    assert dest.read_bytes() == (b"copied" if success else b"encoded")
