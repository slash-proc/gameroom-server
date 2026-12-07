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


def ivf_frames(data):
    offset = 32
    while offset < len(data):
        size = struct.unpack_from('<I', data, offset)[0]
        yield data[offset + 12:offset + 12 + size]
        offset += 12 + size


def create_demo(directory, width=1280, height=720, fps=30, seconds=4, codec="h264", keyframe_interval=None):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    format_name = {"h264": "h264", "hevc": "hevc", "av1": "ivf"}[codec]
    video_path, audio_path = directory / f"demo.{format_name}", directory / "demo.opus"
    keyframe_interval = keyframe_interval or fps
    video_command = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate={fps}",
                     "-t", str(seconds), "-an", "-threads", "2", "-pix_fmt", "yuv420p", "-b:v", "3M"]
    if codec == "h264":
        video_command += ["-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-x264-params",
                          f"keyint={keyframe_interval}:min-keyint={keyframe_interval}:scenecut=0:repeat-headers=1:aud=1"]
    elif codec == "hevc":
        video_command += ["-c:v", "libx265", "-preset", "ultrafast", "-tune", "zerolatency", "-x265-params",
                          f"keyint={keyframe_interval}:min-keyint={keyframe_interval}:scenecut=0:repeat-headers=1:aud=1:pools=1:frame-threads=1:log-level=error"]
    else:
        video_command += ["-c:v", "libaom-av1", "-cpu-used", "8", "-lag-in-frames", "0", "-g", str(keyframe_interval)]
    audio_command = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
                     "-t", str(seconds), "-ac", "2", "-c:a", "libopus", "-frame_duration", "10", "-f", "opus", str(audio_path)]
    subprocess.run(video_command + ["-f", format_name, str(video_path)], check=True)
    subprocess.run(audio_command, check=True)
    data = video_path.read_bytes()
    if codec == "h264":
        frames = h264_frames(data)
    elif codec == "hevc":
        starts = [match.start() for match in re.finditer(b"\x00\x00(?:\x00)?\x01\x46", data)]
        frames = [data[start:end] for start, end in zip(starts, starts[1:] + [len(data)])]
    else:
        frames = list(ivf_frames(data))
    return frames, opus_packets(audio_path.read_bytes())


async def demo_packets(width=1280, height=720, fps=30, repeat=True, codec="h264", work=None, include_audio=True,
                       keyframe_requests=None):
    work = work or Path(__file__).resolve().parents[1] / "build" / "demo"
    work.mkdir(parents=True, exist_ok=True)
    seconds = 12 if keyframe_requests is not None else 4
    keyframe_interval = seconds * fps if keyframe_requests is not None else fps
    with tempfile.TemporaryDirectory(prefix="run-", dir=work) as temp:
        video, audio = await asyncio.to_thread(create_demo, temp, width, height, fps, seconds, codec, keyframe_interval)
        if codec == "av1":
            metadata = await asyncio.to_thread(subprocess.check_output, [
                "ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "frame=key_frame",
                "-of", "json", str(Path(temp) / "demo.ivf"),
            ])
            keys = [bool(frame["key_frame"]) for frame in json.loads(metadata)["frames"]]
            if len(keys) != len(video):
                raise ValueError("AV1 packet/frame count mismatch")
        elif codec == "hevc":
            keys = [any(16 <= (match[1][0] >> 1) & 63 <= 21
                        for match in re.finditer(b"\x00\x00(?:\x00)?\x01(.)", frame, re.DOTALL)) for frame in video]
        else:
            keys = [is_keyframe(frame) for frame in video]
    codec_id = {"h264": 1, "hevc": 2, "av1": 3}[codec]
    duration = round(len(video) * 1_000_000 / fps)
    audio = audio[:duration // 10000]
    events = [(round(i * 1_000_000 / fps), 1, frame, key) for i, (frame, key) in enumerate(zip(video, keys))]
    if include_audio:
        events += [(i * 10000, 2, sample, False) for i, sample in enumerate(audio)]
    events.sort(key=lambda event: (event[0], event[1]))
    sequence, loop, video_index = 0, 0, 0
    start = asyncio.get_running_loop().time()
    while True:
        for timestamp, kind, payload, key in events:
            timestamp += loop * duration
            await asyncio.sleep(max(0, start + timestamp / 1e6 - asyncio.get_running_loop().time()))
            if kind == 1 and keyframe_requests is not None:
                # Restart at the IDR on request. The wire timestamps still
                # advance at the normal cadence, like a Sunshine encoder.
                if keyframe_requests.is_set():
                    keyframe_requests.clear()
                    video_index = 0
                payload, key = video[video_index], keys[video_index]
                video_index = (video_index + 1) % len(video)
            yield packet(kind, payload, timestamp, round(1e6 / fps) if kind == 1 else 10000,
                         sequence, key, codec_id)
            sequence += 1
        if not repeat:
            return
        loop += 1


