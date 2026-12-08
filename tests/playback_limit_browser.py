"""Exercise independent playback limits with real H.264/Opus and WebCodecs.

Runs an isolated ephemeral-port server/source; never uses a Sunshine machine.
Run with the Compose browser service, with current web/server source mounted.
"""
import asyncio
import contextlib
import json
import os
from pathlib import Path
import ssl
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from playwright.async_api import async_playwright
from tests.browser_wait import wait_for_condition
from websockets.asyncio.client import connect

from server.app import Broadcast
from tests.presenter_fixture import grant_headers
from tests.media import demo_packets, source_info


INSTRUMENT = """
window.__fpsStats = {inputs: 0, outputs: 0, draws: 0, audio: 0, openFrames: 0, maxOpenFrames: 0};
const NativeVideoDecoder = window.VideoDecoder;
window.VideoDecoder = class extends NativeVideoDecoder {
  constructor(options) {
    super({...options, output(frame) {
      const stats = window.__fpsStats;
      stats.outputs++; stats.openFrames++;
      stats.maxOpenFrames = Math.max(stats.maxOpenFrames, stats.openFrames);
      const close = frame.close.bind(frame);
      let closed = false;
      frame.close = () => { if (!closed) { closed = true; stats.openFrames--; } close(); };
      options.output(frame);
    }});
  }
  decode(chunk) { window.__fpsStats.inputs++; super.decode(chunk); }
  get decodeQueueSize() {
    return window.__fpsSocket === window.__overloadedSocket ? 100 : super.decodeQueueSize;
  }
};
const NativeAudioDecoder = window.AudioDecoder;
window.AudioDecoder = class extends NativeAudioDecoder {
  constructor(options) {
    super({...options, output(frame) { window.__fpsStats.audio++; options.output(frame); }});
  }
};
const createGain = AudioContext.prototype.createGain;
AudioContext.prototype.createGain = function(...args) {
  const gain = createGain.apply(this, args);
  window.__playbackGain = gain;
  return gain;
};
const draw = CanvasRenderingContext2D.prototype.drawImage;
CanvasRenderingContext2D.prototype.drawImage = function(...args) {
  if (args[0] instanceof VideoFrame) window.__fpsStats.draws++;
  return draw.apply(this, args);
};
const NativeWebSocket = window.WebSocket;
window.WebSocket = class extends NativeWebSocket {
  constructor(...args) { super(...args); window.__fpsSocket = this; }
};
"""


async def publish(uri, certificate, device, fps=60, *, width=320, height=180):
    tls = ssl.create_default_context(cafile=str(certificate))
    async with connect(uri, ssl=tls, proxy=None, compression=None,
                       additional_headers=await grant_headers(uri, tls, device)) as socket:
        await socket.send(source_info('Playback limit validation', width, height, fps))
        async for record in demo_packets(width, height, fps):
            await socket.send(record)


async def snapshot(page):
    return await page.evaluate('({...window.__fpsStats})')


async def measure(pages, seconds=3):
    before = await asyncio.gather(*(snapshot(page) for page in pages))
    await asyncio.sleep(seconds)
    after = await asyncio.gather(*(snapshot(page) for page in pages))
    return [{key: end[key] - start[key] for key in ('inputs', 'outputs', 'draws', 'audio')}
            for start, end in zip(before, after)]


async def check_auto_rate(browser, watch_url):
    from tests.viewer_fixture import unlock

    report = {}
    cases = (
        ('desktop_unknown', False, [7, 23], 120),
        ('desktop_90hz', False, [1000 / 90], 90),
        ('mobile_unknown', True, [7, 23], 60),
        ('mobile_120hz', True, [1000 / 120], 120),
    )
    for label, mobile, intervals, expected in cases:
        context = await browser.new_context(ignore_https_errors=True, is_mobile=mobile, has_touch=mobile)
        try:
            await context.add_init_script(INSTRUMENT)
            await context.add_init_script(f"""(() => {{
              const intervals = {json.dumps(intervals)};
              const schedule = window.setTimeout.bind(window);
              let time = 0, index = 0;
              window.requestAnimationFrame = callback => schedule(() => {{
                time += intervals[index++ % intervals.length];
                callback(time);
              }}, 4);
              window.cancelAnimationFrame = id => clearTimeout(id);
              window.setTimeout = (callback, delay, ...args) => {{
                if (callback.name === 'renderFrame' && window.__lateRenderFrames > 0) {{
                  window.__lateRenderFrames--;
                  delay += 80;
                }}
                return schedule(callback, delay, ...args);
              }};
            }})()""")
            page = await context.new_page()
            await page.goto(watch_url, wait_until='networkidle')
            await unlock(page)
            assert await page.locator('#playback-fps').input_value() == 'auto'
            await page.locator('#watch').click()
            await page.locator('#screen.playing').wait_for()
            await asyncio.sleep(0.5)
            measured, = await measure([page], 1.5)
            report[label] = measured
            assert abs(measured['draws'] / 1.5 - expected) < 12, (label, measured)
            assert measured['inputs'] > 140 and measured['audio'] > 110, (label, measured)
            if label == 'desktop_unknown':
                await page.evaluate('window.__autoSocket = window.__fpsSocket; window.__lateRenderFrames = 8')
                await asyncio.sleep(0.5)
                fallback, = await measure([page], 1.5)
                report['fallback'] = fallback
                assert 52 < fallback['draws'] / 1.5 < 68, fallback
                assert fallback['inputs'] > 140 and fallback['audio'] > 110, fallback
                assert await page.evaluate('window.__fpsSocket === window.__autoSocket')
        finally:
            await context.close()
    return report


async def measure_tone(page):
    return await page.evaluate("""async () => {
      const gain = window.__playbackGain;
      const analyser = gain.context.createAnalyser();
      analyser.fftSize = 32768;
      gain.connect(analyser);
      try {
        await new Promise(resolve => setTimeout(resolve, 750));
        const samples = new Float32Array(analyser.fftSize);
        analyser.getFloatTimeDomainData(samples);
        const count = gain.context.sampleRate / 2;
        const step = 2 * Math.PI * 440 / gain.context.sampleRate;
        let energy = 0, real = 0, imaginary = 0;
        for (let i = 0; i < count; i++) {
          const sample = samples[samples.length - count + i];
          energy += sample * sample;
          real += sample * Math.cos(i * step);
          imaginary += sample * Math.sin(i * step);
        }
        return {rms: Math.sqrt(energy / count), tonePower: 2 * (real ** 2 + imaginary ** 2) / (count * energy)};
      } finally {
        gain.disconnect(analyser);
      }
    }""")


async def main():
    from tests.viewer_fixture import create_room, unlock
    directory = Path('/app/build/browser/playback-limit')
    directory.mkdir(parents=True, exist_ok=True)
    os.environ.update(CONTROL_DIRECTORY=str(directory / 'control'), DISCORD_ENABLED='false')
    application = Broadcast()
    server = await application.start('127.0.0.1', 0, directory / 'tls')
    port = server.sockets[0].getsockname()[1]
    room, token = await create_room(server, f'https://localhost:{port}')
    application = room['broadcast']
    errors = []
    async with server:
        publisher = asyncio.create_task(publish(f'wss://localhost:{port}/ingest/{room["id"]}', directory / 'tls/localhost.crt', token))
        try:
            while application.info is None:
                if publisher.done():
                    publisher.result()
                await asyncio.sleep(0.01)
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(executable_path='/usr/bin/chromium', headless=True,
                    args=['--no-sandbox', '--disable-dev-shm-usage', '--autoplay-policy=no-user-gesture-required'])
                contexts = [await browser.new_context(ignore_https_errors=True, viewport={'width': 1440, 'height': 1120}) for _ in range(2)]
                pages = []
                for context in contexts:
                    await context.add_init_script(INSTRUMENT)
                    page = await context.new_page()
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    await page.goto(room['watch_url'], wait_until='networkidle')
                    await unlock(page)
                    pages.append(page)
                await pages[0].locator('#playback-fps').select_option('30')
                for page in pages:
                    await page.locator('#watch').click()
                    await wait_for_condition(page, "document.getElementById('screen').classList.contains('playing')", timeout=20000)
                    await page.locator('#sound').click()
                await asyncio.sleep(1)
                limited, full = await measure(pages)
                assert 0.4 < limited['draws'] / full['draws'] < 0.65, (limited, full)
                assert 0.9 < limited['inputs'] / full['inputs'] < 1.1, (limited, full)
                assert limited['audio'] > 200 and full['audio'] > 200, (limited, full)
                assert full['draws'] > 140, full
                tone = await measure_tone(pages[0])
                assert tone['rms'] > 0.04 and tone['tonePower'] > 0.9, tone
                # Choosing Source takes effect without a new WebSocket or audio restart.
                await pages[0].locator('#playback-fps').select_option('0')
                await asyncio.sleep(0.3)
                unlimited, _ = await measure(pages)
                assert unlimited['draws'] > limited['draws'] * 1.7, (limited, unlimited)
                # Playback recovers after a main-thread stall rather than
                # rejecting every subsequent frame as permanently late.
                await pages[0].evaluate('() => { const end = performance.now() + 250; while (performance.now() < end) {} }')
                recovered, _ = await measure(pages, 1)
                assert recovered['draws'] > 35, recovered
                # Sustained decoder backlog closes only this viewer. Rejoining
                # goes through the normal keyframe gate and resumes rendering.
                await pages[0].evaluate('window.__overloadedSocket = window.__fpsSocket')
                await wait_for_condition(pages[0], """
                    window.__fpsSocket !== window.__overloadedSocket &&
                    document.getElementById('screen').classList.contains('playing')
                """, timeout=10000)
                assert await pages[1].locator('#screen').evaluate("screen => screen.classList.contains('playing')")
                # Another browser context keeps its own preference.
                assert await pages[1].locator('#playback-fps').input_value() == 'auto'
                await pages[0].locator('#playback-fps').select_option('30')
                await pages[0].reload(wait_until='networkidle')
                assert await pages[0].locator('#playback-fps').input_value() == '30'
                await pages[0].locator('#watch').click()
                await wait_for_condition(pages[0], "document.getElementById('screen').classList.contains('playing')", timeout=20000)
                # Real decoded surfaces are released as frames are skipped/rendered.
                stats = await asyncio.gather(*(snapshot(page) for page in pages))
                assert all(item['maxOpenFrames'] <= 17 for item in stats), stats
                await pages[0].screenshot(path=str(directory / 'player.png'), full_page=True)
                for page in pages:
                    assert await page.locator('#error').is_hidden(), await page.locator('#error').text_content()
                    await page.locator('#pause').click()
                    assert (await snapshot(page))['openFrames'] == 0
                await pages[0].locator('#watch').click()
                await wait_for_condition(pages[0], "document.getElementById('screen').classList.contains('playing')", timeout=20000)
                # A stalled connection gets the same bounded recovery as a
                # decoder backlog. The retry requests a fresh keyframe.
                await pages[0].evaluate('window.__stalledSocket = window.__fpsSocket; window.__stalledSocket.onclose({code: 1013})')
                await wait_for_condition(pages[0], """
                    window.__fpsSocket !== window.__stalledSocket &&
                    document.getElementById('screen').classList.contains('playing')
                """, timeout=10000)
                await pages[0].evaluate('window.__fpsSocket.onclose({code: 1013})')
                assert await pages[0].locator('#error').text_content() == 'Connection stalled'
                assert not errors, errors
                high_room, high_token = await create_room(server, f'https://localhost:{port}')
                high_publisher = asyncio.create_task(publish(f'wss://localhost:{port}/ingest/{high_room["id"]}',
                                                             directory / 'tls/localhost.crt', high_token, fps=120))
                try:
                    async with asyncio.timeout(10):
                        while high_room['broadcast'].info is None:
                            if high_publisher.done():
                                high_publisher.result()
                            await asyncio.sleep(0.01)
                    automatic = await check_auto_rate(browser, high_room['watch_url'])
                finally:
                    high_publisher.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await high_publisher
                result = {'source_fps': 60, 'limited_30': limited, 'source': full, 'live_440_hz_tone': tone,
                          'switched_to_source': unlimited, 'independent_viewers': True,
                          'recovered_after_stall': recovered, 'decoder_backlog_rejoined': True, 'laggard_reconnect_message': True,
                          'preference_persists': True, 'decoded_frames_released': True, 'auto_playback': automatic,
                          'page_errors': errors}
                (directory / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
                print(json.dumps(result, indent=2), flush=True)
                await browser.close()
        finally:
            publisher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await publisher


if __name__ == '__main__':
    asyncio.run(main())
