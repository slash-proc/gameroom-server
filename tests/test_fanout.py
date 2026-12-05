"""Deterministic fanout pressure checks, independent of OS socket buffer sizes.

Real codec and TLS/WebSocket coverage lives in test_codecs/test_stream. Here a
blocked transport proves that one viewer cannot stall ingest or another viewer.
"""
import asyncio
import json
import unittest
from unittest.mock import patch

from server.app import Broadcast


END = object()


class Socket:
    def __init__(self, *, block_media=False, block_close=False):
        self.incoming = asyncio.Queue()
        self.sent = []
        self.changed = asyncio.Event()
        self.media_started = asyncio.Event()
        self.media_cancelled = asyncio.Event()
        self.closed = asyncio.Event()
        self.close_started = asyncio.Event()
        self.media_gate = asyncio.Event()
        self.close_gate = asyncio.Event()
        if not block_media:
            self.media_gate.set()
        if not block_close:
            self.close_gate.set()
        self.close_code = None

    async def send(self, value):
        if isinstance(value, bytes):
            self.media_started.set()
            try:
                await self.media_gate.wait()
            except asyncio.CancelledError:
                self.media_cancelled.set()
                raise
        self.sent.append(value)
        self.changed.set()

    async def recv(self):
        value = await self.incoming.get()
        if value is END:
            raise StopAsyncIteration
        return value

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.recv()

    async def close(self, code=1000, reason=""):
        self.close_code = code
        self.close_started.set()
        await self.close_gate.wait()
        self.closed.set()
        self.incoming.put_nowait(END)

    def put(self, value):
        self.incoming.put_nowait(value)

    async def received(self, value):
        async with asyncio.timeout(1):
            while value not in self.sent:
                self.changed.clear()
                await self.changed.wait()


class Core:
    """Only classify fixture records; these tests exercise scheduling, not codecs."""
    def process(self, value):
        return {"kind": 2 if value.startswith(b"A") else 1,
                "format": 1, "key": value.startswith(b"K")}


def source(name="First source"):
    return json.dumps({"type": "source", "source": name, "width": 320,
                       "height": 180, "fps": 120, "codec": "h264"})


class FanoutTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.patch = patch("server.app.MediaCore", Core)
        self.patch.start()
        self.tasks = []
        self.sockets = []

    async def asyncTearDown(self):
        for socket in self.sockets:
            socket.close_gate.set()
            socket.media_gate.set()
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.patch.stop()

    def socket(self, **kwargs):
        socket = Socket(**kwargs)
        self.sockets.append(socket)
        return socket

    def run_task(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.append(task)
        return task

    async def watch(self, app, **kwargs):
        socket = self.socket(**kwargs)
        task = self.run_task(app.watch(socket))
        async with asyncio.timeout(1):
            await socket.changed.wait()
        return socket, task

    async def publish(self, app, name="First source"):
        publisher = self.socket()
        publisher.put(source(name))
        task = self.run_task(app.ingest(publisher))
        async with asyncio.timeout(1):
            while app.info is None:
                await asyncio.sleep(0)
        return publisher, task

    async def deliver(self, publisher, viewer, record):
        publisher.put(record)
        await viewer.received(record)

    async def test_blocked_viewer_does_not_stall_ingest_or_fast_viewer(self):
        app = Broadcast(viewer_queue_bytes=65536, viewer_queue_packets=64,
                        viewer_send_timeout=10)
        slow, _ = await self.watch(app, block_media=True)
        fast, _ = await self.watch(app)
        publisher, _ = await self.publish(app)
        await self.deliver(publisher, fast, b"K-first")
        await asyncio.wait_for(slow.media_started.wait(), 1)
        for record in (b"D-next", b"A-audio", b"D-third"):
            await self.deliver(publisher, fast, record)
        self.assertEqual(app.packets, 4)
        self.assertFalse(slow.closed.is_set())
        self.assertFalse(fast.closed.is_set())
        self.assertEqual([x for x in fast.sent if isinstance(x, bytes)],
                         [b"K-first", b"D-next", b"A-audio", b"D-third"])

    async def test_byte_and_packet_limits_disconnect_only_lagging_viewer(self):
        for limits in ({"viewer_queue_bytes": 1024, "viewer_queue_packets": 64},
                       {"viewer_queue_bytes": 65536, "viewer_queue_packets": 3}):
            with self.subTest(limits=limits):
                app = Broadcast(**limits, viewer_send_timeout=10)
                slow, slow_task = await self.watch(app, block_media=True,
                                                   block_close=True)
                fast, _ = await self.watch(app)
                publisher, _ = await self.publish(app)
                await self.deliver(publisher, fast, b"K" + b"0" * 255)
                await asyncio.wait_for(slow.media_started.wait(), 1)
                feed = app.feeds[slow]
                for i in range(8):
                    # Let the healthy sender consume each packet. The blocked
                    # viewer must reach a hard queue bound instead of growing.
                    await self.deliver(publisher, fast, b"D" + bytes([i]) * 255)
                    self.assertLessEqual(feed.queued_bytes, app.viewer_queue_bytes)
                    self.assertLessEqual(feed.queue.qsize(), app.viewer_queue_packets)
                await asyncio.wait_for(slow.close_started.wait(), 1)
                self.assertEqual(slow.close_code, 1013)
                self.assertFalse(fast.closed.is_set())
                # Even closing the failed socket can block. Ingest and healthy
                # playback must continue without awaiting that operation.
                await self.deliver(publisher, fast, b"D-after-overflow")
                self.assertEqual(app.packets, 10)
                slow.close_gate.set()
                await asyncio.wait_for(slow.closed.wait(), 1)
                await asyncio.wait_for(slow_task, 1)
                self.assertNotIn(slow, app.viewers)
                self.assertNotIn(slow, app.feeds)
                self.assertEqual(feed.queued_bytes, 0)
                self.assertEqual(feed.queue.qsize(), 0)

    async def test_stalled_send_times_out_without_affecting_other_viewers(self):
        app = Broadcast(viewer_send_timeout=0.03)
        slow, slow_task = await self.watch(app, block_media=True)
        fast, _ = await self.watch(app)
        publisher, _ = await self.publish(app)
        await self.deliver(publisher, fast, b"K-first")
        await asyncio.wait_for(slow.closed.wait(), 1)
        await asyncio.wait_for(slow_task, 1)
        self.assertEqual(slow.close_code, 1013)
        self.assertTrue(slow.media_cancelled.is_set())
        await self.deliver(publisher, fast, b"D-after-timeout")
        self.assertFalse(fast.closed.is_set())

    async def test_stale_backlog_is_not_sent_after_transport_unblocks(self):
        app = Broadcast(viewer_queue_seconds=0.1, viewer_send_timeout=1)
        slow, slow_task = await self.watch(app, block_media=True)
        fast, _ = await self.watch(app)
        publisher, _ = await self.publish(app)
        await self.deliver(publisher, fast, b"K-first")
        await asyncio.wait_for(slow.media_started.wait(), 1)
        await self.deliver(publisher, fast, b"D-queued")
        await asyncio.sleep(0.15)
        slow.media_gate.set()
        await asyncio.wait_for(slow.closed.wait(), 1)
        await asyncio.wait_for(slow_task, 1)
        self.assertEqual(slow.close_code, 1013)
        self.assertNotIn(b"D-queued", slow.sent)
        await self.deliver(publisher, fast, b"D-still-live")
        self.assertFalse(fast.closed.is_set())

    async def test_source_changes_preserve_metadata_order_and_keyframe_gate(self):
        app = Broadcast()
        viewer, _ = await self.watch(app)
        publisher, ingest = await self.publish(app)
        publisher.put(b"D-before-first-key")
        await self.deliver(publisher, viewer, b"K-first")
        await self.deliver(publisher, viewer, b"A-first-audio")
        publisher.put(END)
        await asyncio.wait_for(ingest, 1)
        replacement, _ = await self.publish(app, "Replacement source")
        replacement.put(b"D-before-replacement-key")
        replacement.put(b"A-before-replacement-key")
        await self.deliver(replacement, viewer, b"K-replacement")
        await self.deliver(replacement, viewer, b"D-replacement")
        normalized = [json.loads(x) if isinstance(x, str) else x
                      for x in viewer.sent]
        self.assertEqual([x["type"] if isinstance(x, dict) else x
                          for x in normalized],
                         ["offline", "source", b"K-first", b"A-first-audio",
                          "offline", "source", b"K-replacement", b"D-replacement"])
        self.assertEqual(normalized[1]["source"], "First source")
        self.assertEqual(normalized[5]["source"], "Replacement source")

    async def test_watcher_cancellation_cancels_blocked_writer_and_removes_feed(self):
        app = Broadcast(viewer_send_timeout=10)
        viewer, watch = await self.watch(app, block_media=True)
        publisher, _ = await self.publish(app)
        publisher.put(b"K-first")
        await asyncio.wait_for(viewer.media_started.wait(), 1)
        feed = app.feeds[viewer]
        watch.cancel()
        await asyncio.gather(watch, return_exceptions=True)
        self.assertTrue(feed.task.done())
        self.assertTrue(viewer.media_cancelled.is_set())
        self.assertNotIn(viewer, app.viewers)
        self.assertNotIn(viewer, app.feeds)
        self.assertNotIn(viewer, app.ready)


if __name__ == "__main__":
    unittest.main()
