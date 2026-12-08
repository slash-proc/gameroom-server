"""Exercise the actual HTMX page, WASM and hardware/browser media interfaces."""
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from playwright.sync_api import sync_playwright
from tests.browser_wait import wait_for_condition_sync

url = os.environ.get('VIEWER_URL', 'https://server:18443')
output = Path('/app/build/browser')
output.mkdir(parents=True, exist_ok=True)
errors = []
offline = []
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
    context.add_init_script('''
      const createGain = AudioContext.prototype.createGain;
      AudioContext.prototype.createGain = function(...args) {
        const gain = createGain.apply(this, args);
        window.__volumeGraph = {context: this, gain, sources: [], routed: 0};
        return gain;
      };
      const connect = AudioBufferSourceNode.prototype.connect;
      AudioBufferSourceNode.prototype.connect = function(destination, ...args) {
        const graph = window.__volumeGraph;
        if (graph && destination === graph.gain) {
          graph.sources.push(this); graph.routed++;
          if (graph.isolate) return destination;
        }
        return connect.call(this, destination, ...args);
      };
    ''')
    page = context.new_page()
    def observe_socket(socket):
        def received(payload):
            if isinstance(payload, str) and json.loads(payload).get('type') == 'offline':
                offline.append(payload)
        socket.on('framereceived', received)
    page.on('websocket', observe_socket)
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.on('console', lambda message: print('browser:', message.type, message.text, flush=True) if message.type == 'error' else None)
    page.goto(url, wait_until='networkidle')
    if page.locator('#password-form').is_visible():
        page.locator('#stream-password').fill(os.environ['STREAM_PASSWORD'])
        page.locator('#unlock-stream').click()
        page.locator('#watch-layout').wait_for(state='visible')
    page.screenshot(path=str(output / 'player-standby.png'), full_page=True)
    if page.locator('#viewer-name').is_visible():
        page.locator('#viewer-name').fill('First viewer')
    page.locator('#watch').click()
    try:
        wait_for_condition_sync(page, "document.getElementById('screen').classList.contains('playing')", timeout=20000)
    except Exception:
        print('Playback failure:', page.locator('#error').text_content(), errors, flush=True)
        page.screenshot(path=str(output / 'playback-failure.png'), full_page=True)
        raise
    page.locator('#sound').click()
    page.wait_for_timeout(2000)
    first = page.evaluate('window.__renderedFrames')
    pixel1 = page.evaluate("document.getElementById('video').toDataURL()")
    page.wait_for_timeout(1000)
    pixel2 = page.evaluate("document.getElementById('video').toDataURL()")
    assert pixel1 != pixel2, 'The picture is not changing'
    assert page.locator('#error').is_hidden(), page.locator('#error').inner_text()
    assert page.locator('#sound-label').inner_text() == 'Volume 100%'
    # Measure output amplitude through the same gain used by decoded Opus.
    page.evaluate('''() => {
      const graph = window.__volumeGraph;
      if (!graph.routed) throw new Error('Decoded audio did not pass through the volume gain');
      graph.isolate = true;
      for (const source of graph.sources) source.disconnect();
      const analyser = graph.context.createAnalyser(); analyser.fftSize = 4096;
      graph.gain.disconnect(); graph.gain.connect(analyser); analyser.connect(graph.context.destination);
      const tone = graph.context.createOscillator(); tone.frequency.value = 1000;
      tone.connect(graph.gain); tone.start(); graph.tone = tone; graph.analyser = analyser;
      window.__audioRms = () => {
        const data = new Float32Array(analyser.fftSize); analyser.getFloatTimeDomainData(data);
        return Math.sqrt(data.reduce((sum, value) => sum + value * value, 0) / data.length);
      };
    }''')
    page.wait_for_timeout(150)
    full_volume = page.evaluate('window.__audioRms()')
    page.locator('#volume').evaluate("el => { el.value = '25'; el.dispatchEvent(new Event('input', {bubbles: true})); }")
    page.wait_for_timeout(150)
    quarter_volume = page.evaluate('window.__audioRms()')
    page.locator('#sound').click()
    page.wait_for_timeout(300)
    muted_volume = page.evaluate('window.__audioRms()')
    assert 0.22 < quarter_volume / full_volume < 0.28, (full_volume, quarter_volume)
    assert muted_volume < 0.00001, muted_volume
    page.locator('#sound').click()
    assert page.locator('#sound-label').inner_text() == 'Volume 25%'
    page.evaluate('''() => {
      const graph = window.__volumeGraph; graph.tone.stop(); graph.isolate = false;
      graph.gain.disconnect(); graph.analyser.disconnect(); graph.gain.connect(graph.context.destination);
    }''')
    page.locator('#volume').evaluate("el => { el.value = '100'; el.dispatchEvent(new Event('input', {bubbles: true})); }")
    assert page.locator('#source-status').inner_text() != 'Waiting for a source', 'HTMX did not update the source status'
    page.screenshot(path=str(output / 'player-live.png'), full_page=True)
    # A second page joins the same upstream while the first keeps playing.
    second = context.new_page()
    second.on('pageerror', lambda error: errors.append(str(error)))
    second.goto(url, wait_until='networkidle')
    if second.locator('#viewer-name').is_visible():
        second.locator('#viewer-name').fill('Second viewer')
    second.locator('#watch').click()
    wait_for_condition_sync(second, "document.getElementById('screen').classList.contains('playing')", timeout=20000)
    assert page.evaluate('window.__renderedFrames') > first
    assert not offline, f'The upstream restarted while a second viewer joined: {offline}'
    page.locator('#pause').click()
    assert page.locator('#watch').is_visible()
    assert second.locator('#screen').evaluate("el => el.classList.contains('playing')")
    assert not errors, errors
    result = {'url': url, 'video': 'changing decoded frames', 'audio': 'decoded Opus routed through volume gain',
              'volume_ratio_25_percent': quarter_volume / full_volume, 'mute_rms': muted_volume,
              'wasm': True, 'viewers': 2, 'independent_disconnect': True, 'page_errors': errors,
              'decoded_size': second.locator('#picture-size').inner_text(),
              'playback': second.locator('#playback-status').inner_text(),
              'source': second.locator('#source-status').inner_text()}
    (output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))
    browser.close()
