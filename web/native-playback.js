import { EncodedAudioPacketSource, EncodedPacket, EncodedVideoPacketSource, Mp4OutputFormat, NullTarget, Output } from '/vendor/mediabunny.min.mjs';

const videoCodecs = { avc1: 'avc', avc3: 'avc', av01: 'av1', hev1: 'hevc', hvc1: 'hevc' };
const MAX_FRAGMENT_BYTES = 48 * 1024 * 1024;
const MAX_FRAGMENT_SECONDS = 5;
const MAX_LIVE_DELAY = 3;
const LIVE_BUFFER = 1;
const BUFFER_BEHIND = 6;

function mediaEvent(target, name, signal, action) {
  return new Promise((resolve, reject) => {
    if (signal.aborted) {
      resolve();
      return;
    }
    const cleanup = () => {
      target.removeEventListener(name, complete);
      target.removeEventListener('error', failed);
      signal.removeEventListener('abort', complete);
    };
    const complete = () => { cleanup(); resolve(); };
    const failed = () => { cleanup(); reject(new Error('Browser media buffer failed')); };
    target.addEventListener(name, complete, { once: true });
    target.addEventListener('error', failed, { once: true });
    signal.addEventListener('abort', complete, { once: true });
    try { action?.(); } catch (error) { cleanup(); reject(error); }
  });
}

class FragmentedTrack {
  constructor(record, info, origin, signal) {
    this.signal = signal;
    this.origin = record.timestamp;
    this.offset = (record.timestamp - origin) / 1e6;
    this.isVideo = record.kind === 1;
    this.boxes = [];
    this.pendingBytes = 0;
    this.fragmentStart = 0;
    if (this.isVideo) {
      const codec = videoCodecs[record.codec.split('.')[0]];
      if (!codec) throw new Error('Video codec unavailable in this browser');
      this.source = new EncodedVideoPacketSource(codec);
      this.decoderConfig = { codec: record.codec, codedWidth: info.width, codedHeight: info.height };
      if (record.config.length) this.decoderConfig.description = record.config.slice();
    } else {
      this.source = new EncodedAudioPacketSource('opus');
      this.decoderConfig = { codec: 'opus', numberOfChannels: info.channels, sampleRate: info.sampleRate };
    }
    const addBox = box => { this.boxes.push(box); };
    this.output = new Output({
      format: new Mp4OutputFormat({
        fastStart: 'fragmented',
        minimumFragmentDuration: this.isVideo ? 0.6 : 0.25,
        onFtyp: addBox,
        onMoov: addBox,
        onMoof: addBox,
        onMdat: box => {
          addBox(box);
          this.fragmentReady = true;
        },
      }),
      target: new NullTarget(),
    });
    if (this.isVideo) this.output.addVideoTrack(this.source);
    else this.output.addAudioTrack(this.source);
    this.started = this.output.start();
  }

  async append(record) {
    if (record.timestamp < this.origin || this.signal.aborted) return;
    const timestamp = (record.timestamp - this.origin) / 1e6;
    this.pendingBytes += record.data.byteLength;
    if (this.pendingBytes > MAX_FRAGMENT_BYTES || timestamp - this.fragmentStart > MAX_FRAGMENT_SECONDS) {
      throw new Error('Live fragment buffer limit reached');
    }
    const packet = new EncodedPacket(record.data.slice(), !this.isVideo || record.key ? 'key' : 'delta',
                                     timestamp, record.duration / 1e6);
    await this.started;
    if (this.signal.aborted) return;
    await this.source.add(packet, this.decoderConfig ? { decoderConfig: this.decoderConfig } : undefined);
    this.decoderConfig = null;
    this.latestTimestamp = timestamp;
  }

  async prepare(mediaSource) {
    if (this.buffer || !this.fragmentReady || this.signal.aborted) return;
    const mimeType = await this.output.getMimeType();
    if (this.signal.aborted) return;
    if (!MediaSource.isTypeSupported(mimeType)) {
      throw new Error(`${this.isVideo ? 'Video' : 'Opus audio'} playback unavailable in this browser`);
    }
    this.buffer = mediaSource.addSourceBuffer(mimeType);
    this.buffer.timestampOffset = this.offset;
  }

  async flush(currentTime) {
    if (!this.fragmentReady || this.signal.aborted) return;
    const buffer = this.buffer;
    const keepFrom = currentTime - BUFFER_BEHIND;
    if (buffer.buffered.length && buffer.buffered.start(0) < keepFrom - 1) {
      await mediaEvent(buffer, 'updateend', this.signal, () => buffer.remove(0, keepFrom));
    }
    if (this.signal.aborted) return;
    const fragment = new Uint8Array(this.boxes.reduce((size, box) => size + box.byteLength, 0));
    let position = 0;
    for (const box of this.boxes) {
      fragment.set(box, position);
      position += box.byteLength;
    }
    this.boxes.length = 0;
    this.fragmentReady = false;
    this.fragmentStart = this.latestTimestamp;
    this.pendingBytes = 0;
    await mediaEvent(buffer, 'updateend', this.signal, () => buffer.appendBuffer(fragment));
  }

  close() {
    this.boxes.length = 0;
    this.output.cancel().catch(() => {});
  }
}

export class NativePlayback {
  constructor(element, info, keyframe, requestKeyframe) {
    this.element = element;
    this.info = info;
    this.origin = keyframe.timestamp;
    this.revision = keyframe.revision;
    this.requestKeyframe = requestKeyframe;
    this.lastKeyframe = keyframe.timestamp;
    this.controller = new AbortController();
    this.media = new MediaSource();
    this.ready = mediaEvent(this.media, 'sourceopen', this.controller.signal);
    this.url = URL.createObjectURL(this.media);
    this.element.src = this.url;
    this.element.hidden = false;
  }

  async append(record) {
    if (record.timestamp < this.origin) return;
    await this.ready;
    if (this.controller.signal.aborted) return;
    if (record.kind === 1) {
      if (record.key) {
        this.lastKeyframe = record.timestamp;
      } else if (record.timestamp - this.lastKeyframe >= 1.25e6) {
        // The muxer starts each fragment on a keyframe. Keep long-GOP
        // sources moving, using the room's existing rate-limited endpoint.
        this.lastKeyframe = record.timestamp;
        this.requestKeyframe();
      }
      this.video ??= new FragmentedTrack(record, this.info, this.origin, this.controller.signal);
      await this.video.append(record);
    } else {
      this.audio ??= new FragmentedTrack(record, this.info, this.origin, this.controller.signal);
      await this.audio.append(record);
    }
    if (!this.video.buffer && !this.video.fragmentReady) return;
    const starting = !this.video.buffer;
    await this.video.prepare(this.media);
    await this.audio?.prepare(this.media);
    await this.video.flush(this.element.currentTime);
    await this.audio?.flush(this.element.currentTime);
    if (this.controller.signal.aborted) return;
    const ranges = this.element.buffered;
    if (ranges.length) {
      const start = ranges.start(ranges.length - 1);
      const end = ranges.end(ranges.length - 1);
      if (this.element.currentTime < start || end - this.element.currentTime > MAX_LIVE_DELAY) {
        this.element.currentTime = Math.max(start, end - LIVE_BUFFER);
      }
    }
    return starting;
  }

  close() {
    this.controller.abort();
    this.video?.close();
    this.audio?.close();
    this.element.pause();
    this.element.removeAttribute('src');
    this.element.load();
    this.element.hidden = true;
    URL.revokeObjectURL(this.url);
  }
}
