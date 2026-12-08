"""Admin UI and public enrollment exchange against an isolated HTTPS server."""
import asyncio
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from playwright.async_api import async_playwright
from tests.browser_wait import wait_for_condition
from tests.presenter_fixture import enrollment_request
from server.app import Broadcast


async def main():
    directory = Path('/app/build/browser/admin')
    directory.mkdir(parents=True, exist_ok=True)
    os.environ.update(CONTROL_DIRECTORY=str(directory / 'control'), DISCORD_ENABLED='false')
    server = await Broadcast().start('127.0.0.1', 0, directory / 'tls')
    origin = f'https://localhost:{server.sockets[0].getsockname()[1]}'
    errors = []
    async with server:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(executable_path='/usr/bin/chromium', headless=True,
                args=['--no-sandbox', '--disable-dev-shm-usage'])
            context = await browser.new_context(ignore_https_errors=True, viewport={'width': 1200, 'height': 950})
            page = await context.new_page()
            page.on('pageerror', lambda error: errors.append(str(error)))
            await page.goto(origin + '/admin', wait_until='networkidle')
            await page.locator('#admin-token').fill('incorrect')
            await page.get_by_role('button', name='Sign in', exact=True).click()
            await wait_for_condition(page, "document.getElementById('admin-status').textContent === 'Incorrect password'")
            await page.locator('#admin-token').fill(server.hub.admin_token)
            await page.get_by_role('button', name='Sign in', exact=True).click()
            await page.locator('#enrollment-form').wait_for(state='visible')
            assert await page.locator('#admin-token').input_value() == ''
            name = '<script>window.adminInjected=true</script>'
            await page.locator('#presenter-name').fill(name)
            await page.get_by_role('button', name='Generate token', exact=True).click()
            await page.locator('#issued-panel').wait_for(state='visible')
            token = await page.locator('#issued-token').input_value()
            assert len(token) >= 40
            assert await page.evaluate('window.adminInjected === undefined')
            anonymous = await browser.new_context(ignore_https_errors=True)
            denied = await anonymous.request.get(origin + '/api/admin/enrollments')
            assert denied.status == 401
            enrollment, _ = enrollment_request(token)
            enrolled = await anonymous.request.post(origin + '/api/devices', data=enrollment)
            assert enrolled.status == 201
            device = await enrolled.json()
            assert 'device_token' not in device and device['certificate_pem'].startswith('-----BEGIN CERTIFICATE-----')
            replay = await anonymous.request.post(origin + '/api/devices', data={'enrollment_token': token})
            assert replay.status == 401
            await page.reload(wait_until='networkidle')
            await page.locator('#enrollment-form').wait_for(state='visible')
            assert await page.locator('#issued-panel').is_hidden()
            assert await page.locator('#enrollment-list').get_by_text('Used', exact=True).count() >= 1
            assert await page.evaluate('!Object.values(localStorage).some(value => value.includes(arguments[0]))', server.hub.admin_token)
            for theme in ('theater', 'classic', 'dark', 'light'):
                await page.locator('#theme-select').select_option(theme)
                await page.set_viewport_size({'width': 390, 'height': 844})
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            await page.set_viewport_size({'width': 1200, 'height': 950})
            await page.locator('#theme-select').select_option('theater')
            await page.screenshot(path=str(directory / 'admin.png'), full_page=True)
            await page.locator('#presenter-name').fill('Revoke invitation')
            await page.get_by_role('button', name='Generate token', exact=True).click()
            await page.locator('#issued-panel').wait_for(state='visible')
            pending = await page.locator('#issued-token').input_value()
            await page.locator('#enrollment-list tr').filter(has_text='Revoke invitation').get_by_role('button', name='Revoke').click()
            revoked = await anonymous.request.post(origin + '/api/devices', data={'enrollment_token': pending})
            assert revoked.status == 401
            await page.get_by_role('button', name='Sign out', exact=True).click()
            await page.locator('#login-panel').wait_for(state='visible')
            denied = await context.request.get(origin + '/api/admin/enrollments')
            assert denied.status == 401
            assert not errors, errors
            result = {'admin_login': True, 'one_use_enrollment': True, 'revocation': True,
                      'reload_preserves_session': True, 'token_not_redisplayed': True,
                      'stored_html_is_text': True, 'four_themes_mobile': True, 'page_errors': errors}
            (directory / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
            print(json.dumps(result, indent=2))
            await browser.close()


if __name__ == '__main__':
    asyncio.run(main())
