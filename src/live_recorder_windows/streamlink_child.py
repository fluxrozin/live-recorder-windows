"""Restricted Streamlink subprocess entry for built-in TwitCasting and TikTok plugins."""

import shutil
import sys
from urllib.parse import urlsplit

from requests.adapters import HTTPAdapter
from streamlink import Streamlink
from streamlink.stream.hls import HLSStream


class LoopbackAdapter(HTTPAdapter):
    def __init__(self, port: int):
        super().__init__()
        self.port = port

    def send(self, request, **kwargs):
        parts = urlsplit(request.url)
        if (parts.scheme != "http" or parts.hostname != "127.0.0.1" or parts.port != self.port
                or parts.username or parts.password):
            raise ValueError("Local fixture attempted an external connection")
        return super().send(request, **kwargs)


def copy_local_fixture(url: str, timeout: int) -> None:
    parts = urlsplit(url)
    if parts.scheme != "http" or parts.hostname != "127.0.0.1" or not parts.port:
        raise ValueError("Unsupported local fixture source")
    session = Streamlink({"stream-timeout": timeout, "stream-segment-attempts": 1, "http-timeout": timeout})
    session.http.trust_env = False
    session.http.mount("http://", LoopbackAdapter(parts.port))
    session.http.mount("https://", LoopbackAdapter(parts.port))
    with HLSStream(session, url).open() as content:
        shutil.copyfileobj(content, sys.stdout.buffer, length=65536)


def copy_twitcasting(url: str, movie_id: str, quality: str, timeout: int) -> None:
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc != "twitcasting.tv":
        raise ValueError("Unsupported source")
    session = Streamlink({
        "stream-timeout": timeout, "stream-segment-attempts": 1, "http-timeout": timeout,
    })
    session.http.trust_env = False
    name, plugin_type, canonical = session.resolve_url(url, follow_redirect=False)
    if name != "twitcasting" or canonical != url or not plugin_type.__module__.startswith("streamlink.plugins."):
        raise ValueError("Unexpected Streamlink plugin")
    plugin = plugin_type(session, canonical)
    available = plugin.streams()
    if str(plugin.id) != movie_id:
        raise ValueError("Streamlink Movie ID mismatch")
    for candidate in quality.split(","):
        stream = available.get(candidate)
        if stream is not None:
            with stream.open() as content:
                shutil.copyfileobj(content, sys.stdout.buffer, length=65536)
            return
    raise ValueError("No allowed Streamlink quality")


def copy_tiktok(url: str, quality: str, timeout: int) -> None:
    from streamlink import logger as sl_logger

    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc != "www.tiktok.com" or not parts.path.startswith("/@") or not parts.path.endswith("/live"):
        raise ValueError("Unsupported TikTok source")
    sl_logger.basicConfig(stream=sys.stderr, level="info")
    session = Streamlink({
        "stream-timeout": timeout, "stream-segment-attempts": 1, "http-timeout": timeout,
    })
    session.http.trust_env = False
    session.http.headers.update({"Referer": "https://www.tiktok.com/"})
    name, plugin_type, canonical = session.resolve_url(url, follow_redirect=False)
    if name != "tiktok" or not plugin_type.__module__.startswith("streamlink.plugins."):
        raise ValueError("Unexpected Streamlink plugin")
    plugin = plugin_type(session, canonical)
    available = plugin.streams()
    for candidate in quality.split(","):
        stream = available.get(candidate)
        if stream is not None:
            with stream.open() as content:
                shutil.copyfileobj(content, sys.stdout.buffer, length=65536)
            return
    raise ValueError(f"No allowed Streamlink quality (available={list(available)}, requested={quality})")
