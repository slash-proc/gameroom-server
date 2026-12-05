"""Exercise real encoded HEVC/AV1 through the production WASM module."""
import re
import struct
import subprocess
import unittest

from tests.media import packet
from server.core import MediaCore, ROOT


class CodecTests(unittest.TestCase):
    def test_hevc_and_av1_preserve_decodable_bitstreams(self):
        directory = ROOT / 'build/test-codecs'
        directory.mkdir(parents=True, exist_ok=True)
        for codec in ('hevc', 'av1'):
            with self.subTest(codec=codec):
                path = directory / ('video.hevc' if codec == 'hevc' else 'video.ivf')
                command = ['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc2=size=320x180:rate=30',
                           '-frames:v', '6', '-pix_fmt', 'yuv420p', '-threads', '2']
                if codec == 'hevc':
                    command += ['-c:v', 'libx265', '-preset', 'ultrafast', '-tune', 'zerolatency', '-x265-params',
                                'aud=1:repeat-headers=1:keyint=3:min-keyint=3:scenecut=0:pools=1:frame-threads=1:log-level=error', '-f', 'hevc']
                else:
                    command += ['-c:v', 'libaom-av1', '-cpu-used', '8', '-lag-in-frames', '0', '-g', '3', '-f', 'ivf']
                subprocess.run(command + [str(path)], check=True)
                data = path.read_bytes()
                if codec == 'hevc':
                    positions = [m.start() for m in re.finditer(b'\x00\x00(?:\x00)?\x01\x46', data)]
                    frames = [data[p:q] for p, q in zip(positions, positions[1:] + [len(data)])]
                else:
                    frames = []
                    offset = 32
                    while offset < len(data):
                        size = struct.unpack_from('<I', data, offset)[0]
                        frames.append(data[offset + 12:offset + 12 + size])
                        offset += 12 + size
                self.assertEqual(len(frames), 6)
                core = MediaCore()
                for i, frame in enumerate(frames):
                    info = core.process(packet(1, frame, i * 33333, 33333, i, i % 3 == 0, 2 if codec == 'hevc' else 3))
                    self.assertTrue(info['codec'].startswith('hev1.' if codec == 'hevc' else 'av01.'))
                    self.assertEqual(core.output(), frame)
                # The output remains byte-identical to the independently encoded input.
                self.assertGreater(core.call('config_revision'), 0)
