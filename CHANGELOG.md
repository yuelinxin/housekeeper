# Changelog

## 0.5.3 — 2026-12-29

- Custom icons now appear in Flatseal and other sandboxed apps that use the
  GNOME icon theme. Open Housekeeper once in GNOME to repair existing icons.
- App details no longer repeat the same installation information or file paths.
- The **Install From** menu shows each source’s version alongside the
  **Installed** badge. If a source supplies no version, it shows **Unknown**.
- Flatpak search hides retired apps that declare a replacement. You can still
  manage installed copies.
- Eligible RPM apps show **Uninstall** again when the system finds their
  launcher through a directory linked to `/usr/bin`. Housekeeper still checks
  package ownership, file contents and symbolic links before making changes.

## 0.5.2 — 2026-12-26

- Housekeeper’s tuxedo now fills more of the icon in your launcher and dock.
  Both the color and monochrome icons keep their rounded corners without
  the extra transparent margins.

## 0.5.1 — 2026-12-26

- Housekeeper has a new app icon. Look for a black tuxedo, white shirt and
  red bow tie in your app launcher. The monochrome icon now matches it.

## 0.5.0 — 2026-12-26

- Open results in Install Apps as soon as a source responds. Other sources can
  finish searching without changing your selected package.
- Use the arrow on the Install button to see or change the source, even when
  only one is available. Review the developer, version and estimated installed
  size, and browse or enlarge screenshots supplied by the source.
- Keep the app icon, name and actions on one row. During installation, progress
  and Cancel stay beside the app name, including in narrow windows.
- Check for updates when Housekeeper opens by default. Automatic checks respect
  the daily or weekly interval. You can still check manually or when opening Updates.
- Cancel downloads more quickly. After 30 seconds without new results or progress,
  Install Apps and Updates show a timeout and request cancellation. Partial search
  results stay available. Package managers can finish a write that cannot be
  interrupted safely. Adjust the timeout in Preferences → General → Network.

## 0.4.0 — 2026-11-24

- Add native packages for Ubuntu 24.04, Debian 13 and current Arch Linux, attached
  to each GitHub release with the generated PKGBUILD. DEB and Pacman apps show their
  package, version, size and installation date; native updates, removal and Pacman
  installation stay in the system package manager. These packages are a preview:
  they are tested in containers, and real desktop sessions are only partly checked.
- Bundle the interface's symbolic icons so the sidebar, toolbar and status icons are
  present and consistent in KDE Plasma, Hyprland and other desktops whose icon
  theme lacks them.
- Change the GNOME icon theme only in GNOME sessions. Custom icons set or restored in
  another desktop change its launchers and are applied to GNOME's docks and panels the
  next time Housekeeper starts there, so a restored icon no longer stays in GNOME.
- Skip desktop files for links and services, such as one KDE installs, instead of
  reporting them as unreadable applications.
- Refuse Pacman installation through PackageKit, which also upgrades unrelated system
  packages; the details page explains the pacman command and still offers Flatpak.
- Count fileless Arch metapackages such as `base` as valid package records.
- Offer to open only the system's own package type from the file manager: RPM on
  Fedora, DEB on Ubuntu and Debian, and neither on Arch.

## 0.3.6 — 2026-11-10

- Support Fedora 45. Checking for updates, and updating, installing and removing
  system packages, were turned off there because RPM management only allowed Fedora
  43 and 44.
- Notice software source changes between an update preview and the update on Fedora
  45, which keeps its repositories in /usr/share/dnf5/repos.d, and in dnf5 repository
  overrides and configuration drop-ins.
