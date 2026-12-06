"""Run in this project's Compose tooling container to refresh server assets."""
import io
import json
from pathlib import Path
import tarfile
import urllib.request

ROOT = Path('/workspace')
BUILD = ROOT / 'build'
BUILD.mkdir(exist_ok=True)
(BUILD / 'tmp').mkdir(exist_ok=True)


def get(url):
    request = urllib.request.Request(url, headers={'User-Agent': 'gameroom-server'})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


release = json.loads(get('https://api.github.com/repos/bigskysoftware/htmx/releases/latest'))
tag = release['tag_name']
(ROOT / 'web/vendor/htmx.min.js').write_bytes(get(f'https://raw.githubusercontent.com/bigskysoftware/htmx/{tag}/dist/htmx.min.js'))
(ROOT / 'web/vendor/HTMX-LICENSE').write_bytes(get(f'https://raw.githubusercontent.com/bigskysoftware/htmx/{tag}/LICENSE'))
mediabunny = json.loads(get('https://registry.npmjs.org/mediabunny/latest'))
with tarfile.open(fileobj=io.BytesIO(get(mediabunny['dist']['tarball'])), mode='r:gz') as package:
    for member, name in (
        ('package/dist/bundles/mediabunny.min.mjs', 'mediabunny.min.mjs'),
        ('package/LICENSE', 'MEDIABUNNY-LICENSE'),
    ):
        (ROOT / 'web/vendor' / name).write_bytes(package.extractfile(member).read())
versions = {}
for package in ('websockets', 'cryptography', 'wasmtime', 'playwright', 'aiohttp'):
    versions[package] = json.loads(get(f'https://pypi.org/pypi/{package}/json'))['info']['version']
(ROOT / 'requirements.txt').write_text(''.join(f'{name}=={versions[name]}\n' for name in ('websockets', 'cryptography', 'wasmtime', 'aiohttp')))
(ROOT / 'requirements-browser.txt').write_text(f'playwright=={versions["playwright"]}\n')
provenance = {
    'htmx': {'tag': tag, 'published': release['published_at']},
    'mediabunny': {'version': mediabunny['version']},
    'python': versions,
}
(ROOT / 'dependencies.json').write_text(json.dumps(provenance, indent=2) + '\n')
print(json.dumps(provenance, indent=2))
