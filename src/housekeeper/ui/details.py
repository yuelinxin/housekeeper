"""Shared layout for installed apps and installation previews."""

from gi.repository import Adw, GObject, Gtk, Pango

from housekeeper.ui.icons import icon_image


def details_body(header):
    """Keep the header and the groups below it in the same scrollable column."""
    body = Gtk.Box(
        orientation=Gtk.Orientation.VERTICAL,
        spacing=24,
        margin_top=28,
        margin_bottom=32,
        margin_start=24,
        margin_end=24,
    )
    body.append(header)
    scroll = Gtk.ScrolledWindow(
        hscrollbar_policy=Gtk.PolicyType.NEVER,
        child=Adw.Clamp(maximum_size=720, tightening_threshold=500, child=body),
    )
    # Respond to the page width, which can be narrower than the window with a sidebar.
    page = Adw.BreakpointBin(child=scroll, width_request=280, height_request=120)
    compact = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 540sp"))
    compact.add_setter(header.icon, "pixel-size", 48)
    compact.add_setter(header, "column-spacing", 10)
    compact.add_setter(header.controls, "spacing", 8)
    compact.add_setter(
        header, "css-classes", GObject.Value(GObject.TYPE_STRV, ["compact-app-header"])
    )
    page.add_breakpoint(compact)
    return page, body


class AppHeader(Gtk.Grid):
    """Center the icon, app information and buttons on a single row."""

    def __init__(self, icon, title="", summary=""):
        super().__init__(column_spacing=20, row_spacing=12)
        self.icon = icon_image(icon, 96)
        self.icon.set_valign(Gtk.Align.CENTER)
        self.attach(self.icon, 0, 0, 1, 1)

        self.info = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True, valign=Gtk.Align.CENTER
        )
        self.attach(self.info, 1, 0, 1, 1)
        self.title_row = Gtk.Box(spacing=8)
        self.heading = Gtk.Label(label=title, xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.heading.add_css_class("title-1")
        self.heading.bind_property(
            "label", self.heading, "tooltip-text", GObject.BindingFlags.SYNC_CREATE
        )
        self.title_row.append(self.heading)
        self.info.append(self.title_row)
        self.summary = Gtk.Label(
            label=summary,
            xalign=0,
            wrap=True,
            wrap_mode=Pango.WrapMode.WORD_CHAR,
            ellipsize=Pango.EllipsizeMode.END,
            lines=2,
            visible=bool(summary),
        )
        self.summary.add_css_class("dim-label")
        self.summary.bind_property(
            "label", self.summary, "tooltip-text", GObject.BindingFlags.SYNC_CREATE
        )
        self.info.append(self.summary)
        self.controls = Gtk.Box(spacing=12, halign=Gtk.Align.END, valign=Gtk.Align.CENTER)
        self.attach(self.controls, 2, 0, 1, 1)

    def add_install_progress(self, progress, install_button):
        """Use the summary and action slots so the header stays on one row."""
        self.info.append(progress)
        self.controls.append(progress.cancel)

        def sync(*_args):
            installing = progress.get_visible()
            self.summary.set_visible(not installing and bool(self.summary.get_label()))
            install_button.set_visible(not installing)
            progress.cancel.set_visible(installing)

        progress.connect("notify::visible", sync)
        self.summary.connect("notify::label", sync)
        sync()

    def add_progress(self, progress):
        # Running work must not shift the actions out of line with the app name.
        self.attach(progress, 1, 1, 2, 1)

    def add_button(self, title, *, split=False):
        widget = Adw.SplitButton if split else Gtk.Button
        button = widget(label=title, valign=Gtk.Align.CENTER)
        button.add_css_class("pill")
        self.controls.append(button)
        return button
