"""Swipeable install previews and their larger, keyboard-accessible view."""

from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from housekeeper.i18n import _
from housekeeper.ui.activity import spinner


class ScreenshotView(Gtk.Box):
    def __init__(self, enlarge=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.enlarge = enlarge
        self.frame = Gtk.Overlay(overflow=Gtk.Overflow.HIDDEN)
        self.frame.add_css_class("screenshot-frame")
        self.append(self.frame)
        # The pictures' intrinsic sizes must not dictate the page's width or height.
        self.carousel = Adw.Carousel(allow_scroll_wheel=False, reveal_duration=0, spacing=12)
        self.frame.add_overlay(self.carousel)
        self.previous = self._arrow(
            "housekeeper-go-previous-symbolic", _("Previous Screenshot"), -1
        )
        self.next = self._arrow("housekeeper-go-next-symbolic", _("Next Screenshot"), 1)
        self.dots = Adw.CarouselIndicatorDots(carousel=self.carousel, visible=False)
        self.append(self.dots)
        self.carousel.connect(
            "page-changed", lambda carousel, _i: carousel.get_ancestor(ScreenshotView)._controls()
        )
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", lambda controller, *args: controller.get_widget()._key(*args))
        self.add_controller(keys)
        # Release the textures as soon as the page or the larger window goes away.
        self.connect("unrealize", lambda view: view.clear())

    def clear(self):
        while self.carousel.get_n_pages():
            self.carousel.remove(self.carousel.get_nth_page(0))
        self._controls()

    def _arrow(self, icon, label, step):
        button = Gtk.Button(
            icon_name=icon,
            tooltip_text=label,
            valign=Gtk.Align.CENTER,
            halign=Gtk.Align.START if step < 0 else Gtk.Align.END,
            margin_start=12,
            margin_end=12,
            visible=False,
        )
        button.add_css_class("circular")
        button.add_css_class("osd")
        button.connect("clicked", lambda b: b.get_ancestor(ScreenshotView)._move(step))
        self.frame.add_overlay(button)
        return button

    def _key(self, key, _code, state):
        if state & Gtk.accelerator_get_default_mod_mask() or key not in (
            Gdk.KEY_Left,
            Gdk.KEY_Right,
        ):
            return False
        rtl = self.get_direction() == Gtk.TextDirection.RTL
        self._move(1 if (key == Gdk.KEY_Right) != rtl else -1)
        return True

    def _move(self, step):
        index = round(self.carousel.get_position()) + step
        if 0 <= index < self.carousel.get_n_pages():
            self.carousel.scroll_to(self.carousel.get_nth_page(index), True)

    def _controls(self):
        index = round(self.carousel.get_position())
        count = self.carousel.get_n_pages()
        self.previous.set_visible(count > 1 and index > 0)
        self.next.set_visible(index + 1 < count)
        self.dots.set_visible(count > 1)

    def add_image(self, texture, caption):
        picture = Gtk.Picture(
            paintable=texture,
            hexpand=True,
            content_fit=Gtk.ContentFit.CONTAIN,
            can_shrink=True,
            alternative_text=caption or _("Application Screenshot"),
        )
        if self.enlarge:
            button = Gtk.Button(
                child=picture, hexpand=True, has_frame=False, tooltip_text=_("Enlarge Screenshot")
            )
            button.add_css_class("preview")
            button.set_cursor_from_name("zoom-in")
            button.connect("clicked", self.enlarge)
            self.carousel.append(button)
        else:
            self.carousel.append(picture)
        self._controls()


class ScreenshotGallery(ScreenshotView):
    """Load one image at a time while the selected source is on screen."""

    def __init__(self, service):
        super().__init__(self._enlarge)
        self.add_css_class("screenshot-gallery")
        self.set_visible(False)
        self.service = service
        self.screenshots = ()
        self.index = 0
        self.pending = None
        self.viewer = None
        self.spinner = spinner(
            width_request=32, height_request=32, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER
        )
        self.spinner.update_property([Gtk.AccessibleProperty.LABEL], [_("Loading Screenshots")])
        self.frame.add_overlay(self.spinner)
        # Navigation can briefly map the page twice while pushing it.
        self.connect("map", lambda gallery: GLib.idle_add(gallery._load_next))
        self.connect("unmap", lambda gallery: gallery._stop())

    def _stop(self):
        if self.pending:
            self.pending.cancel()
            self.pending = None

    def clear(self):
        self._stop()
        self.index = 0
        self.spinner.set_visible(True)
        super().clear()

    def set_screenshots(self, screenshots):
        if screenshots == self.screenshots:
            return
        self.clear()
        self.screenshots = screenshots
        self.set_visible(bool(screenshots))
        self._load_next()

    def _load_next(self):
        if self.pending or not self.get_mapped():
            return
        if self.index == len(self.screenshots):
            self.set_visible(self.carousel.get_n_pages() > 0)
            return
        shot = self.screenshots[self.index]
        self.pending = Gio.Cancellable()

        def loaded(image):
            self.pending = None
            self.index += 1
            if image is not None:
                self.spinner.set_visible(False)
                texture = Gdk.Texture.new_for_pixbuf(image)
                self.add_image(texture, shot.caption)
                if self.viewer:
                    self.viewer.add_image(texture, shot.caption)
            self._load_next()

        self.service.load_screenshot(shot.url, self.pending, loaded)

    def _enlarge(self, button):
        window = Adw.Window(
            transient_for=self.get_root(),
            modal=True,
            destroy_with_parent=True,
            title=_("Screenshots"),
            default_width=1100,
            default_height=760,
        )
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())
        window.set_content(toolbar)
        self.viewer = view = ScreenshotView()
        view.frame.set_vexpand(True)
        view.set_focusable(True)
        view.set_margin_bottom(12)
        toolbar.set_content(view)
        for index in range(self.carousel.get_n_pages()):
            page = self.carousel.get_nth_page(index)
            picture = page.get_child()
            view.add_image(picture.get_paintable(), picture.get_alternative_text())
            if page == button:
                view.carousel.scroll_to(view.carousel.get_nth_page(index), False)

        def close(_window):
            index = round(view.carousel.get_position())
            if index < self.carousel.get_n_pages():
                self.carousel.scroll_to(self.carousel.get_nth_page(index), False)
            self.viewer = None

        def close_on_escape(keys, key, _code, _state):
            if key != Gdk.KEY_Escape:
                return False
            keys.get_widget().close()
            return True

        window.connect("unmap", close)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", close_on_escape)
        window.add_controller(keys)
        window.present()
        view.grab_focus()
