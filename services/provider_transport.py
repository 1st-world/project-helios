"""Connect Provider requests to verified addresses while preserving their TLS identity."""

import ipaddress
import socket

import anyio
import httpx
from openai import DEFAULT_CONNECTION_LIMITS

from models.profile import is_blocked_provider_address


class ProviderHTTPTransport(httpx.AsyncHTTPTransport):
    """Use a direct HTTPS pool for a single Provider origin."""

    def __init__(self, endpoint: httpx.URL) -> None:
        """Keep the SDK's pool limits and the configured Provider origin."""
        super().__init__(limits=DEFAULT_CONNECTION_LIMITS)
        self._host = endpoint.raw_host
        self._port = endpoint.port

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Resolve the Provider and connect only to a checked numeric address."""
        url = request.url
        if url.scheme != "https" or (url.raw_host, url.port) != (self._host, self._port):
            raise httpx.ConnectError("Request is outside the configured Provider origin.", request=request)

        host = url.raw_host.decode("ascii")
        timeouts = request.extensions.get("timeout", {})
        connect_timeout = timeouts.get("connect")
        deadline = None if connect_timeout is None else anyio.current_time() + connect_timeout
        try:
            with anyio.fail_after(connect_timeout):
                records = await anyio.getaddrinfo(
                    host, url.port if url.port is not None else 443, type=socket.SOCK_STREAM,
                )
            addresses = tuple(dict.fromkeys(ipaddress.ip_address(record[4][0]) for record in records))
        except TimeoutError:
            raise httpx.ConnectTimeout("Provider address resolution timed out.", request=request) from None
        except (OSError, ValueError):
            raise httpx.ConnectError("Could not resolve the Provider hostname.", request=request) from None
        if not addresses or any(is_blocked_provider_address(address) for address in addresses):
            raise httpx.ConnectError("Provider hostname resolved to an unavailable or blocked address.", request=request)

        headers = httpx.Headers(request.headers)
        headers["Host"] = url.netloc.decode("ascii")
        for address in addresses:
            attempt_extensions = dict(request.extensions)
            # Verify the Provider hostname when dialing a numeric address.
            attempt_extensions["sni_hostname"] = host
            if deadline is not None:
                remaining = deadline - anyio.current_time()
                if remaining <= 0:
                    raise httpx.ConnectTimeout("Provider connection timed out.", request=request)
                attempt_extensions["timeout"] = {**timeouts, "connect": remaining}
            pinned = httpx.Request(
                request.method, url.copy_with(host=str(address)), headers=headers,
                stream=request.stream, extensions=attempt_extensions,
            )
            try:
                return await super().handle_async_request(pinned)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if address == addresses[-1]:
                    raise
        raise httpx.ConnectError("Could not connect to the Provider.", request=request)
