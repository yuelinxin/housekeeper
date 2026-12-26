"""Inventory orchestration and serialized management operations."""

import logging
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from pathlib import Path

from housekeeper.discovery import application_roots, scan_entries
from housekeeper.identity import classify, merge_records
from housekeeper.models import (
    TRASH_PROVIDERS,
    Action,
    ManagementError,
    OperationCancelled,
    OperationResult,
    Outcome,
    Source,
    UpdateAction,
)

LOG = logging.getLogger(__name__)


def collect(partial=None, roots=None, *, indexes=None):
    from copy import deepcopy

    from gi.repository import GLib

    from housekeeper.attribution import attribute
    from housekeeper.inventory import (
        assign_actions,
        discover,
        discovery_indexes,
        installation_record,
    )
    from housekeeper.providers.appimage import AppImageProvider
    from housekeeper.providers.web import WebLauncherProvider

    if partial:
        initial, _ = scan_entries(roots)
        provisional = [classify(entry) for entry in initial]
        for app in provisional:
            app.action = Action.NONE
            app.update_action = UpdateAction.INSTRUCTIONS
        partial(merge_records(provisional))
    indexes = discovery_indexes() if indexes is None else tuple(indexes)
    snapshots = [discover(index) for index in indexes]
    scan_roots = (
        list(roots)
        if roots is not None
        else list(
            dict.fromkeys(
                [*application_roots(), *(root for snapshot in snapshots for root in snapshot.roots)]
            )
        )
    )
    entries, warnings = scan_entries(scan_roots)
    hidden_entries = {
        entry.desktop_id: entry
        for entry in entries
        if "Hidden by a desktop entry override" in entry.reason
    }
    records = [attribute(classify(entry), tuple(snapshots)) for entry in entries]
    for index in indexes:
        # Apply XDG visibility separately from association and authorization.
        for app in getattr(index, "apps", ()):
            hidden = hidden_entries.get(app.metadata.get("app_id", "") + ".desktop")
            copy = deepcopy(app)
            if hidden:
                copy.visible, copy.status = False, hidden.reason
            bound = any(
                record.installation
                and record.installation.context == app.metadata.get("installation")
                and record.installation.identity == app.identity
                for record in records
            )
            if not bound:
                records.append(installation_record(copy))
        warnings.extend(getattr(index, "warnings", ()))
    output = merge_records(records)
    from housekeeper.ownership import FileOwnershipIndex

    ownership = FileOwnershipIndex()
    image_provider = AppImageProvider(ownership=ownership.query)
    web_provider = WebLauncherProvider(ownership=ownership.query)
    capabilities = {
        name: snapshot.capabilities
        for snapshot in snapshots
        for name in snapshot.ownership_backends
        if name in {"rpm", "flatpak"}
    }
    for record in output:
        assign_actions(record, capabilities)
        if record.attribution:
            warnings.extend(record.attribution.errors)
        if record.scope == "Unknown" and record.entries:
            record.metadata["entry_scope"] = (
                "User" if record.entries[0].path.is_relative_to(Path.home()) else "System"
            )
        if record.source == Source.APPIMAGE:
            from housekeeper.storage import measure_storage

            record.software_size = measure_storage(record).software
            record.scope = (
                "User" if Path(record.location).is_relative_to(Path.home()) else "Unknown"
            )
            try:
                image_provider.prepare(record, output)
                record.action = Action.TRASH
            except (ManagementError, OSError, RuntimeError) as error:
                record.action = Action.NONE
                record.metadata["management_reason"] = str(error)
        elif (
            record.source == Source.WEB
            and record.provider == "browser-wrapper"
            and any(entry.housekeeper_created for entry in record.entries)
        ):
            try:
                web_provider.prepare(record, output)
            except (ManagementError, OSError, RuntimeError, ValueError, GLib.Error):
                pass  # Unverified or externally created launchers retain browser guidance.
            else:
                record.provider, record.action = "web-launcher", Action.UNINSTALL
                record.scope = "User"
                record.location = str(record.entries[0].path)
                record.metadata.pop("management_reason", None)
        elif record.source == Source.OTHER and not record.metadata.get("management_reason"):
            record.metadata["management_reason"] = (
                "No supported package manager could establish this application's ownership."
            )
    monitors = list(
        dict.fromkeys(
            [*scan_roots, *(entry.path.parent for app in output for entry in app.entries)]
        )
    )
    installations = {
        path: installation
        for index in indexes
        for path, installation in getattr(index, "installations", {}).items()
    }
    return output, list(dict.fromkeys(warnings)), monitors, installations


class InventoryService:
    def __init__(self, dispatch):
        self.dispatch = dispatch
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="housekeeper")
        # Keep each catalogue on one thread, without making other sources wait for it.
        self.search_executors = {
            name: ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"housekeeper-{name}")
            for name in ("flatpak", "native", "snap")
        }
        # Slow image hosts must not hold up searches or package transactions.
        self.screenshot_executor = ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="housekeeper-screenshots"
        )
        # Read-only process checks for an open confirmation; never queued behind a write.
        self.process_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="housekeeper-processes"
        )
        self.install_search = None
        self.inventory = []
        self.busy = False
        self.scanning = False
        self.cancel_requested = False
        self.revision = 0
        self.pending = None
        self.active_provider = None
        self.closed = False

    def scan(self, partial, completed, failed):
        if self.closed or self.scanning or self.busy:
            return False
        self.scanning = True
        try:
            future = self.executor.submit(collect, lambda apps: self.dispatch(partial, apps))
        except Exception as error:
            self.scanning = False
            self.dispatch(failed, str(error))
            return False

        def done(result):
            self.scanning = False
            try:
                apps, warnings, roots, installations = result.result()
                self.inventory = apps
                self.revision += 1
                self.dispatch(completed, apps, warnings, roots, installations)
            except Exception as error:
                LOG.debug("Inventory scan failed", exc_info=True)
                self.dispatch(failed, str(error))

        future.add_done_callback(done)
        return True

    def _provider(self, app):
        if app.provider == "rpm":
            from housekeeper.providers.rpm import RpmProvider

            return RpmProvider()
        if app.provider == "flatpak":
            from housekeeper.transfers import FlatpakTransfers

            return FlatpakTransfers()
        if app.provider == "appimage":
            from housekeeper.providers.appimage import AppImageProvider

            return AppImageProvider()
        if app.provider == "web-launcher":
            from housekeeper.providers.web import WebLauncherProvider

            return WebLauncherProvider()
        raise ManagementError("This application is managed by another tool.")

    def prepare(self, app, completed, failed):
        self._submit(
            app,
            lambda provider: provider.prepare(app, list(self.inventory)),
            completed,
            failed,
            preserve_error=True,
        )

    def prepare_update(self, app, progress, completed, failed):
        self._submit(
            app,
            lambda provider: provider.prepare_update(
                app, list(self.inventory), lambda *args: self.dispatch(progress, *args)
            ),
            completed,
            failed,
            preserve_error=True,
        )

    def execute_update(self, app, plan, progress, completed):
        self._submit(
            app,
            lambda provider: provider.execute_update(
                app, plan, lambda *args: self.dispatch(progress, *args)
            ),
            completed,
            lambda error: completed(self._failure(error)),
            preserve_error=True,
        )

    def check_updates(self, progress, completed, failed, *, providers=None, include_self=True):
        from housekeeper.batch_updates import UPDATE_PROVIDERS, UpdateBatch

        providers = UPDATE_PROVIDERS if providers is None else tuple(providers)
        # The batch reads the inventory `run` gives it, which may be a newer one.
        batch = UpdateBatch(self._provider, ())

        def run(worker):
            worker.inventory = list(self.inventory)
            installation = None
            if include_self:
                from housekeeper.self_update import current_installation

                try:
                    installation = current_installation()
                except Exception:
                    LOG.warning("Could not identify Housekeeper's installation", exc_info=True)
            return worker.check(
                lambda *args: self.dispatch(progress, *args),
                providers,
                installation=installation,
            )

        self._submit(
            None,
            run,
            completed,
            failed,
            preserve_error=True,
            worker=batch,
        )

    def execute_updates(
        self, items, progress, completed, item_progress=None, item_completed=None, downloads=1
    ):
        from housekeeper.batch_updates import UpdateBatch

        batch = UpdateBatch(self._provider, ())

        def relay(callback):
            return (lambda *args: self.dispatch(callback, *args)) if callback else None

        def run(worker):
            worker.inventory = list(self.inventory)
            return worker.execute(
                items,
                relay(progress),
                relay(item_progress),
                relay(item_completed),
                downloads=downloads,
            )

        self._submit(
            None,
            run,
            completed,
            lambda error: completed(self._failure(error)),
            preserve_error=True,
            worker=batch,
        )

    def execute_self_update(self, item, progress, completed):
        from housekeeper.self_update import SelfUpdater

        self._submit(
            None,
            lambda worker: worker.execute(item, lambda *args: self.dispatch(progress, *args)),
            completed,
            lambda error: completed(self._failure(error)),
            preserve_error=True,
            worker=SelfUpdater(self._provider),
            label="Housekeeper update",
        )

    def check_running(self, items, completed, failed):
        """Re-read which programs each planned update would affect. Advisory only:
        providers still refuse programs started after the plan the person confirmed."""
        if self.closed:
            return

        def run():
            return tuple(
                self._provider(item.app).running_state(item.app, item.plan) for item in items
            )

        try:
            future = self.process_executor.submit(run)
        except RuntimeError:
            return  # Closing.

        def finish(result):
            if self.closed:
                return
            try:
                states = result.result()
            except Exception as error:
                LOG.debug("Could not re-check running programs: %s", error)
                failed(str(error))
                return
            completed(states)

        future.add_done_callback(lambda result: self.dispatch(finish, result))

    def execute(self, app, plan, progress, completed):
        def run(provider):
            # Repeat ownership and shared-file checks against a fresh inventory before file removal.
            if app.provider in TRASH_PROVIDERS:
                current, *_ = collect()
                match = next((item for item in current if item.key == app.key), None)
                if match is None:
                    raise ManagementError(
                        "The application changed. Refresh and review a new preview."
                    )
                fresh = provider.prepare(match, current)
                if fresh.fingerprint != plan.fingerprint:
                    raise ManagementError("The files changed. Review a new preview.")
            return provider.execute(app, plan, lambda *args: self.dispatch(progress, *args))

        self._submit(
            app, run, completed, lambda error: completed(self._failure(error)), preserve_error=True
        )

    def change_icon(self, app, entry, image, completed, failed):
        from housekeeper.app_icons import save_app_icon

        revision = self.revision

        def run(_worker):
            # A scan can publish a new inventory while this request waits its turn, so
            # the launcher the window validated may no longer be the one on disk.
            if self.revision != revision:
                current = next((item for item in self.inventory if item.key == app.key), None)
                if current is None or current.entries != app.entries:
                    raise ManagementError(
                        "The launcher changed while the inventory was refreshing. "
                        "Refresh and try again."
                    )
            return save_app_icon(app, image, self.inventory)

        self._submit(app, run, completed, failed, worker=object())

    def cancel_install_search(self):
        if self.install_search is not None:
            worker, pending = self.install_search
            self.install_search = None
            worker.request_cancel()
            for future in pending.values():
                if future is not None:
                    future.cancel()

    def search_apps(self, query, sources, found, finished, failed):
        """Search independently. Each batch replaces that source's previous matches."""
        from housekeeper.installations import Installer, search_query

        self.cancel_install_search()
        if self.closed:
            return
        try:
            text = search_query(query)
        except ManagementError as error:
            failed(str(error))
            return
        sources = tuple(dict.fromkeys(sources))
        if not sources:
            finished()
            return

        worker = Installer()

        def partial(source, candidates):
            # A batch may already be queued when the user changes the search text.
            if self.install_search is None:
                return
            current, pending = self.install_search
            if current is worker and source in pending:
                found(source, candidates, None)

        def run(source):
            return worker.search(source, text, lambda batch: self.dispatch(partial, source, batch))

        self._search_jobs(worker, sources, run, found, finished)

    def load_screenshot(self, url, cancel, completed):
        from housekeeper.screenshots import load_screenshot

        self._load_preview(self.screenshot_executor, load_screenshot, url, cancel, completed)

    def load_package_size(self, candidate, cancel, completed):
        from housekeeper.providers.install import package_installed_size

        self._load_preview(
            self.search_executors["native"], package_installed_size, candidate, cancel, completed
        )

    def load_appimage_size(self, path, cancel, completed):
        from housekeeper.installations import file_fingerprint

        def size(path, _cancel):
            # Importing an AppImage keeps a copy of the original file.
            _device, _inode, length, _mtime = file_fingerprint(path)
            return length

        self._load_preview(self.search_executors["native"], size, path, cancel, completed)

    def _load_preview(self, executor, load, value, cancel, completed):
        """Optional install details must never block installation or outlive the selection."""
        if self.closed:
            return

        def read():
            if not cancel.is_cancelled():
                return load(value, cancel)
            return None

        def finish(result):
            if self.closed or cancel.is_cancelled():
                return
            try:
                preview = result.result()
            except Exception:
                preview = None
            completed(preview)

        future = executor.submit(read)
        future.add_done_callback(lambda result: self.dispatch(finish, result))

    def inspect_install_file(self, path, completed, failed):
        """Read a package or Flatpak file. A new search cancels the read."""
        from housekeeper.installations import Installer

        self.cancel_install_search()
        if self.closed:
            return
        worker = Installer()

        def report(_source, package, error):
            if error is not None:
                failed(error)
            else:
                completed(package)

        self._search_jobs(worker, ("file",), lambda _: worker.inspect(path), report)

    def _search_jobs(self, worker, sources, run, report, finished=None):
        pending = dict.fromkeys(sources)
        job = (worker, pending)
        self.install_search = job

        def finish(source, result):
            # Only the dispatch (GTK) thread changes the group of outstanding jobs.
            if self.closed or self.install_search is not job:
                return
            del pending[source]
            try:
                value = result.result()
            except (CancelledError, OperationCancelled):
                pass
            except Exception as exc:
                report(source, (), str(exc))
            else:
                report(source, value, None)
            if not pending and self.install_search is job:
                self.install_search = None
                if finished:
                    finished()

        for source in sources:
            executor = self.search_executors.get(source, self.search_executors["native"])
            try:
                pending[source] = executor.submit(run, source)
            except RuntimeError as error:
                pending[source] = Future()
                pending[source].set_exception(error)
        # A quick search can already be complete when its callback is registered.
        for source, future in list(pending.items()):
            future.add_done_callback(lambda result, s=source: self.dispatch(finish, s, result))

    def install(self, request, progress, completed):
        from housekeeper.installations import Installer

        def report(*args):
            self.dispatch(progress, *args)

        def run(worker):
            if request.source in {"flatpak", "web"} or (
                request.source == "file"
                and request.package.kind in {"flatpakref", "flatpak-bundle"}
            ):
                from housekeeper.transfers import run_transfer

                return run_transfer(worker.cancel, Installer, "install", (request,), report)
            return worker.install(request, report)

        self.cancel_install_search()
        self._submit(
            None,
            run,
            completed,
            lambda error: completed(self._failure(error)),
            preserve_error=True,
            worker=Installer(),
            label="installation",
        )

    def software_sources(self, completed, failed):
        from housekeeper.repositories import RepositoryManager

        self._submit(
            None,
            lambda worker: worker.list_sources(),
            completed,
            failed,
            worker=RepositoryManager(),
            label="software sources",
        )

    def prepare_software_source(self, context, value, name, completed, failed):
        from housekeeper.repositories import RepositoryManager

        self._submit(
            None,
            lambda worker: worker.prepare_flatpak_source(context, value, name),
            completed,
            failed,
            worker=RepositoryManager(),
            label="software source preview",
        )

    def change_software_source(self, source, enabled, completed, failed):
        from housekeeper.repositories import RepositoryManager

        self.cancel_install_search()

        def run(worker):
            try:
                return (
                    worker.add_flatpak_source(source)
                    if enabled is None
                    else worker.set_enabled(source, enabled)
                )
            finally:
                # Queue each invalidation behind any cancelled search using that cache.
                from housekeeper.providers.install import forget_native_apps, forget_remote_refs

                try:
                    self.search_executors["flatpak"].submit(forget_remote_refs)
                    self.search_executors["native"].submit(forget_native_apps)
                except RuntimeError:
                    if not self.closed:
                        raise

        self._submit(
            None, run, completed, failed, worker=RepositoryManager(), label="software source change"
        )

    def measure_storage(self, app, completed):
        from housekeeper.storage import StorageUsage, measure_storage

        if self.closed:
            return
        try:
            future = self.executor.submit(measure_storage, app)
        except RuntimeError:
            self.dispatch(completed, StorageUsage())
            return

        def done(result):
            if self.closed:
                return
            try:
                usage = result.result()
            except Exception:
                LOG.debug("Storage measurement failed", exc_info=True)
                usage = StorageUsage()
            self.dispatch(completed, usage)

        future.add_done_callback(done)

    @staticmethod
    def _failure(error):
        outcome = Outcome.CANCELLED if isinstance(error, OperationCancelled) else Outcome.FAILED
        return OperationResult(outcome, str(error))

    def _submit(
        self, app, run, completed, failed, preserve_error=False, worker=None, label="update batch"
    ):
        def failure(error):
            self.dispatch(failed, error if preserve_error else str(error))

        if self.closed or self.busy:
            failure(ManagementError("Wait for the current operation to finish."))
            return
        self.busy = True
        self.cancel_requested = False
        try:
            self.active_provider = worker if worker is not None else self._provider(app)

            def queued(provider):
                # The single worker queues this behind an in-flight inventory scan, and
                # busy stays set while queued so no other operation can overtake it.
                # A cancellation asked for while queued must not start the operation.
                if self.cancel_requested:
                    raise OperationCancelled("The operation was cancelled before it started.")
                return run(provider)

            future = self.executor.submit(queued, self.active_provider)
        except Exception as error:
            self.busy, self.active_provider = False, None
            failure(error)
            return
        self.pending = future

        def done(result):
            self.busy, self.pending, self.active_provider = False, None, None
            try:
                outcome = result.result()
            except CancelledError:
                failure(OperationCancelled("The operation was cancelled before it started."))
                return
            except Exception as error:
                LOG.warning(
                    "Management operation failed for %s",
                    app.identity if app else label,
                    exc_info=True,
                )
                failure(error)
                return
            if isinstance(outcome, OperationResult):
                LOG.log(
                    logging.INFO if outcome.outcome == Outcome.SUCCESS else logging.WARNING,
                    "Operation result for %s: %s; %s; completed=%s; errors=%s",
                    app.identity if app else label,
                    outcome.outcome.value,
                    outcome.message,
                    outcome.completed,
                    outcome.errors,
                )
            self.dispatch(completed, outcome)

        future.add_done_callback(done)

    def cancel_remaining_updates(self):
        """Stop a batch at a transaction boundary without cancelling the current write."""
        from housekeeper.batch_updates import UpdateBatch

        worker = self.active_provider
        if isinstance(worker, UpdateBatch):
            worker.request_cancel(interrupt=False)

    def cancel(self):
        self.cancel_requested = True
        provider, pending = self.active_provider, self.pending
        if hasattr(provider, "request_cancel"):
            provider.request_cancel()
        if pending is not None:
            # Still queued behind an inventory scan: withdraw it now rather than hold the
            # window until the scan releases the worker. A started operation is unaffected.
            pending.cancel()

    def close(self):
        self.closed = True
        self.cancel_install_search()
        for executor in self.search_executors.values():
            executor.shutdown(wait=False, cancel_futures=True)
        self.screenshot_executor.shutdown(wait=False, cancel_futures=True)
        self.process_executor.shutdown(wait=False, cancel_futures=True)
        self.executor.shutdown(wait=False, cancel_futures=True)
