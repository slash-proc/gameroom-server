"""Real WSS/WASM playback in browser and Activity modes, with mocked Discord."""
import asyncio
import contextlib
import json
import os
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from playwright.async_api import async_playwright

from server.app import Broadcast
from tests.test_activity import DiscordApi
from tests.playback_limit_browser import publish
from tests.viewer_fixture import create_room, unlock


MOCK_SDK = '''
export class DiscordSDK {
  constructor(id) {
    this.instanceId = 'test-instance';
    this.commands = {
      authorize: async request => {
        window.__activityScopes = request.scope;
        window.__pkce = request.code_challenge;
        return {code: 'test-code'};
      },
      authenticate: async () => ({user: {id: '100'}}),
      openExternalLink: async ({url}) => { window.__externalUrl = url; },
    };
  }
  async ready() {}
}
'''


async def main():
    directory = Path('/app/build/browser/activity')
    directory.mkdir(parents=True, exist_ok=True)
    temporary = tempfile.TemporaryDirectory(dir=directory)
    public = Ed25519PrivateKey.generate().public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
    os.environ.update(CONTROL_DIRECTORY=str(Path(temporary.name) / 'control'), DISCORD_ENABLED='true',
        DISCORD_APPLICATION_ID='123456789', DISCORD_PUBLIC_KEY=public, DISCORD_GUILD_ID='700',
        DISCORD_CLIENT_SECRET='fake-secret', DISCORD_BOT_TOKEN='fake-bot-token')
    server = await Broadcast().start('127.0.0.1', 0, directory / 'tls')
    origin = f'https://localhost:{server.sockets[0].getsockname()[1]}'
    room, token = await create_room(server, origin)
    activity = server.discord.activity
    activity.http = DiscordApi()
    errors = []
    replacement_publisher = None
    async with server:
        publisher = asyncio.create_task(publish(origin.replace('https:', 'wss:') + '/ingest/' + room['id'], directory / 'tls/localhost.crt', token))
        try:
            async with asyncio.timeout(10):
                while room['status'] != 'live':
                    if publisher.done(): publisher.result()
                    await asyncio.sleep(0.01)
            activity.bind(room['id'], '700', '800')
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(executable_path='/usr/bin/chromium', headless=True,
                    args=['--no-sandbox', '--disable-dev-shm-usage', '--autoplay-policy=no-user-gesture-required'])
                context = await browser.new_context(ignore_https_errors=True, viewport={'width': 1440, 'height': 1000})
                page = await context.new_page()
                page.on('pageerror', lambda error: errors.append(str(error)))
                await context.route('**/discord-sdk.js', lambda route: route.fulfill(status=200, content_type='text/javascript', body=MOCK_SDK))
                await page.goto(origin + '/activity/?frame_id=test', wait_until='domcontentloaded')
                await page.locator('#watch-layout').wait_for(state='visible')
                assert await page.locator('#password-form').is_hidden()
                assert await page.evaluate('window.__activityScopes') == ['identify']
                assert len(await page.evaluate('window.__pkce')) == 43
                await page.locator('#watch').click()
                await page.wait_for_function("document.getElementById('screen').classList.contains('playing')", timeout=20000)
                before = await page.evaluate("document.getElementById('video').toDataURL()")
                await page.wait_for_timeout(500)
                after = await page.evaluate("document.getElementById('video').toDataURL()")
                assert before != after
                await page.wait_for_function("document.getElementById('source-status').textContent.includes('Viewers')")
                await page.locator('#open-browser').click()
                await page.wait_for_function('!!window.__externalUrl')
                assert await page.evaluate('window.__externalUrl') == room['discord_watch_url']
                await page.screenshot(path=str(directory / 'activity.png'), full_page=True)
                normal = await browser.new_context(ignore_https_errors=True)
                normal_page = await normal.new_page()
                normal_page.on('pageerror', lambda error: errors.append(str(error)))
                await normal_page.goto(room['watch_url'], wait_until='domcontentloaded')
                await unlock(normal_page)
                await normal_page.locator('#watch').click()
                await normal_page.wait_for_function("document.getElementById('screen').classList.contains('playing')", timeout=20000)
                assert await normal_page.evaluate('window.gameroomActivity === undefined')
                unsupported = await context.new_page()
                await unsupported.add_init_script("Object.defineProperty(window, 'VideoDecoder', {value: undefined, configurable: true})")
                await unsupported.goto(origin + '/activity/?frame_id=test', wait_until='domcontentloaded')
                await unsupported.locator('#watch-layout').wait_for(state='visible')
                await unsupported.locator('#watch').click()
                await unsupported.locator('#error').wait_for(state='visible')
                await unsupported.locator('#open-browser').click()
                await unsupported.wait_for_function('!!window.__externalUrl')
                assert await unsupported.evaluate('window.__externalUrl') == room['discord_watch_url']
                replacement, replacement_token = await create_room(server, origin)
                replacement_publisher = asyncio.create_task(publish(
                    origin.replace('https:', 'wss:') + '/ingest/' + replacement['id'],
                    directory / 'tls/localhost.crt', replacement_token))
                async with asyncio.timeout(10):
                    while replacement['status'] != 'live':
                        if replacement_publisher.done(): replacement_publisher.result()
                        await asyncio.sleep(0.01)
                activity.bind(replacement['id'], '700', '800')
                await page.wait_for_function('id => window.gameroomActivity?.room_id === id', arg=replacement['id'])
                await page.wait_for_function("document.getElementById('screen').classList.contains('playing')", timeout=20000)
                assert await normal_page.evaluate('location.pathname') == '/r/' + room['id']
                assert await normal_page.locator('#screen').evaluate("element => element.classList.contains('playing')")
                assert not errors, errors
                result = {'activity_sdk_mocked': True, 'real_wss_wasm_video': True, 'moving_frames': True,
                          'ordinary_password_player': True, 'external_browser_action': True,
                          'unsupported_decoder_browser_fallback': True, 'channel_stream_switch': True, 'page_errors': errors}
                (directory / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
                print(json.dumps(result, indent=2))
                await browser.close()
        finally:
            if replacement_publisher is not None:
                replacement_publisher.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await replacement_publisher
            publisher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await publisher
    temporary.cleanup()


if __name__ == '__main__':
    asyncio.run(main())
