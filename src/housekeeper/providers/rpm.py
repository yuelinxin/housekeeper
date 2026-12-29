"""Read RPM ownership locally; delegate changes to PackageKit."""

import logging
import os
from pathlib import Path
from typing import Any

from housekeeper.attribution import check_binding, evidence_digest, plan_binding
from housekeeper.i18n import _
from housekeeper.identity import digest, unwrap_env
from housekeeper.models import (
    AppRecord,
    ManagementError,
    OperationCancelled,
    OperationResult,
    Outcome,
    Progress,
    ProviderCapabilities,
    Source,
    UpdateChange,
    UpdateCheckResult,
    UpdatePlan,
    UpdateState,
)
from housekeeper.providers.packages import byte_size
from housekeeper.sorting import package_timestamp

# Only these system command directories can stand in for an RPM path.
COMMAND_ALIASES = {
    Path("/bin"): (Path("/usr/bin"),),
    Path("/sbin"): (Path("/usr/sbin"), Path("/usr/bin")),
    Path("/usr/sbin"): (Path("/usr/bin"),),
}


def host_support(os_release=None, markers=None):
    if os_release is None:
        os_release = {}
        try:
            for line in Path("/etc/os-release").read_text().splitlines():
                if "=" in line:
                    key, value = line.split("=", 1)
                    os_release[key] = value.strip('"')
        except OSError:
            pass
    if markers is None:
        markers = any(
            Path(p).exists()
            for p in (
                "/run/ostree-booted",
                "/sysroot/ostree",
                "/run/bootc",
                "/nix/var/nix/profiles/system",
            )
        )
    if markers:
        return False, "System packages are managed by this immutable or declarative system."
    if os_release.get("ID") != "fedora" or os_release.get("VERSION_ID") not in {"43", "44", "45"}:
        return False, "Direct RPM management is currently supported on Fedora 43, 44 and 45."
    return True, ""


def self_removal_instructions():
    return _(
        "Housekeeper cannot uninstall itself from within the app. "
        "Close Housekeeper and use your system package manager to remove it."
    )


def manages_context(app):
    """PackageKit operates on the host database, never a user-selected RPM database."""
    if app.installation is None:
        return False
    context = app.installation.context
    if not context.startswith("/:"):
        return False
    database = Path(context[2:]).resolve()
    return database in {Path("/var/lib/rpm").resolve(), Path("/usr/lib/sysimage/rpm").resolve()}


class RpmIndex:
    def __init__(self):
        self.ts = None
        self.error = ""
        self._cache = {}
        try:
            import rpm

            self.context = "/:" + rpm.expandMacro("%{_dbpath}")
            self.ts = rpm.TransactionSet()
            self.ts.openDB()
        except (ImportError, OSError, RuntimeError) as error:
            self.error = str(error)

    @property
    def available(self):
        return self.ts is not None

    def owners(self, path):
        if self.ts is None:
            raise RuntimeError("RPM ownership information is unavailable.")
        path = str(path)
        if path not in self._cache:
            packages = []
            for header in self.headers(path):
                epoch = str(header["epoch"] or 0)
                version = f"{header['version']}-{header['release']}"
                if epoch != "0":
                    version = epoch + ":" + version
                package = {"name": header["name"], "version": version, "arch": header["arch"]}
                for tag in ("size", "installtime"):
                    try:
                        package[tag] = str(header[tag])
                    except (KeyError, ValueError, TypeError):
                        pass  # Optional metadata must not prevent package attribution.
                packages.append(package)
            self._cache[path] = packages
        return self._cache[path]

    def package_path(self, path):
        """Prefer the literal RPM path, then try a merged system bin directory."""
        path = Path(path)
        destinations = COMMAND_ALIASES.get(path.parent)
        if destinations and not self._exact_headers(path):
            # Resolve only the directory. The last component may be a packaged
            # symlink whose literal target and owner still need verification.
            directory = path.parent.resolve(strict=True)
            if directory in destinations:
                return directory / path.name
        return path

    def headers(self, path):
        return self._exact_headers(self.package_path(path))

    def _exact_headers(self, path):
        if not hasattr(self, "_headers"):
            self._headers = {}
        path = str(path)
        if path not in self._headers:
            self._headers[path] = [
                h for h in self.ts.dbMatch("basenames", path) if path in h["filenames"]
            ]
        return self._headers[path]

    def candidates(self, entry):
        if not self.available:
            if self.error and Path("/var/lib/rpm").exists():
                raise RuntimeError(self.error)
            return ()
        from housekeeper.appearance import verified_icon_source
        from housekeeper.attribution import candidate
        from housekeeper.providers.rpm_attribution import RpmAttribution

        entry_path = verified_icon_source(entry.path)
        argv = unwrap_env(entry.argv)
        packages = self.owners(entry_path)
        kind, subject = "desktop", str(entry_path)
        if not packages:
            binary = Path(entry.executable).name
            hosts = {
                "sh",
                "bash",
                "dash",
                "zsh",
                "fish",
                "env",
                "node",
                "java",
                "perl",
                "ruby",
                "wine",
                "wine64",
                "flatpak",
                "snap",
                "gtk-launch",
                "gapplication",
                "gio",
                "xdg-open",
                "electron",
                "appimagelauncher",
                "gnome-terminal",
            }
            if binary in hosts or binary.startswith("python") or not argv:
                return ()
            if any(arg not in {"%u", "%U", "%f", "%F", "%i", "%c", "%k"} for arg in argv[1:]):
                return ()
            paths = {Path(path) for path in (entry.executable, entry.resolved_executable) if path}
            packages = [package for path in paths for package in self.owners(path)]
            kind, subject = "command", entry.executable
        packages = [dict(value) for value in sorted({tuple(sorted(p.items())) for p in packages})]
        if not hasattr(self, "_attribution"):
            self._attribution = RpmAttribution(self)
        result = []
        for package in packages:
            verified = self._attribution.verify(entry, package)
            reason = (
                ""
                if verified
                else _(
                    "This RPM owns the launcher or command, but the application's launch target "
                    "could not be verified. Review it using your system package manager."
                )
            )
            result.append(
                candidate(
                    Source.RPM,
                    getattr(self, "context", "/"),
                    package["name"] + ":" + package["arch"],
                    package["version"],
                    "{name}-{version}.{arch}".format(**package),
                    subject,
                    kind=kind,
                    verified=verified,
                    reason=reason,
                    metadata={**package, "rpm_verified": "true" if verified else "false"},
                    size=byte_size(package.get("size")),
                    updated_at=package_timestamp(package.get("installtime")),
                )
            )
        return tuple(result)


class RpmProvider:
    def __init__(self):
        self.cancel = None
        self.cancel_requested = False
        self._discovered_updates: tuple[Any, ...] | None = None

    @staticmethod
    def _validate_app(app):
        from housekeeper.attribution import revalidate

        if not app.entries or app.metadata.get("rpm_verified") != "true":
            raise ManagementError(_("The application's RPM launch target has not been verified."))
        if not manages_context(app):
            raise ManagementError(
                "This RPM installation is outside the host package database. Use its package manager."
            )
        revalidate(app)

    def capabilities(self):
        supported, reason = host_support()
        try:
            import gi

            gi.require_version("PackageKitGlib", "1.0")
            from gi.repository import PackageKitGlib  # noqa: F401
        except (ImportError, ValueError):
            supported, reason = False, "PackageKit integration is not installed."
        update_supported, update_reason = supported, reason
        try:
            import rpm  # noqa: F401
        except ImportError:
            update_supported, update_reason = False, "RPM version comparison is unavailable."
        return ProviderCapabilities(
            True, supported, supported, reason, update_supported, update_supported, update_reason
        )

    def _client(self, operation: str = "remove") -> tuple[Any, Any, Any, Any]:
        import gi

        gi.require_version("PackageKitGlib", "1.0")
        from gi.repository import Gio, GLib
        from gi.repository import PackageKitGlib as Pk

        from housekeeper.models import ManagementError

        capability = self.capabilities()
        if operation == "update":
            if not capability.update_execute:
                raise ManagementError(capability.update_reason)
        elif not capability.execute:
            raise ManagementError(capability.reason)
        if os.geteuid() == 0:
            raise ManagementError("Run Housekeeper as a regular desktop user.")
        proxy = Gio.DBusProxy.new_for_bus_sync(
            Gio.BusType.SYSTEM,
            Gio.DBusProxyFlags.NONE,
            None,
            "org.freedesktop.PackageKit",
            "/org/freedesktop/PackageKit",
            "org.freedesktop.PackageKit",
            self.cancel if operation == "update" else None,
        )
        proxy.set_default_timeout(15000)
        roles = proxy.get_cached_property("Roles")
        required = (
            (
                Pk.RoleEnum.RESOLVE,
                Pk.RoleEnum.REFRESH_CACHE,
                Pk.RoleEnum.GET_UPDATES,
                Pk.RoleEnum.UPDATE_PACKAGES,
            )
            if operation == "update"
            else (Pk.RoleEnum.REMOVE_PACKAGES,)
        )
        if roles is None or any(not roles.unpack() & (1 << int(role)) for role in required):
            raise ManagementError(f"The installed PackageKit backend cannot {operation} packages.")
        client = Pk.Client()
        client.set_interactive(True)
        if operation == "update":
            # Checks explicitly refresh metadata; subsequent calls can reuse that fresh cache.
            client.set_cache_age(3600)
        return client, Pk, Gio, GLib

    @staticmethod
    def _check(result):
        from housekeeper.models import ManagementError

        error = result.get_error_code()
        if error:
            raise ManagementError(
                error.get_details() or "The package manager rejected this operation."
            )

    def prepare(self, app, inventory):
        from gi.repository import GLib

        from housekeeper.models import ManagementError

        self._validate_app(app)
        try:
            return self._prepare(app, inventory)
        except GLib.Error as error:
            raise ManagementError(
                "PackageKit cannot safely preview this removal: " + error.message
            ) from error

    def _prepare(self, app, inventory):
        from housekeeper.models import ManagementError, RemovalPlan

        if app.metadata.get("name") == "housekeeper":
            raise ManagementError(self_removal_instructions())
        client, pk, _gio, _glib = self._client()
        result = client.resolve(
            1 << int(pk.FilterEnum.INSTALLED), [app.metadata["name"]], None, lambda *_: None, None
        )
        self._check(result)
        matching = [
            p
            for p in result.get_package_array()
            if p.get_name() == app.metadata["name"]
            and p.get_arch() == app.metadata["arch"]
            and p.get_version().removeprefix("0:") == app.version.removeprefix("0:")
        ]
        if len(matching) != 1:
            logging.getLogger(__name__).debug(
                "Expected RPM %s %s %s; PackageKit returned %s",
                app.metadata["name"],
                app.version,
                app.metadata["arch"],
                [
                    (p.get_id(), p.get_name(), p.get_version(), p.get_arch())
                    for p in result.get_package_array()
                ],
            )
            raise ManagementError(
                "The installed package changed. Refresh the inventory and try again."
            )
        package_id = matching[0].get_id()
        preview = client.remove_packages(
            1 << int(pk.TransactionFlagEnum.SIMULATE),
            [package_id],
            False,
            False,
            None,
            lambda *_: None,
            None,
        )
        self._check(preview)
        # Backends must positively report the removal during simulation.
        packages = preview.get_package_array()
        affected_ids = {p.get_id() for p in packages}
        if (
            preview.get_exit_code() != pk.ExitEnum.SUCCESS
            or affected_ids != {package_id}
            or any(p.get_info() != pk.InfoEnum.REMOVING for p in packages)
        ):
            logging.getLogger(__name__).debug(
                "Removal preview for %s returned %s (exit %s)",
                package_id,
                [(p.get_id(), str(p.get_info())) for p in packages],
                str(preview.get_exit_code()),
            )
            raise ManagementError(
                "A safe, single-package removal preview is unavailable. "
                "Use your system package manager to review this operation."
            )
        names = sorted(
            {
                a.name
                for a in inventory
                if (
                    a.target.id == app.target.id
                    if a.target and app.target
                    else a.provider == "rpm" and a.identity == app.identity
                )
            }
        )
        return RemovalPlan(
            app.key,
            "rpm",
            package_id,
            tuple(names),
            "This removes the software package and all application entries it provides. "
            "User data is kept. Additional packages will not be removed.",
            digest(package_id, sorted(affected_ids), evidence_digest(app)),
            **plan_binding(app),
        )

    def execute(self, app, plan, progress):
        check_binding(app, plan)
        from housekeeper.models import ManagementError, OperationResult, Outcome

        current = self.prepare(app, [app])
        if current.fingerprint != plan.fingerprint:
            raise ManagementError(
                "The removal plan changed. Review a new preview before continuing."
            )
        client, pk, gio, glib = self._client()
        self.cancel = gio.Cancellable()
        if self.cancel_requested:
            self.cancel.cancel()
            return OperationResult(Outcome.CANCELLED, "The package operation was cancelled.")

        def report(p, _kind, _data):
            value = p.get_percentage()
            fraction = value / 100 if 0 <= value <= 100 else None
            progress("Removing the system package", fraction, p.get_allow_cancel())

        try:
            result = client.remove_packages(
                0, [plan.target], False, False, self.cancel, report, None
            )
        except glib.Error:
            if self.cancel.is_cancelled():
                return OperationResult(Outcome.CANCELLED, "The package operation was cancelled.")
            raise
        if result.get_exit_code() == pk.ExitEnum.CANCELLED:
            return OperationResult(Outcome.CANCELLED, "The package operation was cancelled.")
        self._check(result)
        if result.get_exit_code() != pk.ExitEnum.SUCCESS:
            return OperationResult(Outcome.FAILED, "The package manager did not report success.")
        return OperationResult(
            Outcome.SUCCESS, "The system package was uninstalled.", (plan.target,)
        )

    def request_cancel(self):
        self.cancel_requested = True
        if self.cancel:
            self.cancel.cancel()

    def _update_client(self):
        """Make the initial PackageKit connection cancellable too."""
        from gi.repository import Gio, GLib

        self.cancel = Gio.Cancellable()
        if self.cancel_requested:
            raise OperationCancelled(_("The update operation was cancelled."))
        try:
            client, pk, _gio, glib = self._client("update")
        except GLib.Error as error:
            if self.cancel.is_cancelled():
                raise OperationCancelled(_("The update operation was cancelled.")) from error
            raise
        if self.cancel.is_cancelled():
            raise OperationCancelled(_("The update operation was cancelled."))
        return client, pk, glib

    @staticmethod
    def _compare(left, right):
        import rpm

        def evr(value):
            epoch, separator, rest = value.partition(":")
            if not separator:
                epoch, rest = "0", value
            version, separator, release = rest.rpartition("-")
            return (epoch, version, release) if separator else (epoch, rest, "")

        return rpm.labelCompare(evr(left), evr(right))

    @staticmethod
    def _update_progress(status: Any, progress: Progress, message: str) -> None:
        if status.get_status().value_nick == "waiting-for-auth":
            message = _(
                "Waiting for administrator authorization. Complete the system password or fingerprint prompt."
            )
        value = status.get_percentage()
        progress(message, value / 100 if 0 <= value <= 100 else None, status.get_allow_cancel())

    def _check_update(self, result: Any, pk: Any) -> None:
        if result.get_exit_code() == pk.ExitEnum.CANCELLED or (
            self.cancel is not None and self.cancel.is_cancelled()
        ):
            raise OperationCancelled(_("The update operation was cancelled."))
        self._check(result)
        if result.get_exit_code() != pk.ExitEnum.SUCCESS:
            raise ManagementError(_("PackageKit did not report a successful update check."))

    def _installed(self, client, pk, names, report):
        result = client.resolve(
            1 << int(pk.FilterEnum.INSTALLED), sorted(set(names)), self.cancel, report, None
        )
        self._check_update(result, pk)
        installed = {}
        for package in result.get_package_array():
            if package.get_name() not in names:
                continue
            key = (package.get_name(), package.get_arch())
            if key in installed:
                raise ManagementError(
                    _("Multiple installed versions require manual package management.")
                )
            installed[key] = package
        local = self._local_versions(names)
        if local.keys() != installed.keys() or any(
            self._compare(local[key], installed[key].get_version()) != 0 for key in local
        ):
            raise ManagementError(
                _(
                    "PackageKit's installed package data changed. Refresh using your package manager."
                )
            )
        return installed

    @staticmethod
    def _local_versions(names):
        import rpm

        ts = rpm.TransactionSet()
        ts.openDB()
        versions = {}
        for name in set(names):
            for header in ts.dbMatch("name", name):
                key = (header["name"], header["arch"])
                if key in versions:
                    raise ManagementError(
                        _("Multiple installed versions require manual package management.")
                    )
                versions[key] = f"{header['epoch'] or 0}:{header['version']}-{header['release']}"
        return versions

    def discover_updates(self, apps: list[AppRecord], progress: Progress) -> set[str]:
        """Refresh and query PackageKit once for an entire desktop inventory."""
        self._discovered_updates = None
        client, pk, glib = self._update_client()

        def report(p: Any, _kind: Any, _data: Any) -> None:
            self._update_progress(p, progress, _("Checking system package updates"))

        try:
            progress(_("Refreshing configured software sources"), None, True)
            self._check_update(client.refresh_cache(True, self.cancel, report, None), pk)
            result = client.get_updates(0, self.cancel, report, None)
            self._check_update(result, pk)
            self._discovered_updates = tuple(result.get_package_array())
        except glib.Error as error:
            if self.cancel.is_cancelled():
                raise OperationCancelled(_("The update check was cancelled.")) from error
            raise ManagementError(
                _("PackageKit could not check for updates: ") + error.message
            ) from error
        identities = {(p.get_name(), p.get_arch()) for p in self._discovered_updates}
        return {
            app.key
            for app in apps
            if (app.metadata.get("name"), app.metadata.get("arch")) in identities
        }

    def prepare_update(
        self, app, inventory, progress, *, refresh=True, use_discovery=False, allow_self=False
    ):
        if self.cancel_requested:
            raise OperationCancelled(_("The update check was cancelled."))
        self._validate_app(app)
        client, pk, glib = self._update_client()
        try:
            candidates = None
            if use_discovery:
                if refresh or self._discovered_updates is None:
                    raise ManagementError(_("Check for updates before preparing this preview."))
                candidates = self._discovered_updates
            return self._prepare_update(
                app,
                inventory,
                progress,
                client,
                pk,
                refresh=refresh,
                available_updates=candidates,
                allow_self=allow_self,
            )
        except glib.Error as error:
            if self.cancel.is_cancelled():
                raise OperationCancelled(_("The update check was cancelled.")) from error
            raise ManagementError(
                _("PackageKit could not check this update: ") + error.message
            ) from error

    def _prepare_update(
        self,
        app,
        inventory,
        progress,
        client,
        pk,
        refresh,
        available_updates=None,
        allow_self=False,
    ):
        # Housekeeper's own update restarts the app, so it is offered only on its own,
        # never as an application or a dependency of another update.
        if (app.metadata.get("name") == "housekeeper") != allow_self:
            raise ManagementError(
                _("Update Housekeeper from the sidebar or the main menu.")
                if not allow_self
                else _("This package is not Housekeeper.")
            )

        def report(p, _kind, _data):
            self._update_progress(p, progress, _("Checking system package updates"))

        progress(_("Reading installed package details"), None, True)
        name, arch = app.metadata["name"], app.metadata["arch"]
        if refresh:
            progress(_("Refreshing configured software sources"), None, True)
            self._check_update(client.refresh_cache(True, self.cancel, report, None), pk)
        installed = self._installed(client, pk, [name], report)
        current = installed.get((name, arch))
        if current is None or self._compare(current.get_version(), app.version) != 0:
            raise ManagementError(
                _("The installed package changed. Refresh and check updates again.")
            )
        if available_updates is None:
            result = client.get_updates(0, self.cancel, report, None)
            self._check_update(result, pk)
            available_updates = result.get_package_array()
        candidates = {
            p.get_id(): p
            for p in available_updates
            if p.get_name() == name and p.get_arch() == arch
        }
        if not candidates:
            return UpdateCheckResult(UpdateState.CURRENT)
        if len(candidates) != 1:
            raise ManagementError(
                _("The update target is ambiguous. Review it in your package manager.")
            )
        candidate = next(iter(candidates.values()))
        if candidate.get_info() == pk.InfoEnum.BLOCKED:
            raise ManagementError(_("This update is blocked by the package manager."))
        if self._compare(candidate.get_version(), current.get_version()) <= 0:
            raise ManagementError(_("PackageKit did not provide a newer package version."))
        flags = (1 << int(pk.TransactionFlagEnum.SIMULATE)) | (
            1 << int(pk.TransactionFlagEnum.ONLY_TRUSTED)
        )
        preview = client.update_packages(flags, [candidate.get_id()], self.cancel, report, None)
        self._check_update(preview, pk)
        packages = preview.get_package_array()
        new = {}
        removed = []
        for package in packages:
            key = (package.get_name(), package.get_arch())
            info = package.get_info()
            if info in (pk.InfoEnum.UPDATING, pk.InfoEnum.INSTALLING):
                if key in new and new[key].get_id() != package.get_id():
                    raise ManagementError(
                        _("The update preview contains ambiguous package versions.")
                    )
                new[key] = package
            elif info == pk.InfoEnum.REMOVING:
                removed.append(package)
            else:
                raise ManagementError(
                    _("The update preview contains an unsupported package operation.")
                )
        if (name, arch) not in new or new[name, arch].get_id() != candidate.get_id():
            raise ManagementError(
                _("A complete update preview is unavailable. Use your package manager.")
            )
        installed = self._installed(client, pk, [key[0] for key in new], report)
        changes = []
        for key, package in sorted(new.items()):
            previous = installed.get(key)
            if key[0] == "housekeeper" and not allow_self:
                raise ManagementError(
                    _("This transaction would update Housekeeper. Update Housekeeper first.")
                )
            if previous and self._compare(package.get_version(), previous.get_version()) <= 0:
                raise ManagementError(_("This transaction would downgrade or reinstall a package."))
            changes.append(
                UpdateChange(
                    ".".join(key),
                    package.get_id(),
                    "update" if previous else "install",
                    package.get_id().split(";", 3)[-1],
                    previous.get_version() if previous else "",
                    package.get_version(),
                )
            )
        for package in removed:
            key = (package.get_name(), package.get_arch())
            previous = installed.get(key)
            if (
                key not in new
                or previous is None
                or self._compare(previous.get_version(), package.get_version()) != 0
            ):
                raise ManagementError(
                    _("This update would remove another package. Use your package manager.")
                )
        changes = tuple(changes)
        names = sorted(
            {
                a.name
                for a in inventory
                if (
                    a.target.id == app.target.id
                    if a.target and app.target
                    else a.provider == "rpm" and a.identity == app.identity
                )
            }
        )
        message = _(
            "Update this package and the dependencies listed below. Personal application data is kept."
        )
        if len(names) > 1:
            message += _("\n\nApplications provided by this package: ") + ", ".join(names)
        repositories = self._repository_state()
        running, in_use = self._running_processes(changes)
        plan = UpdatePlan(
            app.key,
            "rpm",
            candidate.get_id(),
            "System",
            current.get_version(),
            changes,
            digest(app.key, current.get_id(), changes, repositories),
            message,
            **plan_binding(app),
            environment=digest(repositories),
            running=running,
            in_use=in_use,
        )
        return UpdateCheckResult(UpdateState.AVAILABLE, plan)

    def download_updates(self, plans, progress):
        """Download several confirmed updates together into PackageKit's cache.

        Nothing is installed. Each update still rechecks, installs and verifies on its
        own; its transaction then reuses the packages fetched here."""
        client, pk, glib = self._update_client()

        def report(p, _kind, _data):
            self._update_progress(p, progress, _("Downloading system packages"))

        flags = (1 << int(pk.TransactionFlagEnum.ONLY_DOWNLOAD)) | (
            1 << int(pk.TransactionFlagEnum.ONLY_TRUSTED)
        )
        try:
            result = client.update_packages(
                flags, [plan.target for plan in plans], self.cancel, report, None
            )
        except glib.Error as error:
            if self.cancel.is_cancelled():
                raise OperationCancelled(_("The update operation was cancelled.")) from error
            raise ManagementError(
                _("PackageKit could not download these updates: ") + error.message
            ) from error
        self._check_update(result, pk)

    def execute_update(self, app, plan, progress, *, allow_self=False):
        if self.cancel_requested:
            raise OperationCancelled(_("The update operation was cancelled."))
        self._validate_app(app)
        check_binding(app, plan)
        if plan.app_key != app.key or plan.provider != "rpm":
            raise ManagementError(_("The update plan belongs to another application."))
        client, pk, _glib = self._update_client()
        check = self._prepare_update(
            app, [app], progress, client, pk, refresh=False, allow_self=allow_self
        )
        if check.plan is None or check.plan.fingerprint != plan.fingerprint:
            raise ManagementError(
                _("The update plan changed. Check updates and review a new preview.")
            )
        # Quitting an application between the preview and the update is the recommended
        # response to the warning, so only newly started programs invalidate the consent.
        started = sorted(set(check.plan.running) - set(plan.running))
        if started:
            raise ManagementError(
                _("These programs started after the preview and this update would replace them: ")
                + ", ".join(started)
                + _(" Quit them, or check again to review a new preview.")
            )

        def report(p, _kind, _data):
            self._update_progress(p, progress, _("Updating system packages"))

        result, error = None, ""
        if self.cancel.is_cancelled():
            raise OperationCancelled(_("The update operation was cancelled."))
        try:
            result = client.update_packages(
                1 << int(pk.TransactionFlagEnum.ONLY_TRUSTED),
                [plan.target],
                self.cancel,
                report,
                None,
            )
            self._check(result)
        except Exception as failure:
            error = str(failure)
        # Use a fresh local RPM database even after cancellation; emitted progress is not proof of installation.
        completed = self._verified_updates(plan)
        cancelled = self.cancel.is_cancelled() or (
            result is not None and result.get_exit_code() == pk.ExitEnum.CANCELLED
        )
        success = result is not None and result.get_exit_code() == pk.ExitEnum.SUCCESS and not error
        if success and len(completed) == len(plan.changes):
            outcome, message = Outcome.SUCCESS, _("The system packages were updated.")
        elif completed:
            outcome, message = (
                Outcome.PARTIAL,
                _("Some packages changed. Refresh and review the remaining updates."),
            )
        elif cancelled:
            outcome, message = Outcome.CANCELLED, _("The update operation was cancelled.")
        else:
            outcome, message = Outcome.FAILED, _("The package update could not be verified.")
        hints = set()
        if result is not None:
            for restart in result.get_require_restart_array():
                value = restart.get_restart().value_nick
                if value not in {"none", "unknown"}:
                    hints.add(value)
        hint = _("Restart required: ") + ", ".join(sorted(hints)) if hints else ""
        return OperationResult(outcome, message, completed, (error,) if error else (), hint)

    @staticmethod
    def _transaction_files(changes):
        """Installed paths the transaction replaces, read from the local RPM database."""
        import rpm

        ts = rpm.TransactionSet()
        ts.openDB()
        paths = set()
        for change in changes:
            name, _version, arch, _repository = change.target.split(";", 3)
            for header in ts.dbMatch("name", name):
                if header["arch"] != arch:
                    continue
                paths.update(str(path) for path in header["filenames"] or ())
        return paths

    def running_state(self, _app, plan):
        """Programs and in-use files the planned update would replace, as of now."""
        return self._running_processes(plan.changes)

    def _running_processes(self, changes):
        """Report what an update would replace underneath a process that is still using it."""
        from housekeeper.processes import affected

        try:
            return affected(self._transaction_files(changes))
        except Exception as error:
            raise ManagementError(
                _("The processes using this package could not be determined: ") + str(error)
            ) from error

    def _verified_updates(self, plan):
        import rpm

        ts = rpm.TransactionSet()
        ts.openDB()
        completed = []
        for change in plan.changes:
            name, version, arch, _repository = change.target.split(";", 3)
            for header in ts.dbMatch("name", name):
                installed = f"{header['epoch'] or 0}:{header['version']}-{header['release']}"
                if header["arch"] == arch and self._compare(installed, version) == 0:
                    completed.append(change.identity)
                    break
        return tuple(completed)

    @staticmethod
    def _repository_state():
        paths = [Path("/etc/dnf/dnf.conf"), Path("/etc/yum.conf")]
        # dnf5 also reads distribution repositories from /usr (Fedora 45 moved them there)
        # and applies repository overrides and configuration drop-ins on top.
        for directory in (
            "/etc/yum.repos.d",
            "/etc/distro.repos.d",
            "/usr/share/dnf5/repos.d",
            "/etc/dnf/repos.override.d",
            "/usr/share/dnf5/repos.override.d",
        ):
            paths.extend(Path(directory).glob("*.repo"))
        for directory in ("/etc/dnf/libdnf5.conf.d", "/usr/share/dnf5/libdnf.conf.d"):
            paths.extend(Path(directory).glob("*.conf"))
        for directory in ("/etc/dnf/vars", "/etc/yum/vars", "/usr/share/dnf5/vars.d"):
            paths.extend(p for p in Path(directory).glob("*") if p.is_file())
        return tuple((str(p), digest(p.read_bytes())) for p in sorted(paths) if p.exists())
