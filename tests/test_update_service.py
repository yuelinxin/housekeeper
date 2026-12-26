"""Serialized operation lifecycle, including submission and provider failures."""

from concurrent.futures import Future
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from housekeeper.models import (
    AppRecord,
    ManagementError,
    OperationCancelled,
    OperationResult,
    Outcome,
    UpdateCheckResult,
    UpdateState,
)
from housekeeper.services import InventoryService


class Executor:
    def __init__(self):
        self.pending = []
        self.closed = False

    def submit(self, fn, *args):
        if self.closed:
            raise RuntimeError("Executor closed")
        future = Future()
        self.pending.append((future, fn, args))
        return future

    def finish(self):
        future, fn, args = self.pending.pop(0)
        if future.cancelled():
            return
        try:
            value = fn(*args)
        except Exception as error:
            future.set_exception(error)
        else:
            future.set_result(value)

    def shutdown(self, **_kwargs):
        self.closed = True


@pytest.fixture
def service(monkeypatch):
    value = InventoryService(lambda fn, *args: fn(*args))
    value.executor.shutdown()
    value.executor = Executor()
    provider = NS(prepare_update=lambda *_a: UpdateCheckResult(UpdateState.CURRENT))
    monkeypatch.setattr(value, "_provider", lambda _app: provider)
    yield value, provider
    value.close()


def test_check_blocks_other_work_and_releases_before_callback(service):
    value, _provider = service
    app = AppRecord("a", "Example")
    completed, errors = [], []
    value.prepare_update(
        app, lambda *_: None, lambda result: completed.append((result, value.busy)), errors.append
    )
    assert value.busy and value.active_provider is not None
    assert not value.scan(None, None, None)
    value.prepare_update(app, None, completed.append, errors.append)
    assert isinstance(errors[0], ManagementError)
    value.executor.finish()
    assert completed[0][0].state == UpdateState.CURRENT and completed[0][1] is False
    assert value.active_provider is None


@pytest.mark.parametrize("succeeds", [True, False])
def test_icon_change_uses_serial_worker_without_a_package_provider(service, monkeypatch, succeeds):
    value, _provider = service
    calls, completed, errors = [], [], []

    def save(app, image, inventory):
        calls.append((app.key, image, inventory))
        if not succeeds:
            raise ManagementError("Invalid image")
        return "saved.desktop"

    def unexpected_provider(_app):
        raise AssertionError("An icon change must not call a package manager")

    monkeypatch.setattr("housekeeper.app_icons.save_app_icon", save)
    monkeypatch.setattr(value, "_provider", unexpected_provider)
    value.change_icon(AppRecord("a", "Example"), "entry", "image", completed.append, errors.append)
    assert value.busy and not value.scan(None, None, None)
    value.executor.finish()
    assert calls == [("a", "image", value.inventory)]
    assert not value.busy and value.active_provider is None
    assert completed == (["saved.desktop"] if succeeds else [])
    assert errors == ([] if succeeds else ["Invalid image"])


@pytest.mark.parametrize("failure", ["provider", "submit", "worker"])
def test_check_failure_never_leaves_service_busy(service, monkeypatch, failure):
    value, provider = service

    def fail(*_a):
        raise RuntimeError("Unavailable")

    if failure == "provider":
        monkeypatch.setattr(value, "_provider", fail)
    elif failure == "submit":
        value.executor.closed = True
    else:
        provider.prepare_update = fail
    errors = []
    value.prepare_update(AppRecord("a", "A"), lambda *_: None, None, errors.append)
    if failure == "worker":
        value.executor.finish()
    assert errors and not value.busy and value.active_provider is None


def test_check_cancel_reaches_active_provider(service):
    value, provider = service
    cancelled, errors = [], []
    provider.request_cancel = lambda: cancelled.append(True)
    provider.prepare_update = lambda *_a: pytest.fail(
        "A withdrawn check must not contact a provider"
    )
    value.prepare_update(AppRecord("a", "A"), lambda *_: None, None, errors.append)
    value.cancel()
    # The request reaches the provider, and work still queued is withdrawn at once
    # instead of holding the service until the worker gets to it.
    assert cancelled == [True]
    assert isinstance(errors[0], OperationCancelled) and not value.busy
    value.executor.finish()
    assert value.active_provider is None


def test_execution_cancellation_preserves_outcome(service):
    value, provider = service

    def execute(*_a):
        raise OperationCancelled("Cancelled")

    provider.execute_update = execute
    completed = []
    value.execute_update(AppRecord("a", "A"), None, lambda *_: None, completed.append)
    value.executor.finish()
    assert completed[0].outcome == Outcome.CANCELLED


@pytest.mark.parametrize("batch", [False, True])
def test_confirmed_update_waits_for_scan_without_being_rejected(service, monkeypatch, batch):
    value, provider = service
    app = AppRecord("a", "Example")
    monkeypatch.setattr("housekeeper.services.collect", lambda _partial: ([app], [], [], {}))
    calls, completed = [], []

    def execute(*_args):
        assert not value.scanning and value.inventory == [app]
        calls.append("execute")
        return OperationResult(Outcome.SUCCESS, "Updated")

    provider.execute_update = execute
    if batch:

        def execute_batch(worker, *_args, **_kwargs):
            assert worker.inventory == [app]
            return execute()

        monkeypatch.setattr("housekeeper.batch_updates.UpdateBatch.execute", execute_batch)
    value.scan(lambda *_: None, lambda *_: None, pytest.fail)
    if batch:
        value.execute_updates([], lambda *_: None, completed.append)
    else:
        value.execute_update(app, None, lambda *_: None, completed.append)
    assert value.busy and not completed and not calls
    value.executor.finish()
    assert not calls
    value.executor.finish()
    assert calls == ["execute"] and completed[0].outcome == Outcome.SUCCESS
    assert not value.busy


def test_scan_submission_failure_releases_scanning(service):
    value, _provider = service
    value.executor.closed = True
    errors = []
    assert not value.scan(None, None, errors.append)
    assert errors and not value.scanning


@pytest.mark.parametrize("method", ["prepare", "prepare_update"])
def test_preview_queues_behind_scan_and_uses_finished_inventory(service, monkeypatch, method):
    value, provider = service
    app = AppRecord("a", "Example")
    fresh = [app, AppRecord("b", "Another launcher")]
    events, errors = [], []

    def collect(_partial):
        events.append("scan")
        return fresh, [], [], {}

    def preview(_app, inventory, *_args):
        assert not value.scanning and inventory == fresh
        events.append("preview")
        return "ready"

    monkeypatch.setattr("housekeeper.services.collect", collect)
    setattr(provider, method, preview)
    assert value.scan(lambda *_: None, lambda *_: events.append("inventory"), errors.append)
    args = (app, lambda *_: None) if method == "prepare_update" else (app,)
    getattr(value, method)(*args, events.append, errors.append)
    assert value.scanning and value.busy and not errors and not events
    value.prepare(app, events.append, errors.append)
    assert len(errors) == 1  # A second management operation still conflicts.
    value.executor.finish()
    assert events == ["scan", "inventory"] and value.busy
    value.executor.finish()
    assert events == ["scan", "inventory", "preview", "ready"]
    assert not value.busy and not value.scanning


@pytest.mark.parametrize("cancelled", [False, True])
def test_batch_queued_during_scan_uses_new_apps_and_accepts_cancel(service, monkeypatch, cancelled):
    from housekeeper.models import UpdateAction

    value, provider = service
    app = AppRecord("a", "Example", provider="rpm", update_action=UpdateAction.CHECK)
    monkeypatch.setattr("housekeeper.services.collect", lambda _partial: ([app], [], [], {}))
    contacted, results, errors = [], [], []

    def preview(current, inventory, _progress, **_kwargs):
        contacted.append(current)
        assert inventory == [app] and not value.scanning
        return UpdateCheckResult(UpdateState.CURRENT)

    provider.prepare_update = preview
    value.scan(lambda *_: None, lambda *_: None, pytest.fail)
    value.check_updates(lambda *_: None, results.append, errors.append)
    if cancelled:
        value.cancel()
        # Withdrawn at once: the service is free again without waiting out the scan.
        assert not value.busy and value.scanning
    value.executor.finish()
    value.executor.finish()
    if cancelled:
        assert isinstance(errors[0], OperationCancelled) and not results
    else:
        assert not errors and not results[0].cancelled and not results[0].errors
    assert contacted == ([] if cancelled else [app])
    assert not value.busy and value.active_provider is None


def test_queued_icon_change_revalidates_a_refreshed_launcher(service, monkeypatch):
    value, _provider = service
    entry, other = "entry", "moved"
    app = AppRecord("a", "Example", entries=[entry])
    saved, errors = [], []
    monkeypatch.setattr(
        "housekeeper.services.collect",
        lambda _partial: ([replace(app, entries=[other])], [], [], {}),
    )
    monkeypatch.setattr("housekeeper.app_icons.save_app_icon", lambda *args: saved.append(args))
    value.scan(lambda *_: None, lambda *_: None, pytest.fail)
    value.change_icon(app, entry, "image", pytest.fail, errors.append)
    value.executor.finish()
    value.executor.finish()
    # The window validated the launcher against the inventory the scan replaced.
    assert not saved and "Refresh and try again." in errors[0]
    assert not value.busy


def test_failed_scan_does_not_drop_queued_icon_change(service, monkeypatch):
    value, _provider = service
    events, errors = [], []

    def collect(_partial):
        raise RuntimeError("Scan unavailable")

    def save(*_args):
        assert not value.scanning
        events.append("saved")

    monkeypatch.setattr("housekeeper.services.collect", collect)
    monkeypatch.setattr("housekeeper.app_icons.save_app_icon", save)
    value.scan(lambda *_: None, pytest.fail, errors.append)
    value.change_icon(AppRecord("a", "Example"), "entry", "image", events.append, pytest.fail)
    assert not events
    value.executor.finish()
    assert errors == ["Scan unavailable"] and value.busy
    value.executor.finish()
    assert events == ["saved", None] and not value.busy


def test_batch_check_owns_service_until_complete(service):
    value, _provider = service
    from housekeeper.models import UpdateAction

    value.inventory = [AppRecord("a", "A", update_action=UpdateAction.CHECK)]
    results, errors = [], []
    value.check_updates(lambda *_: None, results.append, errors.append)
    assert value.busy and not value.scan(None, None, None)
    value.cancel()
    value.executor.finish()
    # A withdrawn check reports no snapshot, so previous results keep standing.
    assert isinstance(errors[0], OperationCancelled) and not results
    assert not value.busy and value.active_provider is None


def test_batch_submit_failure_recovers(service):
    value, _provider = service
    value.executor.closed = True
    results = []
    value.execute_updates([], lambda *_: None, results.append)
    assert results[0].outcome == Outcome.FAILED
    assert not value.busy and value.active_provider is None


def test_batch_check_forwards_provider_selection(service, monkeypatch):
    value, _provider = service
    from housekeeper.models import UpdateAction

    value.inventory = [
        AppRecord(source, source, provider=source, update_action=UpdateAction.CHECK)
        for source in ("rpm", "flatpak")
    ]
    contacted = []

    def provider(app):
        contacted.append(app.provider)
        return NS(prepare_update=lambda *_: UpdateCheckResult(UpdateState.CURRENT))

    monkeypatch.setattr(value, "_provider", provider)
    results = []
    value.check_updates(lambda *_: None, results.append, pytest.fail, providers=("flatpak",))
    value.executor.finish()
    assert contacted == ["flatpak"]
    assert not results[0].errors and not value.busy


def test_install_is_serialized_and_can_be_cancelled_before_start(service, monkeypatch):
    from housekeeper.installations import Installer, InstallRequest

    value, _provider = service
    calls, results = [], []
    monkeypatch.setattr(Installer, "install", lambda *_args: calls.append(True))
    value.install(InstallRequest("web", "example.org"), lambda *_: None, results.append)
    assert value.busy and not value.scan(None, None, None)
    value.cancel()
    value.executor.finish()
    assert not calls and not value.busy
    assert results[0].outcome == Outcome.CANCELLED


def search_workers(value):
    for name, executor in value.search_executors.items():
        executor.shutdown()
        value.search_executors[name] = Executor()
    return value.search_executors


def test_install_search_streams_while_another_source_is_blocked(monkeypatch):
    from queue import Queue
    from threading import Event

    from housekeeper.installations import Installer

    # Model GTK's main loop and keep the first source waiting for a second remote.
    queued = Queue()
    value = InventoryService(lambda fn, *args: queued.put((fn, args)))
    started, release = Event(), Event()
    seen = []

    def search(_worker, source, query, partial):
        if source == "flatpak":
            partial(("first",))
            started.set()
            assert release.wait(5)
            return ("first", "second")
        assert started.wait(5)
        return (query,)

    def deliver():
        fn, args = queued.get(timeout=5)
        fn(*args)

    monkeypatch.setattr(Installer, "search", search)
    try:
        value.search_apps(
            "notes",
            ("flatpak", "rpm"),
            lambda *args: seen.append(args),
            lambda: seen.append("done"),
            pytest.fail,
        )
        deliver()
        deliver()
        assert seen == [("flatpak", ("first",), None), ("rpm", ("notes",), None)]
        assert value.install_search is not None and not value.busy
        release.set()
        deliver()
        assert seen[2:] == [("flatpak", ("first", "second"), None), "done"]
        assert value.install_search is None
    finally:
        release.set()
        value.close()


def test_new_install_search_cancels_previous_and_close_cancels_pending(service, monkeypatch):
    from housekeeper.installations import Installer

    value, _provider = service
    searches = search_workers(value)
    searched, found = [], []
    monkeypatch.setattr(
        Installer,
        "search",
        lambda _self, source, query, _partial: searched.append((source, query)) or (query,),
    )

    def search(query, sources=("rpm",)):
        value.search_apps(
            query,
            sources,
            lambda *args: found.append(args),
            lambda: found.append("done"),
            pytest.fail,
        )

    search("old", ("flatpak", "rpm"))
    old, pending = value.install_search
    search("new", ("flatpak", "rpm"))
    assert old.cancel.is_cancelled() and all(f.cancelled() for f in pending.values())
    searches["native"].finish()
    searches["native"].finish()
    # The second source returns while the preferred source has not even run.
    assert found == [("rpm", ("new",), None)] and not value.busy
    searches["flatpak"].finish()
    searches["flatpak"].finish()
    assert searched == [("rpm", "new"), ("flatpak", "new")]
    assert found == [("rpm", ("new",), None), ("flatpak", ("new",), None), "done"]
    search("closing", ("snap", "flatpak", "rpm"))
    worker, pending = value.install_search
    value.close()
    assert worker.cancel.is_cancelled() and all(f.cancelled() for f in pending.values())


def test_an_unavailable_source_does_not_stop_the_others(service, monkeypatch):
    from housekeeper.installations import Installer

    value, _provider = service
    searches = search_workers(value)

    def search(_self, source, query, _partial):
        if source == "snap":
            raise ManagementError("Snap is not available on this system.")
        return (source,)

    monkeypatch.setattr(Installer, "search", search)
    found, errors = [], []
    value.search_apps(
        "notes",
        ("snap", "flatpak"),
        lambda *args: found.append(args),
        lambda: found.append("done"),
        errors.append,
    )
    searches["snap"].finish()
    searches["flatpak"].finish()
    assert found == [
        ("snap", (), "Snap is not available on this system."),
        ("flatpak", ("flatpak",), None),
        "done",
    ]
    # A query that no source accepts is one failure, not one per source.
    value.search_apps("x", ("snap", "flatpak"), pytest.fail, pytest.fail, errors.append)
    assert errors == ["Enter at least two characters of an app name."]


def test_package_size_is_optional_and_cancelled_reads_are_ignored(service, monkeypatch):
    from gi.repository import Gio

    value, _ = service
    native = search_workers(value)["native"]
    sizes = []
    calls = []

    def read(candidate, cancel):
        calls.append(candidate)
        if candidate == "unavailable":
            raise ManagementError("Unavailable")
        if candidate == "stale":
            cancel.cancel()
        return 12000

    monkeypatch.setattr("housekeeper.providers.install.package_installed_size", read)
    for candidate in ("queued", "stale", "available", "unavailable"):
        cancel = Gio.Cancellable()
        value.load_package_size(candidate, cancel, sizes.append)
        assert not value.busy and value.install_search is None
        if candidate == "queued":
            cancel.cancel()
        native.finish()
    assert calls == ["stale", "available", "unavailable"]
    assert sizes == [12000, None]


def test_appimage_size_uses_the_selected_file(service, tmp_path):
    from gi.repository import Gio

    value, _ = service
    native = search_workers(value)["native"]
    path = tmp_path / "Example.AppImage"
    path.write_bytes(b"example")
    sizes = []
    value.load_appimage_size(str(path), Gio.Cancellable(), sizes.append)
    native.finish()
    assert sizes == [7]


def test_reading_an_install_file_uses_the_search_worker(service, monkeypatch):
    from housekeeper.installations import Installer

    value, _provider = service
    searches = search_workers(value)
    monkeypatch.setattr(Installer, "inspect", lambda _self, path: ("read", path))
    read, errors = [], []
    value.inspect_install_file("/tmp/notes.rpm", read.append, errors.append)
    # A search started meanwhile replaces the read, whose result is then dropped.
    worker, pending = value.install_search
    value.search_apps("notes", (), pytest.fail, lambda: read.append("searched"), errors.append)
    assert worker.cancel.is_cancelled() and all(f.cancelled() for f in pending.values())
    searches["native"].finish()
    value.inspect_install_file("/tmp/notes.rpm", read.append, errors.append)
    searches["native"].finish()
    assert read == ["searched", ("read", "/tmp/notes.rpm")] and not errors
    monkeypatch.setattr(
        Installer, "inspect", lambda *_args: (_ for _ in ()).throw(ManagementError("Unreadable"))
    )
    value.inspect_install_file("/tmp/notes.rpm", pytest.fail, errors.append)
    searches["native"].finish()
    assert errors == ["Unreadable"]


def test_a_search_finishing_on_its_thread_never_touches_a_newer_search(monkeypatch):
    import threading

    from housekeeper.installations import Installer

    # Like GLib.idle_add: callbacks run later on the GTK thread, never on the worker.
    queued = []
    value = InventoryService(lambda fn, *args: queued.append((fn, args)))
    searches = search_workers(value)

    def partial_search(_self, _source, query, partial):
        partial((query, "early"))
        return (query,)

    monkeypatch.setattr(Installer, "search", partial_search)
    found = []

    def search(query):
        value.search_apps(
            query,
            ("rpm",),
            lambda *args: found.append(args),
            lambda: found.append("done"),
            pytest.fail,
        )

    search("one")
    first = value.install_search
    worker = threading.Thread(target=searches["native"].finish)
    worker.start()
    worker.join()
    assert value.install_search == first  # The search thread changed nothing.
    search("two")
    second = value.install_search
    while queued:
        fn, args = queued.pop(0)
        fn(*args)
    assert value.install_search == second and found == []
    searches["native"].finish()
    while queued:
        fn, args = queued.pop(0)
        fn(*args)
    assert found == [("rpm", ("two", "early"), None), ("rpm", ("two",), None), "done"]
    assert value.install_search is None
    value.close()


@pytest.mark.parametrize("succeeds", [True, False])
def test_source_change_cancels_search_and_invalidates_catalogue_in_order(
    service, monkeypatch, succeeds
):
    from housekeeper.installations import Installer
    from housekeeper.providers import install
    from housekeeper.repositories import RepositoryManager

    value, _provider = service
    searches = search_workers(value)
    calls, completed, errors = [], [], []
    monkeypatch.setattr(Installer, "search", lambda *_: calls.append("search"))
    monkeypatch.setattr(install, "forget_remote_refs", lambda: calls.append("clear flatpak"))
    monkeypatch.setattr(install, "forget_native_apps", lambda: calls.append("clear native"))

    def change(_manager, source, enabled):
        calls.append((source, enabled))
        if not succeeds:
            raise ManagementError("Authorization denied")

    monkeypatch.setattr(RepositoryManager, "set_enabled", change)
    value.search_apps("old", ("flatpak", "rpm"), pytest.fail, pytest.fail, pytest.fail)
    worker, pending = value.install_search
    value.change_software_source("source", False, completed.append, errors.append)
    assert worker.cancel.is_cancelled() and all(f.cancelled() for f in pending.values())
    assert value.busy and not value.scan(None, None, None)
    value.executor.finish()
    assert calls == [("source", False)] and not value.busy
    for name in ("native", "flatpak"):
        searches[name].finish()  # The withdrawn search cannot refill the old catalogue.
        searches[name].finish()
    assert calls == [("source", False), "clear native", "clear flatpak"]
    assert completed == ([None] if succeeds else [])
    assert errors == ([] if succeeds else ["Authorization denied"])


def test_source_change_cancellation_before_start_never_writes(service, monkeypatch):
    from housekeeper.repositories import RepositoryManager

    value, _provider = service
    writes, errors = [], []
    monkeypatch.setattr(RepositoryManager, "add_flatpak_source", lambda *_: writes.append(True))
    value.change_software_source("plan", None, pytest.fail, errors.append)
    value.cancel()
    value.executor.finish()
    assert not writes and not value.busy
    assert errors and "cancelled" in errors[0]


def test_running_recheck_bypasses_the_serial_worker_and_reports_failures(service):
    value, provider = service
    value.process_executor.shutdown()
    value.process_executor = Executor()
    states = iter([(("/usr/bin/app",), ()), ((), ())])
    provider.running_state = lambda _app, _plan: next(states)
    items = (NS(app="app", plan="plan"),)
    value.busy = True  # An open confirmation already holds the operation.
    results, errors = [], []
    value.check_running(items, results.append, errors.append)
    assert not value.executor.pending
    value.process_executor.finish()
    value.check_running(items, results.append, errors.append)
    value.process_executor.finish()
    assert results == [((("/usr/bin/app",), ()),), (((), ()),)]

    def unreadable(_app, _plan):
        raise ManagementError("The processes using this package could not be determined")

    provider.running_state = unreadable
    value.check_running(items, results.append, errors.append)
    value.process_executor.finish()
    assert len(results) == 2 and "could not be determined" in errors[0]
    value.close()
    value.check_running(items, results.append, errors.append)
    assert len(value.process_executor.pending) == 0
