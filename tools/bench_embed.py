"""Offline AYS timings. Run with the dev dependencies and ffmpeg installed.

    python tools/bench_embed.py

Set NVENC=1 to exercise hardware encoding. Put a different checkout on
PYTHONPATH to run the same workload against its app package.
"""
import asyncio
import logging
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse

root = Path(__file__).resolve().parents[1]
sys.path.extend([str(root), str(root / "tests")])
from app import embed, flags, shot
from test_embed_links import post
from test_embed_scale import Live


async def measure(url):
    # The fake CDN address identifies immutable media for revalidation. Map
    # every read to the local fixture before ffmpeg sees it.
    media = "https://video.twimg.com/benchmark/clip.mp4"

    async def fetch(tid, f):
        item = dict(kind="video", url=media, w=1280, h=720, duration=45, poster=None)
        return post(int(tid), media=[] if tid == "5" else [item])

    # Only the synthetic clip on this process's loopback socket is an input.
    def local_only(value):
        if value != media:
            raise ValueError(value)

    embed._post = fetch
    shot.assert_public = local_only
    shot._urlfor = lambda f: url
    shot.PROTOCOLS.extend(["-user_agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"])
    embed._slots = asyncio.Semaphore(4)
    normal = flags.Flags()
    await embed.render("5", normal)  # warm the fonts

    async def timed(tid, f):
        start = time.perf_counter()
        await embed.render(tid, f)
        return round((time.perf_counter() - start) * 1000, 1)

    for label, opts in [("media only", flags.Flags(media=True)), ("full card", normal), ("expired unchanged card", normal)]:
        times = []
        for _ in range(5):
            name = embed._name("6", opts)
            for p in embed.DIR.glob(f"{name}.*"):
                if label == "expired unchanged card":
                    old = time.time() - embed.RENDER_TTL - 30
                    os.utime(p, (old, old))
                else:
                    p.unlink()
            embed._rate.update(cpu=embed.RENDER_RATE, gpu=embed.GPU_RATE)
            times.append(await timed("6", opts))
        print(label, statistics.median(times), "ms", times, flush=True)

    times = []
    for _ in range(3):
        # Force the long queue without needing four ten-minute fixtures.
        embed._rate.update(cpu=10, gpu=10)
        jobs = [embed.render(str(i), normal) for i in range(1, 5)]
        async with asyncio.timeout(10):
            while not embed._long_slot.locked():
                await asyncio.sleep(.01)
        await asyncio.sleep(.15)
        times.append(await timed("5", normal))
        await asyncio.gather(*jobs)
    print("PNG behind four long renders", statistics.median(times), "ms", times)


def main():
    print(embed.__file__, flush=True)
    logging.getLogger().setLevel(logging.WARNING)
    with tempfile.TemporaryDirectory() as tmp:
        clip = Path(tmp) / "clip.mp4"
        embed.DIR = Path(tmp) / "renders"
        embed.DIR.mkdir()
        embed.GIF_DIR = Path(tmp) / "gifs"
        subprocess.run([shot.FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30",
                        "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=48000", "-t", "45",
                        "-c:v", "libx264", "-preset", "veryfast", "-b:v", "2100k", "-maxrate", "2150k",
                        "-bufsize", "4200k", "-g", "90", "-c:a", "aac", "-movflags", "+faststart", str(clip)], check=True)
        app = FastAPI()

        @app.get("/clip.mp4")
        def source():
            return FileResponse(clip)

        with Live(app) as server:
            asyncio.run(measure(server.url + "/clip.mp4"))


if __name__ == "__main__":
    main()
