# Compatibility

## Runtime floor

Python 3.10, GTK 4.12, libadwaita 1.4, and PyGObject are required. Both Wayland and
X11 are intended targets. A GNOME Shell process is not required. Core discovery
uses XDG and freedesktop conventions rather than GNOME Shell internals.

| Environment | Inventory | Native package removal |
| --- | --- | --- |
| Fedora Workstation 43 / 44 / 45 | Supported | Implemented; tested backends currently require manual guidance |
| Other ordinary RPM distributions | RPM metadata when bindings are available | External system package manager |
| Ubuntu 24.04 / Debian 13 | Native DEB packaging; ownership, versions and sizes through dpkg-query | External system package manager |
| Arch Linux (rolling, x86_64) | Native pacman packaging; ownership, versions, sizes and installation dates | External system package manager |
| Manjaro / other Arch derivatives | Existing Pacman inventory adapter; not independently validated | External system package manager |
| Alpine | APK ownership, versions and software sizes; optional integrations | External system package manager |
| openSUSE | RPM metadata when bindings are available; optional integrations | External system package manager |
| OSTree / bootc / NixOS | Available desktop entries and optional integrations | Host changes remain manual |
| Missing optional provider | Other providers remain usable | Affected operation is unavailable |

Ubuntu 24.04 and Debian 13 have DEB build and runtime CI in addition to the Fedora
matrix. Current Arch has a separate rolling build/runtime CI target. Ubuntu 22.04 and Debian 12's default GTK libraries do not meet the runtime
floor. Other releases are not implicitly validated by sharing a package family.

This table describes intended behavior; the independently recorded checks in
[validation](validation.md) distinguish tested environments from future targets.
An RPM file alone does not make a distribution supported for native removal.
The sidebar's second category is named for the host's native package family,
even when that provider is not yet implemented. Unsupported categories explain
the limitation and do not relabel unknown or RPM-owned applications as DEB,
Pacman, or another native format. Only verified inventory populates source filters.

| Native operation | Fedora 43/44/45 | Ubuntu 24.04 / Debian 13 | Arch Linux | Other distributions |
| --- | --- | --- | --- | --- |
| Ownership, version and size | RPM bindings | dpkg-query | Installed ALPM database; real pacman package tested | Existing read-only adapters where available |
| Search and repository installation | PackageKit fixtures | Signed APT/PackageKit fixture with dependencies | AppStream/ALPM search tested; installation external | Backend-dependent; not validated |
| Open local package file | Fedora fixtures | Desktop acceptance pending | External pacman; `.pkg.tar.zst` import not implemented | Backend-dependent; not validated |
| Update installed applications | RPM/PackageKit | External package manager | External package manager | External package manager |
| Remove installed applications | Conservative preview; tested fallbacks | External package manager | External package manager | External package manager |
| Toggle native repositories | Fedora fixture | Desktop acceptance pending | Backend-dependent; not validated | Backend-dependent; not validated |
| Update Housekeeper itself | Supported RPM installations | Install a newer DEB externally | Install a newer package externally | External installation method |

Flatpak operations are a separate integration and do not gain cross-distribution
acceptance from these native package tests. A [real Ubuntu/Plasma VM](plasma-vm-validation.md)
also passes X11 repository installation with KDE Polkit, launcher icon changes,
and native Wayland startup/rendering. Remaining panel and cross-desktop coverage
is tracked in the [desktop checks](desktop-acceptance.md).

The tested Fedora 43 PackageKit/DNF backend rejects `allow_deps=false`. The tested
Fedora 44 PackageKit/DNF5 backend reports success with an empty removal preview for
the fixture package. Housekeeper refuses execution in both cases and shows a
source-specific command for review. Passing these fallback tests is not evidence
of a successful real RPM removal or graphical Polkit authentication.

## Source-specific details

- Software Sources in Preferences reads and toggles native repositories through
  the host's PackageKit backend. Native source creation/deletion remains external.
  Flatpak source listing, toggles and `.flatpakrepo` imports use libflatpak and keep
  user, default system and named system installations separate. Missing integrations
  produce a per-provider explanation. Imports enable signature verification by
  default and disclose an explicit disabled setting before confirmation.
- Pacman reads installed ALPM `desc`/`files` records, including AUR builds installed
  through Pacman. `pacman-conf` supplies custom database and installation roots.
  Fileless metapackages are valid; missing file lists for nonempty packages still
  prevent a negative ownership answer. AUR search/build and local `.pkg.tar.zst`
  installation are not implemented.
- APK reads `/lib/apk/db/installed`; downloaded repository indexes and package archive
  sizes are not used. Broken package records are excluded.
- Snap reads active app revisions through snapd's local `/v2/snaps` endpoint. The
  daemon's desktop-file paths establish ownership. The reported snap size excludes
  data, base snaps, shared runtimes, and inactive revisions. Exported desktop entries
  are discovered even when the Snap desktop directory is missing from XDG_DATA_DIRS.
- Nix, Guix, Portage, XBPS and eopkg do not yet have software-size adapters. Their
  native category labels do not imply package attribution or size support.
- DEB identifies installed owners of desktop files, including verified icon overrides.
  Software size uses the package's declared installed size; unowned launchers and
  ambiguous or diverted files remain unknown. No APT metadata refresh is needed.
- Flatpak enumerates user, system, and named system installations. Different branches
  and installation scopes remain distinct. Runtime refs are not listed as apps.
- Chrome and Chromium web apps retain the profile and explicit data directory from
  their entry. Other Chromium derivatives and sandboxed browser wrappers are manual
  unless their launch structure can be identified without ambiguity.
- PWAsForFirefox entries are identified by their `firefoxpwa site launch` command.
- AppImage identification checks ELF/type markers rather than a filename suffix.
  Trash requires successful negative answers from every applicable supported file
  ownership backend (RPM, dpkg, Pacman, APK, Flatpak and Snap). Unavailable or
  conflicting ownership remains manual, including on non-RPM systems.
- An entry supplied by an unsupported manager is still shown. Removing a shortcut
  alone is never presented as uninstalling the application.
- Hidden and auxiliary entries are opt-in. Explicit hidden overrides continue to
  suppress matching synthetic Flatpak entries.

## Adding applications

Native package installation uses the host's PackageKit backend for RPM, DEB and
other supported native families. The backend and its introspection bindings must
be installed and support package search and installation. App search uses the
AppStream introspection bindings and the distribution catalogue (`appstream` and
`appstream-data` on Fedora) when present; without them, or for repositories that
publish no AppStream metadata, it searches package names limited to packages that
provide a desktop application. Flatpak search uses each remote's AppStream data as
Flatpak last downloaded it; a remote that has none yet shows app IDs until it is
updated, for example by `flatpak update --appstream`. Immutable systems retain
external management. Existing update/removal restrictions are independent of this
new installation path. A signed local RPM and its dependency install successfully
in the Fedora 44 integration fixture. Other native backends and desktop authorization
acceptance still need testing; synthetic tests cover target selection,
trusted-package flags, errors and cancellation.

Pacman is an explicit exception: search is available, but installation remains
external. PackageKit 1.4.0's [ALPM install implementation](https://github.com/PackageKit/PackageKit/blob/v1.4.0/backends/alpm/pk-alpm-sync.c)
queues all available upgrades even for a single requested package. An offline
fixture reproduces an unrelated upgrade in the simulation; Housekeeper refuses
the actual installation before contacting PackageKit. Its details page explains
the external path and still permits choosing a Flatpak source. Supporting this
transaction would require a system-upgrade preview and authorization flow.
Arch [does not support partial upgrades](https://wiki.archlinux.org/title/System_maintenance#Partial_upgrades_are_unsupported).

Flatpak installation needs libflatpak and at least one configured remote. Search
results show the remote, installation scope and branch; dependencies come from
configured remotes. The offline integration fixture verifies a real user-scope app
and runtime installation. System and custom-scope authorization remain desktop
acceptance checks. Snap search needs snapd, and its installation handoff needs an
application that handles `snap://` links.

Web launchers require an installed native Chrome or Chromium executable. They do
not register a PWA inside the browser. Verified Housekeeper launchers offer Uninstall,
which moves their desktop file to Trash and keeps browser data and icons. Other web
apps retain browser management. AppImage imports accept locally selected type
1 or type 2 AppImages and use the filename as the default display name. Importing
does not extract embedded icons, execute the file, or install FUSE/runtime dependencies.
Both forms allow a custom desktop icon from a local image. Housekeeper validates and
stores a normalized copy, so the selected image can be moved or deleted afterward.
New Web Apps try the website's declared icon and `/favicon.ico` during installation;
offline, inaccessible or invalid icons use the generic browser icon. This does not
require a third-party favicon service. AppImages default to the standard GNOME
executable icon. Custom selections override either default.

Web App launchers select the browser's Default profile and include matching Wayland
desktop IDs and X11 StartupWMClass values, so their windows can group under the
website's own name and icon. These remain URL apps, without registration in Chrome's
installed-PWA database. Earlier `housekeeper-web-*.desktop` launchers must be removed
and installed again to receive this integration; their browser data is kept.

Application icon changes are independent of installation source: native packages,
Flatpak, Snap, web apps, AppImages and other desktop apps use the same all-launcher
and named-icon override path. Named overrides need a GNOME session (identified by
`XDG_CURRENT_DESKTOP`) and a writable GNOME `icon-theme` setting. In KDE Plasma,
Xfce, Cinnamon, MATE, Hyprland, Sway and unknown sessions, only launchers change,
even if GNOME schemas are installed. Locked or missing GNOME settings use the same
fallback. Changes and resets made there are still recorded, and the next Housekeeper
launch in a GNOME session applies them, so a reset elsewhere does not leave a custom
named icon behind in GNOME.
The generated theme inherits the current theme and never changes installed icons.
It contains the custom PNGs so Flatpak apps such as Flatseal can load them by
name without access to Housekeeper's data directory. The next Housekeeper launch
in GNOME rebuilds older themes that used absolute symbolic links.
Shared and generic names are deliberately excluded. Changing themes while Housekeeper
is closed suspends named overrides until its next launch; desktop-file overrides
remain in place. Running windows still need the correct desktop association, and
extensions that use their own file paths or embedded icons can bypass both mechanisms.
This feature covers desktop integration, not application content or tray icons.

Optional `squashfs-tools` enables automatic desktop ID and window-class integration
for type-2 AppImages. Old imported launchers gain a missing window class when their
icon is changed. Type-1 images, symlinked root desktop files, ambiguous metadata and
missing readers keep generic integration. Import never executes the selected file.

## Application updates

RPM update capability is checked independently of removal capability. Fedora 43
and 44 ordinary systems use PackageKit to refresh metadata and simulate an exact
application update with its dependencies. Unsupported roles, incomplete previews,
stale installed metadata, extra removals, or downgrades produce management guidance.
The RPM database is checked independently of PackageKit's cached installed inventory.
Immutable/declarative systems and other distributions retain external native management.
Both Fedora backends pass signed local application/dependency upgrades and denied
authorization fixtures; these successful update tests do not change the removal
limitations documented above.

Flatpak update previews require libflatpak 1.9.1 or newer. User, system, and named
installations retain their own paths, refs, branches, and origins. Real local update
fixtures currently exercise user scope; system and custom installation authorization
still require desktop acceptance checks. Missing optional bindings do not prevent
startup or source-specific instructions.

Single-app and selected/all-app batches use the same provider restrictions. Only
explicitly requested application updates are supported. Dependencies and
extensions can be installed or updated after preview; new source configuration,
application migration, runtime cleanup, release upgrades, and automatic restart are
outside this feature. An application with no configured update source cannot be
updated from its package file or release website automatically. AppImage, web apps,
Steam games, and Housekeeper itself provide update instructions.

## Expansion policy

DEB ownership and native packaging are implemented. The signed offline APT fixture
tests repository installation with dependencies and denied authorization on Ubuntu
24.04 and Debian 13. It does not validate local `.deb` installation, repository
toggles or graphical Polkit dialogs on those platforms. Native DEB update/removal
remain external. A separate [Plasma VM run](plasma-vm-validation.md) covers real
X11 graphical authentication and native Wayland startup on Ubuntu 24.04.5.
See [desktop acceptance](desktop-acceptance.md) for the remaining GNOME and Plasma
checks; the container KDE session-identity smoke test is not a Plasma session.

Arch native packaging and installed-package metadata now have a container validation
target; real Arch desktop acceptance remains pending. openSUSE needs independent
packaging and backend validation. Immutable and declarative environments need their
own host-layer semantics. Capability checks and fixture-based removal tests are
required before enabling an operation on a new platform.

A future Flatpak distribution of Housekeeper needs a separate host-access design
and review. The native packages are not sandboxed frontends. Older GNOME installations
below the runtime floor require a suitable bundled runtime or a later compatibility
project; supporting GNOME does not imply every historical library version is supported.

System Flatpak updates use the standard system-helper path: Flatpak rejects explicit
commit requests from an unprivileged client before normal update authorization.
Housekeeper verifies every resolved commit against the preview before deployment;
changed targets still require another preview. User installations retain explicit
commit pinning. Polkit handles system authorization with the desktop agent and its
configured password/fingerprint methods; system policy may authorize without prompting.
