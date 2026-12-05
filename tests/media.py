"""Test-only wire encoder and generated-media fixtures."""
import asyncio
import json
from pathlib import Path
import re
import struct
import subprocess
import tempfile

HEADER = struct.Struct("<4sBBBBIIQII")
MAX_PACKET = 4 * 1024 * 1024 + 32


def packet(kind, payload, timestamp, duration, sequence=0, key=False, codec=1):
    return HEADER.pack(b"GSW1", 1, kind, int(key), codec if kind == 1 else 0, sequence & 0xFFFFFFFF, len(payload), timestamp, duration, 0) + payload


def source_info(source, width, height, fps, codec="h264", bitrate=60000):
    return json.dumps({"type": "source", "source": source, "width": width, "height": height, "fps": fps, "codec": codec, "bitrate": bitrate})


def h264_frames(data):
    # Demo encoder explicitly emits an AUD before each access unit.
    positions = [m.start() for m in re.finditer(b"\x00\x00\x00\x01\x09|\x00\x00\x01\x09", data)]
    if not positions:
        raise ValueError("Demo H.264 file has no access unit delimiters")
    return [data[p:q] for p, q in zip(positions, positions[1:] + [len(data)])]


def is_keyframe(data):
    return any(m.group(1)[0] & 31 == 5 for m in re.finditer(b"\x00\x00(?:\x00)?\x01(.)", data, re.DOTALL))


def opus_packets(data):
    result, current, offset = [], bytearray(), 0
    while offset < len(data):
        if data[offset:offset + 4] != b"OggS":
            raise ValueError("Invalid Ogg/Opus fixture")
        segments = data[offset + 26]
        sizes = data[offset + 27:offset + 27 + segments]
        offset += 27 + segments
        for size in sizes:
            current.extend(data[offset:offset + size])
            offset += size
            if size < 255:
                payload = bytes(current)
                if not payload.startswith((b"OpusHead", b"OpusTags")):
                    result.append(payload)
                current.clear()
    return result


def create_demo(directory, width=1280, height=720, fps=30, seconds=4):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    video_path, audio_path = directory / "demo.h264", directory / "demo.opus"
    video_command = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate={fps}",
                     "-t", str(seconds), "-an", "-c:v", "libx264", "-threads", "2", "-preset", "ultrafast", "-tune", "zerolatency",
                     "-pix_fmt", "yuv420p", "-b:v", "3M", "-x264-params", f"keyint={fps}:min-keyint={fps}:scenecut=0:repeat-headers=1:aud=1",
                     "-f", "h264", str(video_path)]
    audio_command = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
                     "-t", str(seconds), "-ac", "2", "-c:a", "libopus", "-frame_duration", "10", "-f", "opus", str(audio_path)]
    subprocess.run(video_command, check=True)
    subprocess.run(audio_command, check=True)
    return h264_frames(video_path.read_bytes()), opus_packets(audio_path.read_bytes())


async def demo_packets(width=1280, height=720, fps=30, repeat=True):
    work = Path(__file__).resolve().parents[1] / "build" / "demo"
    work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="run-", dir=work) as temp:
        video, audio = await asyncio.to_thread(create_demo, temp, width, height, fps)
    duration = round(len(video) * 1_000_000 / fps)
    audio = audio[:duration // 10000]
    sequence, loop = 0, 0
    start = asyncio.get_running_loop().time()
    while True:
        events = [(round(i * 1_000_000 / fps), 1, frame) for i, frame in enumerate(video)]
        events += [(i * 10000, 2, sample) for i, sample in enumerate(audio)]
        for timestamp, kind, payload in sorted(events, key=lambda event: (event[0], event[1])):
            timestamp += loop * duration
            await asyncio.sleep(max(0, start + timestamp / 1e6 - asyncio.get_running_loop().time()))
            yield packet(kind, payload, timestamp, round(1e6 / fps) if kind == 1 else 10000,
                         sequence, kind == 1 and is_keyframe(payload))
            sequence += 1
        if not repeat:
            return
        loop += 1


