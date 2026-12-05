"""Run the exact same compiled WASM media core used by the browser."""
from pathlib import Path
import wasmtime

ROOT = Path(__file__).resolve().parents[1]
WASM_PATH = ROOT / "web" / "core.wasm"


class MediaCore:
    _engine = wasmtime.Engine()
    _module = None

    def __init__(self):
        if self.__class__._module is None:
            self.__class__._module = wasmtime.Module.from_file(self._engine, str(WASM_PATH))
        self.store = wasmtime.Store(self._engine)
        self.instance = wasmtime.Instance(self.store, self._module, [])
        self.exports = self.instance.exports(self.store)
        self.memory = self.exports["memory"]
        self.pointer = self.call("input_ptr")
        self.capacity = self.call("input_capacity")

    def call(self, name, *args):
        return self.exports[name](self.store, *args)

    def process(self, packet: bytes):
        if len(packet) > self.capacity:
            raise ValueError("Media packet exceeds 4 MiB")
        self.memory.write(self.store, packet, self.pointer)
        kind = self.call("process_packet", len(packet))
        if kind < 0:
            raise ValueError(f"WASM rejected media packet ({kind})")
        return {
            "kind": kind,
            "key": bool(self.call("packet_flags") & 1),
            "codec": bytes(self.memory.read(self.store, self.call('codec_string_ptr'), self.call('codec_string_ptr') + self.call('codec_string_len'))).decode('ascii'),
            "format": self.call('video_format'),
            "timestamp": self.call("timestamp_us"),
            "duration": self.call("duration_us"),
        }

    def output(self):
        p, n = self.call("output_ptr"), self.call("output_len")
        return bytes(self.memory.read(self.store, p, p + n))
