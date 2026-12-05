export class MediaCore {
  static async create(url = '/core.wasm') {
    const response = await fetch(url);
    if (!response.ok) throw new Error('The playback core could not be loaded.');
    const module = await WebAssembly.compile(await response.arrayBuffer());
    return new MediaCore(module);
  }
  constructor(module) { this.module = module; this.wasm = new WebAssembly.Instance(module, {}).exports; }
  process(buffer) {
    const input = new Uint8Array(buffer);
    const w = this.wasm;
    if (input.length > w.input_capacity()) throw new Error('Media packet is too large.');
    new Uint8Array(w.memory.buffer, w.input_ptr(), input.length).set(input);
    const kind = w.process_packet(input.length);
    if (kind < 0) throw new Error(`Invalid media packet (${kind}).`);
    return {
      kind, key: !!(w.packet_flags() & 1), timestamp: Number(w.timestamp_us()),
      duration: w.duration_us(), revision: w.config_revision(),
      codec: new TextDecoder().decode(new Uint8Array(w.memory.buffer, w.codec_string_ptr(), w.codec_string_len())),
      format: w.video_format(),
      config: new Uint8Array(w.memory.buffer, w.config_ptr(), w.config_len()),
      data: new Uint8Array(w.memory.buffer, w.output_ptr(), w.output_len()),
    };
  }
}
