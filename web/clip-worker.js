const MiB = 1024 * 1024;
const MAX_BUFFER = 512 * MiB;
const HEADER_BYTES = 20;
const EXPORT_NAME = 'clip.mp4';
const header = new DataView(new ArrayBuffer(HEADER_BYTES));
const codecs = { avc1: 'avc', hev1: 'hevc', hvc1: 'hevc', av01: 'av1' };

let root, directory, quotaTimer, releaseLock, session;
let segments = [], current, sequence = 0, bytes = 0, budget = 0;
let usage, quota, videoConfig, paused, saving = false;
let lastReport = -Infinity;
let jobs = Promise.resolve();

function enqueue(operation) {
  jobs = jobs.then(operation).catch(() => postMessage({ type: 'error' }));
}

function report(force = false) {
  const now = performance.now();
  if (!force && now - lastReport < 250) return;
  lastReport = now;
  const seconds = segments.length ? (segments.at(-1).end - segments[0].start) / 1e6 : 0;
  postMessage({ type: 'stats', seconds, bytes, budget, usage, quota,
    status: paused || (segments.length ? '' : budget ? 'Waiting for keyframe' : 'Storage limit reached') });
}

async function open() {
  const opfs = await navigator.storage.getDirectory();
  root = await opfs.getDirectoryHandle('gameroom-clips', { create: true });
  session = `session-${crypto.randomUUID()}`;
  // An active tab holds its directory lock. A later opt-in can remove files
  // from a tab that went away without processing the Close message.
  await new Promise((resolve, reject) => {
    navigator.locks.request(session, () => {
      resolve();
      return new Promise(release => { releaseLock = release; });
    }).catch(reject);
  });
  directory = await root.getDirectoryHandle(session, { create: true });
  for await (const name of root.keys()) {
    if (name === session || !name.startsWith('session-')) continue;
    await navigator.locks.request(name, { ifAvailable: true }, lock => {
      if (lock) return root.removeEntry(name, { recursive: true }).catch(() => {});
    });
  }
  await estimate();
  postMessage({ type: 'ready' });
  quotaTimer = setInterval(() => enqueue(estimate), 5000);
}

function closeAccess(segment) {
  if (segment.access && !segment.pinned) {
    segment.access.close();
    segment.access = undefined;
  }
}

async function evict() {
  const segment = segments.shift();
  if (segment === current) current = undefined;
  bytes -= segment.size;
  segment.retired = true;
  closeAccess(segment);
  if (!segment.pinned) await directory.removeEntry(segment.name);
}

async function estimate() {
  try {
    ({ usage, quota } = await navigator.storage.estimate());
  } catch {
    usage = quota = undefined;
  }
  if (Number.isFinite(usage) && Number.isFinite(quota)) {
    // Leave room for an export of the entire buffer, plus container overhead.
    budget = Math.max(0, Math.min(MAX_BUFFER, Math.floor((quota - usage + bytes - 8 * MiB) / 2)));
  } else {
    usage = quota = undefined;
    budget = Math.min(MAX_BUFFER, 64 * MiB);
  }
  while (bytes > budget && segments.length) await evict();
  report(true);
}

function write(access, data, at) {
  if (access.write(data, { at }) !== data.byteLength) {
    throw new DOMException('Incomplete clip write', 'QuotaExceededError');
  }
}

async function record(packet) {
  const { kind, key, timestamp, duration, data, decoderConfig } = packet;
  if (decoderConfig) {
    while (segments.length) await evict();
    videoConfig = decoderConfig;
  }
  const startsSegment = kind === 1 && key;
  if (!startsSegment && !current) return;
  const size = HEADER_BYTES + data.byteLength;
  // The head of the buffer must always be independently decodable.
  while (segments.length && bytes + size > budget) await evict();
  if (bytes + size > budget || (!startsSegment && !current)) return;
  if (startsSegment) {
    if (current) closeAccess(current);
    const name = `segment-${sequence++}`;
    const file = await directory.getFileHandle(name, { create: true });
    let access;
    try {
      access = await file.createSyncAccessHandle();
    } catch (error) {
      await directory.removeEntry(name).catch(() => {});
      throw error;
    }
    current = { name, file, access, size: 0, start: timestamp, end: timestamp };
    segments.push(current);
  }

  header.setFloat64(0, timestamp, true);
  header.setUint32(8, duration, true);
  header.setUint32(12, data.byteLength, true);
  header.setUint8(16, kind);
  header.setUint8(17, Number(key));
  write(current.access, new Uint8Array(header.buffer), current.size);
  write(current.access, data, current.size + HEADER_BYTES);
  current.size += size;
  bytes += size;
  if (kind === 1) current.end = Math.max(current.end, timestamp + duration);
  else current.hasAudio = true;
}

function pause(status) {
  paused = status;
  postMessage({ type: 'paused', status });
  report(true);
}

async function capture(packets) {
  try {
    if (!paused) for (const packet of packets) await record(packet);
  } catch (error) {
    // A partial write can leave extra bytes after the last complete record.
    // The logical size used for exports only includes complete records.
    if (current?.size === 0) {
      const empty = segments.pop();
      closeAccess(empty);
      current = undefined;
      await directory.removeEntry(empty.name).catch(() => {});
    }
    pause(error.name === 'QuotaExceededError' ? 'Storage limit reached' : 'Clip capture paused');
    await estimate().catch(() => {});
  } finally {
    postMessage({ type: 'ack', packets: packets.length, bytes: packets.reduce((total, packet) => total + packet.data.byteLength, 0) });
  }
  report();
}

function read(access, data, at) {
  if (access.read(data, { at }) !== data.byteLength) throw new Error('Incomplete clip read');
}

async function mux(snapshot, start, end, config) {
  const { Output, Mp4OutputFormat, StreamTarget, EncodedPacket, EncodedVideoPacketSource, EncodedAudioPacketSource } =
    await import('/vendor/mediabunny.min.mjs');
  const video = new EncodedVideoPacketSource(codecs[config.codec.split('.')[0]]);
  const lastAudioSegment = snapshot.findLastIndex(({ hasAudio }) => hasAudio);
  const audio = lastAudioSegment >= 0 ? new EncodedAudioPacketSource('opus') : null;
  const file = await directory.getFileHandle(EXPORT_NAME, { create: true });
  const access = await file.createSyncAccessHandle();
  const writable = new WritableStream({
    write({ data, position }) { write(access, data, position); },
  });
  const output = new Output({
    format: new Mp4OutputFormat({ fastStart: false }),
    target: new StreamTarget(writable, { chunked: true, chunkSize: MiB }),
  });
  try {
    output.addVideoTrack(video);
    if (audio) output.addAudioTrack(audio);
    await output.start();
    const recordHeader = new DataView(new ArrayBuffer(HEADER_BYTES));
    const rawHeader = new Uint8Array(recordHeader.buffer);
    let videoMetadata = { decoderConfig: config };
    let audioMetadata = { decoderConfig: { codec: 'opus', numberOfChannels: 2, sampleRate: 48000 } };
    let packetCount = 0;
    for (const [index, { segment, size }] of snapshot.entries()) {
      const input = segment.access ?? await segment.file.createSyncAccessHandle();
      try {
        let offset = 0;
        while (offset < size) {
          read(input, rawHeader, offset);
          const timestamp = recordHeader.getFloat64(0, true);
          const duration = recordHeader.getUint32(8, true);
          const length = recordHeader.getUint32(12, true);
          const isVideo = recordHeader.getUint8(16) === 1;
          const key = recordHeader.getUint8(17);
          offset += HEADER_BYTES;
          if (timestamp >= start && (isVideo || timestamp + duration <= end)) {
            const data = new Uint8Array(length);
            read(input, data, offset);
            const packet = new EncodedPacket(data, key || !isVideo ? 'key' : 'delta',
              (timestamp - start) / 1e6, duration / 1e6);
            if (isVideo) {
              await video.add(packet, videoMetadata);
              videoMetadata = undefined;
            } else {
              await audio.add(packet, audioMetadata);
              audioMetadata = undefined;
            }
          }
          offset += length;
          if (++packetCount % 128 === 0) await new Promise(resolve => setTimeout(resolve, 0));
        }
      } finally {
        if (input !== segment.access) input.close();
      }
      // Stop the muxer waiting for audio packets after the last audio segment.
      if (index === lastAudioSegment) audio.close();
    }
    await output.finalize();
    access.flush();
  } catch (error) {
    await output.cancel().catch(() => {});
    throw error;
  } finally {
    access.close();
  }
  return file.getFile();
}

async function finishSave(snapshot) {
  for (const { segment } of snapshot) {
    segment.pinned = false;
    if (segment !== current) closeAccess(segment);
    if (segment.retired) await directory.removeEntry(segment.name).catch(() => {});
  }
  saving = false;
  await estimate();
}

function save(seconds) {
  if (saving) return;
  const everything = seconds === null;
  if (!segments.length || (!everything && (!Number.isFinite(seconds) || seconds <= 0))) {
    postMessage({ type: 'save-error', status: 'No clip available' });
    return;
  }
  const end = segments.at(-1).end;
  const startIndex = everything ? 0 :
    segments.findLastIndex(segment => segment.start <= end - Math.round(seconds * 1e6));
  if (startIndex < 0) {
    postMessage({ type: 'save-error', status: 'Clip exceeds buffer' });
    return;
  }
  const snapshot = segments.slice(startIndex).map(segment => {
    segment.pinned = true;
    return { segment, size: segment.size, hasAudio: segment.hasAudio };
  });
  const start = snapshot[0].segment.start;
  const config = videoConfig;
  saving = true;
  // Keep the selected files until the export finishes, even if capture evicts
  // them or the stream changes. Capture and playback continue during export.
  (async () => {
    await directory.removeEntry(EXPORT_NAME).catch(error => {
      if (error.name !== 'NotFoundError') throw error;
    });
    const file = await mux(snapshot, start, end, config);
    return { type: 'saved', file, seconds: (end - start) / 1e6 };
  })().catch(async error => {
    await directory.removeEntry(EXPORT_NAME).catch(() => {});
    return { type: 'save-error', status: error.name === 'QuotaExceededError' ? 'Storage limit reached' : 'Clip save failed' };
  }).then(result => enqueue(async () => {
    await finishSave(snapshot);
    postMessage(result);
  }));
}

async function shutdown() {
  clearInterval(quotaTimer);
  try {
    if (current) closeAccess(current);
    if (directory) await root.removeEntry(session, { recursive: true });
  } finally {
    releaseLock?.();
    postMessage({ type: 'closed' });
  }
}

enqueue(open);
self.onmessage = ({ data }) => enqueue(() => {
  if (data.type === 'close') return shutdown();
  if (!directory) return;
  if (data.type === 'packets') return capture(data.packets);
  if (data.type === 'pause') pause('Clip capture paused');
  if (data.type === 'save') save(data.seconds);
});
