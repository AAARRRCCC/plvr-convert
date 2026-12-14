"""How a post's video is composed: the pieces the frame is put together from,
the ffmpeg command, and how a render is fitted to Discord's wait. Nothing
here runs ffmpeg or reaches a site.

Run: PYTHONPATH=. .venv/Scripts/python.exe -m pytest tests
"""
from __future__ import annotations

from fractions import Fraction

import pytest
from PIL import Image

from app import card, embed, shot
from app.plan import Plan


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(shot, "assert_public", lambda url: None)
    monkeypatch.setattr(shot, "_urlfor", lambda f: f.url)
    monkeypatch.setattr(embed, "_rate", {"cpu": embed.RENDER_RATE, "gpu": embed.GPU_RATE})
    monkeypatch.setattr(embed, "NVENC", "0")


def cell(x, y, w, h, radius=32, corners=(True,) * 4, master=False, fit="contain", **item) -> card.Cell:
    return card.Cell(x, y, w, h, fit, {"kind": "video", "url": f"https://v.example/{x}_{y}.mp4", **item}, radius, corners, master)


def a_shot(L: card.Layout, dur: float = 20.0, **kw) -> shot.Shot:
    p = Plan("shot", "mp4", "x.mp4", "x", 0)
    p.args = [str(dur)]
    return shot.Shot({}, L, p, **kw)


def area(rects) -> int:
    return sum(w * h for _, _, w, h in rects)


def overlap(a, b) -> bool:
    return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]


# ------------------------------------------------------------- the pieces ---

def test_the_card_around_one_cell_is_four_rectangles():
    rect = (128, 136, 1036, 584)
    still = shot._around(1196, 832, [rect])
    assert still == [(0, 0, 1196, 136), (0, 136, 128, 584), (1164, 136, 32, 584), (0, 720, 1196, 112)]
    assert area(still) + area([rect]) == 1196 * 832


def test_a_cell_that_fills_the_canvas_leaves_nothing_around_it():
    assert shot._around(1196, 674, [(0, 0, 1196, 674)]) == []


def test_two_cells_side_by_side_share_their_rows():
    cells = [(100, 200, 400, 300), (504, 200, 400, 300)]
    still = shot._around(1000, 600, cells)
    assert area(still) + area(cells) == 1000 * 600
    assert not any(overlap(a, b) for i, a in enumerate(still + cells) for b in (still + cells)[i + 1:])
    assert (500, 200, 4, 300) in still     # the gap between them


def test_cells_at_different_heights_tile_the_canvas():
    cells = [(0, 0, 598, 400), (700, 100, 300, 700), (100, 500, 500, 200)]
    still = shot._around(1196, 900, cells)
    assert area(still) + area(cells) == 1196 * 900
    assert not any(overlap(a, b) for i, a in enumerate(still + cells) for b in (still + cells)[i + 1:])


def test_a_cell_is_grown_to_even_edges():
    assert shot._even(cell(89, 95, 725, 409), 838, 582) == (88, 94, 726, 410)
    assert shot._even(cell(128, 136, 1036, 583), 1196, 832) == (128, 136, 1036, 584)
    # never past the canvas
    assert shot._even(cell(0, 0, 1196, 673), 1196, 672) == (0, 0, 1196, 672)


def test_the_rows_that_hold_a_cells_corners():
    assert shot._corner_rows(cell(0, 0, 1036, 584), 584) == [(0, 34), (550, 34)]
    # square at the top, as under a quote's text
    assert shot._corner_rows(cell(0, 0, 1036, 584, corners=(False, False, True, True)), 584) == [(550, 34)]
    assert shot._corner_rows(cell(0, 0, 1036, 584, radius=0), 584) == []
    # too short for two: one, the whole cell
    assert shot._corner_rows(cell(0, 0, 200, 60), 60) == [(0, 60)]


# -------------------------------------------------------------- the graph ---

def test_the_graph_stacks_the_card_around_the_video():
    L = card.Layout(1196, 832, {}, [], [cell(128, 136, 1036, 583, master=True)])
    parts, out, master = shot._graph(L)
    g = ";".join(parts)
    assert (out, master) == ("out", 0)
    # the card is the input after the videos, cut once into 4 pieces and 2 corner rows
    assert parts[0].startswith("[1:v]split=6")
    assert "[0:v]fps=30,scale=1036:584:" in g and "overlay" in g
    assert g.count("overlay=") == 2 and "xstack=inputs=5:layout=0_0|0_136|1164_136|0_720|128_136[out]" in g
    # nothing is blended over the whole frame
    assert "overlay=0:0:eof_action" not in g and "color=" not in g.split("pad=")[0]


def test_the_media_alone_needs_no_card():
    L = card.Layout(1196, 674, {}, [], [cell(0, 0, 1196, 674, radius=0, master=True)])
    parts, _, _ = shot._graph(L)
    assert parts == ["[0:v]fps=30,scale=1196:674:force_original_aspect_ratio=decrease:force_divisible_by=2,pad=1196:674:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,format=yuv420p[v0]",
                     "[v0]null[out]"]


def test_the_graph_runs_at_the_shots_frame_rate():
    L = card.Layout(1196, 832, {}, [], [cell(128, 136, 1036, 584, master=True)])
    parts, _, _ = shot._graph(L, Fraction(24000, 1001))
    assert "[0:v]fps=24000/1001," in ";".join(parts)


def test_the_second_video_is_the_lead_when_marked():
    L = card.Layout(1196, 1400, {}, [], [cell(128, 136, 1036, 584), cell(128, 760, 1036, 584, master=True)])
    parts, _, master = shot._graph(L)
    assert master == 1 and parts[0].startswith("[2:v]split=")


# ------------------------------------------------------------ the command ---

def test_the_card_is_the_last_input():
    L = card.Layout(1196, 1400, {}, [], [cell(128, 136, 1036, 584, master=True), cell(128, 760, 1036, 584)])
    argv = shot.command(a_shot(L), "superfast", 96)
    inputs = [argv[i + 1] for i, a in enumerate(argv) if a == "-i"]
    assert inputs == ["https://v.example/128_136.mp4", "https://v.example/128_760.mp4", "pipe:0"]
    assert argv[argv.index("-map", argv.index("-map") + 1) + 1] == "0:a?"
    assert argv[argv.index("-b:a") + 1] == "96k" and argv[argv.index("-preset") + 1] == "superfast"
    # the other video goes round until the lead ends
    assert argv.count("-stream_loop") == 1 and argv.index("-stream_loop") > argv.index("https://v.example/128_136.mp4")


def test_quick_is_ultrafast_with_cabac_and_deblocking():
    L = card.Layout(1196, 832, {}, [], [cell(128, 136, 1036, 584, master=True)])
    argv = shot.command(a_shot(L, fps=Fraction(25)), "quick")
    assert argv[argv.index("-preset") + 1] == "ultrafast" and argv[argv.index("-coder") + 1] == "cabac" and "-deblock" in argv
    assert argv[argv.index("-r") + 1] == "25"


def test_a_bitrate_is_a_ceiling_for_x264_and_the_target_too_for_the_card():
    L = card.Layout(1196, 832, {}, [], [cell(128, 136, 1036, 584, master=True)])
    argv = shot.command(a_shot(L), "quick", 96, 1200)
    assert argv[argv.index("-c:v") + 1] == "libx264" and argv[argv.index("-crf") + 1] == "21" and "-b:v" not in argv
    assert argv[argv.index("-maxrate") + 1] == "1200k" and argv[argv.index("-bufsize") + 1] == "2400k"
    argv = shot.command(a_shot(L), "nvenc-quick", 96, 1200)
    assert argv[argv.index("-c:v") + 1] == "h264_nvenc" and argv[argv.index("-preset") + 1] == "p1" and "-crf" not in argv
    assert argv[argv.index("-b:v") + 1] == argv[argv.index("-maxrate") + 1] == "1200k"
    assert shot.encoder("nvenc")[3] == "p4" and "-maxrate" not in shot.encoder("veryfast")


def test_no_video_goes_round_for_good_when_the_length_is_unknown():
    L = card.Layout(1196, 1400, {}, [], [cell(128, 136, 1036, 584, master=True), cell(128, 760, 1036, 584)])
    argv = shot.command(a_shot(L, 0))
    assert "-stream_loop" not in argv and "-t" not in argv


def test_audio_copy_requires_one_aligned_track_within_budget():
    v = dict(codec_type="video", start_time="0", duration="45")
    a = dict(codec_type="audio", codec_name="aac", profile="LC", channels=2,
             start_time="0", duration="45.01", bit_rate="96000")
    assert shot.audio_fits({"streams": [a, v]}, 45, 96)
    assert not shot.audio_fits({"streams": [a, v]}, 45, 64)
    assert not shot.audio_fits({"streams": [a, v, a]}, 45, 128)
    assert not shot.audio_fits({"streams": [a, v]}, 15, 128)
    for change in [dict(start_time="0.5"), dict(channels=6), dict(profile="HE-AAC"),
                   dict(codec_name="opus"), dict(bit_rate="N/A"), dict(duration="42")]:
        assert not shot.audio_fits({"streams": [v, dict(a, **change)]}, 45, 128)


def test_only_the_probed_whole_variant_can_copy_audio():
    c = cell(128, 136, 1036, 584, master=True)
    s = a_shot(card.Layout(1196, 832, {}, [], [c]), copy_audio_from=c.item["url"])
    argv = shot.command(s)
    assert argv[argv.index("-c:a") + 1] == "copy" and "-b:a" not in argv
    s.start = 2
    assert "-b:a" in shot.command(s)
    s.start = 0
    c.item["variants"] = [dict(url="https://v.example/smaller.mp4", w=960, h=540)]
    assert "-b:a" in shot.command(s)


def test_the_frame_rate_is_the_videos_own_up_to_30():
    assert shot.frame_rate(30, 1) == 30 and shot.frame_rate(25, 1) == 25
    assert shot.frame_rate(24000, 1001) == Fraction(24000, 1001)
    assert shot.frame_rate(60, 1) == 30 and shot.frame_rate(50, 1) == 25 and shot.frame_rate(60000, 1001) == Fraction(30000, 1001)
    assert shot.frame_rate(31, 1) == 30          # a phone's uneven 30
    assert shot.frame_rate(0, 0) == 30 and shot.frame_rate(1, 1) == 30


# ------------------------------------------------------- fitting the wait ---

W, H = 1196, 832     # a 16:9 video under a line of text: about a megapixel at 2x
MP = W * H / 1e6


def test_a_short_video_is_drawn_whole_with_the_fast_gpu_preset():
    assert embed._fit(W, H, 20) == (1.0, embed.PRESET, Fraction(30))
    assert embed._fit(W, H, 0) == (1.0, embed.PRESET, Fraction(30))
    assert embed._fit(W, H, 20, gpu=True) == (1.0, "nvenc-quick", Fraction(30))
    assert embed._fit(W, H, 0, gpu=True)[1] == "nvenc"


def test_a_longer_one_is_drawn_whole_with_the_quick_settings():
    budget = embed.RENDER_RATE * embed.RENDER_SECONDS
    # just past what the slower preset fits, and just inside what the quick ones do
    over = budget * embed.SLOWER / (MP * 30) + 1
    assert embed._fit(W, H, over) == (1.0, "quick", Fraction(30))
    assert embed._fit(W, H, budget / (MP * 30) - 1)[:2] == (1.0, "quick")
    budget = embed.GPU_RATE * embed.RENDER_SECONDS
    assert embed._fit(W, H, budget * embed.NV_SLOWER / (MP * 30) + 1, gpu=True) == (1.0, "nvenc-quick", Fraction(30))


def test_past_that_it_is_drawn_a_little_smaller():
    k, preset, rate = embed._fit(W, H, 110)
    assert embed.FAST_SCALE <= k < 1 and preset == "quick" and rate == 30
    # the work left is the budget
    assert MP * k * k * 110 * 30 == pytest.approx(embed.RENDER_RATE * embed.RENDER_SECONDS)


def test_a_video_too_long_to_compose_in_time_is_a_long_one():
    last = embed.RENDER_RATE * embed.RENDER_SECONDS / (MP * embed.FAST_SCALE ** 2 * 30)
    assert embed._fit(W, H, last - 1) is not None and embed._fit(W, H, last + 1) is None
    assert embed._fit(W, H, 600) is None and embed._fit(W, H, 600, gpu=True) is None
    # fewer frames a second take it further
    assert embed._fit(W, H, last + 20, Fraction(24)) is not None


def test_the_card_draws_a_video_whole_or_calls_it_long():
    last = embed.GPU_RATE * embed.RENDER_SECONDS / (MP * 30)
    assert embed._fit(W, H, last - 1, gpu=True) == (1.0, "nvenc-quick", Fraction(30))
    assert embed._fit(W, H, last + 1, gpu=True) is None


def test_so_is_one_whose_share_of_the_file_is_too_few_bits(monkeypatch):
    monkeypatch.setattr(embed, "_rate", {"cpu": 1e6, "gpu": 1e6})    # time is no object
    fair = embed.TARGET_MB * 8000 / (embed.FAIR_KBPS * MP + 96)
    assert embed._fit(W, H, fair - 5) is not None and embed._fit(W, H, fair + 5) is None
    # a smaller canvas needs fewer
    assert embed._fit(W // 2, H // 2, fair + 5) is not None


def test_a_compose_that_must_be_quick_always_gets_an_answer():
    assert embed._fit(W, H, 600, must=True) == (embed.MIN_SCALE, "quick", Fraction(30))
    k, preset, _ = embed._fit(W, H, 200, must=True)
    assert embed.MIN_SCALE < k < embed.FAST_SCALE and preset == "quick"
    assert embed._fit(W, H, 600, gpu=True, must=True)[1] == "nvenc-quick"


def test_composes_already_running_share_the_node():
    assert embed._fit(W, H, 110, others=1) is None and embed._fit(W, H, 110, others=1, must=True)[0] < embed._fit(W, H, 110)[0]
    assert embed._fit(W, H, 45)[1] == embed.PRESET and embed._fit(W, H, 45, others=2)[1] == "quick"


def test_the_rate_follows_the_last_renders_within_bounds():
    embed._learn(900, "quick", 5)
    assert embed.RENDER_RATE < embed._rate["cpu"] < 900 and embed._rate["gpu"] == embed.GPU_RATE
    for _ in range(20):
        embed._learn(5000, "quick", 5)
    assert embed._rate["cpu"] == embed.RENDER_RATE * embed.RATE_SPAN[1]
    for _ in range(20):
        embed._learn(10, "quick", 5)
    assert embed._rate["cpu"] == embed.RENDER_RATE * embed.RATE_SPAN[0]
    # a short compose is mostly ffmpeg starting: it says nothing
    embed._rate["cpu"] = embed.RENDER_RATE
    embed._learn(50, "quick", 1.2)
    assert embed._rate["cpu"] == embed.RENDER_RATE
    # the slower preset counts as the quick settings would have run
    embed._learn(embed.RENDER_RATE * embed.SLOWER, embed.PRESET, 5)
    assert embed._rate["cpu"] == pytest.approx(embed.RENDER_RATE)


def test_a_slow_compose_moves_the_rate_more_than_a_fast_one():
    embed._learn(embed.RENDER_RATE + 100, "quick", 5)
    up = embed._rate["cpu"] - embed.RENDER_RATE
    embed._rate["cpu"] = embed.RENDER_RATE
    embed._learn(embed.RENDER_RATE - 100, "quick", 5)
    assert embed.RENDER_RATE - embed._rate["cpu"] == pytest.approx(2 * up)


def test_the_card_has_a_rate_of_its_own():
    embed._learn(1000, "nvenc-quick", 5)
    assert embed.GPU_RATE < embed._rate["gpu"] < 1000 and embed._rate["cpu"] == embed.RENDER_RATE
    # its slower preset is taken as it ran
    embed._rate["gpu"] = embed.GPU_RATE
    embed._learn(embed.GPU_RATE, "nvenc", 5)
    assert embed._rate["gpu"] == pytest.approx(embed.GPU_RATE)


def test_the_bitrate_keeps_the_file_near_the_target():
    assert embed._rates(0) == (embed.MAXRATE_KBPS, 128)
    assert embed._rates(10) == (embed.MAXRATE_KBPS, 128)        # short: the cap, not the target
    for dur in (60, 96, 146, 300):
        video, audio = embed._rates(dur)
        assert (video + audio) * dur / 8000 == pytest.approx(embed.TARGET_MB, abs=0.1)
    # the sound takes less of a long video's bits
    assert [embed._rates(d)[1] for d in (60, 146, 300, 500)] == [128, 96, 64, 48]
    assert embed._rates(600)[0] == embed.MIN_KBPS
    # a long render's file is bigger
    video, audio = embed._rates(600, embed.LONG_MB)
    assert (video + audio) * 600 / 8000 == pytest.approx(embed.LONG_MB, abs=0.1)


def test_the_card_is_used_when_it_is_there_and_has_a_session_free(monkeypatch):
    assert not embed._gpu()
    monkeypatch.setattr(embed, "NVENC", "1")
    assert embed._gpu()
    monkeypatch.setattr(embed, "_gpu_using", embed.GPU_RENDERS)
    assert not embed._gpu()
    monkeypatch.setattr(embed, "_gpu_using", 0)
    monkeypatch.setattr(embed, "_gpu_off_until", embed.time.monotonic() + 30)       # it refused a moment ago
    assert not embed._gpu()


# ---------------------------------------------------------------- the card ---

def test_the_card_cut_from_the_poster_is_the_card_drawn_with_holes():
    L = card.Layout(400, 300, card.palette("dark"), [("box", 10, 10, 380, 280, 16, "#333333", "#111111")],
                    [cell(40, 60, 320, 180, master=True)])
    whole = card.draw(L, False)
    cut = card.punched(whole, L)
    assert cut.tobytes() == card.draw(L, True).tobytes()
    assert whole.getpixel((200, 150))[3] == 255 and cut.getpixel((200, 150))[3] == 0     # the poster is left as drawn
    small = Image.open(__import__("io").BytesIO(card.png(cut, (200, 150), 1)))
    assert small.size == (200, 150) and small.mode == "RGBA"
