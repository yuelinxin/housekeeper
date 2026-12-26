"""Interrupt downloads without terminating a package transaction."""

import multiprocessing
import os
import socket
import stat
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress

from gi.repository import Gio, GLib

from housekeeper.i18n import _
from housekeeper.models import ManagementError, OperationCancelled
from housekeeper.providers.flatpak import FlatpakProvider


def _sockets():
    """Sockets in this single-transfer process, never the desktop process."""
    try:
        entries = os.listdir("/proc/self/fd")
    except OSError:
        return  # Normal GCancellable support still applies without procfs.
    for entry in entries:
        fd = int(entry)
        if fd <= 2:
            continue
        with suppress(OSError):
            info = os.fstat(fd)
            if stat.S_ISSOCK(info.st_mode):
                yield fd, info.st_ino


def _interrupt_downloads(inherited):
    # OSTree can finish an entire HTTP object before noticing GCancellable.
    # Wake blocked reads, leaving the descriptors and cleanup to their owners.
    for fd, inode in _sockets():
        if inode in inherited:
            continue
        with suppress(OSError), socket.fromfd(fd, socket.AF_UNSPEC, socket.SOCK_STREAM) as conn:
            if (
                os.fstat(conn.fileno()).st_ino == inode
                and conn.getsockopt(socket.SOL_SOCKET, socket.SO_DOMAIN)
                in (socket.AF_INET, socket.AF_INET6)
                and conn.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) == socket.SOCK_STREAM
            ):
                conn.shutdown(socket.SHUT_RDWR)
    # Catch connections still resolving or retrying when Cancel was clicked.
    return GLib.SOURCE_CONTINUE


def _transfer_process(channel, worker_type, method, args):
    """One fresh interpreter owns the network activity of exactly one operation."""
    inherited = {inode for _fd, inode in _sockets()}
    worker = worker_type()
    loop = GLib.MainLoop()

    def cancel(*_args):
        worker.request_cancel()
        _interrupt_downloads(inherited)
        GLib.timeout_add(50, _interrupt_downloads, inherited)
        return GLib.SOURCE_REMOVE

    def send(kind, value):
        with suppress(OSError):
            channel.send((kind, value))
        return GLib.SOURCE_REMOVE

    def progress(*values):
        # Both the transaction and GLib can report progress. Serialize pipe writes.
        GLib.idle_add(send, "progress", values)

    with channel:
        if channel.poll():
            send("cancelled", _("The operation was cancelled before it started."))
            return
        GLib.io_add_watch(
            channel.fileno(), GLib.PRIORITY_HIGH, GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, cancel
        )
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(getattr(worker, method), *args, progress)
            future.add_done_callback(lambda _result: GLib.idle_add(loop.quit))
            loop.run()
        try:
            result = future.result()
        except OperationCancelled as error:
            send("cancelled", str(error))
        except GLib.Error as error:
            # Setup can be interrupted before a transaction has a result to report.
            cancelled = error.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED)
            send("cancelled" if cancelled else "error", error.message)
        except Exception as error:
            send("error", str(error))
        else:
            # A cancellation racing with deployment can still leave completed work.
            send("result", result)


def run_transfer(cancel, worker_type, method, args, progress):
    """Keep the serialized service slot until the backend has finished cleanup."""
    if cancel.is_cancelled():
        raise OperationCancelled(_("The operation was cancelled before it started."))
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(target=_transfer_process, args=(child, worker_type, method, args))

    def interrupt():
        with suppress(OSError):
            parent.send_bytes(b"")

    with parent, child:
        handler = cancel.connect(interrupt)
        try:
            process.start()
            child.close()
            while True:
                try:
                    kind, value = parent.recv()
                except (EOFError, OSError) as error:
                    raise ManagementError(_("The download worker stopped unexpectedly.")) from error
                if kind == "result":
                    return value
                if kind == "cancelled":
                    raise OperationCancelled(value)
                if kind == "error":
                    raise ManagementError(value)
                if kind == "progress" and not cancel.is_cancelled():
                    progress(*value)
        finally:
            if handler:
                cancel.disconnect(handler)
            parent.close()
            if process.pid is not None:
                process.join()
                process.close()


class FlatpakTransfers(FlatpakProvider):
    """Isolate network operations. Local checks and removal stay on the service worker."""

    def __init__(self):
        super().__init__()
        self.cancel = Gio.Cancellable()

    def discover_updates(self, apps, progress):
        return run_transfer(self.cancel, FlatpakProvider, "discover_updates", (apps,), progress)

    def prepare_update(self, app, inventory, progress):
        # Flatpak revalidates the installation itself and needs no other app's data.
        return run_transfer(self.cancel, FlatpakProvider, "prepare_update", (app, ()), progress)

    def execute_update(self, app, plan, progress):
        return run_transfer(self.cancel, FlatpakProvider, "execute_update", (app, plan), progress)
