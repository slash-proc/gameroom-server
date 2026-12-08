"""Verify downloads from the watch page using the enrolled test publisher."""
import argparse
import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from aiohttp import ClientSession
from playwright.async_api import async_playwright
from tests.browser_wait import wait_for_condition

from server.app import Broadcast
from tests.publisher import NAME, enroll, publish
from tests.viewer_fixture import unlock


HEVC_TEST_DECODER = """
const NativeDecoder = window.VideoDecoder;
window.VideoDecoder = class extends NativeDecoder {
  static async isConfigSupported(config) {
    const result = await NativeDecoder.isConfigSupported(config);
    if (!result.supported && config.codec.startsWith('hev1.')) {
      window.hevcTestDecoder = true;
      return { supported: true, config };
    }
    return result;
  }
  configure(config) { if (!window.hevcTestDecoder) super.configure(config); }
  decode(chunk) { if (!window.hevcTestDecoder) super.decode(chunk); }
};
"""

QUOTA_TEST_SIGNAL = """
const quotaTestChannel = new BroadcastChannel('clip-quota-test');
quotaTestChannel.onmessage = () => {
  navigator.storage.estimate = async () => ({ usage: 8 * 1024 ** 2, quota: 8 * 1024 ** 2 });
};
"""


async def check_file(path, codec, requested, include_audio, *, max_extra=1.05):
    def probe():
        return json.loads(subprocess.check_output([
            "ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path),
        ]))

    media = await asyncio.to_thread(probe)
    tracks = {track["codec_type"]: track for track in media["streams"]}
    assert tracks["video"]["codec_name"] == codec, tracks
    if include_audio:
        assert tracks["audio"]["codec_name"] == "opus", tracks
        assert tracks["audio"]["channels"] == 2, tracks
        assert abs(float(tracks["video"]["start_time"]) - float(tracks["audio"]["start_time"])) < 0.02, tracks
        assert abs(float(tracks["video"]["duration"]) - float(tracks["audio"]["duration"])) < 0.06, tracks
    else:
        assert "audio" not in tracks, tracks
    duration = float(media["format"]["duration"])
    assert requested <= duration < requested + max_extra, duration
    for seek in ([], ["-ss", "1.1"]):
        await asyncio.to_thread(subprocess.run, [
            "ffmpeg", "-v", "error", "-xerror", *seek, "-i", str(path), "-t", "1", "-f", "null", "-",
        ], check=True)
    return round(duration, 3)


async def exercise(browser, url, password, codec, artifacts, include_audio):
    name = codec if include_audio else f"{codec}-video-only"
    check_quota = codec == "h264" and include_audio
    context = await browser.new_context(ignore_https_errors=True, viewport={"width": 1200, "height": 900})
    if codec == "hevc":
        await context.add_init_script(HEVC_TEST_DECODER)
    page = await context.new_page()
    if check_quota:
        async def watch_quota(route):
            worker = await route.fetch()
            await route.fulfill(response=worker, body=QUOTA_TEST_SIGNAL + await worker.text())
        await page.route("**/clip-worker.js", watch_quota)
    errors = []
    requests = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("request", lambda request: requests.append(request.url))
    try:
        await page.goto(url)
        await unlock(page, password)
        await page.locator("#watch").click()
        await wait_for_condition(page, "document.querySelector('#screen').classList.contains('playing') || window.hevcTestDecoder",
            timeout=15000,
        )
        assert not await page.locator("#clip-toggle").is_checked()
        assert not await page.locator("#clip-details").is_visible()
        assert not any(url.endswith("/clip-worker.js") for url in requests), requests
        assert not any(url.endswith("/keyframe") for url in requests), requests
        if codec == "hevc":
            async with page.expect_request(lambda request: request.url.endswith("/keyframe"), timeout=5000) as keyframe:
                await page.locator("#clip-toggle").check()
            assert (await keyframe.value).method == "POST"
            await wait_for_condition(page, "parseFloat(document.querySelector('#clip-buffered').textContent) > 0", timeout=5000)
        else:
            await page.locator("#clip-toggle").check()
        await wait_for_condition(page, "Number(document.querySelector('#clip-length').max) >= 3", timeout=15000,
        )
        assert "estimated" in await page.locator("#clip-storage").inner_text()
        assert await page.evaluate("""async () => {
          const root = await navigator.storage.getDirectory();
          const clips = await root.getDirectoryHandle('gameroom-clips');
          for await (const session of clips.values()) {
            for await (const file of session.keys()) if (file.startsWith('segment-')) return true;
          }
          return false;
        }""")
        assert not any(url.endswith("/mediabunny.min.mjs") for url in requests)
        assert float(await page.locator("#clip-length").input_value()).is_integer()
        await page.locator("#clip-length").fill("2.4")
        assert await page.locator("#clip-save").is_disabled()
        requested = 2
        await page.locator("#clip-length").fill(str(requested))
        async with page.expect_download(timeout=15000) as downloaded:
            await page.locator("#clip-save").click()
        path = artifacts / f"{name}.mp4"
        await (await downloaded.value).save_as(str(path))
        assert await page.evaluate("document.querySelector('#screen').classList.contains('playing') || window.hevcTestDecoder")
        await page.screenshot(path=str(artifacts / f"{name}.png"))
        if check_quota:
            presets = page.locator("#clip-presets")
            assert await presets.locator("button").all_text_contents() == [
                "5s", "10s", "20s", "30s", "60s", "5m", "10m", "Everything",
            ]
            five_seconds = presets.get_by_role("button", name="5s", exact=True)
            everything = presets.get_by_role("button", name="Everything", exact=True)
            assert await presets.get_by_role("button", name="10s", exact=True).is_disabled()
            async with page.expect_download(timeout=15000) as fixed_clip:
                await five_seconds.click(timeout=10000)
            fixed_path = artifacts / "h264-5s.mp4"
            await (await fixed_clip.value).save_as(str(fixed_path))
            await check_file(fixed_path, codec, 5, include_audio=True)

            await wait_for_condition(page, "parseFloat(document.querySelector('#clip-buffered').textContent) >= 6.5")
            available = float((await page.locator("#clip-buffered").inner_text()).split()[0])
            async with page.expect_download(timeout=15000) as all_clips:
                await everything.click()
            everything_path = artifacts / "h264-everything.mp4"
            await (await all_clips.value).save_as(str(everything_path))
            await check_file(everything_path, codec, available, include_audio=True)
            assert await page.locator("#clip-length").input_value() == str(requested)

            await page.evaluate("""() => {
              const signal = new BroadcastChannel('clip-quota-test');
              signal.postMessage('reduce');
              signal.close();
            }""")
            await wait_for_condition(page, "document.querySelector('#clip-storage').textContent.startsWith('8.4 MB / 8.4 MB')",
                                         timeout=10000)
            assert await page.locator("#clip-buffered").inner_text() == "0 s"
            assert await page.locator("#clip-save").is_disabled()
            assert await everything.is_disabled()
            assert await page.locator("#screen").evaluate("screen => screen.classList.contains('playing')")
        await page.locator("#clip-toggle").uncheck()
        await wait_for_condition(page, """async () => {
          const root = await navigator.storage.getDirectory();
          const clips = await root.getDirectoryHandle('gameroom-clips');
          for await (const name of clips.keys()) return false;
          return true;
        }""")
        assert not errors, errors
        if await page.evaluate("!!window.hevcTestDecoder"):
            print("hevc: Chromium lacks HEVC decoding. Verifying the downloaded file with FFmpeg.", flush=True)
        # On-demand keyframes arrive after the two-second request interval.
        return await check_file(path, codec, requested, include_audio, max_extra=2.15 if codec == "hevc" else 1.05)
    except Exception:
        await page.screenshot(path=str(artifacts / f"{name}-failure.png"))
        print(f"{name}: {await page.locator('#error').text_content()} / "
              f"{await page.locator('#clip-status').text_content()} / {errors}", flush=True)
        raise
    finally:
        await context.close()


async def main(codecs):
    artifacts = Path("/app/build/browser/clips")
    artifacts.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=artifacts) as temporary:
        directory = Path(temporary)
        os.environ.update(CONTROL_DIRECTORY=str(directory / "control"), DISCORD_ENABLED="false",
                          PUBLIC_URL="", TLS_ENABLED="1")
        server = await Broadcast().start("127.0.0.1", 0, directory / "tls")
        origin = f"https://localhost:{server.sockets[0].getsockname()[1]}"
        tls = ssl.create_default_context(cafile=str(directory / "tls/localhost.crt"))
        async with server, ClientSession() as session, async_playwright() as playwright:
            async with session.post(origin + "/api/admin/enrollments", json={"name": NAME}, ssl=tls, headers={
                "Authorization": f"Bearer {server.hub.admin_token}", "X-Gameroom-Admin": "1",
            }) as invitation:
                invitation.raise_for_status()
                invite = (await invitation.json())["enrollment_token"]
            device = await enroll(origin, tls, invite)
            browser = await playwright.chromium.launch(executable_path="/usr/bin/chromium", headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage"])
            try:
                cases = [(codec, True) for codec in codecs]
                if "h264" in codecs:
                    cases.append(("h264", False))
                for codec, include_audio in cases:
                    loop = asyncio.get_running_loop()
                    live = loop.create_future()
                    publisher = asyncio.create_task(publish(origin, tls, device, codec, "test-clip-pass",
                        None, directory, lambda link, password: live.set_result((link, password)), include_audio,
                        keyframes_on_request=codec == "hevc"))
                    try:
                        done, _ = await asyncio.wait((live, publisher), timeout=30, return_when=asyncio.FIRST_COMPLETED)
                        if publisher in done:
                            publisher.result()
                        link, password = live.result()
                        duration = await exercise(browser, link, password, codec, artifacts, include_audio)
                        audio_result = "with Opus" if include_audio else "video only"
                        print(f"{codec}: {duration} s MP4 ({audio_result}) verified", flush=True)
                    finally:
                        publisher.cancel()
                        with suppress(asyncio.CancelledError):
                            await publisher
                        async with asyncio.timeout(5):
                            while server.hub.devices[device["device_id"]].get("socket"):
                                await asyncio.sleep(.01)
            finally:
                await browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("codecs", nargs="*", default=("h264", "hevc", "av1"))
    asyncio.run(main(parser.parse_args().codecs))
