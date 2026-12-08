"""Verify fragmented MP4 playback with WebCodecs disabled in Chromium and Firefox."""
import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import ssl
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from playwright.async_api import async_playwright
from tests.browser_wait import wait_for_condition
from websockets.asyncio.client import connect

from server.app import Broadcast
from tests.publisher import monitor_media
from tests.presenter_fixture import grant_headers, local_device
from tests.media import demo_packets, source_info
from tests.viewer_fixture import PASSWORD, unlock

async def message(socket, kind, value, field):
    async with asyncio.timeout(15):
        while True:
            data = json.loads(await socket.recv())
            if data.get("type") == kind and data.get(field) == value:
                return data


@asynccontextmanager
async def capture(control, address, tls, device, directory, include_audio, *, width=320, height=180):
    await control.send(json.dumps({"type": "action", "action": "start", "stream_password": PASSWORD}))
    command = await message(control, "command", "start", "action")
    uri = f'{address}/ingest/{command["room_id"]}'
    async with connect(uri, ssl=tls, proxy=None, additional_headers=await grant_headers(uri, tls, device)) as ingest:
        keyframes = asyncio.Event()

        async def send():
            await ingest.send(source_info("Native playback validation", width, height, 30))
            async for record in demo_packets(width, height, 30, work=directory, include_audio=include_audio,
                                             keyframe_requests=keyframes):
                await ingest.send(record)

        tasks = [asyncio.create_task(send()), asyncio.create_task(monitor_media(ingest, keyframes))]
        try:
            state = await message(control, "state", "live", "status")
            yield state["watch_url"]
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def playback_page(browser, control, address, tls, device, directory):
    context = await browser.new_context(ignore_https_errors=True, viewport={"width": 844, "height": 390}, has_touch=True)
    await context.add_init_script("""(() => {
      window.VideoDecoder = window.AudioDecoder = undefined;
      const Socket = window.WebSocket;
      window.WebSocket = class extends Socket {
        constructor(...args) { super(...args); window.viewerSocket = this; }
      };
    })()""")
    page = await context.new_page()
    errors = []
    requests = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("request", lambda request: requests.append(request.url))
    video = page.locator("#native-video")
    try:
        async with capture(control, address, tls, device, directory, True) as watch_url:
            await page.goto(watch_url)
            await unlock(page)
            await page.locator("#watch").click()
            await wait_for_condition(page, """() => {
              const video = document.querySelector('#native-video');
              return video.videoWidth === 320 && video.videoHeight === 180 && video.currentTime > 0.4;
            }""", timeout=15000)
            assert await page.locator("#video").is_hidden()
            await page.evaluate("window.originalViewerSocket = window.viewerSocket")
            assert await page.locator("#playback-fps").is_disabled()
            if await page.locator("#stage-controls-toggle").is_visible():
                await page.locator("#stage-controls-toggle").click()
            await page.locator("#sound").click()
            await wait_for_condition(page, "!document.querySelector('#native-video').muted")
            tone = await asyncio.wait_for(video.evaluate("""async video => {
              const context = new AudioContext();
              const analyser = context.createAnalyser();
              context.createMediaElementSource(video).connect(analyser).connect(context.destination);
              await context.resume();
              await new Promise(resolve => setTimeout(resolve, 750));
              const data = new Float32Array(analyser.fftSize);
              analyser.getFloatTimeDomainData(data);
              return Math.sqrt(data.reduce((sum, sample) => sum + sample ** 2, 0) / data.length);
            }"""), 8)
            assert tone > 0.025, tone
            assert any(url.endswith("/keyframe") for url in requests), "Request a fresh keyframe on a long GOP"
            await control.send('{"type":"action","action":"stop"}')
            await page.get_by_text("Source offline", exact=True).wait_for(timeout=5000)
            assert await video.is_hidden()
        await page.set_viewport_size({"width": 390, "height": 844})
        async with capture(control, address, tls, device, directory, False, width=180, height=320) as restart_url:
            assert restart_url == watch_url
            await wait_for_condition(page, "document.querySelector('#native-video').currentTime > 0.4", timeout=15000)
            assert await page.locator("#picture-size").text_content() == "180 × 320"
            bounds = await page.locator("#screen").bounding_box()
            assert abs(bounds["width"] - bounds["height"] * 9 / 16) < 1, bounds
            assert await page.evaluate("window.viewerSocket === window.originalViewerSocket")
            assert await page.locator("#error").is_hidden(), await page.locator("#error").text_content()
            assert not errors, errors
        return {"audio_rms": tone, "same_room": True, "same_socket": True, "video_only": True}
    except Exception:
        print(await page.locator("#error").text_content(), await video.evaluate("""video => ({
          error: video.error?.message, ready: video.readyState, currentTime: video.currentTime, width: video.videoWidth,
          buffered: Array.from({length: video.buffered.length}, (_, i) => [video.buffered.start(i), video.buffered.end(i)])
        })"""), errors, flush=True)
        raise
    finally:
        await context.close()


async def main(name):
    artifacts = Path("/app/build/browser/native-playback")
    artifacts.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=artifacts) as temporary:
        directory = Path(temporary)
        os.environ.update(CONTROL_DIRECTORY=str(directory / "control"), DISCORD_ENABLED="false", PUBLIC_URL="")
        server = await Broadcast().start("127.0.0.1", 0, directory / "tls")
        address = f"wss://localhost:{server.sockets[0].getsockname()[1]}"
        device = local_device(server.hub, address.replace("wss:", "https:"), name="Native playback fixture")
        tls = ssl.create_default_context(cafile=str(directory / "tls" / "localhost.crt"))
        uri = address + "/control"
        headers = await grant_headers(uri, tls, device)
        async with server, async_playwright() as playwright, connect(uri, ssl=tls, proxy=None, additional_headers=headers) as control:
            await control.send(json.dumps({"type": "hello", "protocol_version": 2}))
            if name == "firefox":
                browser = await playwright.firefox.launch(firefox_user_prefs={
                    "media.autoplay.default": 0,
                    "media.autoplay.block-webaudio": False,
                })
            else:
                browser = await playwright.chromium.launch(executable_path="/usr/bin/chromium",
                    args=["--no-sandbox", "--disable-dev-shm-usage", "--autoplay-policy=no-user-gesture-required"])
            try:
                results = await playback_page(browser, control, address, tls, device, directory)
                print(json.dumps({"browser": name, **results}), flush=True)
            finally:
                await browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("browser", choices=("chromium", "firefox"), default="chromium", nargs="?")
    asyncio.run(main(parser.parse_args().browser))
