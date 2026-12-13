"""Bounded recovery for read requests in the CRM auditor."""

import asyncio
import socket
import ssl

import httpx

RETRY_DELAYS = (1, 2, 4)
NETWORK_ERRORS = (asyncio.TimeoutError, httpx.RequestError)


def temporary_network_error(exc):
    seen = set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        # A non-blocking TLS handshake may be waiting for network I/O when it times out.
        if isinstance(current, ssl.SSLError) and not isinstance(
            current, (ssl.SSLWantReadError, ssl.SSLWantWriteError),
        ):
            return False
        if isinstance(current, socket.gaierror):
            return current.errno == socket.EAI_AGAIN
        # Some HTTP transports preserve the SSL error only in their message.
        if "certificate verify failed" in str(current).lower().replace("_", " "):
            return False
        current = current.__cause__ or current.__context__
    return isinstance(exc, (asyncio.TimeoutError, httpx.TimeoutException, httpx.NetworkError,
                            httpx.RemoteProtocolError))


async def retry_read(request, *args, attempt_timeout=None, **kwargs):
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            return await asyncio.wait_for(request(*args, **kwargs), timeout=attempt_timeout)
        except NETWORK_ERRORS as exc:
            if attempt == len(RETRY_DELAYS) or not temporary_network_error(exc):
                raise
            await asyncio.sleep(RETRY_DELAYS[attempt])
