"""Verify AV1 through the production WASM/player, without changing the live relay.

Run with the Compose browser service. Without --url this starts an isolated
HTTPS/WSS server and a generated AV1 source inside the same container.
"""
import argparse
import asyncio
import contextlib
import json
import os
from pathlib import Path
import ssl
import struct
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from playwright.async_api import async_playwright
from tests.browser_wait import wait_for_condition
from websockets.asyncio.client import connect

from tests.presenter_fixture import grant_headers
from tests.media import packet, source_info
from server.app import Broadcast


def generate(directory):
    path = directory / 'generated-av1.ivf'
    subprocess.run([
        'ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc2=size=320x180:rate=30',
        '-frames:v', '30', '-pix_fmt', 'yuv420p', '-c:v', 'libaom-av1', '-cpu-used', '8',
        '-threads', '2', '-lag-in-frames', '0', '-g', '15', '-f', 'ivf', str(path),
    ], check=True)
    metadata = json.loads(subprocess.check_output([
        'ffprobe', '-v', 'error', '-select_streams', 'v', '-show_entries', 'frame=key_frame',
        '-of', 'json', str(path),
    ]))['frames']
    data = path.read_bytes()
    frames, offset = [], 32
    while offset < len(data):
        size = struct.unpack_from('<I', data, offset)[0]
        frames.append(data[offset + 12:offset + 12 + size])
        offset += 12 + size
    if len(frames) != len(metadata):
        raise ValueError('AV1 packet/frame count mismatch')
    return list(zip(frames, [bool(frame['key_frame']) for frame in metadata]))


async def publish(uri, certificate, frames, device):
    context = ssl.create_default_context(cafile=str(certificate))
    async with connect(uri, ssl=context, proxy=None,
                       additional_headers=await grant_headers(uri, context, device),
                       compression=None) as websocket:
        await websocket.send(source_info('Generated AV1 validation', 320, 180, 30, 'av1', 60000))
        sequence = 0
        start = asyncio.get_running_loop().time()
        while True:
            for frame, key in frames:
                timestamp = round(sequence * 1_000_000 / 30)
                await asyncio.sleep(max(0, start + timestamp / 1e6 - asyncio.get_running_loop().time()))
                await websocket.send(packet(1, frame, timestamp, 33333, sequence, key, codec=3))
                sequence += 1


async def exercise(browser_name, url, directory, *, test_fallback=False):
    errors = []
    async with async_playwright() as playwright:
        launch = dict(headless=True)
        if browser_name == 'chromium':
            launch.update(executable_path='/usr/bin/chromium', args=['--no-sandbox', '--disable-dev-shm-usage'])
        else:
            launch['firefox_user_prefs'] = {'media.autoplay.default': 0, 'media.autoplay.block-webaudio': False}
        browser = await getattr(playwright, browser_name).launch(**launch)
        context = await browser.new_context(ignore_https_errors=True, viewport={'width': 1440, 'height': 1120})
        await context.add_init_script('''
            const NativeAudioContext = window.AudioContext;
            window.AudioContext = new Proxy(NativeAudioContext, {
              construct(target, args) {
                const context = Reflect.construct(target, args);
                window.__av1TestAudioContext = context;
                return context;
              }
            });
        ''')
        if test_fallback:
            await context.add_init_script('''
                const NativeVideoDecoder = window.VideoDecoder;
                window.__av1Modes = [];
                window.VideoDecoder = class extends NativeVideoDecoder {
                  constructor(options) {
                    super(options);
                    window.__av1FailDecoder = () => options.error(new DOMException('Simulated decode failure', 'EncodingError'));
                  }
                  configure(config) {
                    window.__av1Modes.push(config.hardwareAcceleration);
                    super.configure(config);
                  }
                };
            ''')
        page = await context.new_page()
        if os.environ.get('PLAYER_JS_OVERRIDE'):
            script = Path(os.environ['PLAYER_JS_OVERRIDE']).read_text()
            await page.route('**/player.js', lambda route: route.fulfill(status=200, content_type='text/javascript', body=script))
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.on('console', lambda message: print(f'{browser_name} console {message.type}: {message.text}', flush=True) if message.type in ('error', 'warning') else None)
        sockets = []
        page.on('websocket', lambda socket: sockets.append(socket.url))
        await page.goto(url, wait_until='networkidle')
        if await page.locator('#password-form').is_visible():
            from tests.viewer_fixture import unlock, PASSWORD
            await unlock(page, os.environ.get('STREAM_PASSWORD') or PASSWORD)
        if await page.locator('#viewer-name').is_visible():
            await page.locator('#viewer-name').fill('AV1 test viewer')
        capabilities = await page.evaluate('''async () => ({
          videoDecoder: !!window.VideoDecoder,
          audioDecoder: !!window.AudioDecoder,
          av1: window.VideoDecoder ? (await VideoDecoder.isConfigSupported({codec: 'av01.0.13M.08'})).supported : false,
          hevc: window.VideoDecoder ? (await VideoDecoder.isConfigSupported({codec: 'hev1.1.6.L156.90'})).supported : false,
          userAgent: navigator.userAgent
        })''')
        print(json.dumps({'browser': browser_name, 'capabilities': capabilities}), flush=True)
        await page.locator('#watch').click()
        try:
            await wait_for_condition(page, "document.getElementById('screen').classList.contains('playing')", timeout=20000)
        except Exception:
            await page.screenshot(path=str(directory / f'{browser_name}-failure.png'), full_page=True)
            print(json.dumps({'browser': browser_name, 'error': await page.locator('#error').text_content(), 'page_errors': errors,
                              'sockets': sockets, 'waiting': await page.locator('#waiting').inner_text(),
                              'status': await page.locator('#playback-status').inner_text(),
                              'audioState': await page.evaluate('window.__av1TestAudioContext?.state')}), flush=True)
            raise
        await page.wait_for_timeout(1200)
        before = await page.evaluate("document.getElementById('video').toDataURL()")
        await page.wait_for_timeout(350)
        after = await page.evaluate("document.getElementById('video').toDataURL()")
        if before == after:
            raise AssertionError('Decoded AV1 picture is not changing')
        if not await page.locator('#error').is_hidden():
            raise AssertionError(await page.locator('#error').inner_text())
        if errors:
            raise AssertionError(errors)
        if test_fallback:
            assert await page.evaluate('window.__av1Modes') == ['no-preference']
            await page.evaluate('window.__av1FailDecoder()')
            await wait_for_condition(page, """
                window.__av1Modes.length === 2 &&
                document.getElementById('screen').classList.contains('playing')
            """, timeout=10000)
            assert await page.evaluate('window.__av1Modes') == ['no-preference', 'prefer-software']
            assert len(sockets) == 2, sockets
            before = await page.evaluate("document.getElementById('video').toDataURL()")
            await page.wait_for_timeout(350)
            after = await page.evaluate("document.getElementById('video').toDataURL()")
            assert before != after, 'Video stopped advancing after the AV1 fallback'
            assert await page.locator('#error').is_hidden(), await page.locator('#error').text_content()
        await wait_for_condition(page, "document.getElementById('viewer-count').textContent === '1'")
        result = {
            'browser': browser_name, 'capabilities': capabilities,
            'changing_decoded_video': True, 'decoded_size': await page.locator('#picture-size').inner_text(),
            'playback': await page.locator('#playback-status').inner_text(),
            'source': await page.locator('#source-status').inner_text(), 'page_errors': errors,
        }
        await page.screenshot(path=str(directory / f'{browser_name}-av1.png'), full_page=True)
        if test_fallback:
            await page.evaluate('window.__av1FailDecoder()')
            await page.locator('#error').wait_for(state='visible')
            assert await page.locator('#error').text_content() == 'AV1 decoder: Simulated decode failure'
            await page.wait_for_timeout(350)
            assert len(sockets) == 2, 'The software decoder failure must not trigger another retry'
            assert not errors, errors
            result['av1_software_fallback'] = True
        (directory / f'{browser_name}-result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(json.dumps(result, indent=2), flush=True)
        await browser.close()


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--browser', choices=('chromium', 'firefox'), default='chromium')
    parser.add_argument('--url')
    args = parser.parse_args()
    directory = Path('/app/build/browser/av1') / ('live' if args.url else 'generated')
    directory.mkdir(parents=True, exist_ok=True)
    if args.url:
        await exercise(args.browser, args.url, directory)
        return
    frames = await asyncio.to_thread(generate, directory)
    application = Broadcast()
    server = await application.start('127.0.0.1', 0, directory / 'tls')
    port = server.sockets[0].getsockname()[1]
    from tests.viewer_fixture import create_room
    room, token = await create_room(server, f'https://localhost:{port}')
    application = room['broadcast']
    async with server:
        publisher = asyncio.create_task(publish(f'wss://localhost:{port}/ingest/{room["id"]}', directory / 'tls/localhost.crt', frames, token))
        try:
            while application.info is None:
                if publisher.done():
                    publisher.result()
                await asyncio.sleep(0.01)
            await exercise(args.browser, room['watch_url'], directory, test_fallback=True)
        finally:
            publisher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await publisher


if __name__ == '__main__':
    asyncio.run(main())
