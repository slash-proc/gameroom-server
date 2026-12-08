"""Check themes and viewing layout on an isolated server in Chromium.

Run with the Compose browser service. Generated media never uses Sunshine or
the running Gameroom instance; screenshots stay under build/browser/appearance.
"""
import asyncio
import contextlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from playwright.async_api import async_playwright
from tests.browser_wait import wait_for_condition

from server.app import Broadcast
from tests.playback_limit_browser import INSTRUMENT, publish, snapshot
from tests.viewer_fixture import create_room, discord_invite, unlock


async def no_horizontal_overflow(page):
    dimensions = await page.evaluate("""() => ({
      viewport: document.documentElement.clientWidth,
      document: document.documentElement.scrollWidth,
      body: document.body.scrollWidth
    })""")
    assert dimensions['document'] <= dimensions['viewport'] + 1, dimensions
    assert dimensions['body'] <= dimensions['viewport'] + 1, dimensions


async def playback_labels_clear_of_video(page):
    screen = await page.locator('#screen').bounding_box()
    assert screen is not None
    for selector in ('#stream-badge', '#playback-status', '#picture-size'):
        label = await page.locator(selector).bounding_box()
        assert label is not None, selector
        assert label['y'] >= screen['y'] + screen['height'] - 1, (selector, screen, label)


async def check_phone_playback(browser, watch_url):
    portrait = {'width': 390, 'height': 844}
    context = await browser.new_context(ignore_https_errors=True, viewport=portrait,
                                        is_mobile=True, has_touch=True)
    await context.add_init_script(INSTRUMENT)
    try:
        page = await context.new_page()
        await page.goto(watch_url, wait_until='networkidle')
        await unlock(page)
        await page.locator('#viewer-name').fill('Phone viewer')
        await page.locator('#watch').tap()
        await page.locator('#screen.playing').wait_for()
        await page.evaluate('window.__mobileSocket = window.__fpsSocket')
        screen = page.locator('#screen')
        bounds = await screen.bounding_box()
        assert bounds['width'] == portrait['width'], bounds
        assert abs(bounds['height'] - portrait['width'] * 3 / 4) < 1, bounds
        settings = page.locator('#playback-settings-toggle')
        assert await page.locator('#playback-fps').is_hidden()
        await settings.tap()
        await page.locator('#playback-fps').select_option('30')
        await settings.tap()

        controls = page.locator('#stage-controls-toggle')
        for width, height in ((844, 390), (568, 320)):
            await page.set_viewport_size({'width': width, 'height': height})
            await no_horizontal_overflow(page)
            assert await screen.bounding_box() == {'x': 0, 'y': 0, 'width': width, 'height': height}
            assert await page.locator('#sound').is_hidden()
            await controls.tap()
            assert await page.locator('#sound').is_visible()
            await page.locator('#sound').press('Escape')
            assert await controls.evaluate('button => button === document.activeElement')
            assert await page.locator('#sound').is_hidden()

        await page.locator('#video').tap(position={'x': 120, 'y': 100})
        assert await page.locator('#sound').is_visible()
        await page.keyboard.press('Escape')
        assert await page.locator('#sound').is_hidden()

        await page.set_viewport_size(portrait)
        await no_horizontal_overflow(page)
        assert await page.locator('#sound').is_visible()
        assert await controls.is_hidden()
        assert await page.evaluate('window.__mobileSocket === window.__fpsSocket && window.__fpsSocket.readyState === WebSocket.OPEN')
    finally:
        await context.close()


async def check_playback_requirements(browser, watch_url):
    context = await browser.new_context(ignore_https_errors=True, is_mobile=True, has_touch=True,
                                        user_agent='Mozilla/5.0 (Android 15; Mobile) Gecko/161.0 Firefox/161.0')
    try:
        page = await context.new_page()
        await page.add_init_script('window.VideoDecoder = window.AudioDecoder = window.MediaSource = undefined')
        await page.goto(watch_url, wait_until='networkidle')
        await unlock(page)
        watch = page.locator('#watch')
        await watch.tap()
        await page.get_by_text('WebCodecs decoding unavailable. Try Chrome for Android.', exact=True).wait_for()

        await page.evaluate("Object.defineProperty(window, 'isSecureContext', {value: false})")
        await watch.tap()
        await page.get_by_text('A trusted HTTPS connection is required', exact=True).wait_for()
    finally:
        await context.close()


async def main():
    directory = Path('/app/build/browser/appearance')
    directory.mkdir(parents=True, exist_ok=True)
    os.environ.update(CONTROL_DIRECTORY=str(directory / 'control'),
                      DISCORD_ENABLED='false')
    application = Broadcast()
    server = await application.start('127.0.0.1', 0, directory / 'tls')
    port = server.sockets[0].getsockname()[1]
    address = f'https://localhost:{port}'
    room, token = await create_room(server, address)
    application = room['broadcast']
    errors = []
    colors = {}
    async with server:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(
                executable_path='/usr/bin/chromium', headless=True,
                args=['--no-sandbox', '--disable-dev-shm-usage',
                      '--autoplay-policy=no-user-gesture-required'])
            context = await browser.new_context(ignore_https_errors=True,
                                                viewport={'width': 1440, 'height': 1100})
            await context.add_init_script(INSTRUMENT)
            page = await context.new_page()
            page.on('pageerror', lambda error: errors.append(str(error)))
            await page.goto(room['watch_url'], wait_until='networkidle')
            await check_playback_requirements(browser, room['watch_url'])
            await page.locator('#stream-password').fill('incorrect')
            await page.locator('#unlock-stream').click()
            await wait_for_condition(page, "document.getElementById('access-status').textContent === 'Incorrect password'")
            assert await page.locator('#watch-layout').is_hidden()
            await unlock(page)
            assert await page.locator('html').get_attribute('data-theme') == 'theater'
            assert await page.locator('#theme-select').input_value() == 'theater'
            assert await page.locator('#theater-mode').get_attribute('aria-pressed') == 'false'
            assert set(await page.locator('#theme-select option').evaluate_all(
                'options => options.map(option => option.value)')) == {'theater', 'classic', 'dark', 'light'}

            for theme in ('theater', 'classic', 'dark', 'light'):
                await page.locator('#theme-select').select_option(theme)
                assert await page.locator('html').get_attribute('data-theme') == theme
                assert await page.evaluate('localStorage.getItem("gameroom.theme")') == theme
                await page.wait_for_timeout(200)
                colors[theme] = await page.evaluate('getComputedStyle(document.body).backgroundColor')
                await no_horizontal_overflow(page)
                await playback_labels_clear_of_video(page)
                await page.screenshot(path=str(directory / f'{theme}-desktop.png'), full_page=True)
                await page.set_viewport_size({'width': 390, 'height': 844})
                await no_horizontal_overflow(page)
                assert await page.locator('#theme-select').is_visible()
                assert await page.locator('#watch').is_visible()
                await playback_labels_clear_of_video(page)
                await page.screenshot(path=str(directory / f'{theme}-mobile.png'), full_page=True)
                await page.set_viewport_size({'width': 1440, 'height': 1100})
            assert len(set(colors.values())) == 4, colors

            await page.locator('#theme-select').select_option('theater')
            await page.locator('#theme-select').focus()
            await page.keyboard.press('ArrowDown')
            await page.keyboard.press('Enter')
            assert await page.locator('#theme-select').input_value() != 'theater'
            await page.locator('#theme-select').select_option('classic')
            standard = await page.locator('#screen').bounding_box()
            await page.locator('#theater-mode').click()
            assert await page.locator('html').get_attribute('data-layout') == 'wide'
            assert await page.locator('#theater-mode').get_attribute('aria-pressed') == 'true'
            await page.wait_for_timeout(250)
            wide = await page.locator('#screen').bounding_box()
            assert wide['width'] > standard['width'], (standard, wide)
            await page.screenshot(path=str(directory / 'classic-wide.png'), full_page=True)
            await page.reload(wait_until='networkidle')
            assert await page.locator('#theme-select').input_value() == 'classic'
            assert await page.locator('html').get_attribute('data-layout') == 'wide'
            assert await page.locator('#theater-mode').get_attribute('aria-pressed') == 'true'
            await page.locator('#theater-mode').click()

            # Appearance changes must not reconnect media or reset audio.
            publisher = asyncio.create_task(publish(f'wss://localhost:{port}/ingest/{room["id"]}',
                                                    directory / 'tls/localhost.crt', token, height=240))
            try:
                async with asyncio.timeout(10):
                    while application.info is None:
                        if publisher.done():
                            publisher.result()
                        await asyncio.sleep(0.01)
                await page.locator('#viewer-name').fill('Direct viewer')
                await page.locator('#watch').click()
                await wait_for_condition(page, "document.getElementById('screen').classList.contains('playing')", timeout=20000)
                bounds = await page.locator('#screen').bounding_box()
                assert abs(bounds['width'] - bounds['height'] * 4 / 3) < 1, bounds
                await playback_labels_clear_of_video(page)
                await page.locator('#fullscreen').click()
                await wait_for_condition(page, "document.fullscreenElement?.id === 'screen'")
                # Fullscreen paints only this subtree. Playwright visibility
                # alone also counts elements laid out behind the fullscreen layer.
                assert await page.evaluate("""() => {
                  const screen = document.fullscreenElement;
                  return screen?.id === 'screen' &&
                    !screen.querySelector('#stream-badge, #playback-status, #picture-size');
                }""")
                await page.screenshot(path=str(directory / 'fullscreen-live.png'))
                await page.evaluate('document.exitFullscreen()')
                await wait_for_condition(page, 'document.fullscreenElement === null')
                await playback_labels_clear_of_video(page)
                await page.locator('#sound').click()
                await page.evaluate('window.__appearanceSocket = window.__fpsSocket')
                before = await snapshot(page)
                for theme in ('light', 'dark', 'classic', 'theater'):
                    await page.locator('#theme-select').select_option(theme)
                    await page.locator('#theater-mode').click()
                    bounds = await page.locator('#screen').bounding_box()
                    assert abs(bounds['width'] - bounds['height'] * 4 / 3) < 1, bounds
                    await asyncio.sleep(0.15)
                await asyncio.sleep(0.5)
                after = await snapshot(page)
                assert after['draws'] > before['draws'], (before, after)
                assert after['audio'] > before['audio'], (before, after)
                assert await page.evaluate('window.__appearanceSocket === window.__fpsSocket && window.__fpsSocket.readyState === WebSocket.OPEN')
                assert await page.locator('#sound').get_attribute('aria-pressed') == 'true'
                assert await page.locator('#error').is_hidden(), await page.locator('#error').text_content()
                await page.screenshot(path=str(directory / 'theater-live.png'), full_page=True)
                await check_phone_playback(browser, room['watch_url'])
                await page.locator('#pause').click()
            finally:
                publisher.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await publisher

            await page.evaluate("localStorage.setItem('gameroom.theme', 'unknown'); localStorage.setItem('gameroom.layout', 'unknown')")
            await page.reload(wait_until='networkidle')
            assert await page.locator('html').get_attribute('data-theme') == 'theater'
            assert await page.locator('html').get_attribute('data-layout') == 'standard'

            # A denied appearance preference store must leave the controls usable.
            blocked = await browser.new_context(ignore_https_errors=True)
            await blocked.add_init_script("""(() => {
              for (const method of ['getItem', 'setItem']) {
                const original = Storage.prototype[method];
                Storage.prototype[method] = function(key, ...args) {
                  if (['gameroom.theme', 'gameroom.layout'].includes(key)) throw new DOMException('Denied', 'SecurityError');
                  return original.call(this, key, ...args);
                };
              }
            })()""")
            blocked_page = await blocked.new_page()
            blocked_page.on('pageerror', lambda error: errors.append(str(error)))
            await blocked_page.goto(room['watch_url'], wait_until='networkidle')
            await unlock(blocked_page)
            await blocked_page.locator('#theme-select').select_option('light')
            assert await blocked_page.locator('html').get_attribute('data-theme') == 'light'
            await blocked_page.locator('#theater-mode').click()
            assert await blocked_page.locator('html').get_attribute('data-layout') == 'wide'
            discord_context = await browser.new_context(ignore_https_errors=True)
            discord_page = await discord_context.new_page()
            await discord_page.goto(f'{address}/r/{room["id"]}#invite={discord_invite(room)}', wait_until='networkidle')
            await discord_page.locator('#watch-layout').wait_for(state='visible')
            assert await discord_page.locator('#password-form').is_hidden()
            assert await discord_page.locator('#viewer-name').is_hidden()
            assert '#invite=' not in discord_page.url
            await page.locator('#watch').click()
            await wait_for_condition(page, "document.querySelector('#viewer-count').textContent === '1'")
            await discord_page.locator('#watch').click()
            for viewer in (page, discord_page):
                await wait_for_condition(viewer, "document.querySelector('#viewer-count').textContent === '2'")
                assert await viewer.locator('#viewer-list li').all_text_contents() == ['Direct viewer', 'Discord viewer']
            await discord_context.close()
            await wait_for_condition(page, "document.querySelector('#viewer-count').textContent === '1'")
            assert await page.locator('#viewer-list li').all_text_contents() == ['Direct viewer']
            assert not errors, errors
            result = {'themes': list(colors), 'body_colors': colors,
                      'desktop_and_mobile_overflow': False, 'preferences_persist': True,
                      'invalid_preferences_fallback': True, 'denied_storage_usable': True,
                      'keyboard_theme_selection': True, 'wide_layout_expands_player': True,
                      'live_video_and_audio_continue': True, 'same_media_websocket': True,
                      'playback_labels_outside_video': True, 'fullscreen_has_no_labels': True,
                      'password_prompt': True, 'wrong_password_rejected': True, 'discord_bypass': True,
                      'shared_viewer_roster': True, 'phone_rotation_keeps_playback': True,
                      'page_errors': errors}
            (directory / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
            print(json.dumps(result, indent=2), flush=True)
            await browser.close()


if __name__ == '__main__':
    asyncio.run(main())
