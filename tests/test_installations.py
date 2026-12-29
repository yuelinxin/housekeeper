"""Installation inputs, desktop integration and exact package targets; no host changes."""

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from appimage_fixture import image_bytes
from gi.repository import Gio, GLib

from housekeeper.appearance import can_reset_icon, save_icon
from housekeeper.discovery import scan_entries
from housekeeper.identity import classify
from housekeeper.installations import (
    InstallCandidate,
    Installer,
    InstallRequest,
    LocalPackage,
    normalize_url,
    ranked_matches,
)
from housekeeper.models import Action, ManagementError, OperationCancelled, Outcome, Source
from housekeeper.providers import install as backend
from housekeeper.screenshots import Screenshot
from housekeeper.services import collect


@pytest.fixture(autouse=True)
def forget_catalogues():
    backend.forget_remote_refs()
    backend.forget_native_apps()
    yield
    backend.forget_remote_refs()
    backend.forget_native_apps()


@pytest.fixture
def local_install(tmp_path, monkeypatch):
    monkeypatch.setattr("housekeeper.installations.website_icon", lambda *_: "web-browser")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    browser_dir = tmp_path / "browsers"
    browser_dir.mkdir()
    for name in ("google-chrome-stable", "chromium"):
        browser = browser_dir / name
        browser.write_text("#!/bin/sh\nexit 0\n")
        browser.chmod(0o755)
    monkeypatch.setattr(
        "housekeeper.installations.shutil",
        # Keep the browser fixture local: ownership checks still need the real
        # shutil.which to find dpkg-query on Debian and Ubuntu.
        NS(which=lambda name: str(browser_dir / name) if (browser_dir / name).exists() else None),
    )
    return tmp_path, Installer()


def test_pacman_install_never_starts_an_implicit_system_upgrade(monkeypatch):
    client = Mock()
    monkeypatch.setattr(backend, "package_client", client)
    candidate = InstallCandidate("pacman", "example", "example;1.0;any;extra", "Example")
    with pytest.raises(ManagementError, match="sudo pacman -Syu PACKAGE"):
        Installer().install(InstallRequest("pacman", candidate=candidate), lambda *_: None)
    client.assert_not_called()


def test_web_url_default_name_and_inventory_classification(local_install):
    root, installer = local_install
    result = installer.install(InstallRequest("web", "example.org/notes"), lambda *_: None)
    assert result.outcome == Outcome.SUCCESS
    entries, warnings = scan_entries([root / "data/applications"])
    assert len(entries) == 1 and not warnings
    assert entries[0].name == "example.org"
    assert entries[0].housekeeper_created
    assert entries[0].argv == (
        str(root / "browsers/google-chrome-stable"),
        "--profile-directory=Default",
        "--app=https://example.org/notes",
    )
    assert classify(entries[0]).source == Source.WEB
    apps, *_ = collect(roots=[root / "data/applications"], indexes=[])
    assert len(apps) == 1 and apps[0].action == Action.UNINSTALL
    assert apps[0].provider == "web-launcher" and apps[0].scope == "User"
    assert apps[0].location == result.completed[0]
    info = Gio.DesktopAppInfo.new_from_filename(result.completed[0])
    assert info is not None and info.get_name() == "example.org"
    assert info.get_startup_wm_class() == "example.org__notes"
    assert Path(result.completed[0]).name == "chrome-example.org__notes-Default.desktop"
    original = Path(result.completed[0]).read_bytes()
    with pytest.raises(ManagementError, match="already"):
        installer.install(InstallRequest("web", "https://example.org/notes"), lambda *_: None)
    assert Path(result.completed[0]).read_bytes() == original


def test_launcher_is_written_as_utf8_whatever_the_session_locale_is(local_install):
    _root, installer = local_install
    result = installer.install(InstallRequest("web", "example.org", "Café Notes"), lambda *_: None)
    data = Path(result.completed[0]).read_bytes()
    assert "Name=Café Notes".encode() in data
    info = Gio.DesktopAppInfo.new_from_filename(result.completed[0])
    assert info is not None and info.get_name() == "Café Notes"


def test_web_exec_percent_and_metacharacters_stay_in_one_argument(local_install):
    root, installer = local_install
    url = 'https://example.org/a%20b?q="hello"&x=$HOME&z=`id`'
    result = installer.install(
        InstallRequest("web", url, "My Website", "chromium"), lambda *_: None
    )
    keyfile = GLib.KeyFile()
    keyfile.load_from_file(result.completed[0], GLib.KeyFileFlags.NONE)
    command = keyfile.get_string("Desktop Entry", "Exec")
    parsed = GLib.shell_parse_argv(command)[1]
    assert len(parsed) == 3
    assert parsed[0] == str(root / "browsers/chromium")
    assert parsed[1] == "--profile-directory=Default"
    assert parsed[2].replace("%%", "%") == "--app=" + url
    assert Gio.DesktopAppInfo.new_from_filename(result.completed[0]) is not None


@pytest.mark.parametrize(
    "url",
    [
        "",
        "file:///tmp/test",
        "javascript:alert(1)",
        "https://",
        "https://example.org:bad",
        "https://user:password@example.org",
        "https://example.org/\nExec=bad",
        "https://example.org\\evil",
        "ftp://example.org",
    ],
)
def test_invalid_urls(url):
    from housekeeper.web_fetch import http_url

    with pytest.raises(ManagementError):
        normalize_url(url)
    # Fetched icon and redirect URLs share the same rules as typed launcher URLs.
    if "://" in url:
        with pytest.raises(ValueError):
            http_url(url)


def test_a_scheme_inside_the_path_or_query_does_not_replace_the_missing_one():
    assert (
        normalize_url("example.org/out?u=https://docs.example.org")
        == "https://example.org/out?u=https://docs.example.org"
    )
    assert normalize_url("HTTP://example.org") == "http://example.org/"


def test_a_query_with_spaces_is_not_reported_as_too_short():
    with pytest.raises(ManagementError, match="at least two characters"):
        Installer().search("rpm", "f")
    with pytest.raises(ManagementError, match="letters, numbers"):
        Installer().search("rpm", "gnome; maps")


def test_missing_chrome_does_not_silently_use_another_browser(local_install, monkeypatch):
    root, installer = local_install
    monkeypatch.setattr("housekeeper.installations.shutil.which", lambda _name: None)
    with pytest.raises(ManagementError, match="browser is not installed"):
        installer.install(InstallRequest("web", "example.org"), lambda *_: None)
    assert not (root / "data/applications").exists()


def test_appimage_copy_permissions_original_and_inventory(local_install):
    root, installer = local_install
    image = root / "Notes_x86_64.AppImage"
    image.write_bytes(image_bytes())
    image.chmod(0o600)
    result = installer.install(InstallRequest("appimage", str(image)), lambda *_: None)
    assert result.outcome == Outcome.SUCCESS
    copies = list((root / "AppImages").glob("*.AppImage"))
    assert len(copies) == 1 and copies[0].read_bytes() == image.read_bytes()
    assert copies[0].stat().st_mode & 0o777 == 0o755
    assert image.stat().st_mode & 0o777 == 0o600
    entries, _ = scan_entries([root / "data/applications"])
    assert entries[0].name == "Notes"
    assert entries[0].icon == "application-x-executable"
    assert classify(entries[0]).source == Source.APPIMAGE
    assert entries[0].argv == (str(copies[0]),)
    with pytest.raises(ManagementError, match="already"):
        installer.install(InstallRequest("appimage", str(image)), lambda *_: None)
    assert copies[0].exists()


@pytest.mark.parametrize("source", ["web", "appimage"])
def test_custom_icon_is_durable_preserves_duplicates_and_can_reset(local_install, source):
    root, installer = local_install
    image = root / "Notes.AppImage"
    image.write_bytes(image_bytes())
    picture = root / "chosen-icon.svg"
    picture.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="800" height="600">'
        '<rect width="800" height="600" fill="red"/></svg>'
    )
    request = InstallRequest(
        source, "example.org" if source == "web" else str(image), icon=str(picture)
    )
    result = installer.install(request, lambda *_: None)
    launcher = Path(result.completed[0])
    entry = scan_entries([launcher.parent])[0][0]
    icon = Path(entry.icon)
    assert icon.parent == root / "data/housekeeper/icons"
    contents = icon.read_bytes()
    assert contents.startswith(b"\x89PNG")
    assert int.from_bytes(contents[16:20], "big") == 512
    assert int.from_bytes(contents[20:24], "big") == 384
    assert can_reset_icon(entry)
    before = launcher.read_bytes()
    picture.write_text(picture.read_text().replace("red", "blue"))
    with pytest.raises(ManagementError, match="already"):
        installer.install(request, lambda *_: None)
    assert launcher.read_bytes() == before and icon.read_bytes() == contents
    # The refused install's normalized blue icon is not left behind.
    assert list(icon.parent.iterdir()) == [icon]
    picture.unlink()
    assert icon.read_bytes() == contents
    save_icon(entry)
    restored = scan_entries([launcher.parent])[0][0]
    assert restored.icon == ("web-browser" if source == "web" else "application-x-executable")
    assert restored.argv == entry.argv and not can_reset_icon(restored)


def test_website_icon_is_default_and_custom_icon_reset_restores_it(local_install, monkeypatch):
    root, installer = local_install
    website = root / "website.png"
    website.write_bytes(b"stored website icon")
    lookup = Mock(return_value=str(website))
    monkeypatch.setattr("housekeeper.installations.website_icon", lookup)
    result = installer.install(InstallRequest("web", "example.org"), lambda *_: None)
    entry = scan_entries([Path(result.completed[0]).parent])[0][0]
    assert entry.icon == str(website) and not can_reset_icon(entry)
    assert lookup.call_args.args[0] == "https://example.org/"
    custom = root / "custom.svg"
    custom.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32"/>')
    result = installer.install(
        InstallRequest("web", "example.org/custom", icon=str(custom)), lambda *_: None
    )
    entry = next(
        e
        for e in scan_entries([Path(result.completed[0]).parent])[0]
        if e.path == Path(result.completed[0])
    )
    assert entry.icon != str(website) and can_reset_icon(entry)
    save_icon(entry)
    restored = next(e for e in scan_entries([entry.path.parent])[0] if e.path == entry.path)
    assert restored.icon == str(website) and not can_reset_icon(restored)


@pytest.mark.parametrize("source", ["web", "appimage"])
@pytest.mark.parametrize("kind", ["invalid", "oversized"])
def test_invalid_custom_icon_does_not_publish_app(local_install, source, kind):
    root, installer = local_install
    image = root / "Notes.AppImage"
    image.write_bytes(image_bytes())
    picture = root / "bad.png"
    picture.write_bytes(b"not an image")
    if kind == "oversized":
        with picture.open("r+b") as stream:
            stream.truncate(10 * 1024 * 1024 + 1)
    request = InstallRequest(
        source, "example.org" if source == "web" else str(image), icon=str(picture)
    )
    with pytest.raises((ManagementError, GLib.Error)):
        installer.install(request, lambda *_: None)
    assert not list((root / "data/applications").glob("*"))
    assert not list((root / "AppImages").glob("*"))
    assert not list((root / "data/housekeeper/icons").glob("*"))
    assert image.exists() and picture.exists()


@pytest.mark.parametrize("kind", ["invalid", "symlink", "directory", "cancel", "launcher-failure"])
def test_appimage_failures_leave_no_copy_or_launcher(local_install, monkeypatch, kind):
    root, installer = local_install
    image = root / "Example.AppImage"
    image.write_bytes(image_bytes() if kind != "invalid" else b"not an AppImage")
    selected = image
    if kind == "symlink":
        selected = root / "link.AppImage"
        selected.symlink_to(image)
    elif kind == "directory":
        selected = root
    elif kind == "cancel":
        installer.request_cancel()
    elif kind == "launcher-failure":
        monkeypatch.setattr(
            "housekeeper.installations.create_launcher", Mock(side_effect=OSError("Disk full"))
        )
    with pytest.raises((ManagementError, OperationCancelled, OSError)):
        installer.install(InstallRequest("appimage", str(selected)), lambda *_: None)
    assert image.exists()
    assert not list((root / "AppImages").glob("*"))
    assert not list((root / "data/applications").glob("*"))


def test_small_fuzzy_search_ranks_exact_prefix_substring_then_typos():
    candidates = [
        InstallCandidate("rpm", name, name)
        for name in ["firefox-l10n", "libfirefox", "firefox", "firefix", "unrelated"]
    ]
    assert [p.name for p in ranked_matches("firefox", candidates)] == [
        "firefox",
        "firefox-l10n",
        "libfirefox",
        "firefix",
    ]
    flatpaks = [
        InstallCandidate("flatpak", name, name)
        for name in ["org.mozilla.firefox", "org.gnome.Maps", "org.example.FirefoxBeta"]
    ]
    assert ranked_matches("firefx", flatpaks)[0].name == "org.mozilla.firefox"
    assert len(ranked_matches("fire", candidates, limit=2)) == 2


def packages_result(packages=()):
    return NS(
        get_exit_code=lambda: 1,
        get_error_code=lambda: None,
        get_package_array=lambda: list(packages),
    )


def packagekit(monkeypatch, packages=(), *, installed=(), available=(), apps=None):
    pk = NS(
        FilterEnum=NS(NOT_INSTALLED=1, NEWEST=2, ARCH=3, GUI=4, INSTALLED=5),
        TransactionFlagEnum=NS(ONLY_TRUSTED=2),
        ExitEnum=NS(SUCCESS=1, CANCELLED=2),
    )
    result = packages_result(packages)

    def resolve(filters, names, *_args):
        pool = installed if filters & 1 << pk.FilterEnum.INSTALLED else available
        return packages_result([p for p in pool if p.get_name() in names])

    client = NS(
        search_names=Mock(return_value=result),
        resolve=Mock(side_effect=resolve),
        install_packages=Mock(return_value=result),
    )
    monkeypatch.setattr(backend, "package_client", lambda source: (client, pk))
    monkeypatch.setattr(backend, "appstream_apps", lambda *_args: apps)
    return client, pk, result


def rpm_package(name, summary="Summary", repo="updates"):
    return NS(
        get_name=lambda: name,
        get_id=lambda: f"{name};1;x86_64;{repo}",
        get_version=lambda: "1",
        get_arch=lambda: "x86_64",
        get_summary=lambda: summary,
        get_data=lambda: repo,
    )


def app_component(title, summary, icon="", app_id=""):
    icons = [
        NS(
            get_width=lambda: 64,
            get_height=lambda: 64,
            get_scale=lambda: 1,
            get_filename=lambda: icon,
        )
    ]
    icons = icons if icon else []
    return NS(
        get_name=lambda: title,
        get_summary=lambda: summary,
        get_icons=lambda: icons,
        get_id=lambda: app_id,
        get_developer=lambda: None,
        get_screenshots_all=lambda: [],
    )


def test_catalogue_apps_come_first_in_catalogue_order_marking_installed_ones(monkeypatch, tmp_path):
    icon = tmp_path / "te.png"
    icon.write_bytes(b"png")
    apps = {
        "gnome-text-editor": app_component(
            "Text Editor", "Edit text files", str(icon), "org.gnome.TextEditor"
        ),
        "kate": app_component("Kate", "Advanced text editor"),
        "gedit": app_component("gedit", "Text editor"),
        "unavailable": app_component("Gone", "Not in any enabled repository"),
    }
    editor, kate, gedit = (rpm_package(n) for n in ("gnome-text-editor", "kate", "gedit"))
    client, pk, _ = packagekit(
        monkeypatch,
        # dnf5 lists an installed build as available when a repository carries it too.
        available=[kate, gedit, editor],
        installed=[kate],
        apps=apps,
    )
    candidates = Installer().search("rpm", "text")
    assert [c.name for c in candidates] == ["gnome-text-editor", "kate", "gedit"]
    assert [c.title for c in candidates] == ["Text Editor", "Kate", "gedit"]
    assert [c.installed for c in candidates] == [False, True, False]
    assert candidates[0].icon == str(icon) and candidates[2].icon == ""
    assert candidates[0].target == "gnome-text-editor;1;x86_64;updates"
    assert candidates[0].description == "Edit text files · gnome-text-editor · 1 · x86_64 · updates"
    assert candidates[0].app_id == "org.gnome.TextEditor"
    assert candidates[0].summary == "Edit text files" and candidates[0].origin == "updates"
    client.search_names.assert_not_called()
    filters = [call.args[0] for call in client.resolve.call_args_list]
    assert filters[0] & 1 << pk.FilterEnum.NOT_INSTALLED
    assert filters[1] & 1 << pk.FilterEnum.INSTALLED


def test_a_named_catalogue_app_ranks_before_a_keyword_match(monkeypatch):
    apps = {
        "ausweisapp": app_component("AusweisApp", "Office identity card"),
        "libreoffice-draw": app_component("LibreOffice Draw", "Create diagrams"),
        "office-runner": app_component("Office Runner", "Prevent suspend"),
    }
    packagekit(monkeypatch, available=[rpm_package(name) for name in apps], apps=apps)
    names = [c.name for c in Installer().search("rpm", "office")]
    assert names == ["libreoffice-draw", "office-runner", "ausweisapp"]


@pytest.mark.parametrize("apps", [None, {}, {"kate": app_component("Kate", "Editor")}])
def test_desktop_package_fallback_without_an_installable_catalogue_match(monkeypatch, apps):
    chrome, firefox = rpm_package("google-chrome-stable", repo="google"), rpm_package("firefox")
    client, pk, found = packagekit(
        monkeypatch, [chrome, firefox], installed=[firefox, rpm_package("kate")], apps=apps
    )
    early = []

    def partial(batch):
        client.search_names.assert_not_called()
        early.append(batch)

    candidates = Installer().search("rpm", "chrome", partial)
    # An installed catalogue match is listed, but does not stop the search for others.
    shown = [("kate", "Kate")] if apps else []
    assert early == ([candidates[:1]] if apps else [])
    assert [(c.name, c.title) for c in candidates] == [*shown, ("google-chrome-stable", "")]
    assert [c.installed for c in candidates] == [True] * len(shown) + [False]
    assert candidates[-1].version == "1" and candidates[-1].developer == ""
    # Only packages that provide a desktop application: no plugins, libraries or -devel.
    assert client.search_names.call_args.args[0] & 1 << pk.FilterEnum.GUI


def test_native_size_only_reads_the_selected_package(monkeypatch):
    candidate = InstallCandidate("rpm", "editor", "editor;1;x86_64;updates")
    client, _pk, result = packagekit(monkeypatch)
    client.set_interactive = Mock()
    client.get_details = Mock(return_value=result)
    other = NS(get_package_id=lambda: "editor;2;x86_64;testing", get_size=lambda: 3000)
    exact = NS(get_package_id=lambda: candidate.target, get_size=lambda: 4200)
    result.get_details_array = lambda: [other, exact]
    cancel = Gio.Cancellable()
    assert backend.package_installed_size(candidate, cancel) == 4200
    assert client.get_details.call_args.args[:2] == ([candidate.target], cancel)
    client.set_interactive.assert_called_once_with(False)
    result.get_details_array = lambda: [other]
    assert backend.package_installed_size(candidate, cancel) is None
    installed = replace(candidate, target="editor;1;x86_64;installed:updates", installed=True)
    exact.get_package_id = lambda: "editor;1;x86_64;installed"
    result.get_details_array = lambda: [exact]
    assert backend.package_installed_size(installed, cancel) == 4200
    assert backend.package_installed_size(candidate, cancel) is None


@pytest.mark.parametrize("size", [None, 0, -1, 2**64 - 1, False, "not a size"])
def test_unavailable_size_does_not_turn_into_a_disk_estimate(size):
    assert backend.installed_bytes(size) is None


def test_package_search_typo_fallback_and_install_exact_selected_id(monkeypatch):
    client, pk, found = packagekit(monkeypatch, [rpm_package("firefox", "Browser")])
    empty = packages_result()
    # The third search lists installed apps.
    client.search_names.side_effect = [empty, found, empty]
    installer = Installer()
    candidates = installer.search("rpm", "firefx")
    assert len(candidates) == 1
    searches = [call.args[1] for call in client.search_names.call_args_list]
    assert searches == [["firefx"], ["fir"], ["firefx"]]
    assert client.search_names.call_args.args[0] & 1 << pk.FilterEnum.INSTALLED
    # Short queries never fall back to a two-character substring of the whole catalogue.
    client.search_names.reset_mock()
    client.search_names.side_effect = [empty, empty, empty]
    installer.search("rpm", "gimq")
    assert client.search_names.call_args_list[1].args[1] == ["gim"]
    assert all(callable(call.args[3]) for call in client.search_names.call_args_list)
    result = installer.install(InstallRequest("rpm", candidate=candidates[0]), lambda *_: None)
    assert result.outcome == Outcome.SUCCESS
    flags, targets, *_ = client.install_packages.call_args.args
    assert flags == 1 << pk.TransactionFlagEnum.ONLY_TRUSTED
    assert targets == ["firefox;1;x86_64;updates"]


def test_install_requires_selection_and_matching_source(monkeypatch):
    client, _, _ = packagekit(monkeypatch)
    for request in (
        InstallRequest("rpm", "firefox"),
        InstallRequest("deb", candidate=InstallCandidate("rpm", "firefox", "id")),
        InstallRequest(
            "rpm", candidate=InstallCandidate("rpm", "firefox", "firefox;1;x86_64;", installed=True)
        ),
    ):
        with pytest.raises(ManagementError):
            Installer().install(request, lambda *_: None)
    client.install_packages.assert_not_called()


def test_package_manager_failure_is_not_success(monkeypatch):
    client, _, result = packagekit(monkeypatch)
    result.get_error_code = lambda: NS(get_details=lambda: "Authorization denied")
    with pytest.raises(ManagementError, match="Authorization denied"):
        Installer().install(
            InstallRequest(
                "deb", candidate=InstallCandidate("deb", "firefox", "firefox;1;amd64;repo")
            ),
            lambda *_: None,
        )


def test_native_source_mismatch_never_contacts_packagekit(monkeypatch):
    monkeypatch.setattr(backend, "native_package_source", lambda: ("deb", "DEB"))
    with pytest.raises(ManagementError, match="native package type"):
        backend.package_client("rpm")


def test_flatpak_search_keeps_scope_branch_and_remote(monkeypatch):
    def ref(name, kind=1, arch="x86_64", branch="stable"):
        return NS(
            get_name=lambda: name,
            get_origin=lambda: "flathub",
            get_kind=lambda: kind,
            get_arch=lambda: arch,
            get_branch=lambda: branch,
            get_eol=lambda: None,
            get_eol_rebase=lambda: None,
            get_installed_size=lambda: 0,
            format_ref=lambda: f"app/{name}/{arch}/{branch}",
        )

    remote = NS(
        get_disabled=lambda: False,
        get_noenumerate=lambda: False,
        get_name=lambda: "flathub",
        get_title=lambda: "Flathub",
        get_appstream_dir=lambda _arch: None,
    )
    refs = [
        ref("org.mozilla.firefox"),
        ref("org.mozilla.firefox", branch="beta"),
        ref("org.mozilla.firefox", arch="aarch64"),
        ref("org.mozilla.firefox.Locale", kind=2),
        ref("org.gnome.Maps"),
    ]
    installations = [
        NS(
            get_is_user=lambda: True,
            get_path=lambda p=path: Gio.File.new_for_path(p),
            list_remotes=lambda _: [remote],
            list_installed_refs=lambda _: [ref("org.gnome.Maps")],
            list_remote_refs_sync=lambda *_: refs,
        )
        for path in ("/user/flatpak", "/system/flatpak")
    ]
    monkeypatch.setattr(
        backend, "load_flatpak", lambda: NS(RefKind=NS(APP=1), get_default_arch=lambda: "x86_64")
    )
    monkeypatch.setattr(backend, "configured_installations", lambda _: (installations, []))
    candidates = Installer().search("flatpak", "firefx")
    assert len(candidates) == 4
    assert {c.context for c in candidates} == {"/user/flatpak", "/system/flatpak"}
    assert {c.remote for c in candidates} == {"flathub"}
    assert all(c.target.startswith("app/org.mozilla.firefox/x86_64/") for c in candidates)
    assert all(not c.version and not c.developer for c in candidates)
    assert all(c.installed_size is None for c in candidates)


def flatpak_installation(refs, monkeypatch, warnings=(), path="/user/flatpak"):
    remote = NS(
        get_disabled=lambda: False,
        get_noenumerate=lambda: False,
        get_name=lambda: "flathub",
        get_title=lambda: "Flathub",
        get_appstream_dir=lambda _arch: None,
    )
    installation = NS(
        get_is_user=lambda: True,
        get_path=lambda: Gio.File.new_for_path(path),
        list_remotes=lambda _: [remote],
        list_installed_refs=lambda _: [],
        list_remote_refs_sync=Mock(return_value=refs),
    )
    monkeypatch.setattr(
        backend, "load_flatpak", lambda: NS(RefKind=NS(APP=1), get_default_arch=lambda: "x86_64")
    )
    monkeypatch.setattr(
        backend, "configured_installations", lambda _: ([installation], list(warnings))
    )
    return installation


def flatpak_ref(
    name, kind=1, arch="x86_64", branch="stable", origin="flathub", *, eol=None, rebase=None
):
    return NS(
        get_name=lambda: name,
        get_origin=lambda: origin,
        get_kind=lambda: kind,
        get_arch=lambda: arch,
        get_branch=lambda: branch,
        get_eol=lambda: eol,
        get_eol_rebase=lambda: rebase,
        get_installed_size=lambda: 353000000,
        get_download_size=lambda: 134000000,
        format_ref=lambda: f"app/{name}/{arch}/{branch}",
    )


def test_flatpak_search_excludes_only_retired_refs_with_replacements(monkeypatch):
    current = flatpak_ref("org.mozilla.firefox")
    old = flatpak_ref("org.mozilla.Firefox", eol="Renamed", rebase=current.format_ref())
    retired = flatpak_ref("org.mozilla.firefox", branch="legacy", eol="Unsupported")
    beta = flatpak_ref("org.mozilla.firefox", branch="beta", rebase=current.format_ref())
    flatpak_installation([old, current, retired, beta], monkeypatch)
    expected = {ref.format_ref() for ref in (current, retired, beta)}
    for query in ("firefox", "firefx"):
        batches = []
        results = Installer().search("flatpak", query, batches.append)
        assert {item.target for item in results} == expected
        assert all(item.target != old.format_ref() for batch in batches for item in batch)


@pytest.mark.parametrize("identifier, scope", [("default", "System"), ("work", "System · work")])
def test_install_menu_keeps_named_flatpak_installations(monkeypatch, identifier, scope):
    installation = flatpak_installation(
        [flatpak_ref("org.gnome.Maps")], monkeypatch, path="/system"
    )
    installation.get_is_user = lambda: False
    installation.get_id = lambda: identifier
    (candidate,) = Installer().search("flatpak", "maps")
    assert (candidate.origin, candidate.scope, candidate.context) == ("Flathub", scope, "/system")


def test_an_unrelated_source_warning_does_not_mask_an_empty_result(monkeypatch):
    flatpak_installation(
        [flatpak_ref("org.gnome.Maps")],
        monkeypatch,
        warnings=["Flatpak system installation discovery failed: permission denied"],
    )
    assert Installer().search("flatpak", "zzzq") == ()


def test_a_search_that_could_read_nothing_reports_why(monkeypatch):
    installation = flatpak_installation([], monkeypatch)
    installation.list_remote_refs_sync.side_effect = GLib.Error("the remote summary is unreadable")
    with pytest.raises(ManagementError, match="unreadable"):
        Installer().search("flatpak", "firefox")


def test_no_configured_source_is_reported_separately_from_a_failure(monkeypatch):
    installation = flatpak_installation([], monkeypatch)
    installation.list_remotes = lambda _: []
    with pytest.raises(ManagementError, match="No Flatpak sources are configured"):
        Installer().search("flatpak", "firefox")


def test_remote_catalogue_is_enumerated_once_across_keystrokes(monkeypatch):
    installation = flatpak_installation([flatpak_ref("org.mozilla.firefox")], monkeypatch)
    for query in ("fir", "fire", "firefox"):
        assert Installer().search("flatpak", query)[0].name == "org.mozilla.firefox"
    installation.list_remote_refs_sync.assert_called_once()
    backend.forget_remote_refs()
    assert Installer().search("flatpak", "firefox")
    assert installation.list_remote_refs_sync.call_count == 2


def test_flatpak_reports_matches_before_querying_the_next_remote(monkeypatch):
    installation = flatpak_installation([], monkeypatch)
    remote = installation.list_remotes(None)[0]
    second = NS(**vars(remote))
    second.get_name = lambda: "second"
    installation.list_remotes = lambda _: [remote, second]
    installation.list_installed_refs = lambda _: [flatpak_ref("org.example.Notes")]
    batches = []

    def refs(name, _cancel):
        if name == "flathub":
            return [flatpak_ref("org.example.Notes")]
        assert len(batches) == 1
        assert batches[0][0].installed and batches[0][0].remote == "flathub"
        return [flatpak_ref("org.example.Notes"), flatpak_ref("org.example.NotesPlus")]

    installation.list_remote_refs_sync.side_effect = refs
    matches = Installer().search("flatpak", "notes", batches.append)
    assert batches[0] == matches[:1]
    assert [c.name for c in matches] == ["org.example.Notes", "org.example.NotesPlus"]
    assert matches[1].remote == "second"


def test_flatpak_shows_direct_id_matches_before_fuzzy_matches(monkeypatch):
    flatpak_installation(
        [flatpak_ref("org.example.Notes"), flatpak_ref("org.example.Note")], monkeypatch
    )
    batches = []
    matches = Installer().search("flatpak", "notes", batches.append)
    assert [c.name for c in matches] == ["org.example.Notes", "org.example.Note"]
    assert batches == [matches[:1]]


def test_an_installed_application_is_marked_in_a_cached_catalogue(monkeypatch):
    installation = flatpak_installation([flatpak_ref("org.mozilla.firefox")], monkeypatch)
    assert not Installer().search("flatpak", "firefox")[0].installed
    installation.list_installed_refs = lambda _: [flatpak_ref("org.mozilla.firefox")]
    assert Installer().search("flatpak", "firefox")[0].installed
    # Installed from another remote, this remote's copy cannot be installed beside it.
    installation.list_installed_refs = lambda _: [
        flatpak_ref("org.mozilla.firefox", origin="fedora")
    ]
    assert Installer().search("flatpak", "firefox") == ()
    installation.list_remote_refs_sync.assert_called_once()


@pytest.mark.parametrize("outcome", ["success", "failed", "partial", "cancelled"])
def test_flatpak_install_uses_selected_remote_ref_and_context(monkeypatch, outcome):
    callbacks = {}
    tx = Mock()
    tx.connect.side_effect = lambda signal, callback: callbacks.setdefault(signal, callback)
    remotes = [
        NS(get_name=lambda name=name: name, get_disabled=lambda off=off: off)
        for name, off in (("flathub", False), ("beta", False), ("off", True))
    ]
    installation = NS(
        get_path=lambda: Gio.File.new_for_path("/chosen/user"), list_remotes=lambda _: remotes
    )
    fp = NS(Transaction=NS(new_for_installation=Mock(return_value=tx)))
    monkeypatch.setattr(backend, "load_flatpak", lambda: fp)
    monkeypatch.setattr(backend, "configured_installations", lambda _: ([installation], []))
    installer = Installer()
    candidate = InstallCandidate(
        "flatpak",
        "org.example.App",
        "app/org.example.App/x86_64/stable",
        context="/chosen/user",
        remote="flathub",
    )

    def run(cancel):
        assert callbacks["ready"](tx)
        assert not callbacks["add-new-remote"](tx, "unconfirmed", "https://example.org")
        choose = callbacks["choose-remote-for-ref"]
        assert choose(tx, candidate.target, "runtime", ["flathub"]) == 0
        # A runtime offered by several remotes comes from the selected one, then the
        # first enabled remote of this installation; unknown remotes are never used.
        assert choose(tx, candidate.target, "runtime", ["other", "flathub"]) == 1
        assert choose(tx, candidate.target, "runtime", ["flathub", "other"]) == 0
        assert choose(tx, candidate.target, "runtime", ["off", "beta"]) == 1
        assert choose(tx, candidate.target, "runtime", ["off", "unknown"]) == -1
        if outcome in {"success", "partial"}:
            callbacks["operation-done"](
                tx,
                NS(
                    get_ref=lambda: (
                        candidate.target
                        if outcome == "success"
                        else "runtime/dependency/x86_64/stable"
                    )
                ),
                "commit",
                None,
            )
        if outcome == "cancelled":
            cancel.cancel()
        if outcome != "success":
            callbacks["operation-error"](tx, None, RuntimeError("Stopped"), None)
        return outcome == "success"

    tx.run.side_effect = run
    result = installer.install(InstallRequest("flatpak", candidate=candidate), lambda *_: None)
    assert (
        result.outcome
        == {
            "success": Outcome.SUCCESS,
            "failed": Outcome.FAILED,
            "partial": Outcome.PARTIAL,
            "cancelled": Outcome.CANCELLED,
        }[outcome]
    )
    tx.add_install.assert_called_once_with("flathub", candidate.target, None)
    assert fp.Transaction.new_for_installation.call_args.args[0] is installation


def snapd(monkeypatch, tmp_path, present=True):
    socket = tmp_path / "snapd.socket"
    if present:
        socket.touch()
    monkeypatch.setattr("housekeeper.providers.snap.SNAP_SOCKET", socket)


def test_snap_search_without_snapd_reports_the_missing_service(monkeypatch, tmp_path):
    connection = Mock(side_effect=AssertionError("snapd must not be contacted"))
    snapd(monkeypatch, tmp_path, present=False)
    monkeypatch.setattr(
        "housekeeper.providers.snap.SnapConnection", lambda *_args, **_kwargs: connection
    )
    with pytest.raises(ManagementError, match="not available"):
        Installer().search("snap", "fire")
    connection.request.assert_not_called()


def test_snap_search_reports_a_refused_socket_without_raw_errno(monkeypatch, tmp_path):
    connection = Mock()
    connection.request.side_effect = ConnectionRefusedError(111, "Connection refused")
    snapd(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "housekeeper.providers.snap.SnapConnection", lambda *_args, **_kwargs: connection
    )
    with pytest.raises(ManagementError) as error:
        Installer().search("snap", "fire")
    assert "Errno" not in str(error.value) and "unavailable" in str(error.value)
    connection.close.assert_called_once()


def test_snap_search_keeps_store_package_name(monkeypatch, tmp_path):
    import json

    snapd(monkeypatch, tmp_path)
    connection = Mock()
    connection.getresponse.return_value = NS(
        status=200,
        read=lambda _: json.dumps(
            {
                "type": "sync",
                "result": [
                    {
                        "name": "firefox",
                        "title": "Firefox",
                        "summary": "Browser",
                        "version": "140.0",
                        "installed-size": 240000000,
                        "download-size": 80000000,
                        "publisher": {"display-name": "Mozilla", "username": "mozilla"},
                        "common-ids": ["org.mozilla.firefox.desktop"],
                        "media": [
                            {"type": "icon", "url": "https://store.example/icon.png"},
                            {"type": "screenshot", "url": "https://store.example/app.png"},
                            {"type": "screenshot", "url": "https://store.example/app.png"},
                            {"type": "screenshot", "url": None},
                        ],
                    },
                    {"name": "other"},
                ],
            }
        ).encode(),
    )
    monkeypatch.setattr(
        "housekeeper.providers.snap.SnapConnection", lambda *_args, **_kwargs: connection
    )
    result = Installer().search("snap", "fire")
    assert len(result) == 1 and result[0].name == "firefox"
    assert result[0].title == "Firefox" and result[0].summary == "Browser"
    assert result[0].version == "140.0" and result[0].publisher == "Mozilla"
    assert result[0].installed_size == 240000000
    assert result[0].developer == ""
    assert result[0].app_id == "org.mozilla.firefox.desktop"
    assert result[0].screenshots == (Screenshot("https://store.example/app.png"),)
    connection.request.assert_called_once_with("GET", "/v2/find?q=fire")
    connection.close.assert_called_once()


@pytest.mark.parametrize("kind", ["stale-launcher", "cancel-after-icon"])
def test_a_failed_install_leaves_no_new_icon(local_install, monkeypatch, kind):
    root, installer = local_install
    icons = root / "data/housekeeper/icons"
    picture = root / "chosen-icon.svg"
    picture.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32"/>')
    if kind == "stale-launcher":
        # The copied AppImage was deleted by hand, but its launcher is still installed.
        image = root / "Notes.AppImage"
        image.write_bytes(image_bytes())
        result = installer.install(InstallRequest("appimage", str(image)), lambda *_: None)
        next((root / "AppImages").iterdir()).unlink()
        request = InstallRequest("appimage", str(image), icon=str(picture))
        error = ManagementError
    else:
        website = root / "website.png"
        website.write_bytes((root / "chosen-icon.svg").read_bytes())
        from housekeeper.appearance import store_icon_image

        def fetched(_url, _check, created):
            icon = store_icon_image(website, created)
            installer.request_cancel()  # Cancel arrives while the icon is being fetched.
            return str(icon)

        monkeypatch.setattr("housekeeper.installations.website_icon", fetched)
        request = InstallRequest("web", "example.org")
        error = OperationCancelled
    with pytest.raises(error):
        installer.install(request, lambda *_: None)
    assert not icons.exists() or not list(icons.iterdir())
    if kind == "stale-launcher":
        assert Path(result.completed[0]).exists()


def test_appstream_catalogue_yields_only_packaged_desktop_apps(tmp_path, monkeypatch):
    try:
        import gi

        gi.require_version("AppStream", "1.0")
        from gi.repository import AppStream as As
    except (ImportError, ValueError):
        pytest.skip("AppStream introspection is unavailable")
    icon = tmp_path / "editor.png"
    icon.write_bytes(b"png")
    (tmp_path / "catalog").mkdir()
    (tmp_path / "catalog/fixture.xml").write_text(
        '<?xml version="1.0"?>\n<components version="1.0" origin="fixture">'
        '<component type="desktop-application"><id>org.example.Editor</id>'
        "<name>Example Editor</name><summary>Edit text files</summary>"
        "<developer_name>Editor Team</developer_name>"
        '<releases><release version="9.0" timestamp="1750000000"/></releases>'
        f'<pkgname>example-editor</pkgname><icon type="local">{icon}</icon>'
        '<screenshots><screenshot type="default"><caption>Editing</caption>'
        '<image type="source">https://example.org/editor.png</image>'
        '<image type="thumbnail" width="624" height="351">http://example.org/small.png</image>'
        "</screenshot></screenshots></component>"
        '<component type="desktop-application"><id>org.example.Bundled</id>'
        "<name>Bundled Editor</name><summary>Edit text from a bundle</summary>"
        '<bundle type="flatpak">app/org.example.Bundled/x86_64/stable</bundle></component>'
        '<component type="console-application"><id>org.example.edit-cli</id>'
        "<name>edit-cli</name><summary>Edit text in a terminal</summary>"
        "<pkgname>edit-cli</pkgname></component>"
        '<component type="addon"><id>org.example.Editor.Spell</id><extends>org.example.Editor'
        "</extends><name>Editor Spelling</name><summary>Edit text with spelling</summary>"
        "<pkgname>example-editor-spell</pkgname></component>"
        "</components>"
    )
    pool = As.Pool()
    pool.set_flags(As.PoolFlags.NONE)
    pool.add_extra_data_location(str(tmp_path / "catalog"), As.FormatStyle.CATALOG)
    pool.load(None)
    monkeypatch.setattr(backend, "_appstream", [pool])
    apps = backend.appstream_apps(Installer(), "edit")
    assert list(apps) == ["example-editor"]
    assert apps["example-editor"].get_name() == "Example Editor"
    assert backend.appstream_icon(apps["example-editor"]) == str(icon)
    packagekit(monkeypatch, available=[rpm_package("example-editor")], apps=apps)
    candidate = Installer().search("rpm", "edit")[0]
    # The selected distro package can differ from the latest upstream release.
    assert candidate.developer == "Editor Team" and candidate.version == "1"
    assert candidate.screenshots == (Screenshot("https://example.org/editor.png", "Editing"),)
    backend.forget_native_apps()
    assert backend._appstream == []


def test_flatpak_search_uses_each_remotes_appstream_catalogue(tmp_path, monkeypatch):
    import gzip
    import os

    if backend.load_appstream() is None:
        pytest.skip("AppStream introspection is unavailable")
    directory = tmp_path / "appstream/flathub/x86_64/active"
    # The largest copy on disk wins; the 128px one is listed but missing.
    for size in ("64x64", "128x128@2"):
        (directory / "icons" / size).mkdir(parents=True)
        (directory / "icons" / size / "com.obsproject.Studio.png").write_bytes(b"png")

    def app(ident, name, summary, kind="desktop-application", keyword=""):
        ref = f"app/{ident}/x86_64/stable"
        keywords = f"<keywords><keyword>{keyword}</keyword></keywords>" if keyword else ""
        return (
            f'<component type="{kind}"><id>{ident}</id><name>{name}</name>{keywords}'
            f'<summary>{summary}</summary><bundle type="flatpak">{ref}</bundle>'
            '<developer id="org.example"><name>Video &amp; Audio</name></developer>'
            '<releases><release version="1.9" timestamp="1700000000"/>'
            '<release version="1.10" timestamp="1750000000"/></releases>'
            f'<icon type="cached" width="64" height="64">{ident}.png</icon>'
            f'<icon type="cached" width="128" height="128">{ident}.png</icon>'
            f'<icon type="cached" width="128" height="128" scale="2">{ident}.png</icon>'
            "<screenshots>"
            '<screenshot><image type="source">https://example.org/second.png</image></screenshot>'
            '<screenshot type="default"><caption>Recording</caption>'
            '<image type="source" width="3840" height="2160">https://example.org/full.png</image>'
            '<image type="thumbnail" width="224" height="126">https://example.org/tiny.png</image>'
            '<image type="thumbnail" width="1248" height="702">https://example.org/main.png</image>'
            "</screenshot>"
            '<screenshot><image type="source">https://example.org/second.png</image></screenshot>'
            '<screenshot><image type="source">file:///local.png</image></screenshot>'
            '<screenshot><video codec="vp9">https://example.org/video.webm</video></screenshot>'
            "</screenshots>"
            "</component>"
        )

    def publish(*components):
        xml = '<?xml version="1.0"?><components version="1.0" origin="flathub">'
        (directory / "appstream.xml.gz").write_bytes(
            gzip.compress((xml + "".join(components) + "</components>").encode())
        )

    components = [
        app("org.example.Recorder", "Recorder", "Record the screen", keyword="obs"),
        app("com.obsproject.Studio", "OBS Studio", "Live stream and record videos"),
        app("com.obsproject.Studio.Plugin.Obs", "Obs Plugin", "An obs plugin", kind="addon"),
        app("org.example.Unlisted", "Unlisted Obs", "Not offered by this remote"),
        app("org.example.Installed", "Installed Obs", "Already installed"),
    ]
    publish(*components)
    installation = flatpak_installation(
        [
            flatpak_ref(name)
            for name in ("org.example.Recorder", "com.obsproject.Studio", "org.example.Installed")
        ],
        monkeypatch,
    )
    installation.list_installed_refs = lambda _: [flatpak_ref("org.example.Installed")]
    remote = installation.list_remotes(None)[0]
    remote.get_appstream_dir = lambda _arch: Gio.File.new_for_path(str(directory))
    found = Installer().search("flatpak", "obs")
    names = ["com.obsproject.Studio", "org.example.Installed", "org.example.Recorder"]
    assert [c.name for c in found] == names
    assert [c.installed for c in found] == [False, True, False]
    studio = found[0]
    assert studio.title == "OBS Studio" and studio.remote == "flathub"
    assert studio.app_id == "com.obsproject.Studio" and studio.origin == "Flathub"
    assert studio.scope == "User"
    assert studio.summary == "Live stream and record videos"
    assert studio.developer == "Video & Audio" and studio.version == "1.10"
    assert studio.installed_size == 353000000
    assert studio.icon == str(directory / "icons/128x128@2/com.obsproject.Studio.png")
    assert studio.screenshots == (
        Screenshot("https://example.org/main.png", "Recording"),
        Screenshot("https://example.org/second.png"),
    )
    assert studio.description.startswith("Live stream and record videos · com.obsproject.Studio")
    assert found[2].icon == ""  # A cached icon that is missing on disk is not shown.
    # The parsed catalogue is reused until Flatpak publishes a new one.
    pool = backend.remote_catalogue(installation, remote)[0]
    assert backend.remote_catalogue(installation, remote)[0] is pool
    publish(*components[1:])
    stat = (directory / "appstream.xml.gz").stat()
    os.utime(directory / "appstream.xml.gz", ns=(stat.st_atime_ns, stat.st_mtime_ns + 10**9))
    assert backend.remote_catalogue(installation, remote)[0] is not pool
    assert [c.name for c in Installer().search("flatpak", "obs")] == names[:2]


def test_a_phrase_reaches_appstream_whole_and_name_search_by_its_longest_word(monkeypatch):
    seen = []
    apps = {"openshot": app_component("OpenShot Video Editor", "Create videos")}
    client, pk, _ = packagekit(monkeypatch, available=[rpm_package("openshot")])
    monkeypatch.setattr(
        backend, "appstream_apps", lambda _worker, query: seen.append(query) or apps
    )
    assert [c.title for c in Installer().search("rpm", "  video \t editor ")] == [
        "OpenShot Video Editor"
    ]
    assert seen == ["video editor"]
    # Without a catalogue match, names are searched by the longest word only.
    monkeypatch.setattr(backend, "appstream_apps", lambda *_: {})
    client.search_names.return_value = packages_result([rpm_package("shotcut-video")])
    found = Installer().search("rpm", "video editors")
    assert client.search_names.call_args.args[1] == ["editors"]
    assert found == ()


def test_a_phrase_counts_as_named_only_when_every_word_is_in_the_name():
    assert not backend.named_first("text editor", "COSMIC Text Editor", "cosmic-edit")
    assert backend.named_first("text editor", "Kate", "kate")
    assert backend.named_first("video editor", "Video Player", "")


def test_source_order_puts_the_preferred_source_first():
    from housekeeper.installations import source_order

    assert source_order("flatpak", "rpm") == ["flatpak", "rpm", "snap"]
    assert source_order("native", "deb") == ["deb", "flatpak", "snap"]
    assert source_order("snap", "rpm") == ["snap", "flatpak", "rpm"]


def test_combined_results_merge_one_app_across_sources():
    from housekeeper.installations import group_candidates

    native = InstallCandidate(
        "rpm",
        "firefox",
        "firefox;1;x86_64;fedora",
        title="Firefox",
        app_id="org.mozilla.firefox.desktop",
    )
    plain = InstallCandidate("rpm", "firefox-langpacks", "firefox-langpacks;1;x86_64;fedora")
    system = InstallCandidate("flatpak", "org.mozilla.firefox", "app/a", "System", "/system")
    user = replace(system, target="app/b", description="User", context="/user", title="Firefox")
    snap = InstallCandidate("snap", "firefox", "firefox", app_id="org.mozilla.firefox")
    tool = InstallCandidate("snap", "firefox-tool", "firefox-tool", title="Fox Tool")
    order = ["flatpak", "rpm", "snap"]
    choices = group_candidates(
        "firefox",
        {"rpm": (native, plain), "flatpak": (system, system, user), "snap": (tool, snap)},
        order,
    )
    firefox = choices[0]
    assert firefox.options == (system, user, native, snap)
    assert firefox.title == "Firefox" and firefox.is_app
    assert [choice.best for choice in choices[1:]] == [tool, plain]
    assert choices[1].is_app and not choices[2].is_app
    # The preference only orders copies of one app; it never hides another source.
    choices = group_candidates("firefox", {"rpm": (native,), "snap": (snap,)}, ["snap", "rpm"])
    assert choices[0].options == (snap, native)
    assert not choices[0].installed
    # An installed copy leads its app, whatever the preference, so its page opens on it.
    installed = replace(native, installed=True)
    choices = group_candidates("firefox", {"rpm": (installed,), "snap": (snap,)}, ["snap", "rpm"])
    assert choices[0].options == (installed, snap) and choices[0].installed


def test_a_named_app_outranks_a_keyword_match_from_another_source():
    from housekeeper.installations import group_candidates

    keyword = InstallCandidate("flatpak", "org.example.Studio", "a", title="Studio")
    named = InstallCandidate("rpm", "kate", "b", title="Kate")
    choices = group_candidates("kate", {"flatpak": (keyword,), "rpm": (named,)}, ["flatpak"])
    assert [choice.best for choice in choices] == [named, keyword]


@pytest.mark.parametrize(
    ("text", "website"),
    [
        ("example.org", True),
        ("https://example.org/notes", True),
        ("www.example", True),
        ("music.youtube.com/library", True),
        ("localhost:8080", False),
        ("org.gnome.Maps", False),
        ("firefox", False),
        ("video editor", False),
        ("", False),
    ],
)
def test_website_detection(text, website):
    from housekeeper.installations import looks_like_website

    assert looks_like_website(text) is website


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("Notes-x86_64.AppImage", "appimage"),
        ("notes.RPM", "rpm"),
        ("notes_1.0_amd64.deb", "deb"),
        ("org.example.Notes.flatpakref", "flatpakref"),
        ("notes.flatpak", "flatpak-bundle"),
        ("flathub.flatpakrepo", "flatpakrepo"),
        ("notes.tar.gz", None),
    ],
)
def test_file_kinds_follow_the_extension(name, kind):
    from housekeeper.installations import file_kind

    assert file_kind(name) == kind


def flatpakref(tmp_path, **values):
    lines = "".join(f"{key}={value}\n" for key, value in values.items())
    path = tmp_path / "app.flatpakref"
    path.write_text("[Flatpak Ref]\n" + lines)
    return path


def test_a_flatpakref_is_reviewed_with_its_source_and_signing(monkeypatch, tmp_path):
    flatpak_installation([], monkeypatch)
    path = flatpakref(
        tmp_path,
        Name="org.example.Notes",
        Title="Notes",
        Comment="Take notes",
        Branch="stable",
        Url="https://dl.example.org/repo/",
        SuggestRemoteName="example",
        GPGKey="a2V5",
        RuntimeRepo="https://dl.example.org/example.flatpakrepo",
    )
    package = Installer().inspect(str(path))
    assert (package.kind, package.title, package.name) == (
        "flatpakref",
        "Notes",
        "org.example.Notes",
    )
    assert package.summary == "Take notes" and package.branch == "stable"
    assert not package.version
    assert package.origin == "dl.example.org" and package.verified
    assert package.adds_remote == "example" and package.runtime_repo
    assert package.installations == (("/user/flatpak", "User"),)
    assert package.data == path.read_bytes()
    unsigned = flatpakref(tmp_path, Name="org.example.Notes", Url="https://dl.example.org/")
    assert not Installer().inspect(str(unsigned)).verified


def test_bundle_reads_developer_and_version_separately_from_branch(monkeypatch, tmp_path):
    import gzip

    if backend.load_appstream() is None:
        pytest.skip("AppStream introspection is unavailable")
    xml = (
        b'<components version="1.0"><component type="desktop-application">'
        b"<id>org.example.Notes</id><name>Notes</name><summary>Write notes</summary>"
        b'<developer id="org.example"><name>Notes Team</name></developer>'
        b'<releases><release version="2.1" timestamp="1750000000"/></releases>'
        b"</component></components>"
    )
    flatpak_installation([], monkeypatch)
    fp = backend.load_flatpak()
    bundle = Mock()
    bundle.get_kind.return_value = fp.RefKind.APP
    bundle.get_name.return_value = "org.example.Notes"
    bundle.get_branch.return_value = "stable"
    bundle.get_installed_size.return_value = 20000000
    bundle.get_appstream.return_value = GLib.Bytes.new(gzip.compress(xml))
    bundle.get_icon.return_value = bundle.get_origin.return_value = None
    bundle.get_runtime_repo_url.return_value = None
    fp.BundleRef = NS(new=lambda _: bundle)
    monkeypatch.setattr(backend, "load_flatpak", lambda: fp)
    path = tmp_path / "notes.flatpak"
    path.write_bytes(b"flatpak")
    package = Installer().inspect(str(path))
    assert (package.title, package.summary) == ("Notes", "Write notes")
    assert (package.developer, package.version, package.branch) == ("Notes Team", "2.1", "stable")
    assert package.installed_size == 20000000
    bundle.get_appstream.return_value = None
    package = Installer().inspect(str(path))
    assert package.title == "org.example.Notes" and not package.developer and not package.version


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"Name": "org.example.Notes"}, "does not name an app"),
        ({"Name": "org.example.Platform", "Url": "https://x", "IsRuntime": "true"}, "runtime"),
    ],
)
def test_a_flatpakref_that_is_not_an_app_is_refused(monkeypatch, tmp_path, values, message):
    flatpak_installation([], monkeypatch)
    with pytest.raises(ManagementError, match=message):
        Installer().inspect(str(flatpakref(tmp_path, **values)))


def test_a_flatpakref_installs_the_reviewed_bytes_and_may_add_its_source(monkeypatch, tmp_path):
    from housekeeper.installations import file_fingerprint

    callbacks = {}
    tx = Mock()
    tx.connect.side_effect = lambda signal, callback: callbacks.setdefault(signal, callback)
    tx.run.side_effect = lambda _cancel: callbacks["add-new-remote"](
        tx, 0, "", "example", "https://dl.example.org/"
    )
    installation = NS(
        get_path=lambda: Gio.File.new_for_path("/chosen/system"), list_remotes=lambda _: []
    )
    fp = NS(Transaction=NS(new_for_installation=Mock(return_value=tx)))
    monkeypatch.setattr(backend, "load_flatpak", lambda: fp)
    monkeypatch.setattr(backend, "configured_installations", lambda _: ([installation], []))
    path = flatpakref(tmp_path, Name="org.example.Notes", Url="https://dl.example.org/")
    reviewed = path.read_bytes()
    package = LocalPackage(
        "flatpakref",
        str(path),
        "Notes",
        "org.example.Notes",
        fingerprint=file_fingerprint(path),
        data=reviewed,
    )
    request = InstallRequest("file", package=package, context="/chosen/system")
    result = Installer().install(request, lambda *_: None)
    # The user reviewed the source this file names, so the transaction may add it.
    assert result.outcome == Outcome.SUCCESS
    assert tx.add_install_flatpakref.call_args.args[0].get_data() == reviewed
    assert fp.Transaction.new_for_installation.call_args.args[0] is installation
    # A file replaced after it was reviewed is never installed.
    path.write_text(path.read_text() + "Title=Changed\n")
    with pytest.raises(ManagementError, match="changed after it was opened"):
        Installer().install(request, lambda *_: None)


def package_file_backend(monkeypatch, native="rpm"):
    pk = NS(
        TransactionFlagEnum=NS(ONLY_TRUSTED=1),
        ErrorEnum=NS(
            BAD_GPG_SIGNATURE=10,
            MISSING_GPG_SIGNATURE=11,
            GPG_FAILURE=12,
            CANNOT_INSTALL_REPO_UNSIGNED=13,
        ),
        client_error_quark=lambda: GLib.quark_from_string("pk-client-error-quark"),
    )
    client = Mock()
    details = NS(
        get_package_id=lambda: "notes;2.0-1;x86_64;local",
        get_summary=lambda: "Notes",
        get_size=lambda: 3000000,
    )
    client.get_details_local.return_value = NS(get_details_array=lambda: [details])
    client.install_files.return_value = NS(get_error_code=lambda: None)
    monkeypatch.setattr(backend, "native_package_source", lambda: (native, native.upper()))
    monkeypatch.setattr(backend, "package_client", lambda source: (client, pk))
    monkeypatch.setattr(backend, "checked_packages", lambda *_args: ())
    return client, pk


def test_a_package_file_is_read_before_installing(monkeypatch, tmp_path):
    client, _pk = package_file_backend(monkeypatch)
    path = tmp_path / "notes-2.0-1.x86_64.rpm"
    path.write_bytes(b"rpm")
    package = Installer().inspect(str(path))
    assert (package.kind, package.name, package.summary) == ("rpm", "notes", "Notes")
    assert package.version == "2.0-1" and package.arch == "x86_64"
    assert package.installed_size == 3000000
    assert client.get_details_local.call_args.args[0] == [str(path)]
    deb = tmp_path / "notes_2.0_amd64.deb"
    deb.write_bytes(b"deb")
    with pytest.raises(ManagementError, match="DEB package, but this system uses RPM"):
        Installer().inspect(str(deb))


def test_an_unverified_package_file_needs_explicit_consent(monkeypatch, tmp_path):
    from housekeeper.installations import file_fingerprint

    client, pk = package_file_backend(monkeypatch)
    path = tmp_path / "notes.rpm"
    path.write_bytes(b"rpm")
    package = LocalPackage("rpm", str(path), "notes", "notes", fingerprint=file_fingerprint(path))
    client.install_files.side_effect = GLib.Error.new_literal(
        pk.client_error_quark(), "Package is not signed", 0xFF + 11
    )
    with pytest.raises(ManagementError, match="Allow Unverified Package"):
        Installer().install(InstallRequest("file", package=package), lambda *_: None)
    assert client.install_files.call_args.args[0] == 1 << 1  # Only trusted packages.
    # PackageKit's dnf5 backend refuses any local file under ONLY_TRUSTED with its own code.
    client.install_files.side_effect = GLib.Error.new_literal(
        pk.client_error_quark(),
        "The following packages cannot be authenticated:\nnotes-0:2.0-1.x86_64",
        0xFF + 13,
    )
    with pytest.raises(ManagementError, match="Allow Unverified Package"):
        Installer().install(InstallRequest("file", package=package), lambda *_: None)
    client.install_files.side_effect = None
    result = Installer().install(
        InstallRequest("file", package=package, untrusted=True), lambda *_: None
    )
    assert result.outcome == Outcome.SUCCESS and client.install_files.call_args.args[0] == 0


def test_an_installed_package_file_is_moved_to_the_trash_only_when_asked(monkeypatch, tmp_path):
    from housekeeper.installations import file_fingerprint

    client, _pk = package_file_backend(monkeypatch)
    trashed = []
    monkeypatch.setattr("housekeeper.installations.trash_file", trashed.append)
    path = tmp_path / "notes.rpm"
    path.write_bytes(b"rpm")
    package = LocalPackage("rpm", str(path), "notes", "notes", fingerprint=file_fingerprint(path))
    Installer().install(InstallRequest("file", package=package), lambda *_: None)
    assert not trashed
    request = InstallRequest("file", package=package, trash_file=True)
    result = Installer().install(request, lambda *_: None)
    assert result.outcome == Outcome.SUCCESS and trashed == [str(path)]
    assert "moved to the Trash" in result.message
    # A failed install keeps the file.
    trashed.clear()
    client.install_files.side_effect = GLib.Error.new_literal(
        GLib.quark_from_string("other"), "No space", 1
    )
    with pytest.raises(GLib.Error):
        Installer().install(request, lambda *_: None)
    assert not trashed


def test_a_trash_failure_or_changed_file_keeps_the_installation(monkeypatch, tmp_path):
    from housekeeper.installations import file_fingerprint

    package_file_backend(monkeypatch)
    path = tmp_path / "notes.rpm"
    path.write_bytes(b"rpm")
    package = LocalPackage("rpm", str(path), "notes", "notes", fingerprint=file_fingerprint(path))
    request = InstallRequest("file", package=package, trash_file=True)

    def refuse(_path):
        raise GLib.Error.new_literal(Gio.io_error_quark(), "No trash here", 15)

    monkeypatch.setattr("housekeeper.installations.trash_file", refuse)
    result = Installer().install(request, lambda *_: None)
    assert result.outcome == Outcome.SUCCESS and "No trash here" in result.message
    trashed = []
    monkeypatch.setattr("housekeeper.installations.trash_file", trashed.append)
    # The file was replaced after it was installed (here, during the install).
    real = backend.install_package_file

    def replaced(*args):
        outcome = real(*args)
        path.write_bytes(b"different rpm")
        return outcome

    monkeypatch.setattr(backend, "install_package_file", replaced)
    result = Installer().install(request, lambda *_: None)
    assert result.outcome == Outcome.SUCCESS and not trashed and path.exists()
    assert "so it was kept" in result.message


def test_an_installed_appimage_source_is_moved_to_the_trash(local_install, monkeypatch):
    root, installer = local_install
    trashed = []
    monkeypatch.setattr("housekeeper.installations.trash_file", trashed.append)
    image = root / "Notes_x86_64.AppImage"
    image.write_bytes(image_bytes())
    request = InstallRequest("appimage", str(image), trash_file=True)
    result = installer.install(request, lambda *_: None)
    assert result.outcome == Outcome.SUCCESS and trashed == [str(image)]
    # Web apps have no file to remove.
    result = installer.install(
        InstallRequest("web", "example.org/notes", trash_file=True), lambda *_: None
    )
    assert result.outcome == Outcome.SUCCESS and trashed == [str(image)]
