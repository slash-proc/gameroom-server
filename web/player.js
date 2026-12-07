import { MediaCore } from '/core.js';
import { ClipControls } from '/clips.js';

const $ = id => document.getElementById(id);
const room = location.pathname.match(/^\/r\/([A-Za-z0-9_-]+)$/)?.[1];
const link = new URLSearchParams(location.hash.slice(1));
let discordInvite = link.get('invite');
const viewerToken = discordInvite ? '' : link.get('token') || '';
const viewerHeaders = viewerToken ? { Authorization: `Bearer ${viewerToken}` } : {};
const nickname = $('viewer-name');
$('viewer-name-label').hidden = !viewerToken;
nickname.required = !!viewerToken;
if (viewerToken) nickname.value = sessionStorage.getItem('gameroom.viewerName') || '';
let viewerAuthorized = false;
// Link secrets stay in the fragment and WebSocket subprotocol: they never enter
// HTTP request URLs, access logs, or Discord's link preview requests.
document.addEventListener('htmx:config:request', event => {
  if (!viewerAuthorized) { event.preventDefault(); return; }
  const request = event.detail.ctx.request;
  if (viewerToken && new URL(request.action, location.href).pathname === `/status/${room}`) {
    request.headers.Authorization = viewerHeaders.Authorization;
  }
});
document.addEventListener('htmx:before:response', event => {
  if ([401, 404].includes(event.detail.ctx.response.status)) {
    event.preventDefault();
    checkViewerAccess();
  }
});

async function checkViewerAccess() {
  try {
    if (!room) throw new Error('Open a stream link');
    if (discordInvite) {
      const redemption = await fetch(`/api/viewer/${room}/invite`, { method: 'POST',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ code: discordInvite }) });
      if (!redemption.ok) throw new Error((await redemption.json()).message || 'Open a new watch link in Discord');
      discordInvite = null;
      history.replaceState(null, '', location.pathname + location.search);
    }
    const response = await fetch(`/api/viewer/${room}`, { headers: viewerHeaders });
    const access = await response.json();
    if (!response.ok) throw new Error(access.message || 'Stream unavailable');
    viewerAuthorized = access.authenticated;
    $('viewer-access').hidden = viewerAuthorized;
    $('watch-layout').hidden = !viewerAuthorized;
    $('password-form').hidden = viewerAuthorized || !access.password_configured;
    $('access-status').textContent = viewerAuthorized || access.password_configured ? '' : 'The stream owner has not set a password';
    if (viewerAuthorized) window.htmx?.trigger('#source-status', 'refresh');
  } catch (error) {
    viewerAuthorized = false;
    $('viewer-count').textContent = '0';
    $('viewer-list').replaceChildren();
    $('viewer-access').hidden = false;
    $('watch-layout').hidden = true;
    $('password-form').hidden = true;
    $('access-status').textContent = error.message;
  }
  return viewerAuthorized;
}

$('password-form').addEventListener('submit', async event => {
  event.preventDefault();
  $('unlock-stream').disabled = true;
  try {
    const response = await fetch(`/api/viewer/${room}`, { method: 'POST',
      headers: { ...viewerHeaders, 'Content-Type': 'application/json' },
      body: JSON.stringify({ password: $('stream-password').value }) });
    $('stream-password').value = '';
    const result = await response.json();
    if (!response.ok) throw new Error(result.message || 'Access denied');
    await checkViewerAccess();
  } catch (error) { $('access-status').textContent = error.message; }
  finally { $('unlock-stream').disabled = false; }
});
checkViewerAccess();
const canvas = $('video');
const context = canvas.getContext('2d', { alpha: false, desynchronized: true });
const stageControls = $('stage-controls-toggle');
const clips = new ClipControls(() => {
  if (!viewerAuthorized || socket?.readyState !== WebSocket.OPEN) return;
  fetch(`/api/viewer/${room}/keyframe`, { method: 'POST', headers: viewerHeaders })
    .catch(() => {});
});
let core, socket, video, audio, audioContext, volumeGain, source;
let generation = 0, revision = -1, muted = true;
let clipEpoch = 0;
// Reuse existing volume preferences when upgrading to the new application name.
let volume = Math.max(0, Math.min(1, Number(localStorage.getItem('gameroom.volume') ?? localStorage.getItem('screenroom.volume') ?? 1)));
if (!Number.isFinite(volume)) volume = 1;
localStorage.setItem('gameroom.volume', String(volume));
let previousVolume = volume || 1;
let playbackFps = Number(localStorage.getItem('gameroom.playbackFps') || 0);
if (![0, 30, 60, 120].includes(playbackFps)) playbackFps = 0;
let timeline = null;
let fpsStart = 0, fpsFrames = 0, measuredFps = 0;
const timers = new Map(), sounds = new Set();
const MAX_RENDER_FRAMES = 16, MAX_RENDER_DELAY_MS = 250;
const MAX_PENDING_PACKETS = 96, MAX_PENDING_BYTES = 16 * 1024 * 1024;
const MAX_VIDEO_DECODE_QUEUE = 24, MAX_AUDIO_DECODE_QUEUE = 50;
const MAX_AUDIO_CLOCK_DRIFT = 0.025;
let reconnectTimer, opening = false;
let renderOrigin = null, renderSlot = -1;

function resetRendering() {
  for (const [timer, frame] of timers) { clearTimeout(timer); frame.close(); }
  timers.clear();
  renderOrigin = null;
  renderSlot = -1;
  fpsStart = fpsFrames = measuredFps = 0;
}

function keepRenderedFrame(timestamp) {
  if (!playbackFps) return true;
  if (renderOrigin === null || timestamp < renderOrigin) {
    renderOrigin = timestamp;
    renderSlot = -1;
  }
  // Use source time, with tolerance for integer microsecond rounding. Keeping
  // whole cadence slots avoids drift when e.g. 120 FPS is displayed at 60 FPS.
  const slot = Math.floor((timestamp - renderOrigin) * playbackFps / 1e6 + 0.001);
  if (slot <= renderSlot) return false;
  renderSlot = slot;
  return true;
}

function showError(error) {
  $('error').textContent = error.message || String(error);
  $('error').hidden = false;
}

function updateVolume() {
  if (volumeGain) volumeGain.gain.setTargetAtTime(muted ? 0 : volume, audioContext.currentTime, 0.01);
  $('volume').value = String(Math.round(volume * 100));
  $('volume').setAttribute('aria-valuetext', `${Math.round(volume * 100)} percent`);
  $('sound').setAttribute('aria-pressed', String(!muted));
  $('sound').setAttribute('aria-label', muted ? 'Turn sound on' : 'Mute sound');
  $('sound-label').textContent = muted ? 'Sound off' : `Volume ${Math.round(volume * 100)}%`;
}

function clock(timestamp) {
  const pts = timestamp / 1e6;
  if (!timeline) timeline = { pts, wall: performance.now() / 1000 + 0.06 };
  return timeline.wall + pts - timeline.pts;
}

function resetDecoders() {
  resetRendering();
  for (const sound of sounds) { try { sound.stop(); } catch {} }
  sounds.clear();
  if (video && video.state !== 'closed') video.close();
  if (audio && audio.state !== 'closed') audio.close();
  video = audio = null;
  timeline = null;
  revision = -1;
  fpsStart = 0;
  fpsFrames = 0;
  measuredFps = 0;
}

function idle(title = '') {
  $('screen').classList.remove('playing');
  stageControls.setAttribute('aria-expanded', 'false');
  $('waiting').hidden = false;
  $('waiting-title').textContent = title;
  $('waiting-title').hidden = !title;
  $('stream-badge').classList.remove('active');
  $('stream-badge').innerHTML = '<span class="dot"></span> Standby';
}

function stop() {
  generation++;
  clearTimeout(reconnectTimer);
  opening = false;
  if (socket) socket.close();
  socket = null;
  resetDecoders();
  $('watch').disabled = false;
  $('watch-form').hidden = false;
  $('pause').disabled = true;
  $('sound').disabled = true;
  $('volume').disabled = true;
  $('playback-status').textContent = 'Disconnected';
  idle();
}

async function configureVideo(record, current, hardwareAcceleration, decoderError) {
  if (record.revision === revision) return;
  if (record.format === 1 && !record.config.length) throw new Error('Video configuration unavailable');
  const config = { codec: record.codec, optimizeForLatency: true, hardwareAcceleration,
                   codedWidth: source.width, codedHeight: source.height };
  if (record.config.length) config.description = record.config.slice();
  const supported = await VideoDecoder.isConfigSupported(config);
  if (current !== generation) return;
  if (!supported.supported) throw new Error('Decoding unavailable');
  if (video && video.state !== 'closed') video.close();
  const decoder = new VideoDecoder({
    output(frame) {
      if (current !== generation || !keepRenderedFrame(frame.timestamp)) {
        frame.close();
        return;
      }
      const target = clock(frame.timestamp);
      const delay = target * 1000 - performance.now();
      if (delay > MAX_RENDER_DELAY_MS) {
        frame.close();
        return;
      }
      // Limit retained GPU/decoder surfaces even if output arrives in bursts.
      if (timers.size >= MAX_RENDER_FRAMES) {
        const [oldTimer, oldFrame] = timers.entries().next().value;
        clearTimeout(oldTimer);
        timers.delete(oldTimer);
        oldFrame.close();
      }
      const wait = Math.max(0, delay);
      const timer = setTimeout(() => {
        timers.delete(timer);
        if (current === generation) {
          if (canvas.width !== frame.displayWidth || canvas.height !== frame.displayHeight) {
            canvas.width = frame.displayWidth;
            canvas.height = frame.displayHeight;
          }
          context.drawImage(frame, 0, 0, canvas.width, canvas.height);
          $('screen').classList.add('playing');
          $('waiting').hidden = true;
          $('stream-badge').classList.add('active');
          $('stream-badge').innerHTML = '<span class="dot"></span> Live';
          $('picture-size').textContent = `${canvas.width} × ${canvas.height}`;
          const now = performance.now();
          if (!fpsStart) fpsStart = now;
          fpsFrames++;
          if (now - fpsStart >= 1000) {
            measuredFps = fpsFrames * 1000 / (now - fpsStart);
            fpsFrames = 0;
            fpsStart = now;
          }
          $('playback-status').textContent = measuredFps ? `${Math.round(measuredFps)} fps` : 'Playing';
        }
        frame.close();
      }, wait);
      timers.set(timer, frame);
    },
    error(error) {
      if (video === decoder) decoderError(error);
    },
  });
  video = decoder;
  video.configure(config);
  revision = record.revision;
}

function configureAudio(current, recover) {
  audio = new AudioDecoder({
    output(frame) {
      if (current !== generation) {
        frame.close();
        return;
      }
      const target = clock(frame.timestamp);
      const wallNow = performance.now() / 1000;
      if (sounds.size >= MAX_AUDIO_DECODE_QUEUE || target - wallNow > 0.5) {
        frame.close();
        recover();
        return;
      }
      if (audioContext?.state === 'running') {
        const contextNow = audioContext.currentTime;
        const offset = contextNow - wallNow;
        // currentTime advances in render quanta. Keep one clock mapping across
        // packets so those steps do not introduce gaps or overlaps in the audio.
        if (timeline.audioOffset === undefined || Math.abs(offset - timeline.audioOffset) > MAX_AUDIO_CLOCK_DRIFT) {
          timeline.audioOffset = offset;
        }
        const sampleRate = audioContext.sampleRate;
        const packetStart = Math.round((target + timeline.audioOffset) * sampleRate);
        const packetEnd = packetStart + Math.round(frame.numberOfFrames / frame.sampleRate * sampleRate);
        const playAt = Math.max(packetStart, Math.round(contextNow * sampleRate), timeline.audioEnd ?? 0);
        if (playAt >= packetEnd) {
          frame.close();
          return;
        }
        const buffer = audioContext.createBuffer(frame.numberOfChannels, frame.numberOfFrames, frame.sampleRate);
        for (let channel = 0; channel < frame.numberOfChannels; channel++) {
          frame.copyTo(buffer.getChannelData(channel), { planeIndex: channel, format: 'f32-planar' });
        }
        const sound = audioContext.createBufferSource();
        sound.buffer = buffer;
        sound.connect(volumeGain);
        sounds.add(sound);
        sound.onended = () => sounds.delete(sound);
        sound.start(playAt / sampleRate, (playAt - packetStart) / sampleRate);
        timeline.audioEnd = packetEnd;
      } else {
        timeline.audioOffset = undefined;
      }
      frame.close();
    },
    error(error) { if (current === generation) { stop(); showError(error); } },
  });
  audio.configure({ codec: 'opus', sampleRate: 48000, numberOfChannels: 2 });
}

async function watch({ retrying = false, hardwareAcceleration = 'no-preference' } = {}) {
  if (opening || socket) return;
  clearTimeout(reconnectTimer);
  opening = true;
  const current = ++generation;
  const authorized = await checkViewerAccess();
  if (current !== generation) return;
  opening = false;
  if (!authorized) return;
  if (!window.isSecureContext || !window.VideoDecoder || !window.AudioDecoder) {
    showError(new Error('Secure connection and browser video/audio decoding required'));
    return;
  }
  $('error').hidden = true;
  $('watch').disabled = true;
  opening = true;
  try {
    if (!audioContext) {
      audioContext = new AudioContext({ sampleRate: 48000, latencyHint: 'interactive' });
      volumeGain = audioContext.createGain();
      volumeGain.connect(audioContext.destination);
      volumeGain.gain.value = muted ? 0 : volume;
    }
    audioContext.resume().catch(error => { if (!muted) showError(error); });
    const initialized = await MediaCore.create();
    if (current !== generation) return;
    core = initialized;
    opening = false;
    const protocols = ['gameroom'];
    if (viewerToken) {
      const encodedName = btoa(String.fromCharCode(...new TextEncoder().encode(nickname.value)))
        .replaceAll('+', '-').replaceAll('/', '_').replace(/=+$/, '');
      protocols.push(`token.${viewerToken}`, `name.${encodedName}`);
    }
    socket = new WebSocket(`${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}/watch/${room}`, protocols);
    socket.binaryType = 'arraybuffer';
    socket.onopen = () => {
      if (current !== generation) return;
      $('watch-form').hidden = true;
      $('pause').disabled = false;
      $('sound').disabled = false;
      $('volume').disabled = false;
      idle('Waiting for video');
      $('playback-status').textContent = 'Connected';
    };
    // Rejoining requests a fresh keyframe. Give each Watch action one retry.
    const recover = (message = 'Device cannot keep up with this stream', acceleration = hardwareAcceleration) => {
      if (current !== generation) return;
      stop();
      if (retrying) {
        checkViewerAccess();
        showError(new Error(message));
      } else {
        $('playback-status').textContent = 'Reconnecting';
        reconnectTimer = setTimeout(() => watch({ retrying: true, hardwareAcceleration: acceleration }), 250);
      }
    };
    const decoderError = error => {
      if (current !== generation) return;
      const codec = source?.codec?.toUpperCase() || 'Video';
      const message = `${codec} decoder: ${error.message}`;
      if (source?.codec === 'av1' && !retrying) {
        recover(message, 'prefer-software');
      } else {
        stop();
        showError(new Error(message));
      }
    };
    let pending = Promise.resolve(), queuedPackets = 0, queuedBytes = 0;
    socket.onmessage = event => {
      if (current !== generation) return;
      const bytes = typeof event.data === 'string' ? event.data.length * 2 : event.data.byteLength;
      if (queuedPackets >= MAX_PENDING_PACKETS || queuedBytes + bytes > MAX_PENDING_BYTES) {
        recover();
        return;
      }
      queuedPackets++;
      queuedBytes += bytes;
      pending = pending.then(async () => {
        if (current !== generation) return;
        if (typeof event.data === 'string') {
          const info = JSON.parse(event.data);
          resetDecoders();
          // A new WASM instance clears the previous source's codec configuration.
          core = new MediaCore(core.module);
          if (info.type === 'offline') {
            source = null;
            idle('Source offline');
            $('playback-status').textContent = 'Connected';
          } else if (info.type === 'source') {
            source = info;
            clipEpoch++;
            configureAudio(current, recover);
            idle('Waiting for video');
          }
          return;
        }
        const record = core.process(event.data);
        if (record.kind === 1) {
          try {
            await configureVideo(record, current, hardwareAcceleration, decoderError);
            if (current !== generation) return;
            if (video.decodeQueueSize >= MAX_VIDEO_DECODE_QUEUE) return recover();
            video.decode(new EncodedVideoChunk({ type: record.key ? 'key' : 'delta', timestamp: record.timestamp,
                                                duration: record.duration, data: record.data }));
          } catch (error) {
            decoderError(error);
            return;
          }
        } else if (audio) {
          if (audio.decodeQueueSize >= MAX_AUDIO_DECODE_QUEUE) return recover();
          audio.decode(new EncodedAudioChunk({ type: 'key', timestamp: record.timestamp,
                                              duration: record.duration, data: record.data }));
        }
        clips.append(record, source, clipEpoch);
      }).catch(error => { if (current === generation) { stop(); showError(error); } })
        .finally(() => { queuedPackets--; queuedBytes -= bytes; });
    };
    socket.onerror = () => { if (current === generation) showError(new Error('Stream connection failed')); };
    socket.onclose = event => {
      if (current !== generation) return;
      if (event.code === 1013) return recover('Connection stalled');
      if (event.code === 1006) return recover('Stream connection lost');
      stop();
      checkViewerAccess();
    };
  } catch (error) { if (current === generation) { stop(); showError(error); } }
}

$('watch-form').addEventListener('submit', event => {
  event.preventDefault();
  if (viewerToken) {
    nickname.value = nickname.value.trim();
    if (!nickname.reportValidity()) return;
    sessionStorage.setItem('gameroom.viewerName', nickname.value);
  }
  watch();
});
$('pause').addEventListener('click', stop);
$('sound').addEventListener('click', () => {
  muted = !muted;
  if (!muted && volume === 0) volume = previousVolume;
  updateVolume();
  if (!muted) audioContext?.resume().catch(showError);
});
$('volume').addEventListener('input', event => {
  volume = Number(event.target.value) / 100;
  muted = volume === 0;
  if (volume > 0) previousVolume = volume;
  localStorage.setItem('gameroom.volume', String(volume));
  updateVolume();
  if (!muted) audioContext?.resume().catch(showError);
});
const screen = $('screen');
const fullscreen = $('fullscreen');
const settingsToggle = $('playback-settings-toggle');
function toggleDisclosure(button) {
  button.setAttribute('aria-expanded', String(button.getAttribute('aria-expanded') === 'false'));
}
stageControls.addEventListener('click', () => toggleDisclosure(stageControls));
settingsToggle.addEventListener('click', () => toggleDisclosure(settingsToggle));
canvas.addEventListener('click', () => {
  if (stageControls.getClientRects().length) {
    stageControls.focus({ preventScroll: true });
    toggleDisclosure(stageControls);
  }
});
$('player-stage').addEventListener('keydown', event => {
  if (event.key === 'Escape' && stageControls.getClientRects().length &&
      stageControls.getAttribute('aria-expanded') === 'true') {
    stageControls.focus({ preventScroll: true });
    stageControls.setAttribute('aria-expanded', 'false');
  }
});
fullscreen.hidden = !document.fullscreenEnabled || !screen.requestFullscreen;
fullscreen.addEventListener('click', () => {
  (document.fullscreenElement ? document.exitFullscreen() : screen.requestFullscreen()).catch(showError);
});
$('playback-fps').value = String(playbackFps);
$('playback-fps').addEventListener('change', event => {
  const selected = Number(event.target.value);
  playbackFps = [0, 30, 60, 120].includes(selected) ? selected : 0;
  localStorage.setItem('gameroom.playbackFps', String(playbackFps));
  resetRendering();
});
window.addEventListener('pagehide', stop);
updateVolume();
