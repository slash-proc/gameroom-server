"""Real Sunshine -> Rust worker -> scoped WSS room -> browser integration.

Run alongside the native-smoke Compose service. It never prints private links.
"""
import json
from pathlib import Path
import re
import sys
import time
from urllib.parse import urlsplit, urlunsplit, parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from playwright.sync_api import sync_playwright
from tests.browser_wait import wait_for_condition_sync

OUTPUT = Path('/app/build/browser')


def wait_file(name, seconds=100):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if (OUTPUT / name).exists():
            return OUTPUT / name
        time.sleep(0.25)
    raise RuntimeError(f'Timed out waiting for {name}')


def main():
    fixture = json.loads(wait_file('native-room.json').read_text())
    parsed = urlsplit(fixture['watch_url'])
    token = parse_qs(parsed.fragment)['token'][0]
    url = urlunsplit(('https', 'server:18443', parsed.path, '', parsed.fragment))
    errors = []
    sources = []
    connections = []
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path='/usr/bin/chromium', headless=True,
                                   args=['--no-sandbox', '--disable-dev-shm-usage', '--autoplay-policy=no-user-gesture-required'])
        context = browser.new_context(ignore_https_errors=True, viewport={'width': 1440, 'height': 1120})
        context.add_init_script('''
          window.__renderedFrames = 0;
          const draw = CanvasRenderingContext2D.prototype.drawImage;
          CanvasRenderingContext2D.prototype.drawImage = function(...args) {
            if (args[0] instanceof VideoFrame) window.__renderedFrames++;
            return draw.apply(this, args);
          };
        ''')
        page = context.new_page()
        page.on('pageerror', lambda error: errors.append(str(error)))

        def socket_opened(socket):
            connections.append(socket)

            def received(payload):
                if isinstance(payload, str):
                    record = json.loads(payload)
                    if record.get('type') == 'source':
                        sources.append(record)
            socket.on('framereceived', received)

        page.on('websocket', socket_opened)
        page.goto(url, wait_until='networkidle')
        page.locator('#stream-password').fill('smoke-viewer-password')
        page.locator('#unlock-stream').click()
        page.locator('#watch-layout').wait_for(state='visible')
        status_url = f'https://server:18443/status/{fixture["room_id"]}'
        valid = context.request.get(status_url, headers={'Authorization': f'Bearer {token}'})
        assert valid.status == 200, f'Authorized room status failed ({valid.status})'
        missing = context.request.get(status_url)
        assert missing.status == 401, f'Room status did not require a token ({missing.status})'
        page.locator('#viewer-name').fill('Sunshine test viewer')
        page.locator('#watch').click()
        wait_for_condition_sync(page, "document.getElementById('screen').classList.contains('playing') && document.getElementById('video').width === 3840 && document.getElementById('video').height === 2160", timeout=35000)
        assert sources, 'No authenticated room source announcement'
        assert (sources[-1]['width'], sources[-1]['height'], sources[-1]['fps'], sources[-1]['bitrate'], sources[-1]['codec']) == (3840, 2160, 120, 60000, 'av1'), sources[-1]
        first = page.evaluate('window.__renderedFrames')
        pixel1 = page.evaluate("document.getElementById('video').toDataURL()")
        page.wait_for_timeout(1200)
        assert page.evaluate('window.__renderedFrames') > first, 'Rendered frames did not advance at 4K'
        pixel2 = page.evaluate("document.getElementById('video').toDataURL()")
        assert page.locator('#error').is_hidden(), page.locator('#error').inner_text()
        page.screenshot(path=str(OUTPUT / 'native-room-4k.png'), full_page=True)
        print('Browser: authenticated AV1 4K source decodes; requesting quality change', flush=True)
        (OUTPUT / 'change-settings').touch()
        wait_for_condition_sync(page, "document.getElementById('screen').classList.contains('playing') && document.getElementById('video').width === 1920 && document.getElementById('video').height === 1080", timeout=45000)
        wait_file('native-quality-applied', 5)
        assert (sources[-1]['width'], sources[-1]['height'], sources[-1]['fps'], sources[-1]['bitrate'], sources[-1]['codec']) == (1920, 1080, 60, 30000, 'av1'), sources[-1]
        assert len(connections) == 1, 'Changing quality replaced the viewer WebSocket'
        lower = page.evaluate('window.__renderedFrames')
        page.wait_for_timeout(1200)
        assert page.evaluate('window.__renderedFrames') > lower, 'Rendered frames did not advance after quality change'
        assert page.locator('#error').is_hidden(), page.locator('#error').inner_text()
        page.screenshot(path=str(OUTPUT / 'native-room-1080p.png'), full_page=True)
        print('Browser: same viewer connection decodes the changed source; stopping', flush=True)
        (OUTPUT / 'stop-request').touch()
        wait_for_condition_sync(page, "!document.getElementById('screen').classList.contains('playing') && !document.getElementById('watch').hidden", timeout=20000)
        wait_file('native-stopped', 5)
        revoked = context.request.get(status_url, headers={'Authorization': f'Bearer {token}'})
        assert revoked.status == 404, f'Stopped room still accepts its old token ({revoked.status})'
        refused = page.evaluate('''async ({room, token}) => await new Promise(resolve => {
          const ws = new WebSocket(`wss://${location.host}/watch/${room}`, ['gameroom', `token.${token}`]);
          const timer = setTimeout(() => { ws.close(); resolve(false); }, 5000);
          ws.onopen = () => { clearTimeout(timer); ws.close(); resolve(false); };
          ws.onerror = () => { clearTimeout(timer); resolve(true); };
        })''', {'room': fixture['room_id'], 'token': token})
        assert refused, 'A stopped viewing link opened a new WebSocket'
        assert not errors, errors
        result = {'native_rust_worker': True, 'authenticated_room': True, 'wasm_browser_playback': True,
                  'initial_size': '3840x2160', 'initial_target_fps': 120, 'initial_bitrate_kbps': 60000,
                  'changed_size': '1920x1080', 'changed_target_fps': 60, 'changed_bitrate_kbps': 30000,
                  'codec': 'av1', 'decoded_frames_advance': True, 'pixel_change_observed': pixel1 != pixel2,
                  'same_viewer_websocket': True, 'stopped_link_revoked': True, 'page_errors': errors}
        (OUTPUT / 'native-room-result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(json.dumps(result, indent=2), flush=True)
        browser.close()


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        # Exception messages from navigation can contain the secret fragment.
        print(re.sub(r'token[.=][A-Za-z0-9_-]+', 'token=[redacted]', f'{type(error).__name__}: {error}'), file=sys.stderr, flush=True)
        sys.exit(1)
