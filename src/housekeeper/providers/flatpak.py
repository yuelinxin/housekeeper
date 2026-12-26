"""Optional libflatpak inventory and transactions."""

from copy import deepcopy
from pathlib import Path
from typing import Any

from housekeeper import APP_ID
from housekeeper.attribution import check_binding, evidence_digest, plan_binding
from housekeeper.i18n import _
from housekeeper.identity import digest
from housekeeper.models import (
    Action,
    AppRecord,
    ManagementError,
    OperationCancelled,
    OperationResult,
    Outcome,
    Progress,
    ProviderCapabilities,
    RemovalPlan,
    Source,
    UpdateChange,
    UpdateCheckResult,
    UpdatePlan,
    UpdateState,
)
from housekeeper.providers.packages import byte_size
from housekeeper.updates import has_application_update


def load_flatpak() -> Any:
    import gi

    gi.require_version("Flatpak", "1.0")
    from gi.repository import Flatpak

    return Flatpak


SANDBOX_KEYS = ("shared", "sockets", "devices", "features", "filesystems", "persistent")
BUS_POLICIES = (("Session Bus Policy", "session bus"), ("System Bus Policy", "system bus"))


def sandbox_permissions(metadata: Any) -> set[str]:
    """Sandbox access a Flatpak metadata key file grants, as comparable display entries."""
    from gi.repository import GLib

    entries: set[str] = set()
    if metadata is None:
        return entries
    for key in SANDBOX_KEYS:
        try:
            values = metadata.get_string_list("Context", key)
        except GLib.Error:
            continue
        # A negated entry withdraws access and can never widen the sandbox.
        entries.update(f"{key}: {v}" for v in values if v and not v.startswith("!"))
    for group, label in BUS_POLICIES:
        try:
            names = metadata.get_keys(group)[0]
        except GLib.Error:
            continue
        for name in names:
            try:
                policy = metadata.get_string(group, name)
            except GLib.Error:
                continue
            if policy and policy != "none":
                entries.add(f"{label}: {name} ({policy})")
    return entries


def configured_installations(fp: Any) -> tuple[list[Any], list[str]]:
    from gi.repository import Gio, GLib

    candidates: list[Any] = []
    warnings: list[str] = []
    for name, discover in (
        ("user", lambda: [fp.Installation.new_user(None)]),
        ("system", lambda: fp.get_system_installations(None)),
    ):
        try:
            candidates.extend(discover())
        except Exception as error:
            if (
                name == "system"
                and isinstance(error, GLib.Error)
                and error.matches(Gio.io_error_quark(), Gio.IOErrorEnum.NOT_FOUND)
            ):
                continue
            warnings.append(f"Flatpak {name} installation discovery failed: {error}")
    return candidates, warnings


class FlatpakIndex:
    def __init__(self):
        self.installations = {}
        self.apps = []
        self.warnings: list[str] = []
        self.available = False
        self.attribution_errors = []
        try:
            fp = load_flatpak()
        except (ImportError, ValueError):
            return
        self.available = True
        candidates, self.warnings = configured_installations(fp)
        for installation in candidates:
            path = installation.get_path().get_path()
            self.installations[path] = installation
            try:
                for ref in installation.list_installed_refs(None):
                    if ref.get_kind() != fp.RefKind.APP:
                        continue
                    identity = ref.format_ref()
                    try:
                        size = byte_size(ref.get_installed_size())
                    except Exception:
                        size = None
                    self.apps.append(
                        AppRecord(
                            key=digest("flatpak", path, identity),
                            name=ref.get_appdata_name() or ref.get_name(),
                            source=Source.FLATPAK,
                            provider="flatpak",
                            version=ref.get_appdata_version() or "",
                            scope="User" if installation.get_is_user() else "System",
                            identity=identity,
                            origin=ref.get_origin() or "",
                            location=ref.get_deploy_dir() or "",
                            icon=ref.get_name(),
                            action=Action.UNINSTALL,
                            software_size=size,
                            metadata={
                                "installation": path,
                                "app_id": ref.get_name(),
                                "commit": ref.get_commit() or "",
                                "installation_id": installation.get_id() or "default",
                                "current": "true" if ref.get_is_current() else "false",
                            },
                        )
                    )
            except Exception as error:
                self.warnings.append(f"Could not read a Flatpak installation: {error}")
        self.attribution_errors = list(self.warnings)
        from housekeeper.providers.flatpak_history import enrich_history

        enrich_history(self.apps, self.installations)

    @property
    def roots(self):
        return [Path(path) / "exports/share/applications" for path in self.installations]

    def candidates(self, entry):
        from housekeeper.attribution import candidate
        from housekeeper.identity import classify

        app = self.associate(classify(entry))
        if app is None:
            return ()
        return (
            candidate(
                Source.FLATPAK,
                app.metadata["installation"],
                app.identity,
                app.version,
                app.identity,
                str(entry.path),
                kind="export",
                verified=True,
                metadata=app.metadata,
                scope=app.scope,
                location=app.location,
                origin=app.origin,
                size=app.software_size,
                updated_at=app.updated_at,
            ),
        )

    def associate(self, app):
        from housekeeper.providers.flatpak_attribution import (
            binding,
            parse_launch,
            select_installation,
        )

        if not app.entries or app.source not in {Source.OTHER, Source.FLATPAK}:
            return None
        entry = app.entries[0]
        # Visibility overlays never establish an ownership relationship.
        if "Hidden by a desktop entry override" in entry.reason:
            return None
        launch = parse_launch(entry)
        if launch is None or (entry.flatpak_id and entry.flatpak_id != launch.app_id):
            return None
        match = select_installation(launch, self.apps)
        if match is None:
            return None
        evidence = binding(entry, match, launch, self.apps)
        if not evidence:
            return None
        result = deepcopy(match)
        result.entries = [entry]
        result.name, result.icon = app.name, app.icon
        result.visible, result.status = app.visible, app.status
        result.metadata["flatpak_binding"] = evidence
        return result

    @staticmethod
    def validate(app):
        if not app.entries:
            return  # Installation records are rechecked by the transaction backend.
        from housekeeper.discovery import read_entry
        from housekeeper.identity import classify

        index = FlatpakIndex()
        for entry in app.entries:
            try:
                current = index.associate(classify(read_entry(entry.path, entry.root)))
            except Exception as error:
                raise ManagementError(
                    "The Flatpak launcher cannot be verified. Refresh the inventory."
                ) from error
            if (
                current is None
                or current.identity != app.identity
                or current.metadata.get("installation") != app.metadata.get("installation")
                or current.metadata.get("flatpak_binding") != app.metadata.get("flatpak_binding")
            ):
                raise ManagementError(
                    "The Flatpak launcher or installation changed. Refresh and review a new preview."
                )


class FlatpakProvider:
    def __init__(self):
        self.cancel = None
        self.cancel_requested = False

    def capabilities(self):
        try:
            fp = load_flatpak()
            version = (fp.MAJOR_VERSION, fp.MINOR_VERSION, fp.MICRO_VERSION)
            supported = version >= (1, 9, 1)
            reason = "" if supported else "Flatpak 1.9.1 or newer is required for update previews."
            return ProviderCapabilities(True, True, True, "", supported, supported, reason)
        except (ImportError, ValueError):
            reason = "Flatpak integration is not installed."
            return ProviderCapabilities(False, reason=reason, update_reason=reason)

    def _transaction(self, app):
        if app.installation:
            from housekeeper.attribution import revalidate

            revalidate(app)
        else:
            FlatpakIndex.validate(app)
        fp = load_flatpak()
        installations, warnings = configured_installations(fp)
        match = next(
            (i for i in installations if i.get_path().get_path() == app.metadata["installation"]),
            None,
        )
        if match is None:
            raise ManagementError(
                "The Flatpak installation is no longer available. " + " ".join(warnings)
            )
        refs = {r.format_ref(): r for r in match.list_installed_refs(None)}
        if app.identity not in refs:
            raise ManagementError("The application is no longer installed. Refresh the inventory.")
        if app.metadata.get("commit") and refs[app.identity].get_commit() != app.metadata["commit"]:
            raise ManagementError("The installed Flatpak changed. Refresh the inventory.")
        transaction = fp.Transaction.new_for_installation(match, None)
        transaction.set_include_unused_uninstall_ops(False)
        transaction.set_disable_related(True)
        transaction.add_uninstall(app.identity)
        return fp, transaction, refs[app.identity].get_commit()

    @staticmethod
    def _operations(transaction):
        return tuple(
            sorted(
                (op.get_ref(), int(op.get_operation_type()))
                for op in transaction.get_operations()
                if not op.get_is_skipped()
            )
        )

    def prepare(self, app, inventory):
        fp, transaction, commit = self._transaction(app)
        captured = []

        def ready(tx):
            captured.extend(self._operations(tx))
            return False

        transaction.connect("ready", ready)
        try:
            transaction.run(None)
        except Exception:
            if not captured:
                raise
        expected = [(app.identity, int(fp.TransactionOperationType.UNINSTALL))]
        if captured != expected:
            raise ManagementError("Flatpak could not produce a single-application removal plan.")
        return RemovalPlan(
            app.key,
            "flatpak",
            app.identity,
            tuple(
                sorted(
                    {
                        a.name
                        for a in inventory
                        if a.target and app.target and a.target.id == app.target.id
                    }
                    or {app.name}
                )
            ),
            _("This removes this installation of the application. Shared runtimes are kept."),
            digest(
                app.metadata["installation"],
                commit,
                captured,
                evidence_digest(app),
            ),
            **plan_binding(app),
        )

    def execute(self, app, plan, progress):
        from gi.repository import Gio

        check_binding(app, plan)
        if plan.app_key != app.key or plan.provider != "flatpak" or plan.target != app.identity:
            raise ManagementError(_("The removal plan belongs to another application."))
        self.cancel = Gio.Cancellable()
        if self.cancel_requested:
            self.cancel.cancel()
            return OperationResult(Outcome.CANCELLED, "The Flatpak removal was cancelled.")
        cleanup = None
        if plan.delete_user_data:
            from housekeeper.providers.flatpak_data import cleanup_command

            cleanup = cleanup_command(app)
        _fp, transaction, commit = self._transaction(app)
        mismatch = []
        accepted = False

        def ready(tx):
            nonlocal accepted
            if self.cancel.is_cancelled():
                return False
            fingerprint = digest(
                app.metadata["installation"],
                commit,
                list(self._operations(tx)),
                evidence_digest(app),
            )
            if fingerprint != plan.fingerprint:
                mismatch.append(True)
                return False
            accepted = True
            return True

        def started(_tx, _operation, operation_progress):
            def changed(p):
                fraction = None if p.get_is_estimating() else p.get_progress() / 100
                progress(p.get_status() or "Removing Flatpak", fraction, False)

            operation_progress.connect("changed", changed)
            changed(operation_progress)

        transaction.connect("ready", ready)
        transaction.connect("new-operation", started)
        try:
            success = transaction.run(self.cancel)
            if success is False or not accepted:
                raise ManagementError(_("The Flatpak removal could not be completed."))
        except Exception:
            if mismatch:
                raise ManagementError(
                    "The Flatpak removal plan changed. Review a new preview."
                ) from None
            if self.cancel.is_cancelled():
                return OperationResult(Outcome.CANCELLED, "The Flatpak removal was cancelled.")
            raise
        if cleanup is not None:
            from housekeeper.providers.flatpak_data import delete_user_data

            progress(_("Deleting Flatpak user data"), None, False)
            try:
                delete_user_data(app, cleanup)
            except Exception as error:
                return OperationResult(
                    Outcome.PARTIAL,
                    _(
                        "The application was uninstalled, but its user data or permissions could not be fully deleted."
                    ),
                    (plan.target,),
                    (str(error),),
                )
            return OperationResult(
                Outcome.SUCCESS,
                _("The Flatpak application and its user data were removed."),
                (plan.target,),
            )
        return OperationResult(
            Outcome.SUCCESS, "The Flatpak application was uninstalled.", (plan.target,)
        )

    def request_cancel(self):
        self.cancel_requested = True
        if self.cancel:
            self.cancel.cancel()

    def _update_transaction(self, app, target=None):
        import os

        from gi.repository import Gio

        if self.cancel_requested:
            raise OperationCancelled(_("The update operation was cancelled."))
        if os.geteuid() == 0:
            raise ManagementError(_("Run Housekeeper as a regular desktop user."))
        if app.metadata.get("app_id") == APP_ID:
            raise ManagementError(_("Update Housekeeper's Flatpak with your software manager."))
        if app.installation:
            from housekeeper.attribution import revalidate

            revalidate(app)
        else:
            FlatpakIndex.validate(app)
        fp = load_flatpak()
        self.cancel = Gio.Cancellable()
        if self.cancel_requested:
            raise OperationCancelled(_("The update operation was cancelled."))
        installations, warnings = configured_installations(fp)
        installation = next(
            (
                i
                for i in installations
                if i.get_path().get_path() == app.metadata.get("installation")
            ),
            None,
        )
        if installation is None:
            raise ManagementError(
                _("The Flatpak installation is unavailable. ") + " ".join(warnings)
            )
        refs = self._installed_refs(installation)
        current = refs.get(app.identity)
        if current is None:
            raise ManagementError(
                _("The application is no longer installed. Refresh the inventory.")
            )
        if not app.origin or current.get_origin() != app.origin:
            raise ManagementError(
                _("The application's Flatpak source changed. Refresh the inventory.")
            )
        if app.metadata.get("commit") and app.metadata["commit"] != current.get_commit():
            raise ManagementError(
                _("The installed Flatpak changed. Refresh and check updates again.")
            )
        remote = installation.get_remote_by_name(app.origin, self.cancel)
        if remote.get_disabled():
            raise ManagementError(_("This application's Flatpak source is disabled."))
        tx = fp.Transaction.new_for_installation(installation, self.cancel)
        # Use the desktop Polkit agent for password/fingerprint authorization when required.
        tx.set_no_interaction(False)
        tx.set_include_unused_uninstall_ops(False)
        tx.set_disable_dependencies(False)
        tx.set_disable_related(False)
        tx.set_disable_prune(True)
        # System-helper updates reject explicit commits before Polkit authorization.
        # Resolve the normal system update, then compare every commit at ready before deployment.
        tx.add_update(app.identity, None, target if installation.get_is_user() else None)
        return fp, installation, tx

    @staticmethod
    def _installed_refs(installation):
        return {ref.format_ref(): ref for ref in installation.list_installed_refs(None)}

    @staticmethod
    def _new_permissions(op):
        """Report the sandbox access an update adds, as `flatpak` does before applying one."""
        new, old = op.get_metadata(), op.get_old_metadata()
        if new is None or old is None:
            raise ManagementError(
                _("This update's sandbox permissions could not be read. Use your software manager.")
            )
        return tuple(sorted(sandbox_permissions(new) - sandbox_permissions(old)))

    def running_state(self, app, _plan):
        """Live instances of this ref, as of now. Flatpak replaces no file in use."""
        return self._running_instances(app), ()

    @staticmethod
    def _running_instances(app):
        """Name live instances of this ref. Their deployment survives until they exit."""
        fp = load_flatpak()
        identity = app.identity.split("/")
        if len(identity) != 4:
            return ()
        _kind, app_id, arch, branch = identity
        try:
            instances = fp.Instance.get_all()
        except Exception:
            return ()  # Instance reporting is advisory; it never blocks a Flatpak update.
        return tuple(
            sorted(
                {
                    instance.get_app()
                    for instance in instances
                    if instance.is_running()
                    and (instance.get_app(), instance.get_arch(), instance.get_branch())
                    == (app_id, arch, branch)
                }
            )
        )

    @staticmethod
    def _remote_state(installation):
        return tuple(
            sorted(
                (r.get_name(), r.get_url(), r.get_gpg_verify(), r.get_disabled())
                for r in installation.list_remotes(None)
            )
        )

    def _update_plan(self, app, fp, installation, tx):
        refs = self._installed_refs(installation)
        current = refs.get(app.identity)
        if current is None or current.get_origin() != app.origin:
            raise ManagementError(_("The Flatpak installation changed. Check updates again."))
        changes, total = [], 0
        target, permissions = current.get_commit(), ()
        for op in tx.get_operations():
            if op.get_is_skipped():
                continue
            kind, identity, commit = op.get_operation_type(), op.get_ref(), op.get_commit()
            if kind not in (
                fp.TransactionOperationType.INSTALL,
                fp.TransactionOperationType.UPDATE,
            ):
                raise ManagementError(
                    _("This update requires removal or migration. Use your software manager.")
                )
            if not commit or identity.split("/")[1] == APP_ID:
                raise ManagementError(_("This update target requires external management."))
            previous = refs.get(identity)
            if previous and previous.get_origin() != op.get_remote():
                raise ManagementError(_("This update would change a Flatpak source."))
            if identity.startswith("app/") and identity != app.identity:
                raise ManagementError(_("This transaction would change another application."))
            if identity == app.identity:
                target = commit
                permissions = self._new_permissions(op)
            changes.append(
                UpdateChange(
                    identity,
                    commit,
                    "update" if previous else "install",
                    op.get_remote(),
                    previous.get_commit() if previous else "",
                    commit,
                )
            )
            total += op.get_download_size()
        changes = tuple(sorted(changes, key=lambda c: c.identity))
        current_commit = current.get_commit()
        message = _(
            "Update this installation and the dependencies listed below. Personal application data is kept."
        )
        if changes and not any(c.identity == app.identity for c in changes):
            message = _(
                "The application itself is current. Only the listed runtimes or extensions will be updated."
            )
        remotes = self._remote_state(installation)
        return UpdatePlan(
            app.key,
            "flatpak",
            target,
            app.metadata["installation"],
            current_commit,
            changes,
            digest(
                app.key,
                app.identity,
                app.metadata["installation"],
                current_commit,
                app.origin,
                evidence_digest(app),
                remotes,
                changes,
                permissions,
            ),
            message,
            total,
            environment=digest(remotes),
            permissions=permissions,
            # A live instance keeps its own deployment until it exits, so this is a
            # disclosure that the running window stays on the old commit, not a hazard.
            running=self._running_instances(app),
            **plan_binding(app),
        )

    @staticmethod
    def _update_policy(tx, installation, issues):
        remotes = {r.get_name() for r in installation.list_remotes(None)}

        def refuse(message):
            def callback(*_args):
                issues.append(message)
                return False

            return callback

        def choose(_tx, _ref, choices):
            if len(choices) == 1 and choices[0] in remotes:
                return 0
            issues.append(_("The dependency source is ambiguous. Use your software manager."))
            return -1

        tx.connect(
            "add-new-remote",
            refuse(_("This update needs a new software source. Use your software manager.")),
        )
        tx.connect("choose-remote-for-ref", choose)
        tx.connect(
            "end-of-lifed-with-rebase",
            refuse(_("This application needs migration. Use your software manager.")),
        )
        tx.connect(
            "basic-auth-start",
            refuse(_("This source requires a login. Use your software manager.")),
        )
        tx.connect(
            "webflow-start", refuse(_("This source requires a login. Use your software manager."))
        )
        tx.connect(
            "install-authenticator",
            refuse(_("This source requires an authenticator. Use your software manager.")),
        )

    def discover_updates(self, apps: list[AppRecord], progress: Progress) -> set[str]:
        """Query one installation once; candidates still need exact transaction previews."""
        from gi.repository import Gio, GLib

        self.cancel = Gio.Cancellable()
        if self.cancel_requested:
            raise OperationCancelled(_("The update check was cancelled."))
        path = apps[0].metadata.get("installation")
        if not path or any(app.metadata.get("installation") != path for app in apps):
            raise ManagementError(_("The Flatpak installation could not be identified uniquely."))
        fp = load_flatpak()
        installations, warnings = configured_installations(fp)
        installation = next((i for i in installations if i.get_path().get_path() == path), None)
        if installation is None:
            raise ManagementError(
                _("The Flatpak installation is unavailable. ") + " ".join(warnings)
            )
        progress(_("Checking Flatpak application updates"), None, True)
        try:
            installation.drop_caches(self.cancel)
            refs = installation.list_installed_refs_for_update(self.cancel)
        except GLib.Error as error:
            if self.cancel.is_cancelled():
                raise OperationCancelled(_("The update check was cancelled.")) from error
            raise ManagementError(
                _("Flatpak could not check for updates: ") + error.message
            ) from error
        if self.cancel.is_cancelled():
            raise OperationCancelled(_("The update check was cancelled."))
        # libflatpak can also return apps whose only change is a missing related ref.
        # prepare_update checks the application's own resolved commit before listing it.
        identities = {ref.format_ref() for ref in refs if ref.get_kind() == fp.RefKind.APP}
        return {app.key for app in apps if app.identity in identities}

    def prepare_update(self, app, inventory, progress):
        from gi.repository import GLib

        progress(_("Resolving Flatpak updates"), None, True)
        try:
            fp, installation, tx = self._update_transaction(app)
        except GLib.Error as error:
            if self.cancel_requested:
                raise OperationCancelled(_("The update check was cancelled.")) from error
            raise ManagementError(
                _("Flatpak could not check this update: ") + error.message
            ) from error
        issues, captured = [], []
        self._update_policy(tx, installation, issues)

        def ready(transaction):
            if self.cancel.is_cancelled():
                return False
            try:
                captured.append(self._update_plan(app, fp, installation, transaction))
            except Exception as error:
                issues.append(str(error))
            return False

        tx.connect("ready-pre-auth", ready)
        try:
            tx.run(self.cancel)
        except GLib.Error as error:
            if self.cancel.is_cancelled():
                raise OperationCancelled(_("The update check was cancelled.")) from error
            if issues:
                raise ManagementError("\n".join(issues)) from error
            if not captured or not error.matches(fp.error_quark(), fp.Error.ABORTED):
                raise ManagementError(
                    _("Flatpak could not check this update: ") + error.message
                ) from error
        if self.cancel.is_cancelled():
            raise OperationCancelled(_("The update check was cancelled."))
        if issues:
            raise ManagementError("\n".join(issues))
        if not captured:
            raise ManagementError(_("Flatpak did not provide a complete update check."))
        plan = captured[0]
        if not has_application_update(app, plan):
            return UpdateCheckResult(UpdateState.CURRENT)
        return UpdateCheckResult(UpdateState.AVAILABLE, plan)

    def execute_update(self, app, plan, progress):
        check_binding(app, plan)
        if (
            plan.app_key != app.key
            or plan.provider != "flatpak"
            or plan.installation != app.metadata.get("installation")
        ):
            raise ManagementError(_("The update plan belongs to another installation."))
        fp, installation, tx = self._update_transaction(app, plan.target)
        issues, completed = [], []
        self._update_policy(tx, installation, issues)
        accepted = False

        def ready(transaction):
            nonlocal accepted
            if self.cancel.is_cancelled():
                return False
            try:
                fresh = self._update_plan(app, fp, installation, transaction)
                if fresh.fingerprint != plan.fingerprint:
                    issues.append(
                        _("The update plan changed. Check updates and review a new preview.")
                    )
            except Exception as error:
                issues.append(str(error))
            accepted = not issues and not self.cancel.is_cancelled()
            return accepted

        def started(_tx, _op, operation_progress):
            def changed(p):
                progress(
                    p.get_status() or _("Updating Flatpak"),
                    None if p.get_is_estimating() else p.get_progress() / 100,
                    True,
                )

            operation_progress.connect("changed", changed)
            changed(operation_progress)

        def done(_tx, op, _commit, _result):
            completed.append(op.get_ref())

        def failed(_tx, _op, error, _details):
            issues.append(str(error))
            return False

        tx.connect("ready", ready)
        tx.connect("new-operation", started)
        tx.connect("operation-done", done)
        tx.connect("operation-error", failed)
        # GCancellable requests a cooperative stop; never terminate the helper or worker.
        progress(_("Rechecking the Flatpak update plan"), None, True)
        success = False
        try:
            success = tx.run(self.cancel)
        except Exception as error:
            if not issues:
                issues.append(str(error))
        progress(_("Verifying installed Flatpak components"), None, False)
        # Refresh the installation cache before verifying commits after deployment.
        try:
            installation.drop_caches(None)
            refs = self._installed_refs(installation)
        except Exception as error:
            refs = {}
            issues.append(_("Could not verify installed Flatpak commits: ") + str(error))
        # Deployment is "every planned component now sits at its planned commit and remote".
        # A repair operation resolves to the commit it already has, so requiring a version
        # change here would report a complete transaction as partial and stop the batch.
        deployed = tuple(
            c.identity
            for c in plan.changes
            if accepted
            and c.identity in refs
            and refs[c.identity].get_commit() == c.target
            and refs[c.identity].get_origin() == c.source
        )
        changed = tuple(
            c.identity
            for c in plan.changes
            if c.identity in deployed and c.current_version != c.target
        )
        if accepted and success and not issues and len(deployed) == len(plan.changes):
            outcome, message = (
                Outcome.SUCCESS,
                _("The Flatpak application components were updated."),
            )
        elif accepted and (changed or completed):
            outcome, message = (
                Outcome.PARTIAL,
                _("Some Flatpak components changed. Review the remaining updates."),
            )
        elif self.cancel.is_cancelled():
            outcome, message = Outcome.CANCELLED, _("The update operation was cancelled.")
        else:
            outcome, message = Outcome.FAILED, _("The Flatpak update could not be completed.")
        return OperationResult(
            outcome,
            message,
            tuple(dict.fromkeys((*changed, *completed))),
            tuple(dict.fromkeys(issues)),
        )
