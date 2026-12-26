"""Screenshot metadata, HTTP limits and cancellation, without external requests."""

import io
from email.message import Message
from queue import Queue
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest
from gi.repository import Gio, GLib

from housekeeper import screenshots
from housekeeper.providers.install import snap_screenshots
from housekeeper.services import InventoryService

URL = "https://store.example/app.png"


@pytest.fixture
def opener(monkeypatch):
    opener = Mock()
    monkeypatch.setattr(screenshots, "build_opener", lambda *_: opener)
    return opener


def response(data):
    reply = io.BytesIO(data)
    reply.headers = Message()
    return reply


def test_snap_screenshots_accept_old_store_responses_and_bound_the_list():
    entries = [{"url": f"{URL}?i={i}"} for i in range(30)]
    shots = snap_screenshots({"media": "invalid", "screenshots": [None, {}, *entries]})
    assert len(shots) == screenshots.MAX_SCREENSHOTS
    assert shots[0].url == URL + "?i=0"
    assert snap_screenshots({"media": [{}], "screenshots": None}) == ()


@pytest.mark.parametrize(
    "target",
    [
        "http://example.org/insecure.png",
        "https://me:secret@example.org/private.png",
        "file:///etc/passwd",
        "https://localhost/local",
        "https://127.0.0.1/local",
        "https://[::1]/local",
        "https://example.org:8443/other",
    ],
)
def test_unsuitable_images_and_redirects_are_never_opened(opener, target):
    with pytest.raises(ValueError):
        screenshots.load_screenshot(target, Gio.Cancellable())
    opener.open.assert_not_called()
    opener.open.side_effect = HTTPError(URL, 302, "Found", {"Location": target}, io.BytesIO())
    with pytest.raises(ValueError):
        screenshots.load_screenshot(URL, Gio.Cancellable())
    opener.open.assert_called_once()


def test_preview_decode_preserves_aspect_ratio_and_bounds_dimensions(opener):
    import gi

    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf

    image = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 1600, 800)
    image.fill(0x3584E4FF)
    _ok, data = image.save_to_bufferv("png", [], [])
    opener.open.return_value = response(data)
    picture = screenshots.load_screenshot(URL, Gio.Cancellable())
    assert picture.get_width() == 1280
    assert picture.get_height() == 640


@pytest.mark.parametrize("data", [b"<svg/>", b"\x89PNG\r\n\x1a\n" + b"0" * 100])
def test_unsupported_or_oversized_image_is_rejected(opener, monkeypatch, data):
    monkeypatch.setattr(screenshots, "MAX_BYTES", 100)
    opener.open.return_value = response(data)
    with pytest.raises(ValueError):
        screenshots.load_screenshot(URL, Gio.Cancellable())


def test_cancelled_download_never_opens_a_connection(opener):
    cancel = Gio.Cancellable()
    cancel.cancel()
    with pytest.raises(GLib.Error):
        screenshots.load_screenshot(URL, cancel)
    opener.open.assert_not_called()


def test_worker_skips_stale_results_and_reports_unavailable_images(monkeypatch):
    pending = Queue()
    service = InventoryService(lambda *args: pending.put(args))
    received = []
    loader = Mock(side_effect=[object(), OSError("offline"), object()])
    monkeypatch.setattr(screenshots, "load_screenshot", loader)
    try:
        for state in ("switched", "failed", "closed"):
            cancel = Gio.Cancellable()
            service.load_screenshot(URL, cancel, received.append)
            assert not service.busy and service.install_search is None
            finish, result = pending.get(timeout=5)
            if state == "switched":
                cancel.cancel()
            elif state == "closed":
                service.close()
            finish(result)
        assert received == [None]
    finally:
        service.close()
