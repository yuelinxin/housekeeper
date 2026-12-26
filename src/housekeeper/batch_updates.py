"""Explicit inventory-wide checks and serialized, confirmed update batches."""

import logging
from dataclasses import dataclass
from threading import Lock

from housekeeper.i18n import _, ngettext
from housekeeper.models import (
    AppRecord,
    ManagementError,
    OperationCancelled,
    OperationResult,
    Outcome,
    UpdateAction,
    UpdatePlan,
    UpdateState,
)
from housekeeper.updates import has_application_update

LOG = logging.getLogger(__name__)
UPDATE_PROVIDERS = ("rpm", "flatpak")


@dataclass(frozen=True)
class UpdateItem:
    app: AppRecord
    plan: UpdatePlan
    names: tuple[str, ...]


@dataclass(frozen=True)
class UpdateReport:
    items: tuple[UpdateItem, ...]
    errors: tuple[str, ...] = ()
    cancelled: bool = False
    unsupported: int = 0
    # Housekeeper's own update is offered apart from the list. `self_checked` tells a
    # successful check finding nothing from one that did not look or failed.
    self_update: UpdateItem | None = None
    self_checked: bool = False
    # How to update a Housekeeper installation it cannot update itself.
    self_note: str = ""


def installation_key(app):
    if app.installation:
        return (app.provider, app.installation.id)
    if app.provider == "rpm":
        return ("rpm", app.metadata.get("name", app.identity), app.metadata.get("arch", ""))
    return (app.provider, app.metadata.get("installation", ""), app.identity)


def grouped_names(records, app):
    """Name every checkable launcher an update covers, the subject first, without repeats."""
    installation = installation_key(app)
    return tuple(
        dict.fromkeys(
            [app.name]
            + [
                record.name
                for record in records
                if record.visible
                and record.update_action == UpdateAction.CHECK
                and installation_key(record) == installation
            ]
        )
    )


def change_key(plan, change):
    return (plan.provider, plan.installation, change.identity)


def discovery_key(app):
    return (app.provider, app.metadata.get("installation", "") if app.provider == "flatpak" else "")


def _phase_progress(progress, overall, label=""):
    """Report progress within a phase without advancing the overall bar."""

    def report(message, fraction, can_cancel):
        # Percentages restart for each phase, but changes still signal a live request.
        if fraction is not None:
            message = f"{message} ({fraction:.0%})"
        if label:
            message = f"{label}\n{message}" if message else label
        progress(message, overall, can_cancel)

    return report


class UpdateBatch:
    """One service task; cancellation follows the current provider between transactions."""

    def __init__(self, factory, inventory):
        self.factory = factory
        self.inventory = inventory
        self.cancelled = False
        self.provider = None
        self.lock = Lock()

    def request_cancel(self, *, interrupt=True):
        with self.lock:
            self.cancelled = True
            provider = self.provider
        if interrupt and provider:
            provider.request_cancel()

    def _check_cancelled(self):
        if self.cancelled:
            raise OperationCancelled(_("The update operation was cancelled."))

    def _activate(self, app, provider=None):
        with self.lock:
            self._check_cancelled()
            self.provider = provider if provider is not None else self.factory(app)
            return self.provider

    def check(self, progress, providers=UPDATE_PROVIDERS, *, installation=None):
        """Check the inventory; with an `installation`, Housekeeper's own update too."""
        from housekeeper.self_update import installation_record, is_housekeeper

        groups, unsupported = {}, 0
        for app in self.inventory:
            if not app.visible:
                continue
            if is_housekeeper(app):
                continue  # Offered on its own, never as a row of the list.
            if app.provider in UPDATE_PROVIDERS and app.provider not in providers:
                continue
            if app.update_action != UpdateAction.CHECK:
                unsupported += 1
                continue
            groups.setdefault(installation_key(app), []).append(app)
        items, errors = [], []
        discoveries, discovery_errors = {}, {}
        source_apps = {}
        for apps in groups.values():
            source_apps.setdefault(discovery_key(apps[0]), []).append(apps[0])
        refreshed = False
        own = installation_record(installation, self.inventory) if installation else None
        total = len(groups) + (own is not None)
        if self.cancelled:
            return UpdateReport((), (), True, unsupported)
        if not total:
            progress(_("No applications to check"), 1.0, False)
        for index, apps in enumerate(groups.values()):
            app = apps[0]
            label = _("Checking %(name)s (%(index)d of %(total)d)") % {
                "name": app.name,
                "index": index + 1,
                "total": total,
            }

            checking_progress = _phase_progress(progress, index / total, label)
            try:
                source = discovery_key(app)
                if source in discovery_errors:
                    raise ManagementError(discovery_errors[source])
                discovery = discoveries.get(source)
                provider = self._activate(app, discovery[0] if discovery else None)
                progress(label, index / total, True)
                self._check_cancelled()
                if discovery is None and hasattr(provider, "discover_updates"):
                    try:
                        candidates = provider.discover_updates(
                            source_apps[source], checking_progress
                        )
                    except OperationCancelled:
                        raise
                    except Exception as error:
                        # A broken source is attempted once, never once per application.
                        discovery_errors[source] = str(error)
                        raise
                    discovery = (provider, candidates)
                    discoveries[source] = discovery
                    if app.provider == "rpm":
                        refreshed = True
                if self.cancelled:
                    raise OperationCancelled(_("The update check was cancelled."))
                kwargs = {"refresh": not refreshed} if app.provider == "rpm" else {}
                if discovery is not None and app.provider == "rpm":
                    kwargs["use_discovery"] = True
                if discovery is None or app.key in discovery[1]:
                    check = provider.prepare_update(
                        app, self.inventory, checking_progress, **kwargs
                    )
                    if app.provider == "rpm":
                        refreshed = True
                    if check.state == UpdateState.AVAILABLE:
                        if check.plan is None or not check.plan.changes:
                            raise ManagementError(
                                _("The manager did not provide an update preview.")
                            )
                        if has_application_update(app, check.plan):
                            items.append(UpdateItem(app, check.plan, grouped_names(apps, app)))
            except OperationCancelled:
                return UpdateReport(tuple(items), tuple(errors), True, unsupported)
            except Exception as error:
                LOG.warning(
                    "Update check failed for %s (%s, %s): %s",
                    app.name,
                    app.provider,
                    app.identity,
                    error,
                    exc_info=True,
                )
                errors.append(f"{app.name}: {error}")
            if self.cancelled:
                return UpdateReport(tuple(items), tuple(errors), True, unsupported)
            progress(
                ngettext(
                    "Checked %(done)d of %(total)d application",
                    "Checked %(done)d of %(total)d applications",
                    total,
                )
                % {"done": index + 1, "total": total},
                (index + 1) / total,
                index + 1 < total,
            )
        if own is None:
            note = ""
            if installation is not None and not installation.updatable:
                note = "\n\n".join(
                    part for part in (installation.reason, installation.command) if part
                )
            return UpdateReport(tuple(items), tuple(errors), False, unsupported, self_note=note)
        try:
            own_update = self._check_self(
                own, installation, discoveries, discovery_errors, refreshed, progress, total
            )
        except OperationCancelled:
            return UpdateReport(tuple(items), tuple(errors), True, unsupported)
        except Exception as error:
            # Housekeeper's own check never makes the applications' check incomplete.
            LOG.warning("Housekeeper's own update check failed: %s", error, exc_info=True)
            return UpdateReport(tuple(items), tuple(errors), self.cancelled, unsupported)
        progress(_("Checked Housekeeper"), 1.0, False)
        return UpdateReport(
            tuple(items), tuple(errors), self.cancelled, unsupported, own_update, True
        )

    def _check_self(
        self, app, installation, discoveries, discovery_errors, refreshed, progress, total
    ):
        from housekeeper.self_update import SelfUpdater

        label = _("Checking Housekeeper (%(index)d of %(total)d)") % {
            "index": total,
            "total": total,
        }
        progress(label, (total - 1) / total, True)
        source = discovery_key(app)
        if source in discovery_errors:
            raise ManagementError(discovery_errors[source])
        # Reuse the candidates the applications' check already fetched from this source.
        discovery = discoveries.get(source)
        provider = self._activate(app, discovery[0] if discovery else None)
        kwargs = (
            {"refresh": False, "use_discovery": True} if discovery else {"refresh": not refreshed}
        )
        return SelfUpdater(self.factory, self.inventory, installation).check(
            _phase_progress(progress, (total - 1) / total, label),
            provider=provider,
            **kwargs,
        )

    @staticmethod
    def _download(provider, items, start, limit, downloaded, progress):
        """Download the next `limit` system package updates together, from `start`'s.

        Only an optimization: a failed download leaves each update to fetch its own."""
        group = [
            index
            for index in range(start, len(items))
            if items[index].app.provider == "rpm" and index not in downloaded
        ][:limit]
        downloaded.update(group)
        if len(group) < 2:
            return
        try:
            provider.download_updates([items[index].plan for index in group], progress)
        except OperationCancelled:
            raise
        except Exception as error:
            LOG.warning("Downloading %d updates together failed: %s", len(group), error)

    @staticmethod
    def _remaining_plan(original, fresh, verified):
        # A preceding successful transaction may have updated a shared dependency.
        # Accept only its exact disappearance, with the original source configuration.
        remaining = tuple(c for c in original.changes if verified.get(change_key(original, c)) != c)
        if fresh.fingerprint == original.fingerprint:
            return fresh
        if not (
            original.environment
            and fresh.environment == original.environment
            and (
                fresh.app_key,
                fresh.provider,
                fresh.installation,
                fresh.target,
                fresh.current_version,
                fresh.instance_id,
                fresh.target_id,
                fresh.evidence_digest,
                fresh.permissions,
            )
            == (
                original.app_key,
                original.provider,
                original.installation,
                original.target,
                original.current_version,
                original.instance_id,
                original.target_id,
                original.evidence_digest,
                original.permissions,
            )
            and fresh.changes == remaining
        ):
            raise ManagementError(
                _("The update plan changed. Check again and review a new preview.")
            )
        return fresh

    def execute(self, items, progress, item_progress=None, item_completed=None, downloads=1):
        """Update `items` in order, stopping at the first failure.

        `item_progress(key, fraction)` follows the item being updated, with no fraction
        while its plan is rechecked or the manager is estimating. `item_completed(keys)`
        names the records each finished update covers, as soon as it finishes. With
        `downloads` above 1, that many system package updates download together before
        the first of them installs.
        """
        completed, errors, hints, verified = [], [], [], {}
        completed_app_keys, downloaded = [], set()
        outcome = Outcome.SUCCESS
        total = len(items)
        for index, item in enumerate(items):
            app, original = item.app, item.plan

            preparing = _phase_progress(progress, index / total)

            def updating(message, fraction, can_cancel, index=index, key=app.key):
                progress(message, (index + (fraction or 0)) / total, can_cancel)
                if item_progress:
                    item_progress(key, fraction)

            def finish(app=app):
                keys = tuple(
                    a.key for a in self.inventory if installation_key(a) == installation_key(app)
                )
                completed_app_keys.extend(keys)
                if item_completed:
                    item_completed(keys)

            try:
                provider = self._activate(app)
                progress(
                    _("Updating %(name)s (%(index)d of %(total)d)")
                    % {"name": app.name, "index": index + 1, "total": total},
                    index / total,
                    True,
                )
                if item_progress:
                    item_progress(app.key, None)
                self._check_cancelled()
                if all(verified.get(change_key(original, c)) == c for c in original.changes):
                    completed.extend(item.names)
                    finish()
                    continue
                if downloads > 1 and app.provider == "rpm" and index not in downloaded:
                    self._download(provider, items, index, downloads, downloaded, preparing)
                    self._check_cancelled()
                kwargs = {"refresh": False} if app.provider == "rpm" else {}
                check = provider.prepare_update(app, self.inventory, preparing, **kwargs)
                self._check_cancelled()
                if check.state != UpdateState.AVAILABLE or check.plan is None:
                    raise ManagementError(
                        _("The update plan changed. Check again and review a new preview.")
                    )
                plan = self._remaining_plan(original, check.plan, verified)
                self._check_cancelled()
                result = provider.execute_update(app, plan, updating)
                if result.restart_hint:
                    hints.append(result.restart_hint)
                if result.outcome != Outcome.SUCCESS:
                    LOG.warning(
                        "Update failed for %s (%s, %s): %s; %s",
                        app.name,
                        app.provider,
                        app.identity,
                        result.message,
                        "; ".join(result.errors),
                    )
                    completed.extend(f"{app.name}: {identity}" for identity in result.completed)
                    errors.extend((f"{app.name}: {result.message}", *result.errors))
                    outcome = result.outcome
                    break
                completed.extend(item.names)
                verified.update((change_key(plan, c), c) for c in plan.changes)
                finish()
            except Exception as error:
                LOG.warning(
                    "Update execution failed for %s (%s, %s): %s",
                    app.name,
                    app.provider,
                    app.identity,
                    error,
                    exc_info=True,
                )
                outcome = (
                    Outcome.CANCELLED if isinstance(error, OperationCancelled) else Outcome.FAILED
                )
                errors.append(f"{app.name}: {error}")
                break
        if outcome != Outcome.SUCCESS and completed:
            outcome = Outcome.PARTIAL
        return OperationResult(
            outcome,
            _("All requested updates completed.")
            if outcome == Outcome.SUCCESS
            else _("The batch stopped. Check again to review the remaining updates."),
            tuple(dict.fromkeys(completed)),
            tuple(errors),
            "\n".join(dict.fromkeys(hints)),
            completed_app_keys=tuple(completed_app_keys),
        )
