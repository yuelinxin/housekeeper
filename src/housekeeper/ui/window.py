"""Adaptive native inventory, details, and management confirmation windows."""

import logging
import shlex
import time
from dataclasses import replace
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, GObject, Gtk, Pango

from housekeeper import APP_ID, VERSION
from housekeeper.activity import ActivityLog
from housekeeper.batch_updates import UpdateItem, grouped_names, installation_key
from housekeeper.i18n import _, ngettext
from housekeeper.models import (
    TRASH_PROVIDERS,
    Action,
    OperationCancelled,
    Outcome,
    Source,
    UpdateAction,
    UpdateState,
)
from housekeeper.platforms import native_package_source
from housekeeper.services import InventoryService
from housekeeper.sorting import sort_key
from housekeeper.ui.activity import ActivityButton, ActivityProgress
from housekeeper.ui.appearance import ICON_REFRESH_NOTICE, AppearanceGroup
from housekeeper.ui.details import AppHeader, details_body
from housekeeper.ui.disclosure import DetailsDisclosure, details_label
from housekeeper.ui.icons import set_icon
from housekeeper.ui.install import InstallPage
from housekeeper.ui.self_update import SelfUpdateCard
from housekeeper.ui.update_confirmation import configure_update_confirmation
from housekeeper.ui.updates import UpdatesPage
from housekeeper.updates import update_instructions

SOURCES = {
    "all": (_("All Apps"), "housekeeper-view-app-grid-symbolic"),
    "rpm": (_("RPM"), "housekeeper-package-x-generic-symbolic"),
    "deb": (_("DEB"), "housekeeper-package-x-generic-symbolic"),
    "pacman": (_("Pacman"), "housekeeper-package-x-generic-symbolic"),
    "apk": (_("APK"), "housekeeper-package-x-generic-symbolic"),
    "snap": (_("Snap"), "housekeeper-application-x-addon-symbolic"),
    "flatpak": (_("Flatpak"), "housekeeper-flatpak-symbolic"),
    "web": (_("Web Apps"), "housekeeper-web-browser-symbolic"),
    "appimage": (_("AppImage"), "housekeeper-application-x-executable-symbolic"),
    "steam": (_("Steam"), "housekeeper-applications-games-symbolic"),
    "other": (_("Other"), "housekeeper-folder-symbolic"),
}
AUTO_REFRESH_DELAY = 30
# A burst of file events is one transaction; read its result only once it stops writing.
CHANGE_SETTLE_DELAY = 5
SCAN_COOLDOWN = 300
FAILED_SCAN_COOLDOWN = 60
BADGES = {
    "rpm": "RPM",
    "deb": "DEB",
    "pacman": "Pacman",
    "apk": "APK",
    "snap": "Snap",
    "flatpak": "Flatpak",
    "web": _("Web App"),
    "appimage": "AppImage",
    "steam": "Steam",
    "other": _("Other"),
}


def dispatch(callback, *args):
    def invoke():
        callback(*args)
        return GLib.SOURCE_REMOVE

    GLib.idle_add(invoke)


def label(text, **kwargs):
    return Gtk.Label(label=text, xalign=0, **kwargs)


def removal_details(app, plan):
    """Name the exact targets of an irreversible removal, folded away until asked for."""
    lines = []
    if app.installation:
        lines.append(
            _("Installation: %s") % app.installation.context
            + "\n"
            + _("Target: %s") % (app.target.value if app.target else plan.target)
        )
    if plan.affected:
        lines.append(
            (
                _("Files moved to Trash:")
                if plan.provider in TRASH_PROVIDERS
                else _("Application entries removed:")
            )
            + "\n"
            + "\n".join(plan.affected)
        )
    return "\n\n".join(lines)


class AppObject(GObject.Object):
    sort_mode = GObject.Property(type=str, default="name")

    def __init__(self, record, sort_mode="name"):
        super().__init__()
        self.record = record
        self.search = record.search_text
        self.update_sort(sort_mode)

    def update_sort(self, mode):
        self.sort_key = sort_key(
            self.record, mode, GLib.utf8_collate_key(self.record.name.casefold(), -1)
        )
        self.sort_mode = mode


def last_updated_date(app, *, detailed=False):
    if app.updated_at is not None:
        date = GLib.DateTime.new_from_unix_local(app.updated_at)
        if date is not None:
            return date.format("%Y-%m-%d %H:%M" if detailed else "%Y-%m-%d")
    return _("Unknown")


@Gtk.Template(resource_path="/io/github/yuelinxin/housekeeper/window.ui")
class HousekeeperWindow(Adw.ApplicationWindow):
    __gtype_name__ = "HousekeeperWindow"
    toast_overlay = Gtk.Template.Child()
    split = Gtk.Template.Child()
    sidebar = Gtk.Template.Child()
    sidebar_header = Gtk.Template.Child()
    sidebar_box = Gtk.Template.Child()
    search_button = Gtk.Template.Child()
    sidebar_button = Gtk.Template.Child()
    pages_sidebar = Gtk.Template.Child()
    install_row = Gtk.Template.Child()
    updates_row = Gtk.Template.Child()
    updates_count = Gtk.Template.Child()
    navigation = Gtk.Template.Child()
    overview_page = Gtk.Template.Child()
    overview_box = Gtk.Template.Child()
    overview_toolbar = Gtk.Template.Child()
    header = Gtk.Template.Child()

    def __init__(self, application, settings):
        super().__init__(application=application)
        self.settings = settings
        self.service = InventoryService(dispatch)
        self.native_source, native_title = native_package_source()
        self.sources = {
            "all": SOURCES["all"],
            self.native_source: (native_title, "housekeeper-package-x-generic-symbolic"),
            **{
                key: value
                for key, value in SOURCES.items()
                if key not in {"all", self.native_source}
            },
        }
        self.source = "all"
        self.query = ""
        self.sort_mode = settings.get_string("sort-mode")
        self.records = []
        self.monitors = []
        self.monitor_paths = set()
        self.refresh_source = 0
        self.auto_refresh_source = 0
        self.last_scan_finished = None
        self.scan_cooldown = SCAN_COOLDOWN
        self.last_change = None
        self.refresh_pending = False
        self.initialized = False
        self.closed = False
        self.operation_active = False
        self.cancel_requested = False
        self.operation_kind = "remove"
        self.operation_serial = 0
        self.operation_key = None
        self.operation_timeout = None
        self.task_deferred_cancel = False
        self.confirm_dialog = None
        self.detail_app = None
        # The pages a details page opened over: the app list, or Install Apps' pages.
        self.detail_below = []
        self.activities = ActivityLog()
        self.activity_id = None
        self.scan_activity_id = None
        self.warnings = []
        self.set_default_size(settings.get_int("window-width"), settings.get_int("window-height"))
        if settings.get_boolean("maximized"):
            self.maximize()
        self.section = "apps"
        self._build_overview()
        # Below the pages: Housekeeper's own update, apart from other apps' updates.
        self.self_update = SelfUpdateCard(self)
        self.sidebar_box.append(self.self_update)
        self.install_page = InstallPage(self)
        self.updates_page = UpdatesPage(self)
        self.pages_sidebar.connect("row-activated", self._page_activated)
        self._actions()
        # Focus restoration can change selection; only activation changes the source.
        self.sidebar_handler = self.sidebar.connect("row-activated", self._source_activated)
        self.sidebar_button.connect("clicked", lambda _b: self.split.set_show_sidebar(True))
        self.connect("close-request", self._close)
        self.connect("notify::is-active", self._activated)
        self.settings.connect("changed::auto-refresh", self._auto_refresh_changed)
        self.refresh()

    def _build_overview(self):
        # Inset like the list rows below it; the shared style matches Install Apps.
        self.search = Gtk.SearchEntry(
            placeholder_text=_("Search apps, packages, and paths"),
            hexpand=True,
            margin_start=12,
            margin_end=12,
            margin_top=12,
            margin_bottom=12,
        )
        self.search.add_css_class("page-search")
        self.search.connect("search-changed", self._search_changed)
        self.search.connect("stop-search", lambda *_: self.search_button.set_active(False))
        self.search_revealer = Gtk.Revealer(
            child=self.search, transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN
        )
        self.overview_box.append(self.search_revealer)
        self.search_button.connect("toggled", self._search_toggled)
        self.banner = Adw.Banner(
            title=_("Some sources could not be read"), button_label=_("Details")
        )
        self.banner.connect(
            "button-clicked",
            lambda _b: self.message(_("Inventory Details"), "\n\n".join(self.warnings)),
        )
        self.overview_box.append(self.banner)
        self.status_box = Gtk.Box(spacing=8, margin_start=20, margin_end=20, margin_bottom=8)
        self.spinner = Gtk.Spinner(spinning=True)
        self.summary = label(
            _("Finding your applications"), hexpand=True, ellipsize=Pango.EllipsizeMode.END
        )
        self.summary.add_css_class("dim-label")
        self.status_box.append(self.spinner)
        self.status_box.append(self.summary)
        self.overview_box.append(self.status_box)

        self.store = Gio.ListStore.new(AppObject)
        self.filter = Gtk.CustomFilter.new(self._matches)
        self.filter_model = Gtk.FilterListModel(model=self.store, filter=self.filter)
        self.sorter = Gtk.CustomSorter.new(self._compare)
        self.filtered = Gtk.SortListModel(model=self.filter_model, sorter=self.sorter)
        self.selection = Gtk.SingleSelection(
            model=self.filtered, autoselect=False, can_unselect=True
        )
        self.views = Gtk.Stack(vexpand=True)
        self.scrolls = {}
        for mode in ("list", "grid"):
            factory = Gtk.SignalListItemFactory()
            factory.connect("setup", self._factory_setup, mode)
            factory.connect("bind", self._factory_bind, mode)
            factory.connect("unbind", self._factory_unbind)
            if mode == "list":
                view = Gtk.ListView(
                    model=self.selection, factory=factory, single_click_activate=True
                )
            else:
                view = Gtk.GridView(
                    model=self.selection,
                    factory=factory,
                    single_click_activate=True,
                    min_columns=2,
                    max_columns=8,
                )
            view.add_css_class("inventory-" + mode)
            view.connect("activate", self._open_position)
            scroll = Gtk.ScrolledWindow(
                hscrollbar_policy=Gtk.PolicyType.NEVER,
                child=view,
            )
            self.scrolls[mode] = scroll
            self.views.add_named(scroll, mode)
        self.empty = Adw.StatusPage(
            title=_("Finding Applications"),
            description=_("Installed applications will appear here."),
            icon_name="housekeeper-view-app-grid-symbolic",
        )
        self.empty.add_css_class("page-status")
        self.views.add_named(self.empty, "empty")
        self.overview_box.append(self.views)
        self.view_buttons = {}
        group = None
        controls = self.view_controls = Gtk.Box()
        controls.add_css_class("linked")
        for mode, icon, title in (
            ("list", "housekeeper-view-list-symbolic", _("List View")),
            ("grid", "housekeeper-view-grid-symbolic", _("Grid View")),
        ):
            button = Gtk.ToggleButton(icon_name=icon, tooltip_text=title)
            if group:
                button.set_group(group)
            group = button
            button.connect("toggled", self._view_toggled, mode)
            self.view_buttons[mode] = button
            controls.append(button)
        self.view_buttons[self.settings.get_string("view-mode")].set_active(True)

    def _actions(self):
        for name, callback in (
            (
                "refresh",
                lambda *_: (
                    self.updates_page.check() if self.section == "updates" else self.refresh()
                ),
            ),
            ("search", self._show_search),
            ("add", lambda *_: self._page_activated(self.pages_sidebar, self.install_row)),
            ("refresh-inventory", lambda *_: self.refresh()),
            ("preferences", lambda *_: self.preferences()),
            ("about", lambda *_: self.about()),
        ):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", callback)
            self.add_action(action)
        hidden = self.settings.create_action("show-hidden")
        self.add_action(hidden)
        self.add_action(self.settings.create_action("view-mode"))
        self.settings.connect(
            "changed::view-mode",
            lambda *_: self.view_buttons[self.settings.get_string("view-mode")].set_active(True),
        )
        self.settings.connect("changed::show-hidden", lambda *_: self._refilter())
        self.add_action(self.settings.create_action("sort-mode"))
        self.settings.connect("changed::sort-mode", self._sort_changed)
        sort_menu = Gio.Menu()
        sort_menu.append(_("Name (A–Z)"), "win.sort-mode::name")
        sort_menu.append(_("Size (Largest First)"), "win.sort-mode::size")
        sort_menu.append(_("Last Updated (Newest First)"), "win.sort-mode::installed")
        self.sort_button = Gtk.MenuButton(
            icon_name="housekeeper-view-sort-ascending-symbolic", menu_model=sort_menu
        )
        self._sort_tooltip()
        menu = Gio.Menu()
        menu.append(_("Refresh App List"), "win.refresh-inventory")
        menu.append(_("Preferences"), "win.preferences")
        menu.append(_("About Housekeeper"), "win.about")
        self.sidebar_header.pack_end(
            Gtk.MenuButton(
                icon_name="housekeeper-open-menu-symbolic",
                menu_model=menu,
                tooltip_text=_("Main Menu"),
            )
        )
        self.activity_button = ActivityButton(self.activities, self.cancel_operation)
        self.sidebar_header.pack_start(self.activity_button)
        self.header.pack_start(self.sort_button)
        self.header.pack_end(self.view_controls)
        self.get_application().set_accels_for_action("win.search", ["<Primary>f"])
        self.get_application().set_accels_for_action("win.refresh", ["<Primary>r", "F5"])
        self.get_application().set_accels_for_action("win.preferences", ["<Primary>comma"])

    def _factory_setup(self, _factory, item, mode):
        box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL if mode == "list" else Gtk.Orientation.VERTICAL,
            spacing=14 if mode == "list" else 10,
        )
        box.add_css_class("app-row" if mode == "list" else "app-tile")
        picture = Gtk.Image(pixel_size=40 if mode == "list" else 64)
        box.append(picture)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        name = label("", ellipsize=Pango.EllipsizeMode.END, max_width_chars=32)
        name.add_css_class("heading")
        subtitle = label("", ellipsize=Pango.EllipsizeMode.END, max_width_chars=35)
        subtitle.add_css_class("dim-label")
        metric = label("", ellipsize=Pango.EllipsizeMode.END)
        metric.add_css_class("dim-label")
        if mode == "grid":
            name.set_xalign(0.5)
            subtitle.set_xalign(0.5)
            metric.set_xalign(0.5)
            box.set_size_request(130, 150)
        text.append(name)
        text.append(subtitle)
        text.append(metric)
        box.append(text)
        badge = label("", valign=Gtk.Align.CENTER, halign=Gtk.Align.START)
        badge.add_css_class("source-badge")
        if mode == "list":
            box.append(badge)
        item.set_child(box)
        item.widgets = (picture, name, subtitle, badge, metric)

    def _factory_bind(self, _factory, item, mode):
        obj = item.get_item()
        app = obj.record
        picture, name, subtitle, badge, metric = item.widgets
        set_icon(picture, app.icon)
        picture.set_opacity(1.0 if app.visible else 0.5)
        name.set_label(app.name)
        subtitle.set_label(
            app.status or (BADGES[app.source.value] if mode == "grid" else app.scope)
        )
        badge.set_label(BADGES[app.source.value])
        self._factory_metric(item)
        item.sort_object = obj
        item.sort_handler = obj.connect("notify::sort-mode", lambda *_: self._factory_metric(item))

    @staticmethod
    def _factory_unbind(_factory, item):
        item.sort_object.disconnect(item.sort_handler)
        item.sort_object = None

    def _factory_metric(self, item):
        obj = item.get_item()
        app, mode = obj.record, obj.sort_mode
        metric = item.widgets[-1]
        metric.set_visible(mode != "name")
        if mode == "size":
            metric.set_label(
                GLib.format_size(app.software_size)
                if app.software_size is not None
                else _("Size unknown")
            )
        elif mode == "installed":
            metric.set_label(
                last_updated_date(app) if app.updated_at is not None else _("Last updated unknown")
            )
        item.get_child().set_tooltip_text(
            f"{app.name}\n{BADGES[app.source.value]} · {app.scope}"
            + (f"\n{app.status}" if app.status else "")
            + (f"\n{metric.get_label()}" if mode != "name" else "")
        )

    def _sort_tooltip(self):
        descriptions = {
            "name": _("Sort Apps: Name (A–Z)"),
            "size": _("Sort Apps: Largest First. Unknown sizes appear last."),
            "installed": _(
                "Sort Apps: Last Updated, Newest First. Dates refer to the installation or "
                "update of the current version. Unknown dates appear last."
            ),
        }
        self.sort_button.set_tooltip_text(descriptions[self.sort_mode])

    def _sort_changed(self, *_args):
        if self.closed:
            return
        self.sort_mode = self.settings.get_string("sort-mode")
        self._sort_tooltip()
        # Keep item identities so GTK preserves selection and keyboard focus on reorder.
        for position in range(self.store.get_n_items()):
            self.store.get_item(position).update_sort(self.sort_mode)
        self.sorter.changed(Gtk.SorterChange.DIFFERENT)
        if self.selection.get_selected_item() is not None:
            view = self.scrolls[self.settings.get_string("view-mode")].get_child()
            focus = self.get_focus()
            view.scroll_to(
                self.selection.get_selected(),
                Gtk.ListScrollFlags.FOCUS
                if focus is not None and focus.is_ancestor(view)
                else Gtk.ListScrollFlags.NONE,
                None,
            )

    def _matches(self, obj):
        app = obj.record
        return (
            (app.visible or self.settings.get_boolean("show-hidden"))
            and (self.source == "all" or app.source.value == self.source)
            and all(word in obj.search for word in self.query.split())
        )

    @staticmethod
    def _compare(first, second, _data=None):
        left, right = first.sort_key, second.sort_key
        return (left > right) - (left < right)

    def _refilter(self):
        self.filter.changed(Gtk.FilterChange.DIFFERENT)
        self._sidebar()
        self._update_count()

    def _sidebar(self):
        counts = {key: 0 for key in self.sources}
        for app in self.records:
            if app.visible or self.settings.get_boolean("show-hidden"):
                counts["all"] += 1
                counts[app.source.value] += 1
        if counts.get(self.source, 0) == 0 and self.source != self.native_source:
            self.source = "all"
            self.filter.changed(Gtk.FilterChange.DIFFERENT)
        # Rebuilding navigation rows must not activate another source.
        self.sidebar.handler_block(self.sidebar_handler)
        try:
            child = self.sidebar.get_first_child()
            while child:
                following = child.get_next_sibling()
                self.sidebar.remove(child)
                child = following
            for key, (title, icon) in self.sources.items():
                if key not in {"all", self.native_source} and not counts[key]:
                    continue
                row = Gtk.ListBoxRow()
                row.source = key
                box = Gtk.Box(
                    spacing=10, margin_top=9, margin_bottom=9, margin_start=6, margin_end=6
                )
                box.append(Gtk.Image(icon_name=icon))
                box.append(label(title, hexpand=True))
                count = label(str(counts[key]))
                count.add_css_class("dim-label")
                box.append(count)
                row.set_child(box)
                self.sidebar.append(row)
                if key == self.source and self.section == "apps":
                    self.sidebar.select_row(row)
        finally:
            self.sidebar.handler_unblock(self.sidebar_handler)
        self.overview_page.set_title(self.sources[self.source][0])

    def _page_activated(self, _list, row):
        if row is None:
            return
        section, page = (
            ("install", self.install_page)
            if row is self.install_row
            else ("updates", self.updates_page)
        )
        self.detail_app = None
        self.sidebar.unselect_all()
        self.pages_sidebar.select_row(row)
        self.section = section
        if self.navigation.get_visible_page() is not page:
            self.navigation.replace([page])
        if self.split.get_collapsed():
            self.split.set_show_sidebar(False)
        if page is self.updates_page:
            self.updates_page.enter()

    def _source_activated(self, _list, row):
        if row is None:
            return
        if self.section != "apps":
            self.navigation.replace([self.overview_page])
        self.section = "apps"
        self.pages_sidebar.unselect_all()
        self.source = row.source
        self.overview_page.set_title(self.sources[self.source][0])
        self.filter.changed(Gtk.FilterChange.DIFFERENT)
        self._update_count()
        if self.split.get_collapsed():
            self.split.set_show_sidebar(False)
        if self.detail_app is not None:
            self.navigation.pop_to_tag("overview")
            self.detail_app = None

    def _show_search(self, *_args):
        if not self.search_button.get_active():
            self.search_button.set_active(True)
            return
        self._source_activated(
            self.sidebar, self.sidebar.get_selected_row() or self.sidebar.get_row_at_index(0)
        )
        self.search.grab_focus()

    def _search_toggled(self, button):
        active = button.get_active()
        self.search_revealer.set_reveal_child(active)
        if active:
            self._show_search()
        else:
            self.search.set_text("")
            self._search_changed(self.search)

    def _search_changed(self, entry):
        self.query = entry.get_text().casefold()
        self.filter.changed(Gtk.FilterChange.DIFFERENT)
        self._update_count()

    def _update_count(self):
        count = self.filtered.get_n_items()
        if not self.service.scanning:
            self.summary.set_label(ngettext("%d application", "%d applications", count) % count)
        if count:
            self.views.set_visible_child_name(self.settings.get_string("view-mode"))
        else:
            self.empty.set_title(_("No Results") if self.query else _("No Applications"))
            self.empty.set_description(
                _("Try a different search or source.")
                if self.query
                else _("Refresh, or enable hidden and auxiliary entries.")
            )
            if self.source == self.native_source and self.native_source not in {
                "rpm",
                "deb",
                "pacman",
                "apk",
            }:
                self.empty.set_title(_("Package Source Not Yet Supported"))
                self.empty.set_description(
                    _(
                        "Native package detection for %s is not available yet. "
                        "Applications with unverified sources appear under Other."
                    )
                    % self.sources[self.native_source][0]
                )
            self.views.set_visible_child_name("empty")

    def _view_toggled(self, button, mode):
        if button.get_active():
            self.settings.set_string("view-mode", mode)
            self._update_count()

    def refresh(self):
        if self.closed:
            return
        if self.service.scanning or self.service.busy or self.operation_active:
            self.refresh_pending = True
            return
        self.refresh_pending = False
        if self.auto_refresh_source:
            GLib.source_remove(self.auto_refresh_source)
            self.auto_refresh_source = 0
        self.spinner.set_visible(True)
        self.spinner.start()
        self.summary.set_label(_("Reading installed applications"))
        if self.service.scan(self._partial, self._complete, self._scan_failed):
            self.scan_activity_id = self.activities.start("scan", _("Refreshing App List"))

    def _replace(self, records):
        if self.closed:
            return
        self.records = records
        self.store.splice(
            0, self.store.get_n_items(), [AppObject(a, self.sort_mode) for a in records]
        )
        # Rebuilding source rows must not navigate away from an open detail page.
        saved = self.detail_app
        self.detail_app = None
        self._sidebar()
        self.detail_app = saved
        self._update_count()

    def _partial(self, records):
        if not self.initialized:
            self._replace(records)
            self.summary.set_label(_("Identifying installation sources"))

    def _scan_finished(self):
        self.spinner.stop()
        self.spinner.set_visible(False)
        self.last_scan_finished = time.monotonic()
        # A queued request only starts once the inventory releases the worker.
        if self.operation_timeout is not None and not self.cancel_requested:
            self.operation_timeout.reset()

    def _complete(self, records, warnings, roots, installations):
        if self.closed:
            return
        # Refreshes run often and on their own, so only a failed one is kept as recent.
        self.activities.finish(self.scan_activity_id)
        self._scan_finished()
        self.scan_cooldown = SCAN_COOLDOWN
        unchanged = self.initialized and self.records == records
        self.initialized = True
        if not unchanged:
            self._replace(records)
            # Removed apps release their custom named icons without a restart.
            queue_icons = getattr(self.get_application(), "queue_icon_refresh", None)
            if queue_icons:
                queue_icons()
        count = self.filtered.get_n_items()
        self.summary.set_label(ngettext("%d application", "%d applications", count) % count)
        self.warnings = warnings
        self.banner.set_revealed(bool(warnings))
        self._monitor(roots, installations)
        if self.detail_app:
            match = next((r for r in records if r.key == self.detail_app.key), None)
            if match is None:
                self.detail_notice.set_title(_("This application is no longer in the inventory."))
                self.detail_notice.set_revealed(True)
                self.manage_button.set_sensitive(False)
                self.open_button.set_sensitive(False)
                self.appearance_group.set_actions_sensitive(False)
            else:
                if self.detail_app != match:
                    self.show_details(match, replace=True)
        self.updates_page.inventory_ready()
        self.self_update.inventory_ready()
        if self.refresh_pending:
            self.refresh_pending = False
            self._schedule_refresh()

    def _scan_failed(self, error):
        if self.closed:
            return
        self.activities.finish(
            self.scan_activity_id, Outcome.FAILED, _("Could Not Refresh App List"), str(error)
        )
        # A failed scan must not spend the cooldown a successful one earns.
        self._scan_finished()
        self.scan_cooldown = FAILED_SCAN_COOLDOWN
        self.updates_page.check_when_ready = False
        self.updates_page.status.set_label(_("Inventory could not be refreshed. Try again."))
        self.summary.set_label(_("Inventory could not be refreshed"))
        self.warnings = [error]
        self.banner.set_revealed(True)

    def _monitor(self, roots, installations):
        for root in roots:
            target = root if root.is_dir() else root.parent
            if str(target) in self.monitor_paths:
                continue
            try:
                monitor = Gio.File.new_for_path(str(target)).monitor_directory(
                    Gio.FileMonitorFlags.NONE, None
                )
                monitor.connect("changed", lambda *_: self._schedule_auto_refresh())
                self.monitors.append(monitor)
                self.monitor_paths.add(str(target))
            except GLib.Error:
                logging.getLogger(__name__).debug("Could not monitor an application directory")
        for path, installation in installations.items():
            key = "flatpak:" + path
            if key not in self.monitor_paths:
                try:
                    monitor = installation.create_monitor(None)
                    monitor.connect("changed", lambda *_: self._schedule_auto_refresh())
                    self.monitors.append(monitor)
                    self.monitor_paths.add(key)
                except GLib.Error:
                    pass

    def _schedule_refresh(self):
        if self.closed:
            return
        if self.refresh_source:
            GLib.source_remove(self.refresh_source)

        def run():
            self.refresh_source = 0
            self.refresh()
            return GLib.SOURCE_REMOVE

        self.refresh_source = GLib.timeout_add(750, run)

    def _schedule_auto_refresh(self):
        if self.closed or not self.settings.get_boolean("auto-refresh"):
            return
        self.last_change = time.monotonic()
        if self.auto_refresh_source:
            return

        def run():
            # Keep automatic requests separate from queued manual refreshes.
            if self.service.scanning or self.service.busy or self.operation_active:
                return GLib.SOURCE_CONTINUE
            now = time.monotonic()
            # Reading a package transaction halfway through would report a broken state.
            if self.last_change is not None and now - self.last_change < CHANGE_SETTLE_DELAY:
                return GLib.SOURCE_CONTINUE
            if (
                self.last_scan_finished is not None
                and now - self.last_scan_finished < self.scan_cooldown
            ):
                return GLib.SOURCE_CONTINUE
            self.auto_refresh_source = 0
            self.refresh()
            return GLib.SOURCE_REMOVE

        self.auto_refresh_source = GLib.timeout_add_seconds(AUTO_REFRESH_DELAY, run)

    def _auto_refresh_changed(self, *_):
        if self.auto_refresh_source:
            GLib.source_remove(self.auto_refresh_source)
            self.auto_refresh_source = 0
        if self.initialized:
            self._schedule_auto_refresh()

    def _activated(self, *_):
        if self.is_active() and self.initialized:
            self._schedule_auto_refresh()

    def _open_position(self, _view, position):
        if self.service.scanning and not self.initialized:
            self.toast(_("Installation details are still loading."))
            return
        obj = self.filtered.get_item(position)
        if obj:
            self.show_details(obj.record)

    def _property(self, group, title, value, path=False):
        if not value:
            return
        row = Adw.ActionRow(title=title, subtitle=value)
        row.set_subtitle_lines(3)
        copy = Gtk.Button(
            icon_name="housekeeper-edit-copy-symbolic",
            valign=Gtk.Align.CENTER,
            tooltip_text=_("Copy %s") % title,
        )
        copy.add_css_class("flat")
        copy.connect("clicked", lambda _b: self._copy(value))
        row.add_suffix(copy)
        if path and Path(value).exists():
            open_button = Gtk.Button(
                icon_name="housekeeper-folder-open-symbolic",
                valign=Gtk.Align.CENTER,
                tooltip_text=_("Open File Location"),
            )
            open_button.add_css_class("flat")
            open_button.connect("clicked", lambda _b: self.open_location(value))
            row.add_suffix(open_button)
        group.add(row)

    def show_details(self, app, replace=False):
        self.detail_app = app
        page = Adw.NavigationPage(title=app.name)
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())
        header = AppHeader(app.icon, app.name, f"{BADGES[app.source.value]} · {app.scope}")
        scroll, body = details_body(header)
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.detail_notice = Adw.Banner(title="")
        outer.append(self.detail_notice)
        outer.append(scroll)
        scroll.set_vexpand(True)
        toolbar.set_content(outer)
        page.set_child(toolbar)
        self.update_badge = Gtk.Image(
            icon_name="housekeeper-software-update-available-symbolic",
            pixel_size=16,
            halign=Gtk.Align.CENTER,
            valign=Gtk.Align.CENTER,
            tooltip_text=_("Update Available"),
        )
        self.update_badge.add_css_class("update-badge")
        self.update_badge.update_property([Gtk.AccessibleProperty.LABEL], [_("Update Available")])
        header.title_row.append(self.update_badge)
        self._refresh_update_badge()
        action_titles = {
            Action.UNINSTALL: _("Uninstall"),
            Action.TRASH: _("Move to Trash"),
            Action.CHROME: _("Manage in App"),
            Action.STEAM: _("Manage in Steam"),
            Action.INSTRUCTIONS: _("Manage"),
            Action.NONE: _("Manage"),
        }
        self.open_button = header.add_button(_("Open"))
        self.open_button.add_css_class("suggested-action")
        self.open_button.connect("clicked", lambda _b: self.open_app(app))
        self.manage_button = header.add_button(action_titles[app.action])
        if app.action in {Action.UNINSTALL, Action.TRASH}:
            self.manage_button.add_css_class("destructive-action")
        elif app.action in {Action.INSTRUCTIONS, Action.NONE}:
            self.manage_button.set_tooltip_text(_("Show Management Instructions"))
        self.manage_button.connect("clicked", lambda _b: self.manage(app))
        self.manage_button.set_sensitive(not self.operation_active)
        self.open_button.set_sensitive(not self.operation_active and bool(app.entries))
        # Removing, updating or re-iconing this app.
        self.detail_progress = ActivityProgress(
            self.activities,
            self.cancel_operation,
            lambda activity: activity.key == app.key,
            page,
        )
        header.add_progress(self.detail_progress)
        if app.status:
            status = Gtk.Label(label=app.status, wrap=True)
            status.add_css_class("dim-label")
            body.append(status)
        installation = Adw.PreferencesGroup(title=_("Installation"))
        self._property(installation, _("Source"), BADGES[app.source.value])
        self._property(installation, _("Version"), app.version or _("Unknown"))
        installed = Adw.ActionRow(
            title=_("Last Updated"), subtitle=last_updated_date(app, detailed=True)
        )
        installed.set_tooltip_text(
            _(
                "When the current version was installed or updated, according to package metadata or local deployment history."
            )
            if app.updated_at is not None
            else _(
                "No reliable update time is available. Package metadata or local history may be unavailable."
            )
        )
        installation.add(installed)
        self._property(installation, _("Scope"), app.scope)
        if app.scope == "Unknown":
            self._property(
                installation,
                _("Scope Details"),
                _("The installation scope could not be verified from its desktop entry."),
            )
        self._property(installation, _("Desktop Entry Scope"), app.metadata.get("entry_scope", ""))
        self._property(installation, _("Application or Package ID"), app.identity)
        self._property(installation, _("Origin"), app.origin)
        self._property(installation, _("Browser Profile"), app.metadata.get("profile", ""))
        body.append(installation)
        storage = Adw.PreferencesGroup(
            title=_("Storage"),
            description=_(
                "Software size covers the installed package or app file, excluding shared "
                "dependencies and runtimes."
            ),
        )
        software_size = Adw.ActionRow(title=_("Software Size"), subtitle=_("Calculating…"))
        storage.add(software_size)
        self.storage_group = storage
        self.software_size_row = software_size
        body.append(storage)

        def storage_ready(usage):
            if self.closed or self.detail_app is not app or self.storage_group is not storage:
                return
            software_size.set_subtitle(
                GLib.format_size(usage.software) if usage.software is not None else _("Unknown")
            )

        files = Adw.PreferencesGroup(title=_("File Locations"))
        self._property(files, _("Installation Location"), app.location, True)
        self._property(
            files, _("Browser Data Directory"), app.metadata.get("user_data_dir", ""), True
        )
        seen = set()
        for entry in app.entries:
            self._property(files, _("Desktop Entry"), str(entry.path), True)
            if entry.executable and entry.executable not in seen:
                self._property(
                    files,
                    _("Host Program") if app.source in {Source.WEB, Source.STEAM} else _("Program"),
                    entry.executable,
                    True,
                )
                seen.add(entry.executable)
                if entry.resolved_executable != entry.executable:
                    self._property(
                        files, _("Resolved Program Path"), entry.resolved_executable, True
                    )
        body.append(files)
        self.appearance_group = AppearanceGroup(self, app)
        advanced = Adw.PreferencesGroup()
        expander = Adw.ExpanderRow(title=_("Technical Details"))
        for entry in app.entries:
            row = Adw.ActionRow(
                title=entry.desktop_id, subtitle=entry.command or _("D-Bus activation")
            )
            row.set_subtitle_lines(0)
            expander.add_row(row)
        expander.add_row(self.appearance_group.icon_file)
        if app.attribution:
            row = Adw.ActionRow(
                title=_("Ownership"),
                subtitle=app.attribution.state.value
                + (": " + app.attribution.reason if app.attribution.reason else ""),
            )
            row.set_subtitle_lines(0)
            expander.add_row(row)
            for candidate in app.attribution.candidates:
                row = Adw.ActionRow(
                    title=candidate.instance.provider + ": " + candidate.identity,
                    subtitle=candidate.relationship.value + " · " + candidate.instance.context,
                )
                row.set_subtitle_lines(0)
                expander.add_row(row)
        advanced.add(expander)
        body.append(advanced)
        body.append(self.appearance_group)
        if replace:
            self.navigation.replace([*(self.detail_below or [self.overview_page]), page])
        else:
            stack = self.navigation.get_navigation_stack()
            self.detail_below = [stack.get_item(i) for i in range(stack.get_n_items())]
            self.navigation.push(page)
        self.detail_app = app
        page.connect("hidden", self._detail_hidden, app.key)
        self.service.measure_storage(app, storage_ready)

    def _detail_hidden(self, _page, key):
        if (
            self.detail_app
            and self.detail_app.key == key
            and self.detail_below
            and self.navigation.get_visible_page() is self.detail_below[-1]
        ):
            self.detail_app = None

    def _copy(self, value):
        self.get_clipboard().set(value)
        self.toast(_("Copied to Clipboard"))

    def choose_icon(self, app, entry):
        if self.operation_active or self.closed:
            return
        filters = Gio.ListStore.new(Gtk.FileFilter)
        images = Gtk.FileFilter(name=_("Images"))
        images.add_pixbuf_formats()
        filters.append(images)
        dialog = Gtk.FileDialog(title=_("Change Icon for %s") % app.name, filters=filters)

        def selected(chooser, result):
            try:
                file = chooser.open_finish(result)
            except GLib.Error as error:
                if not error.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                    self.message(_("Could Not Open Image"), str(error))
                return
            if self.closed:
                return
            path = file.get_path()
            if path is None:
                self.message(_("Could Not Open Image"), _("Choose a local image file."))
                return
            self.change_icon(app, entry, path)

        dialog.open(self, None, selected)

    def change_icon(self, app, entry, image):
        current = next((item for item in self.records if item.key == app.key), None)
        if current is None or entry not in current.entries:
            self.toast(_("The launcher has changed. Refresh the inventory and try again."))
            return
        if not self._begin_operation(current, "icon"):
            return
        # An icon save reports no progress, so Cancel is offered only while it is queued.
        self._start_task(_("Saving Application Icon"), detail="")

        def completed(_path):
            saved = _("Icon saved") if image else _("Original icon restored")
            self._end_operation(Outcome.SUCCESS, saved)
            notice = Adw.Toast(
                title=saved,
                button_label=_("Learn More"),
                timeout=8,
            )
            notice.connect(
                "button-clicked",
                lambda _toast: self.message(_("Refreshing Application Icons"), ICON_REFRESH_NOTICE),
            )
            self.toast_overlay.add_toast(notice)
            self.refresh()

        def failed(error):
            cancelled = self.cancel_requested
            if cancelled:
                self._end_operation(Outcome.CANCELLED, _("Icon Change Cancelled"))
                self.toast(_("Icon change cancelled."))
            else:
                self._end_operation(Outcome.FAILED, _("Could Not Change Icon"), str(error))
                self.message(_("Could Not Change Icon"), str(error))
            self.refresh()

        self.service.change_icon(current, entry, image, self._guard(completed), self._guard(failed))

    def open_location(self, value):
        file = Gio.File.new_for_path(value)
        if not file.query_exists(None):
            self.message(
                _("Location Unavailable"), _("This file no longer exists. Refresh the inventory.")
            )
            return
        try:
            Gtk.FileLauncher.new(file).open_containing_folder(self, None, self._location_opened)
        except GLib.Error as error:
            self.message(_("Could Not Open Location"), str(error))

    def _location_opened(self, launcher, result):
        try:
            launcher.open_containing_folder_finish(result)
        except GLib.Error as error:
            self.message(_("Could Not Open Location"), str(error))

    def open_app(self, app):
        if self.closed or self.operation_active:
            return
        current = next((item for item in self.records if item.key == app.key), None)
        if current is None:
            self.message(
                _("Could Not Open App"), _("This application is no longer in the inventory.")
            )
            return
        entries = list({entry.path: entry for entry in current.entries}.values())
        if not entries:
            self.message(_("Could Not Open App"), _("No desktop launcher is available."))
        elif len(entries) == 1:
            self._launch_entry(current, entries[0])
        else:
            chooser = Gtk.DropDown.new_from_strings(
                [f"{entry.name} — {entry.desktop_id}" for entry in entries]
            )
            dialog = Adw.MessageDialog(
                transient_for=self,
                heading=_("Choose a Launcher"),
                body=_("This application has multiple desktop launchers."),
                extra_child=chooser,
            )
            dialog.add_response("cancel", _("Cancel"))
            dialog.add_response("open", _("Open"))
            dialog.set_response_appearance("open", Adw.ResponseAppearance.SUGGESTED)
            dialog.set_default_response("open")
            dialog.set_close_response("cancel")
            dialog.connect(
                "response",
                lambda _dialog, response: (
                    self._launch_entry(current, entries[chooser.get_selected()])
                    if response == "open"
                    else None
                ),
            )
            dialog.present()

    def _launch_entry(self, app, entry):
        if self.closed or self.operation_active:
            return
        current = next((item for item in self.records if item.key == app.key), None)
        if current is None or entry not in current.entries:
            self.message(
                _("Could Not Open App"),
                _("The launcher has changed. Refresh the inventory and try again."),
            )
            return
        try:
            info = Gio.DesktopAppInfo.new_from_filename(str(entry.path))
            if info is None:
                self.message(
                    _("Could Not Open App"), _("The desktop launcher is missing or invalid.")
                )
                return
            context = self.get_display().get_app_launch_context()
            info.launch([], context)
        except GLib.Error as error:
            self.message(_("Could Not Open App"), str(error))

    def manage(self, app):
        if self.operation_active:
            return
        if app.action in {Action.UNINSTALL, Action.TRASH}:
            if not self._begin_operation(app, "remove"):
                return
            self._start_task(_("Preparing a removal preview"))
            self.service.prepare(
                app,
                self._guard(lambda plan: self._confirm(app, plan)),
                self._guard(self._preview_failed),
            )
        elif app.action == Action.CHROME:
            try:
                Gio.Subprocess.new(list(app.management), Gio.SubprocessFlags.NONE)
                self.toast(_("In the web app, open the top-right menu and choose Uninstall."))
            except GLib.Error as error:
                self.message(_("Could Not Open Web App"), str(error))
        elif app.action == Action.STEAM:
            Gtk.UriLauncher.new(app.management[0]).launch(self, None, self._uri_opened)
            self.toast(_("In Steam, select the game, then Manage → Uninstall."))
        else:
            instructions = app.metadata.get("management_reason", "")
            if app.provider == "firefoxpwa":
                instructions = _(
                    "Open your browser's PWAsForFirefox extension, find this app, "
                    "and use its remove action. Housekeeper keeps browser profiles intact."
                )
            self.message(
                _("Management Instructions"),
                instructions
                or _(
                    "Review the publisher's uninstall instructions and the file locations shown here."
                ),
                help_url="https://pwasforfirefox.filips.si/user-guide/console/"
                if app.provider == "firefoxpwa"
                else None,
                command=app.metadata.get("management_command", ""),
            )

    def _begin_operation(self, app, kind, notify=None, subject=None):
        if self.closed:
            return False
        if self.operation_active or self.service.busy:
            # A modal caller passes its own reporter; a toast would be hidden behind it.
            (notify or self.toast)(_("Wait for the current operation to finish."))
            return False
        self.operation_active = True
        self.cancel_requested = False
        self.operation_kind = kind
        self.operation_key = app.key if app is not None else kind
        self.operation_serial += 1
        titles = {
            "install": _("Installing"),
            "remove": _("Preparing Removal"),
            "update": _("Checking for Updates"),
            "icon": _("Saving Application Icon"),
            "sources": _("Saving Software Sources"),
            "self-update": _("Updating Housekeeper"),
        }
        self.activity_id = self.activities.start(
            kind,
            titles.get(kind, _("Working")),
            (app.name if app is not None else "") if subject is None else subject,
            self.operation_key,
        )
        if self.detail_app:
            self.manage_button.set_sensitive(False)
            self.open_button.set_sensitive(False)
            self.appearance_group.set_actions_sensitive(False)
        self.self_update.sync_sensitive()
        return True

    def _guard(self, callback):
        serial, key = self.operation_serial, self.operation_key

        def guarded(*args):
            if (
                not self.closed
                and self.operation_active
                and self.operation_serial == serial
                and self.operation_key == key
            ):
                callback(*args)

        return guarded

    def _end_operation(self, outcome=None, title="", detail=""):
        """Release the window; an outcome keeps the operation in recent activity."""
        if self.operation_timeout is not None:
            # A manager can complete an already committed write despite cancellation.
            if outcome == Outcome.SUCCESS:
                self.operation_timeout.clear()
            else:
                self.operation_timeout.stop()
            self.operation_timeout = None
        self.activities.finish(self.activity_id, outcome, title, detail)
        self.activity_id = None
        self.operation_active = False
        self.operation_serial += 1
        pending = self.updates_page.inventory_pending
        self.confirm_dialog = None
        self.updates_page._selection_changed()
        self.self_update.sync_sensitive()
        if self.detail_app:
            available = any(app.key == self.detail_app.key for app in self.records)
            self.manage_button.set_sensitive(available)
            self.open_button.set_sensitive(available and bool(self.detail_app.entries))
            self.appearance_group.set_actions_sensitive(available)
        if pending:
            self.updates_page.inventory_ready()
        if self.refresh_pending:
            self._schedule_refresh()

    def _refresh_update_badge(self):
        app = self.detail_app
        if app is None:
            return
        available = app.update_action == UpdateAction.CHECK and any(
            installation_key(item.app) == installation_key(app) for item in self.updates_page.items
        )
        own = self.self_update.item
        available = available or (own is not None and own.app.key == app.key)
        self.update_badge.set_visible(available)

    def check_update(self, app):
        if self.operation_active:
            return
        if app.update_action != UpdateAction.CHECK:
            self.message(_("Update Instructions"), update_instructions(app))
            return
        if not self._begin_operation(app, "update"):
            return
        self._start_task(_("Checking Updates for %s") % app.name, deferred_cancel=True)
        self.service.prepare_update(
            app,
            self._guard(self._progress),
            self._guard(lambda result: self._update_checked(app, result)),
            self._guard(lambda error: self._update_failed(app, error)),
        )

    def _update_checked(self, app, result):
        if result.state == UpdateState.CURRENT:
            self._end_operation(Outcome.SUCCESS, _("No Updates Available"))
            self.announce(
                Outcome.SUCCESS,
                _("No Updates Available"),
                _("No updates are available from the configured software sources."),
                app.name,
            )
        elif result.plan is not None:
            self._confirm(app, result.plan, update=True)
        else:
            self._update_failed(
                app, _("The application manager did not provide an update preview.")
            )

    def _update_failed(self, app, error):
        if isinstance(error, OperationCancelled):
            self._end_operation(Outcome.CANCELLED, _("Update Check Cancelled"), str(error))
            self.announce(Outcome.CANCELLED, _("Update Check Cancelled"), str(error), app.name)
        else:
            self._end_operation(Outcome.FAILED, _("Update Unavailable"), str(error))
            self.message(_("Update Unavailable"), str(error) + "\n\n" + update_instructions(app))

    def _uri_opened(self, launcher, result):
        try:
            launcher.launch_finish(result)
        except GLib.Error as error:
            self.message(_("Could Not Open Manager"), str(error))

    def _preview_failed(self, error):
        if self.closed:
            return
        if isinstance(error, OperationCancelled):
            self._end_operation(Outcome.CANCELLED, _("Removal Cancelled"), str(error))
            self.announce(Outcome.CANCELLED, _("Removal Cancelled"), str(error))
            return
        self._end_operation(Outcome.FAILED, _("Removal Unavailable"), str(error))
        error = str(error)
        if self.detail_app and self.detail_app.provider == "rpm":
            package = self.detail_app.metadata.get("name")
            if package:
                error += "\n\n" + _("Review this package in a terminal:") + "\n\n"
                error += "sudo dnf remove -- " + shlex.quote(package)
        self.message(_("Removal Unavailable"), error)
        if self.refresh_pending:
            self._schedule_refresh()

    def _confirm(self, app, plan, update=False):
        if self.closed:
            return
        dialog = Adw.MessageDialog(
            transient_for=self,
            heading=(_("Update %s?") if update else _("Remove %s?")) % app.name,
            body="" if update else plan.message,
            modal=True,
        )
        self.confirm_dialog = dialog
        keep_data = None
        shown = None
        if update:
            names = grouped_names(self.records, app)
            shown = configure_update_confirmation(
                dialog, (UpdateItem(app, plan, names),), self.service.check_running
            )
        else:
            content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
            if plan.provider == "flatpak":
                group = Adw.PreferencesGroup()
                keep_data = Adw.SwitchRow(
                    title=_("Keep User Data"),
                    subtitle=_(
                        "Turn off to permanently delete this app's Flatpak data and reset "
                        "permissions for all installations and branches. Other files are kept."
                    ),
                    active=True,
                )
                group.add(keep_data)
                content.append(group)
            if details := removal_details(app, plan):
                content.append(DetailsDisclosure(details_label(details)))
            if content.get_first_child() is not None:
                dialog.set_extra_child(content)
        dialog.add_response("cancel", _("Cancel"))
        response_id = "update" if update else "remove"
        dialog.add_response(
            response_id,
            _("Update")
            if update
            else (_("Move to Trash") if app.action == Action.TRASH else _("Uninstall")),
        )
        dialog.set_response_appearance(
            response_id,
            Adw.ResponseAppearance.SUGGESTED if update else Adw.ResponseAppearance.DESTRUCTIVE,
        )
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def response(_dialog, result):
            self.confirm_dialog = None
            if result == response_id:
                if shown is not None:
                    # Confirm the running programs the dialog showed last.
                    selected_plan = shown()[0].plan
                elif keep_data is not None:
                    selected_plan = replace(plan, delete_user_data=not keep_data.get_active())
                else:
                    selected_plan = plan
                self._execute(app, selected_plan, update=update)
            else:
                self._end_operation()

        dialog.connect("response", self._guard(response))
        dialog.present()

    def _execute(self, app, plan, update=False):
        if not self.operation_active and not self._begin_operation(
            app, "update" if update else "remove"
        ):
            return
        self._start_task((_("Updating %s") if update else _("Removing %s")) % app.name)
        execute = self.service.execute_update if update else self.service.execute
        execute(app, plan, self._guard(self._progress), self._guard(self._operation_finished))

    def _start_task(self, title, *, deferred_cancel=False, detail=None, request_timeout=None):
        """Name the running operation; its progress shows in Activity and on its page."""
        # Checks accept a cancellation request even if the current backend phase
        # must finish first; other work can be withdrawn while it waits for a scan.
        self.task_deferred_cancel = deferred_cancel
        queued = self.service.scanning
        self.operation_timeout = request_timeout
        if request_timeout is not None:
            request_timeout.clear()
            if not queued:
                request_timeout.reset()
        if queued:
            detail = _("Waiting for the application inventory")
        elif detail is None:
            detail = _("Waiting for the application manager")
        self.activities.update(
            self.activity_id,
            title=title,
            detail=detail,
            fraction=None,
            cancellable=(
                deferred_cancel
                or queued
                or self.operation_kind == "install"
                or self.updates_page.executing
            )
            and not self.cancel_requested,
        )

    def _request_timed_out(self):
        activity = self.activities.get(self.activity_id)
        if activity is None or self.cancel_requested:
            return
        self.activities.update(self.activity_id, timed_out=True)
        if activity.cancellable:
            self.cancel_operation()
        elif self.updates_page.executing:
            # Let an uninterruptible write finish, but don't start the next update.
            self.service.cancel_remaining_updates()

    def cancel_operation(self):
        activity = self.activities.get(self.activity_id)
        if (
            not self.operation_active
            or self.cancel_requested
            or activity is None
            or not activity.cancellable
        ):
            return
        self._request_cancel()

    def _request_cancel(self):
        self.cancel_requested = True
        if self.operation_timeout is not None:
            self.operation_timeout.stop()
        self.activities.update(self.activity_id, detail=_("Cancelling…"), cancellable=False)
        self.service.cancel()

    def _progress(self, message, fraction, can_cancel):
        if self.cancel_requested:
            return  # Ignore progress already queued before the cancellation request.
        if self.operation_timeout is not None:
            if self.operation_timeout.timed_out:
                if can_cancel:
                    self._request_cancel()
                return
            self.operation_timeout.reset((message, fraction))
        summary = message.partition("\n")[0]
        self.activities.update(
            self.activity_id,
            detail=summary,
            fraction=fraction,
            cancellable=self.task_deferred_cancel or can_cancel,
        )

    def _operation_finished(self, result):
        activity = self.activities.get(self.activity_id)
        if activity and activity.timed_out and result.outcome == Outcome.CANCELLED:
            # No changes were committed. Keep the cached updates and avoid starting
            # an inventory spinner immediately after the timeout stopped the download.
            self._end_operation(
                Outcome.CANCELLED, _("Operation Cancelled"), _("Request timed out.")
            )
            return
        update = self.operation_kind == "update"
        # Record what this operation changed before releasing the page, so a scan that
        # finished mid-operation is reconciled against it rather than against nothing.
        if update:
            if result.outcome == Outcome.SUCCESS:
                self.updates_page.updates_completed((self.operation_key,))
        else:
            self.updates_page.invalidate()
        complete, failed = {
            "install": (_("Installation Complete"), _("Installation Failed")),
            "update": (_("Update Complete"), _("Update Failed")),
        }.get(self.operation_kind, (_("Removal Complete"), _("Removal Failed")))
        title = {
            Outcome.SUCCESS: complete,
            Outcome.PARTIAL: _("Partially Completed"),
            Outcome.CANCELLED: _("Operation Cancelled"),
            Outcome.FAILED: failed,
        }[result.outcome]
        subject = activity.subject if activity else ""
        self._end_operation(result.outcome, title, result.message)
        if self.operation_kind == "install" and result.outcome == Outcome.SUCCESS:
            self.install_page.installed()
        body = result.message
        if result.completed:
            body += "\n\n" + _("Completed:") + "\n" + "\n".join(result.completed)
        if result.errors:
            body += "\n\n" + "\n".join(result.errors)
        if result.restart_hint:
            body += "\n\n" + result.restart_hint
        if update and result.outcome == Outcome.FAILED and self.detail_app:
            body += "\n\n" + update_instructions(self.detail_app)
        self.announce(result.outcome, title, body, subject)
        self.refresh()

    def message(self, heading, body, help_url=None, command=None):
        dialog = Adw.MessageDialog(transient_for=self, heading=heading, body=body)
        if command:
            row = Gtk.Box(spacing=8)
            entry = Gtk.Entry(
                text=command, editable=False, hexpand=True, width_chars=min(len(command), 36)
            )
            entry.add_css_class("monospace")
            entry.update_property([Gtk.AccessibleProperty.LABEL], [_("Command")])
            row.append(entry)
            copy = Gtk.Button(
                icon_name="housekeeper-edit-copy-symbolic", tooltip_text=_("Copy Command")
            )

            def copy_command(button):
                self._copy(command)
                button.set_icon_name("housekeeper-object-select-symbolic")
                button.set_tooltip_text(_("Copied"))

            copy.connect("clicked", copy_command)
            row.append(copy)
            dialog.set_extra_child(row)
        dialog.add_response("close", _("Close"))
        dialog.set_close_response("close")
        if help_url:
            dialog.add_response("help", _("Open Management Guide"))
            dialog.connect(
                "response",
                lambda _d, response: (
                    Gtk.UriLauncher.new(help_url).launch(self, None, self._uri_opened)
                    if response == "help"
                    else None
                ),
            )
        dialog.present()

    def toast(self, text):
        self.toast_overlay.add_toast(Adw.Toast(title=text, timeout=5))

    def open_install_file(self, path):
        """Show the install page for a file opened with Housekeeper."""
        self._page_activated(self.pages_sidebar, self.install_row)
        if not path:
            self.toast(_("Choose a local file."))
            return
        self.install_page.open_file(path)

    def announce(self, outcome, title, body, subject=""):
        """Report finished work; only results that need attention interrupt with a dialog."""
        if outcome in {Outcome.FAILED, Outcome.PARTIAL}:
            self.message(title, body)
            return
        # Work runs in the background, so name what finished.
        text = _("%(title)s · %(subject)s") % {"title": title, "subject": subject}
        toast = Adw.Toast(title=GLib.markup_escape_text(text if subject else title), timeout=5)
        if body:
            toast.set_button_label(_("Details"))
            toast.connect("button-clicked", lambda _toast: self.message(title, body))
        self.toast_overlay.add_toast(toast)

    def preferences(self, page_name=None, import_file=None):
        from housekeeper.ui.repositories import SoftwareSourcesPage

        window = Adw.PreferencesWindow(transient_for=self, modal=True, title=_("Preferences"))
        page = Adw.PreferencesPage(
            title=_("General"), icon_name="housekeeper-preferences-system-symbolic", name="general"
        )
        group = Adw.PreferencesGroup(title=_("Application Inventory"))
        row = Adw.SwitchRow(
            title=_("Automatically Refresh App List"),
            subtitle=_("Refresh after returning or app changes, at most once every 5 minutes."),
        )
        self.settings.bind("auto-refresh", row, "active", Gio.SettingsBindFlags.DEFAULT)
        group.add(row)
        row = Adw.SwitchRow(
            title=_("Show Hidden and Auxiliary Entries"),
            subtitle=_("Include entries normally omitted by the desktop launcher."),
        )
        self.settings.bind("show-hidden", row, "active", Gio.SettingsBindFlags.DEFAULT)
        group.add(row)
        page.add(group)
        updates = Adw.PreferencesGroup(
            title=_("Update Checks"),
            description=_("You can always check manually on the Updates page."),
        )

        def choice(key, title, choices):
            values, titles = zip(*choices, strict=True)
            row = Adw.ComboRow(title=title, model=Gtk.StringList.new(titles))
            row.set_selected(values.index(self.settings.get_string(key)))
            row.connect(
                "notify::selected",
                lambda row, _pspec: self.settings.set_string(key, values[row.get_selected()]),
            )
            updates.add(row)
            return row

        mode = choice(
            "update-check-mode",
            _("Check for Updates"),
            (
                ("on-startup", _("On App Launch")),
                ("on-entry", _("When Opening Updates")),
                ("manual", _("Manually Only")),
            ),
        )
        interval = choice(
            "update-check-interval",
            _("Check Interval"),
            (("daily", _("Every Day")), ("weekly", _("Every Week"))),
        )
        interval.set_subtitle(_("Reuse recent results until this interval has passed."))

        def sync_interval(*_args):
            interval.set_sensitive(self.settings.get_string("update-check-mode") != "manual")

        mode.connect("notify::selected", sync_interval)
        sync_interval()
        page.add(updates)
        updating = Adw.PreferencesGroup(title=_("Updating Apps"))
        row = Adw.ComboRow(
            title=_("Parallel Downloads"),
            subtitle=_(
                "System package apps that download at once, then install one at a time. "
                "Flatpak apps download one at a time."
            ),
            model=Gtk.StringList.new(["1", "2", "3"]),
        )
        row.set_selected(self.settings.get_int("update-parallel-downloads") - 1)
        row.connect(
            "notify::selected",
            lambda row, _pspec: self.settings.set_int(
                "update-parallel-downloads", row.get_selected() + 1
            ),
        )
        updating.add(row)
        page.add(updating)
        installing = Adw.PreferencesGroup(title=_("Installing Apps"))
        preferences = ("flatpak", "native", "snap")
        row = Adw.ComboRow(
            title=_("Preferred Source"),
            subtitle=_("Offered first when several sources have the same app."),
            model=Gtk.StringList.new(
                [_("Flatpak"), self.sources[self.native_source][0], _("Snap")]
            ),
        )
        row.set_selected(preferences.index(self.settings.get_string("install-source-preference")))
        row.connect(
            "notify::selected",
            lambda row, _pspec: self.settings.set_string(
                "install-source-preference", preferences[row.get_selected()]
            ),
        )
        installing.add(row)
        row = Adw.SwitchRow(
            title=_("Allow Unverified Packages"),
            subtitle=_(
                "Start package files with Allow Unverified Package on. Each install still "
                "asks for administrator authorization."
            ),
        )
        self.settings.bind("install-allow-unverified", row, "active", Gio.SettingsBindFlags.DEFAULT)
        installing.add(row)
        row = Adw.SwitchRow(
            title=_("Move Installed Files to Trash"),
            subtitle=_(
                "After a package, Flatpak or AppImage file installs, move the file you "
                "opened to the Trash."
            ),
        )
        self.settings.bind("install-trash-file", row, "active", Gio.SettingsBindFlags.DEFAULT)
        installing.add(row)
        page.add(installing)
        network = Adw.PreferencesGroup(title=_("Network"))
        timeout = Adw.SpinRow.new_with_range(1, 600, 1)
        timeout.set_title(_("Request Timeout (seconds)"))
        timeout.set_subtitle(
            _("Cancel stalled searches, installations and updates when it is safe to stop.")
        )
        self.settings.bind("request-timeout", timeout, "value", Gio.SettingsBindFlags.DEFAULT)
        network.add(timeout)
        page.add(network)
        window.add(page)
        window.sources_page = SoftwareSourcesPage(self, window)
        window.add(window.sources_page)
        if page_name:
            window.set_visible_page_name(page_name)
        if import_file:
            window.sources_page.import_file(import_file)
        window.present()

    def about(self):
        Adw.AboutWindow(
            transient_for=self,
            modal=True,
            application_name="Housekeeper",
            application_icon=APP_ID,
            version=VERSION,
            developer_name="Yuelin Xin",
            developers=["Yuelin Xin"],
            copyright="© 2026 Yuelin Xin",
            license_type=Gtk.License.MIT_X11,
            comments=_(
                "Understand where your applications come from and manage them with confidence."
            ),
            website="https://github.com/yuelinxin/housekeeper",
            issue_url="https://github.com/yuelinxin/housekeeper/issues",
        ).present()

    def restart(self):
        """Close and start again, so an updated Housekeeper runs its new code."""
        application = self.get_application()
        application.restart_requested = True
        self.close()
        if self.closed:
            # Preferences or About must not keep the old version running.
            application.quit()
        else:
            application.restart_requested = False

    def _close(self, _window):
        if self.operation_active or self.service.busy:
            self.toast(_("Wait for the current operation, or cancel it when available."))
            return True
        self.settings.set_boolean("maximized", self.is_maximized())
        if not self.is_maximized():
            self.settings.set_int("window-width", max(360, min(10000, self.get_width())))
            self.settings.set_int("window-height", max(420, min(10000, self.get_height())))
        self.closed = True
        self.install_page.close()
        if self.auto_refresh_source:
            GLib.source_remove(self.auto_refresh_source)
            self.auto_refresh_source = 0
        for monitor in self.monitors:
            monitor.cancel()
        if self.refresh_source:
            GLib.source_remove(self.refresh_source)
        self.service.close()
        return False
