"""Install Apps: one search across sources, and one install page for every kind of app."""

import re
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango

from housekeeper.appearance import load_icon_image
from housekeeper.i18n import _
from housekeeper.installations import (
    InstallRequest,
    app_key,
    appimage_name,
    file_kind,
    group_candidates,
    looks_like_website,
    normalize_url,
    search_query,
    source_order,
)
from housekeeper.models import ManagementError
from housekeeper.ui.activity import ActivityProgress, RequestTimeout, StatusSpinner, spinner
from housekeeper.ui.details import AppHeader, details_body
from housekeeper.ui.icons import icon_image, set_icon
from housekeeper.ui.screenshots import ScreenshotGallery


def sidebar_header(window, header):
    toggle = Gtk.Button(
        icon_name="housekeeper-sidebar-show-symbolic", tooltip_text=_("Show Sources")
    )
    toggle.connect("clicked", lambda _b: window.split.set_show_sidebar(True))
    window.split.bind_property("collapsed", toggle, "visible", GObject.BindingFlags.SYNC_CREATE)
    window.split.bind_property(
        "collapsed", header, "show-start-title-buttons", GObject.BindingFlags.SYNC_CREATE
    )
    header.pack_start(toggle)


def list_body():
    """A full-width scrollable column, inset like the app list and its search field."""
    box = Gtk.Box(
        orientation=Gtk.Orientation.VERTICAL,
        spacing=18,
        margin_start=12,
        margin_end=12,
        margin_top=12,
        margin_bottom=12,
    )
    return Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, child=box), box


def choose_file(window, title, filter_name, extensions, chosen, failed):
    chooser = Gtk.FileDialog(title=title)
    filters = Gio.ListStore.new(Gtk.FileFilter)
    installable = Gtk.FileFilter(name=filter_name)
    for extension in extensions:
        # File chooser patterns are case-sensitive; downloads use either spelling.
        for spelling in {extension, extension.lower(), extension.upper()}:
            installable.add_pattern("*" + spelling)
    filters.append(installable)
    all_files = Gtk.FileFilter(name=_("All Files"))
    all_files.add_pattern("*")
    filters.append(all_files)
    chooser.set_filters(filters)

    def done(dialog, result):
        try:
            file = dialog.open_finish(result)
        except GLib.Error as error:
            if not error.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                failed(str(error))
            return
        path = file.get_path()
        if not path:
            failed(_("Choose a local file."))
            return
        chosen(path)

    chooser.open(window, None, done)


def choose_appimage(window, chosen, failed):
    choose_file(window, _("Choose AppImage"), _("AppImage Files"), (".AppImage",), chosen, failed)


class InstallPage(Adw.NavigationPage):
    def __init__(self, window):
        super().__init__(title=_("Install Apps"), tag="install")
        self.owner = window
        self.closed = False
        self.timer = 0
        self.serial = 0
        self.query = ""
        self.order = []
        self.searching = False
        self.found = {}
        self.errors = {}
        self.app_rows = {}
        self.package_choices = ()
        self.packages_expanded = False
        toolbar = Adw.ToolbarView()
        self.set_child(toolbar)
        header = Adw.HeaderBar(show_back_button=False)
        sidebar_header(window, header)
        toolbar.add_top_bar(header)
        self.request_timeout = RequestTimeout(toolbar, window.settings, self.interrupt_search)
        self.request_timeout.banner.set_button_label(_("Retry"))
        self.request_timeout.banner.connect(
            "button-clicked", lambda _b: self._query_changed(self.search)
        )
        # Searching is what this page is for, so typing can start as soon as it shows,
        # including on return from an install page.
        self.connect("shown", lambda _page: self.search.grab_focus())
        scroll, content = list_body()
        # A file dragged over the page covers it with where to drop it.
        overlay = Gtk.Overlay(child=scroll)
        toolbar.set_content(overlay)
        self.drop_zone = Adw.StatusPage(
            icon_name="housekeeper-install-apps-symbolic",
            title=_("Drop to Install"),
            description=_("AppImages, packages and Flatpak files"),
            hexpand=True,
            vexpand=True,
        )
        self.drop_zone.add_css_class("page-status")
        self.drop_zone.add_css_class("drop-zone")
        self.drop_overlay = Gtk.Box(visible=False)
        self.drop_overlay.add_css_class("drop-overlay")
        self.drop_overlay.append(self.drop_zone)
        overlay.add_overlay(self.drop_overlay)
        self.search = Gtk.SearchEntry(
            placeholder_text=_("Search apps, or enter a website address"), hexpand=True
        )
        self.search.add_css_class("page-search")
        # The page debounces searches itself, so skip the entry's own delay.
        self.search.connect("changed", self._query_changed)
        content.append(self.search)
        self.website_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, visible=False)
        self.website_list.add_css_class("boxed-list")
        self.website_row = Adw.ActionRow(
            subtitle=_("Opens in its own browser window"), activatable=True
        )
        self.website_row.add_css_class("install-result")
        self.website_row.add_prefix(icon_image("web-browser", 40))
        self.website_row.add_suffix(Gtk.Image(icon_name="housekeeper-go-next-symbolic"))
        self.website_row.connect("activated", lambda _r: self.open_website(self.query))
        self.website_list.append(self.website_row)
        content.append(self.website_list)
        self.results = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, visible=False)
        self.results.add_css_class("boxed-list")
        self.results.set_sort_func(lambda a, b: a.rank - b.rank)
        self.results.connect("row-activated", lambda _l, row: self.open_choice(row.choice))
        content.append(self.results)
        self.packages = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, visible=False)
        self.packages.add_css_class("boxed-list")
        content.append(self.packages)
        # Later sources are still being searched below the results already shown.
        self.progress = spinner(
            visible=False, halign=Gtk.Align.CENTER, width_request=32, height_request=32
        )
        self.progress.update_property([Gtk.AccessibleProperty.LABEL], [_("Searching")])
        content.append(self.progress)
        self.notice = Gtk.Label(wrap=True, xalign=0, visible=False)
        self.notice.add_css_class("dim-label")
        self.notice.add_css_class("caption")
        content.append(self.notice)
        self.placeholder = Adw.StatusPage(vexpand=True)
        self.placeholder.add_css_class("page-status")
        placeholder_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=12, halign=Gtk.Align.CENTER
        )
        # Searching shows a spinner in place of the icon.
        self.spinner = StatusSpinner(self.placeholder, placeholder_box)
        self.placeholder_file = Gtk.Button(label=_("Install from File…"))
        self.placeholder_file.add_css_class("pill")
        self.placeholder_file.connect("clicked", self.choose_file)
        placeholder_box.append(self.placeholder_file)
        self.placeholder.set_child(placeholder_box)
        content.append(self.placeholder)
        drop = Gtk.DropTarget.new(Gio.File, Gdk.DragAction.COPY)
        # Ahead of the search field, which would take the file's path as text.
        drop.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        drop.connect("drop", self._dropped)
        drop.connect(
            "notify::current-drop",
            lambda target, _p: self.drop_overlay.set_visible(target.get_current_drop() is not None),
        )
        self.add_controller(drop)
        window.settings.connect(
            "changed::install-source-preference", lambda *_: self._query_changed(self.search)
        )
        self._show_placeholder("idle")

    def _stop_search(self):
        self.serial += 1
        self.request_timeout.stop()
        if self.timer:
            GLib.source_remove(self.timer)
            self.timer = 0
        self.owner.service.cancel_install_search()

    def interrupt_search(self):
        """Keep results already shown when an operation takes over from a search."""
        if self.searching:
            self._stop_search()
            self.searching = False
            self._render()

    def close(self):
        self.closed = True
        self._stop_search()

    def installed(self):
        """Start over once the requested app is installed; failures keep the input."""
        if self.closed:
            return
        if self.get_parent() is not None and self.owner.navigation.get_visible_page() is not self:
            self.owner.navigation.pop_to_page(self)
        self.search.set_text("")

    def search_sources(self):
        from housekeeper.providers.snap import SNAP_SOCKET

        order = source_order(
            self.owner.settings.get_string("install-source-preference"), self.owner.native_source
        )
        # Most systems have no snapd; a source that cannot exist is not an error.
        return [source for source in order if source != "snap" or SNAP_SOCKET.exists()]

    def _show_placeholder(self, state, detail=""):
        searching = state == "searching"
        self.placeholder_file.set_visible(state == "idle")
        title, icon, description = {
            "idle": (
                _("Find Apps to Install"),
                "housekeeper-install-apps-symbolic",
                _("Search for an app, enter a website, or open or drop a downloaded file."),
            ),
            "searching": (_("Searching for Apps"), None, ""),
            "timeout": (
                _("Search Cancelled"),
                "housekeeper-dialog-warning-symbolic",
                _("Check your connection and try again."),
            ),
            "empty": (
                _("No Results Found"),
                "housekeeper-edit-find-symbolic",
                _("Try a shorter name; the app may already be installed."),
            ),
            "error": (_("Search Failed"), "housekeeper-dialog-warning-symbolic", detail),
        }[state]
        self.placeholder.set_title(title)
        # Clear the spinner first: libadwaita keeps its spinner style otherwise.
        self.spinner.set_active(searching)
        self.placeholder.set_icon_name(icon)
        self.placeholder.set_description(GLib.markup_escape_text(description))
        self.placeholder.set_visible(True)

    def _query_changed(self, entry):
        self._stop_search()
        self.request_timeout.clear()
        text = entry.get_text().strip()
        self.query = text
        self.found, self.errors = {}, {}
        website = looks_like_website(text)
        self.website_list.set_visible(website)
        if website:
            self.website_row.set_title(GLib.markup_escape_text(_("Add “%s” as a Web App") % text))
        try:
            query = search_query(text)
        except ManagementError:
            query = None
        self.searching = query is not None
        if self.searching:
            self.order = self.search_sources()
        self._render()
        if query is None:
            return
        serial = self.serial

        def found(source, candidates, error):
            if self.closed or serial != self.serial or not self.searching:
                return
            if error is not None:
                self.errors[source] = error
            elif self.found.get(source) == candidates:
                return
            else:
                self.found[source] = candidates
            self.request_timeout.reset()
            self._render()

        def finished(failure=""):
            if not self.closed and serial == self.serial:
                self.request_timeout.stop()
                self.searching = False
                self._render(failure=failure)

        def search():
            self.timer = 0
            self.request_timeout.reset()
            self.owner.service.search_apps(text, self.order, found, finished, finished)
            return GLib.SOURCE_REMOVE

        self.timer = GLib.timeout_add(200, search)

    def _render(self, failure=""):
        # Sources list installed copies; the inventory also knows those, e.g. Snap's.
        found = {
            source: tuple(
                c if c.installed or self.installed_app(c) is None else replace(c, installed=True)
                for c in candidates
            )
            for source, candidates in self.found.items()
        }
        choices = group_candidates(self.query, found, self.order)
        apps = {app_key(c.best): c for c in choices if c.is_app}
        # Keep focus and in-progress clicks on their original app as more sources arrive.
        for key in self.app_rows.keys() - apps.keys():
            self.results.remove(self.app_rows.pop(key))
        for rank, (key, choice) in enumerate(apps.items()):
            row = self.app_rows.get(key)
            if row is None:
                self.app_rows[key] = row = self._result_row(choice)
                row.rank = rank
                self.results.append(row)
            else:
                row.rank = rank
                if row.choice != choice:
                    details = self.owner.navigation.get_visible_page()
                    if isinstance(details, InstallDetailsPage) and details.choice is row.choice:
                        details.update_sources(choice)
                    self._update_result_row(row, choice)
        self.results.invalidate_sort()
        self.results.set_visible(bool(apps))
        packages = tuple(c for c in choices if not c.is_app)
        if packages != self.package_choices:
            self.package_choices = packages
            self._render_packages(packages)
        sources = self.owner.sources
        shown = bool(choices) or self.website_list.get_visible()
        searching = self.searching
        self.progress.set_visible(searching and shown)
        failed = [sources[source][0] for source in self.order if source in self.errors]
        self.notice.set_visible(bool(failed) and bool(choices))
        self.notice.set_label(_("Could not search: %s") % ", ".join(failed))
        self.notice.set_tooltip_text("\n".join(self.errors.values()) or None)
        if self.request_timeout.timed_out and not shown:
            self._show_placeholder("timeout")
        elif failure or (failed and not choices and not searching and not shown):
            self._show_placeholder("error", failure or "\n".join(self.errors.values()))
        elif shown:
            self.spinner.set_active(False)
            self.placeholder.set_visible(False)
        elif searching:
            self._show_placeholder("searching")
        elif self.found:
            self._show_placeholder("empty")
        else:
            self._show_placeholder("idle")

    def _render_packages(self, packages):
        if old := self.packages.get_first_child():
            self.packages.remove(old)
        self.packages.set_visible(bool(packages))
        if not packages:
            return
        expander = Adw.ExpanderRow(
            title=_("More Packages"),
            subtitle=_("Packages without an app listing, such as tools and libraries"),
            expanded=self.packages_expanded,
        )
        expander.connect(
            "notify::expanded",
            lambda row, _p: setattr(self, "packages_expanded", row.get_expanded()),
        )
        for choice in packages:
            row = self._result_row(choice)
            row.connect("activated", lambda r: self.open_choice(r.choice))
            expander.add_row(row)
        self.packages.append(expander)

    def _result_row(self, choice):
        row = Adw.ActionRow(activatable=True)
        row.add_css_class("install-result")
        row.set_title_lines(1)
        row.set_subtitle_lines(2)
        row.app_icon = Gtk.Image(pixel_size=40)
        row.add_prefix(row.app_icon)
        row.installed = Gtk.Label(label=_("Installed"), valign=Gtk.Align.CENTER)
        row.installed.add_css_class("installed-badge")
        row.add_suffix(row.installed)
        row.sources = Gtk.Label(valign=Gtk.Align.CENTER)
        row.sources.add_css_class("dim-label")
        row.sources.add_css_class("caption")
        row.add_suffix(row.sources)
        row.add_suffix(Gtk.Image(icon_name="housekeeper-go-next-symbolic"))
        self._update_result_row(row, choice)
        return row

    def _update_result_row(self, row, choice):
        row.set_title(GLib.markup_escape_text(choice.title))
        row.set_subtitle(GLib.markup_escape_text(choice.summary))
        if choice.icon:
            row.app_icon.set_from_file(choice.icon)
        else:
            row.app_icon.set_from_icon_name(
                "application-x-executable" if choice.is_app else "package-x-generic"
            )
        row.installed.set_visible(choice.installed)
        names = dict.fromkeys(self.owner.sources[o.source][0] for o in choice.options)
        row.sources.set_label(" · ".join(names))
        row.choice = choice

    def installed_app(self, candidate):
        """The inventory's app for an installed search result, or None."""

        def same(app):
            if app.source.value != candidate.source:
                return False
            if candidate.source == "flatpak":
                installation = app.metadata.get("installation")
                return (app.identity, installation) == (candidate.target, candidate.context)
            return app.metadata.get("name") == candidate.name

        apps = [app for app in self.owner.records if same(app)]
        # A package may hold several apps; prefer the one its catalogue entry names.
        key = app_key(candidate)
        named = (
            app
            for app in apps
            if any(e.desktop_id.casefold().removesuffix(".desktop") == key for e in app.entries)
        )
        return next(named, apps[0] if apps else None)

    def _open(self, page):
        self.owner.navigation.push(page)
        return page

    def open_choice(self, choice):
        return self._open(InstallDetailsPage(self, "app", choice=choice))

    def open_website(self, url):
        return self._open(InstallDetailsPage(self, "web", value=url))

    def open_appimage(self, path):
        return self._open(InstallDetailsPage(self, "appimage", value=path))

    def open_file(self, path):
        """Open the install page that suits a downloaded file; False if none does."""
        kind = file_kind(path)
        if kind is None:
            self.owner.toast(_("This type of file cannot be installed here."))
            return False
        if kind == "appimage":
            self.open_appimage(path)
        elif kind == "flatpakrepo":
            # A repository file adds a source, which Software Sources reviews.
            self.owner.preferences("software-sources", import_file=path)
        else:
            self._open(InstallDetailsPage(self, "file", value=path))
        return True

    def _dropped(self, _target, file, _x, _y):
        path = file.get_path()
        if not path:
            self.owner.toast(_("Choose a local file."))
            return False
        return self.open_file(path)

    def choose_file(self, *_args):
        native = self.owner.native_source
        extensions = [".AppImage", ".flatpakref", ".flatpak", ".flatpakrepo"]
        if native in {"rpm", "deb"}:
            extensions.append("." + native)
        choose_file(
            self.owner,
            _("Install from File"),
            _("Installable Files"),
            extensions,
            lambda path: None if self.closed else self.open_file(path),
            self.owner.toast,
        )


class InstallSizeRow(Adw.ActionRow):
    """Show one source's size, ignoring late replies after a switch or navigation."""

    def __init__(self, settings):
        super().__init__(title=_("Estimated Installed Size"))
        self.set_subtitle_selectable(True)
        self.set_tooltip_text(
            _("Space for the app itself, excluding dependencies, shared runtimes and user data.")
        )
        self.settings = settings
        self.target = None
        self.cancel = None
        self.timer = 0
        self.connect("unrealize", lambda row: row.stop())

    def stop(self):
        if self.cancel is not None:
            self.set_size(None)

    def set_size(self, size, *, target=None):
        if self.timer:
            GLib.source_remove(self.timer)
            self.timer = 0
        if self.cancel is not None:
            self.cancel.cancel()
            self.cancel = None
        self.target = target
        self.set_subtitle(GLib.format_size(size) if size is not None else _("Unknown"))

    def lookup(self, target, load):
        if self.target == target:
            return
        self.stop()
        self.target = target
        cancel = self.cancel = Gio.Cancellable()
        self.set_subtitle(_("Calculating…"))

        def done(size):
            if self.cancel is cancel:
                self.cancel = None
                # More search batches can refresh the same selection.
                self.set_size(size, target=target)

        def expire():
            self.timer = 0
            self.stop()
            return GLib.SOURCE_REMOVE

        self.timer = GLib.timeout_add_seconds(self.settings.get_int("request-timeout"), expire)
        load(target, cancel, done)


def source_version(candidate, app):
    """Use the same version in the source picker and the installation details."""
    if app and app.version:
        return app.version
    if candidate.version or candidate.source in {"flatpak", "snap"}:
        return candidate.version
    # PackageKit IDs contain name;version;arch;repository.
    return candidate.target.partition(";")[2].partition(";")[0]


def source_labels(options, sources, installed_app):
    """Show the repository first and distinguish otherwise identical choices."""
    groups = {}
    rows = []
    for option in options:
        app = installed_app(option) if option.installed else None
        version = source_version(option, app) or _("Unknown")
        if option.source == "flatpak":
            title = option.origin or option.remote or _("Flatpak")
            branch = option.target.rsplit("/", 1)[-1]
            parts = (
                _("Flatpak") if title != _("Flatpak") else "",
                option.scope,
                branch if branch != "stable" else "",
            )
            subtitle = " · ".join(part for part in parts if part)
        elif option.source == "snap":
            title, subtitle = option.origin or _("Snap Store"), ""
        else:
            title, subtitle = sources[option.source][0], option.origin
        label = (title, subtitle, version)
        groups.setdefault(label, []).append(option)
        rows.append((option, label))

    for option, label in rows:
        title, subtitle, version = label
        peers = groups[label]
        # Different refs can have the same version and differ only in capitalization.
        for field in ("remote", "name", "target", "context"):
            if len(peers) == 1:
                break
            if len({getattr(o, field) for o in peers}) > 1:
                subtitle = " · ".join(filter(None, (subtitle, getattr(option, field))))
                peers = [o for o in peers if getattr(o, field) == getattr(option, field)]
        yield option, title, subtitle, version


class InstallDetailsPage(Adw.NavigationPage):
    """Confirms one installation: where it comes from, its options and Install."""

    def __init__(self, page, kind, choice=None, value=""):
        super().__init__(title=_("Install"))
        self.page = page
        self.owner = page.owner
        self.kind = kind
        self.choice = choice
        self.file = None
        self.icon_file = ""
        self.package = None
        toolbar = Adw.ToolbarView()
        self.set_child(toolbar)
        toolbar.add_top_bar(Adw.HeaderBar())
        self.request_timeout = RequestTimeout(
            toolbar, self.owner.settings, self.owner._request_timed_out
        )
        header = AppHeader("application-x-executable")
        scroll, content = details_body(header)
        toolbar.set_content(scroll)
        self.icon_preview = header.icon
        self.heading = header.heading
        self.summary = header.summary
        self.install_button = header.add_button(_("Install"), split=kind == "app")
        if kind == "app":
            self._build_source_menu()
        else:
            self.install_button.connect("clicked", self._install)
        self.install_button.bind_property(
            "label", self.install_button, "tooltip-text", GObject.BindingFlags.SYNC_CREATE
        )
        self.install_button.add_css_class("suggested-action")
        # The install started here takes the button's place until it finishes.
        self.activity_id = None
        self.progress = ActivityProgress(
            self.owner.activities,
            self.owner.cancel_operation,
            lambda activity: activity.id == self.activity_id,
            self,
            inline=True,
        )
        header.add_install_progress(self.progress, self.install_button)
        self.status = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER, visible=False)
        self.status.add_css_class("error")
        self.status.connect(
            "notify::label", lambda label, _p: label.set_visible(bool(label.get_label()))
        )
        content.append(self.status)
        self.warning = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, visible=False)
        content.append(self.warning)
        self.group = Adw.PreferencesGroup(title=_("Installation"))
        content.append(self.group)
        {
            "app": self._build_app,
            "web": self._build_web,
            "appimage": self._build_appimage,
            "file": self._build_file,
        }[kind](value)

    def _build_source_menu(self):
        # Disable only the main action for externally managed or installed packages.
        # The arrow must still allow inspecting and switching sources.
        actions = Gio.SimpleActionGroup()
        self.install_action = Gio.SimpleAction.new("confirm", None)
        self.install_action.connect("activate", self._install)
        actions.add_action(self.install_action)
        button = self.install_button
        button.insert_action_group("install", actions)
        button.set_action_name("install.confirm")
        button.set_can_shrink(True)
        heading = Gtk.Label(label=_("Install From"), xalign=0, margin_start=12, margin_top=6)
        heading.add_css_class("heading")
        self.source_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.source_list.add_css_class("install-sources")
        scroll = Gtk.ScrolledWindow(
            child=self.source_list,
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            propagate_natural_height=True,
            max_content_height=360,
            width_request=264,
        )
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.append(heading)
        box.append(scroll)
        popover = Gtk.Popover(child=box)
        button.set_popover(popover)
        popover.set_halign(Gtk.Align.END)
        # Shift the menu by half the arrow's width so its base clears the rounded corner.
        popover.set_offset(-12 if popover.get_direction() == Gtk.TextDirection.RTL else 12, 0)

    def _select_source(self, row):
        if not self.install_button.get_visible():
            return
        self.install_button.get_popover().popdown()
        self.source_index = row.get_index()
        row.radio.set_active(True)
        self._option_changed()

    def _build_app(self, _value):
        self.gallery = None
        self.connect("notify::root", self._sync_gallery)
        self._add_package_rows()
        self._show_choice(self.choice, 0)
        # The installed app may have been removed from its page meanwhile.
        self.connect("shown", lambda _page: self._option_changed())

    def update_sources(self, choice):
        """Offer late matches without switching the package under review."""
        selected = self.candidate
        if selected not in choice.options:
            return
        self._show_choice(choice, choice.options.index(selected))

    def _show_choice(self, choice, index):
        self.choice = choice
        self.set_title(choice.title)
        self.heading.set_label(choice.title)
        self.summary.set_label(choice.summary)
        set_icon(
            self.icon_preview,
            choice.icon or ("application-x-executable" if choice.is_app else "package-x-generic"),
        )
        self.source_index = index
        while row := self.source_list.get_first_child():
            self.source_list.remove(row)
        group = None
        labels = source_labels(choice.options, self.owner.sources, self.page.installed_app)
        for option, title, subtitle, version in labels:
            row = Adw.ActionRow(title=title, subtitle=subtitle, use_markup=False, activatable=True)
            row.connect("activated", self._select_source)
            row.summary = " · ".join(filter(None, (title, subtitle, version)))
            row.radio = Gtk.CheckButton(can_target=False, focusable=False)
            if group is not None:
                row.radio.set_group(group)
            else:
                group = row.radio
            row.add_prefix(row.radio)
            status = Gtk.Box(
                orientation=Gtk.Orientation.VERTICAL, spacing=2, valign=Gtk.Align.CENTER
            )
            row.version_label = Gtk.Label(
                label=version,
                halign=Gtk.Align.END,
                wrap=True,
                wrap_mode=Pango.WrapMode.WORD_CHAR,
                max_width_chars=16,
            )
            row.version_label.add_css_class("dim-label")
            row.version_label.add_css_class("numeric")
            status.append(row.version_label)
            if option.installed:
                badge = Gtk.Label(label=_("Installed"), halign=Gtk.Align.END)
                badge.add_css_class("installed-badge")
                status.append(badge)
            row.add_suffix(status)
            row.set_tooltip_text(
                "\n".join(filter(None, (option.target, option.remote, option.context)))
            )
            self.source_list.append(row)
        self.source_list.get_row_at_index(index).radio.set_active(True)
        self._option_changed()

    def _sync_gallery(self, *_args):
        # Keep the previews while navigating to an installed copy and back, and
        # release the entire carousel when the install page leaves the window.
        content = self.group.get_parent()
        if self.get_root() is None:
            if self.gallery:
                content.remove(self.gallery)
                self.gallery = None
        elif self.gallery is None and self.candidate.screenshots:
            self.gallery = ScreenshotGallery(self.owner.service)
            content.insert_child_after(self.gallery, self.warning)
        if self.gallery:
            self.gallery.set_screenshots(self.candidate.screenshots)

    @property
    def candidate(self):
        if self.kind != "app":
            return None
        return self.choice.options[self.source_index]

    def _option_changed(self):
        candidate = self.candidate
        row = self.source_list.get_row_at_index(self.source_index)
        label = row.summary
        if candidate.installed:
            label = _("%s (Installed)") % label
        self.install_button.set_dropdown_tooltip(
            GLib.markup_escape_text(_("Install From") + "\n" + label)
        )
        self._sync_gallery()
        snap = candidate.source == "snap"
        app = self.page.installed_app(candidate) if candidate.installed else None
        version = source_version(candidate, app)
        if candidate.source in {"snap", "flatpak"}:
            package = candidate.target
        else:
            # A PackageKit ID reads "name;version;arch;repository".
            name, _version, arch, *_rest = [*candidate.target.split(";"), "", "", ""]
            package = " · ".join(v for v in (name, arch) if v)
        self._set_package_rows(package, candidate.developer, version, candidate.publisher)
        size = (
            app.software_size if app and app.software_size is not None else candidate.installed_size
        )
        if size is None and candidate.source not in {"flatpak", "snap"}:
            self.size_row.lookup(candidate, self.owner.service.load_package_size)
        else:
            self.size_row.set_size(size)
        if candidate.installed:
            # An installed copy is managed from its app page, not installed again.
            self.install_button.set_label(_("View Details") if app else _("Installed"))
            self.install_action.set_enabled(app is not None)
            self.install_button.remove_css_class("suggested-action")
            others = any(not option.installed for option in self.choice.options)
            self.group.set_description(
                _("Already installed from this source. Choose another source to install it there.")
                if others
                else _("Already installed.")
            )
            return
        if candidate.source == "pacman":
            self.install_button.set_label(_("Use System Package Manager"))
            self.install_action.set_enabled(False)
            self.install_button.remove_css_class("suggested-action")
            self.group.set_description(
                _(
                    "Pacman installation is managed externally. On Arch Linux, use "
                    "sudo pacman -Syu PACKAGE to upgrade the system and install the "
                    "package together. Flatpak sources can be installed here."
                )
            )
            return
        self.install_button.set_label(_("Open in Snap Store") if snap else _("Install"))
        self.install_action.set_enabled(True)
        self.install_button.add_css_class("suggested-action")
        self.group.set_description(
            _("Installation continues in the Snap Store.")
            if snap
            else _("Required dependencies are installed automatically.")
        )

    def _build_web(self, value):
        self.set_title(_("Web App"))
        self.group.set_title(_("Web App"))
        self.value = self._entry(_("Website URL"))
        self.value.set_input_purpose(Gtk.InputPurpose.URL)
        self.name = self._entry(_("Name (Optional)"))
        self.browser = Adw.ComboRow(
            title=_("Browser"), model=Gtk.StringList.new(["Google Chrome", "Chromium"])
        )
        self.group.add(self.browser)
        self.value.connect("changed", self._web_changed)
        self.name.connect("changed", self._web_changed)
        for row in (self.value, self.name):
            row.connect("entry-activated", self._install)
        self._build_icon_row()
        self.group.set_description(_("The web app opens in its own browser window."))
        self.value.set_text(value)
        self._web_changed()

    def _web_changed(self, *_args):
        url = self.value.get_text().strip()
        try:
            host = urlsplit(url if "://" in url else "//" + url).hostname or ""
        except ValueError:
            host = ""
        self.heading.set_label(self.name.get_text().strip() or host or _("Web App"))
        self.summary.set_label(_("Web app for %s") % host if host else "")
        self.install_button.set_sensitive(bool(url))
        self.status.set_label("")

    def _build_appimage(self, path):
        self.set_title(_("AppImage"))
        self.group.set_title(_("AppImage"))
        self.file_row = Adw.ActionRow(title=_("AppImage File"))
        self.file_row.set_subtitle_lines(1)
        self.file_button = Gtk.Button(label=_("Change…"), valign=Gtk.Align.CENTER)
        self.file_button.connect(
            "clicked",
            lambda _b: choose_appimage(self.owner, self._set_file, self.status.set_label),
        )
        self.file_row.add_suffix(self.file_button)
        self.file_row.set_activatable_widget(self.file_button)
        self.group.add(self.file_row)
        self.size_row = InstallSizeRow(self.owner.settings)
        self.group.add(self.size_row)
        self.name = self._entry(_("Name"))
        self.name.connect("changed", self._appimage_changed)
        self.name.connect("entry-activated", self._install)
        self._build_icon_row()
        self.group.set_description(
            _(
                "A copy is kept in ~/AppImages and added to your app menu. The original file is kept."
            )
        )
        self._set_file(path)

    def _set_file(self, path):
        if self.page.closed:
            return
        self.file = path
        self.file_row.set_subtitle(GLib.markup_escape_text(Path(path).name))
        self.file_row.set_tooltip_text(path)
        self.size_row.lookup(path, self.owner.service.load_appimage_size)
        self.summary.set_label(Path(path).name)
        self.name.set_text(appimage_name(path))
        self.status.set_label("")

    def _appimage_changed(self, entry):
        name = entry.get_text().strip()
        self.heading.set_label(name or _("AppImage"))
        self.install_button.set_sensitive(self.file is not None and bool(name))

    @staticmethod
    def _selected(row):
        return row.get_selected() if isinstance(row, Adw.ComboRow) else 0

    def _choice_row(self, title, labels):
        """A drop-down when there is a choice, otherwise a plain row naming the only one."""
        if len(labels) > 1:
            row = Adw.ComboRow(title=title, model=Gtk.StringList.new(labels))
        else:
            row = Adw.ActionRow(title=title, subtitle=GLib.markup_escape_text(labels[0]))
        self.group.add(row)
        return row

    def _row(self, title, value="", tooltip=None):
        # Package metadata and file names are plain text, including literal '&' and '<'.
        row = Adw.ActionRow(use_markup=False, title=title, subtitle=value)
        row.set_subtitle_selectable(True)
        row.set_tooltip_text(tooltip)
        self.group.add(row)
        return row

    def _add_package_rows(self):
        self.developer_row = self._row(_("Developer"))
        self.version_row = self._row(_("Version"))
        self.size_row = InstallSizeRow(self.owner.settings)
        self.group.add(self.size_row)
        self.details_row = self._row(_("Package"))

    def _set_package_rows(self, package, developer, version, publisher=""):
        self.developer_row.set_title(
            _("Publisher") if publisher and not developer else _("Developer")
        )
        for row, value in (
            (self.developer_row, developer or publisher),
            (self.version_row, version),
            (self.details_row, package),
        ):
            row.set_subtitle(value)
            row.set_visible(bool(value))

    def _build_file(self, path):
        name = Path(path).name
        self.set_title(name)
        self.heading.set_label(name)
        self.summary.set_label(_("Reading the file…"))
        set_icon(self.icon_preview, "package-x-generic")
        self.install_button.set_sensitive(False)
        self.spinner = Gtk.Spinner(spinning=True, halign=Gtk.Align.START)
        self.group.add(self.spinner)

        def failed(error):
            if self.page.closed:
                return
            self.group.remove(self.spinner)
            self.summary.set_label("")
            self.status.set_label(error)
            self.install_button.set_visible(False)

        self.page.interrupt_search()
        self.owner.service.inspect_install_file(path, self._file_ready, failed)

    def _file_ready(self, package):
        if self.page.closed:
            return
        self.group.remove(self.spinner)
        self.package = package
        flatpak = package.kind in {"flatpakref", "flatpak-bundle"}
        self.set_title(package.title)
        self.heading.set_label(package.title)
        self.summary.set_label(package.summary)
        if package.icon:
            try:
                set_icon(
                    self.icon_preview, Gdk.Texture.new_from_bytes(GLib.Bytes.new(package.icon))
                )
            except GLib.Error:
                set_icon(self.icon_preview, "application-x-executable")
        else:
            set_icon(
                self.icon_preview, "application-x-executable" if flatpak else "package-x-generic"
            )
        native = self.owner.sources[package.kind][0] if not flatpak else ""
        source = {
            "flatpakref": _("Flatpak reference from %s") % package.origin,
            "flatpak-bundle": _("Flatpak bundle"),
        }.get(package.kind, _("%s package file") % native)
        self._row(_("Source"), source)
        self._add_package_rows()
        label = " · ".join(v for v in (package.name, package.arch, package.branch) if v)
        self._set_package_rows(label, package.developer, package.version)
        self.size_row.set_size(package.installed_size)
        self._row(_("File"), Path(package.path).name, package.path)
        if flatpak:
            self.target_row = self._choice_row(
                _("Install For"), [label for _path, label in package.installations]
            )
        else:
            self.untrusted_row = Adw.SwitchRow(
                title=_("Allow Unverified Package"),
                subtitle=_(
                    "Needed when the package is not signed by a key this system trusts. "
                    "Asks for administrator authorization."
                ),
            )
            # Follow the preference, even when it changes while this page is open, without
            # saving a choice made for this one file.
            self.owner.settings.bind(
                "install-allow-unverified",
                self.untrusted_row,
                "active",
                Gio.SettingsBindFlags.GET,
            )
            self.group.add(self.untrusted_row)
        self._show_file_warning(package)
        self.group.set_description(_("Required dependencies are installed automatically."))
        self.install_button.set_sensitive(True)

    def _show_file_warning(self, package):
        from housekeeper.ui.update_confirmation import notice_card

        lines = [
            _(
                "This file is not from one of your software sources. Only install files "
                "from publishers you trust."
            )
        ]
        heading = _("Not From Your Software Sources")
        if package.kind == "flatpakref":
            if package.adds_remote:
                heading = _("Adds a Software Source")
                lines.append(
                    _(
                        "If %(host)s is not set up yet, it is added as the Flatpak source "
                        "“%(name)s”, which provides this app and its updates."
                    )
                    % {"host": package.origin, "name": package.adds_remote}
                )
            if not package.verified:
                lines.append(_("The file includes no signing key, so downloads are not verified."))
        elif package.kind == "flatpak-bundle":
            lines.append(_("Flatpak cannot verify who published a bundle."))
            lines.append(
                _("Updates come from %s.") % package.origin
                if package.origin
                else _("The bundle names no update source, so it will not receive updates.")
            )
        else:
            lines.append(
                _(
                    "It is updated only if one of your sources also provides it, or if the "
                    "package adds a source of its own."
                )
            )
        if package.runtime_repo:
            lines.append(_("A Flatpak source may be added for the runtime the app needs."))
        self.warning.append(notice_card(heading, "\n\n".join(lines), warning=True))
        self.warning.set_visible(True)

    def _build_icon_row(self):
        self.default_icon = "web-browser" if self.kind == "web" else "application-x-executable"
        self.default_icon_label = (
            _("Website icon (automatic)") if self.kind == "web" else _("Executable icon")
        )
        set_icon(self.icon_preview, self.default_icon)
        self.icon_row = Adw.ActionRow(
            title=_("Desktop Icon (Optional)"), subtitle=self.default_icon_label, use_markup=False
        )
        self.icon_row.set_title_lines(2)
        self.icon_row.set_subtitle_lines(1)
        self.icon_button = Gtk.Button(
            icon_name="housekeeper-document-edit-symbolic",
            tooltip_text=_("Choose Icon"),
            valign=Gtk.Align.CENTER,
            css_classes=["flat"],
        )
        self.icon_button.connect("clicked", self._choose_icon)
        self.icon_row.add_suffix(self.icon_button)
        self.icon_row.set_activatable_widget(self.icon_button)
        self.icon_reset = Gtk.Button(
            icon_name="housekeeper-edit-undo-symbolic",
            tooltip_text=_("Use Default Icon"),
            valign=Gtk.Align.CENTER,
            sensitive=False,
            css_classes=["flat"],
        )
        self.icon_reset.connect("clicked", self._reset_icon)
        self.icon_row.add_suffix(self.icon_reset)
        self.group.add(self.icon_row)

    def _reset_icon(self, *_args):
        self.icon_file = ""
        set_icon(self.icon_preview, self.default_icon)
        self.icon_row.set_subtitle(self.default_icon_label)
        self.icon_row.set_tooltip_text(None)
        self.icon_reset.set_sensitive(False)

    def _choose_icon(self, *_args):
        filters = Gio.ListStore.new(Gtk.FileFilter)
        images = Gtk.FileFilter(name=_("Images"))
        images.add_pixbuf_formats()
        filters.append(images)
        chooser = Gtk.FileDialog(title=_("Choose Desktop Icon"), filters=filters)

        def chosen(dialog, result):
            try:
                file = dialog.open_finish(result)
                if self.page.closed:
                    return
                path = file.get_path()
                if path is None:
                    raise ManagementError(_("Choose a local image file."))
                load_icon_image(path, 96)
                self.icon_file = path
                set_icon(self.icon_preview, path)
                self.icon_row.set_subtitle(Path(path).name)
                self.icon_row.set_tooltip_text(path)
                self.icon_reset.set_sensitive(True)
                self.status.set_label("")
            except (GLib.Error, ManagementError, OSError) as error:
                if self.page.closed:
                    return
                if isinstance(error, GLib.Error) and error.matches(
                    Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED
                ):
                    return
                self.status.set_label(str(error))

        chooser.open(self.owner, None, chosen)

    def _entry(self, title):
        row = Adw.EntryRow(title=title)
        self.group.add(row)
        return row

    def _install(self, *_args):
        if not self.install_button.get_sensitive():
            return
        candidate = self.candidate
        if candidate is not None and candidate.installed:
            app = self.page.installed_app(candidate)
            if app is not None:
                self.owner.show_details(app)
            return
        if candidate is not None and candidate.source == "snap":
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", candidate.name):
                self.status.set_label(_("This Snap package name is not valid."))
                return
            Gtk.UriLauncher.new("snap://" + candidate.name).launch(
                self.owner, None, self.owner._uri_opened
            )
            return
        if self.kind == "web":
            try:
                url = normalize_url(self.value.get_text())
            except ManagementError as error:
                self.status.set_label(str(error))
                return
            request = InstallRequest(
                "web",
                url,
                self.name.get_text(),
                ("chrome", "chromium")[self.browser.get_selected()],
                icon=self.icon_file,
            )
        elif self.kind == "appimage":
            request = InstallRequest(
                "appimage",
                self.file,
                self.name.get_text(),
                icon=self.icon_file,
                trash_file=self.owner.settings.get_boolean("install-trash-file"),
            )
        elif self.kind == "file":
            package = self.package
            flatpak = package.kind in {"flatpakref", "flatpak-bundle"}
            request = InstallRequest(
                "file",
                package=package,
                context=package.installations[self._selected(self.target_row)][0]
                if flatpak
                else "",
                untrusted=not flatpak and self.untrusted_row.get_active(),
                trash_file=self.owner.settings.get_boolean("install-trash-file"),
            )
        else:
            request = InstallRequest(candidate.source, candidate=candidate)
        if not self.owner._begin_operation(None, "install", subject=self.heading.get_label()):
            return
        if self.kind in {"app", "appimage"}:
            self.size_row.stop()
        self.page.interrupt_search()
        self.activity_id = self.owner.activity_id
        self.owner._start_task(
            _("Installing %s") % self.heading.get_label(),
            request_timeout=self.request_timeout if self.kind != "appimage" else None,
        )
        self.owner.service.install(
            request,
            self.owner._guard(self.owner._progress),
            self.owner._guard(self.owner._operation_finished),
        )
