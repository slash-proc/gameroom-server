"""HTTPS transport shared by the server API and Discord webhook replies."""
from dataclasses import dataclass
from typing import Any

import aiohttp


@dataclass(frozen=True)
class Response:
    status: int
    body: dict[str, Any] | list[Any]


class HttpTransport:
    def __init__(self, session: aiohttp.ClientSession):
        self.session = session

    async def request(self, method, url, *, headers=None, body=None):
        try:
            async with self.session.request(method, url, headers=headers, json=body) as response:
                try:
                    payload = await response.json(content_type=None)
                except (ValueError, UnicodeDecodeError):
                    payload = {}
                return Response(response.status, payload if isinstance(payload, (dict, list)) else {})
        except TimeoutError:
            raise RuntimeError("The service request timed out.") from None
        except aiohttp.ClientError:
            # Client exceptions may contain a Discord interaction token in a URL.
            raise RuntimeError("Could not reach the service over HTTPS.") from None
