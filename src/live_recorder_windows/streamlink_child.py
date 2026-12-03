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


def copy_tiktok(url: str, quality: str, timeout: int, stream_id: str = "", room_id: str = "") -> None:
    from streamlink import logger as sl_logger

    from .capture import same_tiktok_live

    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc != "www.tiktok.com" or not parts.path.startswith("/@") or not parts.path.endswith("/live"):
        raise ValueError("Unsupported TikTok source")
    sl_logger.basicConfig(stream=sys.stderr, level="info")
    session = Streamlink({
        "stream-timeout": timeout, "stream-segment-attempts": 1, "http-timeout": timeout,
    })
    session.http.trust_env = False
    session.http.headers.update({"Referer": "https://www.tiktok.com/"})
    observed_room = None
    observed_stream = None

    def observe_room(response, **_):
        nonlocal observed_room, observed_stream
        address = urlsplit(response.url)
        if (address.scheme, address.netloc, address.path) == ("https", "www.tiktok.com", "/api-live/user/room"):
            try:
                payload = response.json()
                live_room = payload["data"]["liveRoom"] if payload["statusCode"] == 0 else {}
                room = live_room.get("roomId") or live_room.get("room_id")
                stream = live_room.get("streamId")
                observed_room = str(room) if room else None
                observed_stream = str(stream) if stream else None
            except (ValueError, KeyError, TypeError, AttributeError):
                observed_room = observed_stream = None
        return response

    session.http.hooks["response"].append(observe_room)
    name, plugin_type, canonical = session.resolve_url(url, follow_redirect=False)
    if name != "tiktok" or canonical != url or not plugin_type.__module__.startswith("streamlink.plugins."):
        raise ValueError("Unexpected Streamlink plugin")
    plugin = plugin_type(session, canonical)
    available = plugin.streams()
    if not available:
        raise ValueError(f"No allowed Streamlink quality (available=[], requested={quality})")
    plugin_id = str(plugin.id) if getattr(plugin, "id", None) else None
    if observed_stream and plugin_id != observed_stream:
        raise ValueError("TikTok Streamlink identity mismatch")
    if not same_tiktok_live(stream_id or None, room_id or None, plugin_id, observed_room):
        raise ValueError("TikTok Streamlink identity unavailable or mismatched")
    for candidate in quality.split(","):
        stream = available.get(candidate)
        if stream is not None:
            with stream.open() as content:
                shutil.copyfileobj(content, sys.stdout.buffer, length=65536)
            return
    raise ValueError(f"No allowed Streamlink quality (available={list(available)}, requested={quality})")
