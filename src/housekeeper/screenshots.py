"""Catalogue screenshot references and bounded downloads for the install page."""

import time
from dataclasses import dataclass
from urllib.parse import urlsplit
from urllib.request import build_opener

from gi.repository import Gio, GLib

from housekeeper.web_fetch import NoRedirect, fetch, http_url

MAX_SCREENSHOTS = 8
MAX_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True)
class Screenshot:
    url: str
    caption: str = ""


def screenshot_url(value):
    """Only request HTTPS images on named hosts, including after redirects."""
    if not isinstance(value, str) or len(value) > 4096:
        raise ValueError("Invalid screenshot URL")
    url = http_url(value)
    parsed = urlsplit(url)
    host = parsed.hostname
    if (
        parsed.scheme != "https"
        or parsed.port not in (None, 443)
        or "." not in host
        or not host.rsplit(".", 1)[1].isalpha()
        or host.endswith((".local", ".localhost"))
    ):
        raise ValueError("Invalid screenshot host")
    return url


def load_screenshot(url, cancel):
    """Fetch and decode one raster preview off the GTK thread."""
    import gi

    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf

    deadline = time.monotonic() + 8

    def check():
        cancel.set_error_if_cancelled()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Screenshot download timed out")
        return remaining

    data, _, _ = fetch(build_opener(NoRedirect()), url, MAX_BYTES, check, validate=screenshot_url)
    if not (
        data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff"))
        or (data.startswith(b"RIFF") and data[8:12] == b"WEBP")
    ):
        raise ValueError("Unsupported screenshot format")
    stream = Gio.MemoryInputStream.new_from_bytes(GLib.Bytes.new(data))
    return GdkPixbuf.Pixbuf.new_from_stream_at_scale(stream, 1280, 960, True, cancel)
