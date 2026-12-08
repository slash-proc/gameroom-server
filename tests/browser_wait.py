"""Poll browser state without requiring the page policy to allow eval."""
import asyncio
import time


async def wait_for_condition(page, expression, *, timeout=30_000):
    async with asyncio.timeout(timeout / 1000):
        while not await page.evaluate(expression):
            await asyncio.sleep(0.05)


def wait_for_condition_sync(page, expression, *, timeout=30_000):
    deadline = time.monotonic() + timeout / 1000
    while not page.evaluate(expression):
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Browser condition did not become true: {expression}")
        page.wait_for_timeout(50)
