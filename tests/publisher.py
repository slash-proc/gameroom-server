"""Publish generated video and audio through an enrolled presenter connection."""
import argparse
import asyncio
from contextlib import suppress
from getpass import getpass
import json
import os
from pathlib import Path
import secrets
import ssl
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from tests.media import demo_packets, source_info


LOCAL_SERVER = "https://server:18443"
STATE = Path("/app/build/publisher")
NAME = "Test publisher"


def https_origin(value):
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise argparse.ArgumentTypeError("Use an HTTPS origin such as https://localhost:18443")
    return f"https://{parsed.netloc}"


async def enroll(origin, tls, invite):
    async with ClientSession(timeout=ClientTimeout(total=15)) as session:
        async with session.post(origin + "/api/devices", json={"enrollment_token": invite},
                                ssl=tls, allow_redirects=False) as response:
            if response.status >= 300:
                raise ValueError(f"Enrollment failed (HTTP {response.status})")
            return await response.json()


async def media(socket, codec, width, height, fps, work, include_audio, keyframe_requests):
    await socket.send(source_info(NAME, width, height, fps, codec, 3000))
    async for record in demo_packets(width, height, fps, codec=codec, work=work, include_audio=include_audio,
                                     keyframe_requests=keyframe_requests):
        await socket.send(record)


async def monitor_media(socket, keyframe_requests):
    async for raw in socket:
        if keyframe_requests is not None and json.loads(raw).get("type") == "request_idr":
            keyframe_requests.set()
    raise ValueError("Media connection closed")


async def publish(origin, tls, device, codec, password, viewer_origin, work, on_live, include_audio=True,
                  *, keyframes_on_request=False):
    ws = "wss:" + origin.removeprefix("https:")
    options = dict(ssl=tls, additional_headers={"Authorization": f'Bearer {device["device_token"]}'},
                   compression=None)
    width, height, fps = 640, 360, 30
    chosen = dict(host="test-publisher", width=width, height=height, fps=fps, bitrate=3000, codec=codec)
    async with connect(ws + "/control", **options) as control:
        await control.send(json.dumps(dict(type="hello", device_id=device["device_id"], name=NAME,
                                           settings=chosen, allow_discord=False)))
        request_id = secrets.token_hex(8)
        await control.send(json.dumps(dict(type="action", action="start", request_id=request_id,
                                           stream_password=password)))
        async with asyncio.timeout(15):
            while True:
                message = json.loads(await control.recv())
                if message.get("type") == "result" and not message.get("ok"):
                    raise ValueError(message.get("message", "Room start failed"))
                if message.get("type") == "command" and message.get("request_id") == request_id:
                    room = message["room_id"]
                    break
        async with connect(f"{ws}/ingest/{room}", **options) as ingest:
            async def monitor_room():
                async with asyncio.timeout(30):
                    while True:
                        message = json.loads(await control.recv())
                        if message.get("status") == "error" or (message.get("type") == "result" and not message.get("ok")):
                            raise ValueError(message.get("message") or message.get("error") or "Room start failed")
                        if message.get("status") == "live":
                            link = message["watch_url"]
                            if viewer_origin:
                                url = urlsplit(link)
                                link = url._replace(scheme="https", netloc=urlsplit(viewer_origin).netloc).geturl()
                            on_live(link, password)
                            break
                async for raw in control:
                    message = json.loads(raw)
                    if message.get("action") == "stop" or message.get("status") in ("error", "stopped"):
                        return

            keyframe_requests = asyncio.Event() if keyframes_on_request else None
            tasks = [asyncio.create_task(task) for task in (
                media(ingest, codec, width, height, fps, work, include_audio, keyframe_requests),
                monitor_media(ingest, keyframe_requests), monitor_room(),
            )]
            try:
                finished, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in finished:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)


async def run(args):
    state = args.device_file
    ca = args.ca or (STATE / "localhost.crt" if args.server == LOCAL_SERVER else None)
    viewer_origin = args.viewer_origin or ("https://localhost:18443" if args.server == LOCAL_SERVER else None)
    tls = ssl.create_default_context(cafile=str(ca) if ca else None)
    if args.enroll:
        if state.exists():
            raise ValueError(f"{state} already exists. Choose a new --device-file to enroll.")
        invite = os.environ.get("TEST_PUBLISHER_INVITE") or getpass("Presenter invitation: ")
        device = await enroll(args.server, tls, invite.strip())
        with os.fdopen(os.open(state, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as file:
            json.dump({"origin": args.server, **device}, file)
    else:
        if not state.exists():
            raise ValueError("Run with --enroll and a presenter invitation first")
        device = json.loads(state.read_text())
        if device["origin"] != args.server:
            raise ValueError("Device credentials belong to another server. Choose its --device-file.")
    password = secrets.token_urlsafe(12)

    def show_link(link, password):
        print(f"Watch: {link}\nStream password: {password}", flush=True)

    await publish(args.server, tls, device, args.codec, password, viewer_origin, state.parent, show_link)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", type=https_origin, default=LOCAL_SERVER)
    parser.add_argument("--viewer-origin", type=https_origin, help="Override the origin in the printed viewing link")
    parser.add_argument("--ca", type=Path, help="CA certificate for a server with a private certificate")
    parser.add_argument("--device-file", type=Path, default=STATE / "device.json")
    parser.add_argument("--enroll", action="store_true", help="Enroll with a one-use presenter invitation")
    parser.add_argument("--codec", choices=("h264", "hevc", "av1"), default="h264")
    args = parser.parse_args()
    with suppress(KeyboardInterrupt):
        try:
            asyncio.run(run(args))
        except (ClientError, OSError, ValueError, WebSocketException) as error:
            parser.exit(1, f"Test publisher: {error}\n")


if __name__ == "__main__":
    main()
