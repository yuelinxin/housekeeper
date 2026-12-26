"""Exercise real blocked reads in the isolated transfer process."""

import socket
from queue import Queue

import pytest
from gi.repository import Gio, GLib

from housekeeper.installations import InstallRequest
from housekeeper.models import ManagementError, OperationCancelled, OperationResult, Outcome
from housekeeper.services import InventoryService
from housekeeper.transfers import run_transfer


class Transfer:
    def __init__(self):
        self.cancelled = False

    def request_cancel(self):
        self.cancelled = True

    def download(self, address, progress):
        local, peer = socket.socketpair()
        with local, peer, socket.create_connection(address, timeout=5) as conn:
            progress("Downloading", 0.1, True)
            # The server deliberately sends nothing. Waiting for the read timeout fails.
            assert conn.recv(1) == b""
            assert self.cancelled
            local.sendall(b"ok")
            assert peer.recv(2) == b"ok"
            progress("Late progress", 0.8, True)
            return OperationResult(Outcome.PARTIAL, "Stopped", ("runtime",))

    def check(self, result, progress):
        progress("Checking", None, True)
        if result == "failed":
            raise ManagementError("Offline")
        if result == "cancelled":
            raise GLib.Error.new_literal(
                Gio.io_error_quark(), "Cancelled during setup", Gio.IOErrorEnum.CANCELLED
            )
        return result


def test_cancel_interrupts_only_this_download_and_keeps_partial_results():
    cancel = Gio.Cancellable()
    seen = []

    def progress(*values):
        seen.append(values)
        cancel.cancel()

    with socket.create_server(("127.0.0.1", 0)) as server:
        address = server.getsockname()
        # A concurrent connection in the app to the same origin must stay usable.
        with socket.create_connection(address, timeout=5) as other, server.accept()[0] as peer:
            result = run_transfer(cancel, Transfer, "download", (address,), progress)
            peer.sendall(b"ok")
            assert other.recv(2) == b"ok"
        with server.accept()[0] as stopped:
            stopped.settimeout(1)
            assert stopped.recv(1) == b""
    assert seen == [("Downloading", 0.1, True)]
    assert result.outcome == Outcome.PARTIAL and result.completed == ("runtime",)


def test_transfer_completion_error_and_cancellation_before_start():
    cancel = Gio.Cancellable()
    seen = []
    assert (
        run_transfer(cancel, Transfer, "check", ("done",), lambda *args: seen.append(args))
        == "done"
    )
    assert seen == [("Checking", None, True)]
    with pytest.raises(ManagementError, match="Offline"):
        run_transfer(cancel, Transfer, "check", ("failed",), lambda *_: None)
    with pytest.raises(OperationCancelled, match="Cancelled during setup"):
        run_transfer(cancel, Transfer, "check", ("cancelled",), lambda *_: None)
    cancel.cancel()
    with pytest.raises(OperationCancelled):
        run_transfer(cancel, Transfer, "check", ("never run",), pytest.fail)


def test_cancel_web_install_closes_stalled_http_request(tmp_path, monkeypatch):
    browser = tmp_path / "google-chrome-stable"
    browser.touch(mode=0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    results = Queue()
    service = InventoryService(lambda fn, *args: fn(*args))
    try:
        with socket.create_server(("127.0.0.1", 0)) as server:
            server.settimeout(5)
            url = f"http://127.0.0.1:{server.getsockname()[1]}/"
            service.install(InstallRequest("web", url), lambda *_: None, results.put)
            with server.accept()[0] as conn:
                conn.settimeout(1)
                assert conn.recv(4096).startswith(b"GET / ")
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 128\r\n\r\n<html>")
                service.cancel()
                assert conn.recv(1) == b""
                assert results.get(timeout=3).outcome == Outcome.CANCELLED
        assert not service.busy and not (tmp_path / "data/applications").exists()
    finally:
        service.close()
