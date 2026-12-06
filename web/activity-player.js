import { DiscordSDK } from './discord-sdk.js';

const $ = id => document.getElementById(id);
let sdk, sessionToken, currentView, loaded = false, polling = false;

function status(message) { $('access-status').textContent = message; }
async function api(path, body) {
  const response = await fetch('/api/discord/activity/' + path, {
    method: body === undefined ? 'GET' : 'POST', credentials: 'omit',
    headers: { 'Content-Type': 'application/json', ...(sessionToken ? { Authorization: `Bearer ${sessionToken}` } : {}) },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.message || 'Discord Activity request failed');
  return result;
}

function base64url(bytes) {
  return btoa(String.fromCharCode(...bytes)).replaceAll('+', '-').replaceAll('/', '_').replace(/=+$/, '');
}

async function applyView(view) {
  if (new URL(view.watch_url).protocol !== 'https:') throw new Error('HTTPS viewing link required');
  if (view.room_id === currentView?.room_id && view.token === currentView?.token) return;
  currentView = view;
  window.gameroomActivity = view;
  if (!loaded) {
    await import('./player.js');
    loaded = true;
  } else {
    document.dispatchEvent(new CustomEvent('gameroom:stream', { detail: view }));
  }
  $('open-browser').hidden = false;
}

async function setup() {
  const config = await api('config');
  if (config.missing.length) throw new Error('Set ' + config.missing.join(', ') + ' for Discord Activities');
  if (!new URLSearchParams(location.search).has('frame_id')) throw new Error('Open Gameroom from Discord');
  sdk = new DiscordSDK(config.application_id);
  await sdk.ready();
  status('Authorizing with Discord');
  const verifier = base64url(crypto.getRandomValues(new Uint8Array(32)));
  const challenge = base64url(new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(verifier))));
  const { code } = await sdk.commands.authorize({ client_id: config.application_id, response_type: 'code',
    state: base64url(crypto.getRandomValues(new Uint8Array(24))), prompt: 'none',
    code_challenge: challenge, code_challenge_method: 'S256', scope: ['identify'] });
  const auth = await api('auth', { code, code_verifier: verifier });
  sessionToken = auth.session_token;
  const authenticated = await sdk.commands.authenticate({ access_token: auth.access_token });
  if (!authenticated) throw new Error('Discord authentication failed');
  await applyView(await api('join', { instance_id: sdk.instanceId }));
  setInterval(async () => {
    if (polling) return;
    polling = true;
    try { await applyView(await api('view')); }
    catch (error) {
      document.dispatchEvent(new CustomEvent('gameroom:activity-error', { detail: error.message }));
    } finally { polling = false; }
  }, 5000);
}

const openBrowser = document.createElement('button');
openBrowser.id = 'open-browser';
openBrowser.className = 'primary';
openBrowser.textContent = 'Open in browser';
openBrowser.hidden = true;
openBrowser.addEventListener('click', async () => {
  if (!currentView) return;
  try { await sdk.commands.openExternalLink({ url: currentView.watch_url }); }
  catch { status('Could not open the browser'); }
});
document.querySelector('.header-actions').append(openBrowser);
setup().catch(error => status(error.message));
