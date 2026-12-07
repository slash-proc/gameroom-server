const MAX_PENDING_BYTES = 16 * 1024 * 1024;
const MAX_PENDING_PACKETS = 512;
const KEYFRAME_INTERVAL_MS = 2000;

function sizeLabel(bytes) {
  if (bytes >= 1e9) return `${(bytes / 1e9).toFixed(1)} GB`;
  if (bytes >= 1e6) return `${(bytes / 1e6).toFixed(1)} MB`;
  if (bytes >= 1e3) return `${Math.round(bytes / 1e3)} kB`;
  return `${bytes} B`;
}

export class ClipControls {
  constructor(requestKeyframe) {
    this.requestKeyframe = requestKeyframe;
    const field = name => document.getElementById(`clip-${name}`);
    this.toggle = field('toggle');
    this.details = field('details');
    this.form = field('form');
    this.length = field('length');
    this.save = field('save');
    this.presets = field('presets').querySelectorAll('button');
    this.status = field('status');
    this.buffered = field('buffered');
    this.size = field('size');
    this.storage = field('storage');
    this.toggle.checked = false;
    this.toggle.addEventListener('change', () => this.toggle.checked ? this.enable() : this.disable());
    this.length.addEventListener('input', () => {
      this.chosenLength = true;
      this.updateSave();
    });
    this.form.addEventListener('submit', event => {
      event.preventDefault();
      this.requestSave(this.length.valueAsNumber);
    });
    for (const button of this.presets) {
      button.addEventListener('click', () => {
        this.requestSave(button.dataset.seconds === 'all' ? null : Number(button.dataset.seconds));
      });
    }
  }

  enable() {
    this.details.hidden = false;
    this.status.textContent = 'Opening clip storage';
    this.available = this.pendingBytes = this.pendingPackets = 0;
    this.nextKeyframeRequest = 0;
    this.buffered.textContent = '0 s';
    this.size.textContent = '0 B';
    this.storage.textContent = 'Unavailable';
    this.length.value = '';
    this.chosenLength = false;
    this.updateSave();
    const worker = new Worker('/clip-worker.js', { type: 'module' });
    this.worker = worker;
    worker.onmessage = ({ data }) => {
      if (this.worker !== worker) return;
      if (data.type === 'stats') {
        this.available = Math.floor(data.seconds * 10) / 10;
        this.buffered.textContent = this.available ? `${this.available.toFixed(1)} s` : '0 s';
        this.size.textContent = `${sizeLabel(data.bytes)} / ${sizeLabel(data.budget)}`;
        this.storage.textContent = data.quota === undefined
          ? 'Unavailable' : `${sizeLabel(data.usage)} / ${sizeLabel(data.quota)} (estimated)`;
        if (!this.saving) this.status.textContent = this.saveMessage || data.status;
        this.updateSave();
      } else if (data.type === 'ready') {
        this.capturing = true;
      } else if (data.type === 'ack') {
        this.pendingBytes -= data.bytes;
        this.pendingPackets -= data.packets;
      } else if (data.type === 'saved') {
        URL.revokeObjectURL(this.downloadUrl || '');
        this.downloadUrl = URL.createObjectURL(data.file);
        const link = document.createElement('a');
        link.href = this.downloadUrl;
        link.download = `gameroom-${new Date().toISOString().replace(/[:.]/g, '-')}.mp4`;
        link.click();
        this.finishSave(`Download started (${data.seconds.toFixed(1)} s)`);
      } else if (data.type === 'save-error') {
        this.finishSave(data.status);
      } else if (data.type === 'paused') {
        this.capturing = false;
        this.saveMessage = undefined;
        this.status.textContent = data.status;
      } else if (data.type === 'error') {
        this.unavailable(worker);
      }
    };
    worker.onerror = () => this.unavailable(worker);
  }

  disable() {
    this.capturing = false;
    clearTimeout(this.batchTimer);
    this.batchTimer = this.batch = this.configuration = this.saveMessage = undefined;
    const worker = this.worker;
    this.worker = undefined;
    if (worker) {
      worker.onmessage = ({ data }) => { if (data.type === 'closed') worker.terminate(); };
      worker.onerror = () => worker.terminate();
      worker.postMessage({ type: 'close' });
    }
    URL.revokeObjectURL(this.downloadUrl || '');
    this.downloadUrl = undefined;
    this.details.hidden = true;
    this.status.textContent = '';
    this.status.hidden = true;
  }

  unavailable(worker) {
    if (this.worker !== worker) return;
    this.toggle.checked = false;
    this.finishSave('');
    this.disable();
    this.status.hidden = false;
    this.status.textContent = 'Clip storage unavailable';
  }

  finishSave(message) {
    this.saving = false;
    this.toggle.disabled = false;
    this.saveMessage = this.status.textContent = message;
    this.updateSave();
  }

  requestSave(seconds) {
    if (!this.worker || this.saving) return;
    this.flush();
    this.saving = true;
    this.saveMessage = undefined;
    this.toggle.disabled = true;
    this.status.textContent = 'Saving clip';
    this.updateSave();
    this.worker.postMessage({ type: 'save', seconds });
  }

  updateSave() {
    this.status.hidden = false;
    const wholeSeconds = Math.floor(this.available);
    this.length.max = wholeSeconds;
    this.length.disabled = !wholeSeconds;
    if (!this.chosenLength) this.length.value = wholeSeconds ? Math.min(30, wholeSeconds) : '';
    this.save.disabled = this.saving || !wholeSeconds || !this.length.value || !this.length.validity.valid;
    for (const button of this.presets) {
      const required = button.dataset.seconds === 'all' ? 0.1 : Number(button.dataset.seconds);
      button.disabled = this.saving || this.available < required;
    }
  }

  append({ kind, key, revision, codec, config, timestamp, duration, data }, source, epoch) {
    if (!this.capturing) return;
    let decoderConfig;
    if (kind === 1 && (this.configuration?.epoch !== epoch || this.configuration.revision !== revision)) {
      this.configuration = { epoch, revision };
      decoderConfig = { codec, codedWidth: source.width, codedHeight: source.height };
      if (config.length) decoderConfig.description = config.slice();
      this.nextKeyframeRequest = 0;
    }
    if (!this.configuration) return;
    if (this.pendingBytes + data.byteLength > MAX_PENDING_BYTES || this.pendingPackets >= MAX_PENDING_PACKETS) {
      this.flush();
      this.capturing = false;
      this.worker.postMessage({ type: 'pause' });
      return;
    }
    if (kind === 1) {
      const now = performance.now();
      if (key) {
        this.nextKeyframeRequest = now + KEYFRAME_INTERVAL_MS;
      } else if (now >= this.nextKeyframeRequest) {
        this.nextKeyframeRequest = now + KEYFRAME_INTERVAL_MS;
        this.requestKeyframe();
      }
    }
    this.batch ??= [];
    this.batch.push({ kind, key, timestamp, duration, data: data.slice(), decoderConfig });
    this.pendingBytes += data.byteLength;
    this.pendingPackets++;
    this.batchTimer ??= setTimeout(() => this.flush(), 50);
  }

  flush() {
    clearTimeout(this.batchTimer);
    this.batchTimer = undefined;
    if (!this.batch) return;
    const packets = this.batch;
    this.batch = undefined;
    this.worker.postMessage({ type: 'packets', packets }, packets.map(packet => packet.data.buffer));
  }
}
