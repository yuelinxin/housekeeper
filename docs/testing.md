# Testing and releases

## Local tests

`test_app_icons.py` exercises application-wide icon changes for every source,
multi-launcher updates, real GTK named-icon lookup (including Chromium task-panel
names), theme inheritance/rebasing, generic/shared-name exclusion, reset, concurrent
updates and rollback. Theme settings are injected; no host preferences change.
`test_appimage_identity.py` builds temporary SquashFS fixtures when `squashfs-tools`
is available and checks embedded identity import, collisions, old-launcher repair,
ambiguous metadata and bounded reads. Fixture AppImages are never executed.
A stalled metadata reader exercises cancellation, cleanup of the imported copy
and preservation of the original file.

`test_transfers.py` blocks a real loopback connection in an isolated download
process. It checks that cancellation ends the read, leaves a simultaneous
connection to the same destination and local IPC usable, and preserves partial
results. It also cancels a web installation during a stalled HTTP response and
checks that no launcher is published. Batch tests cover cancellation between a
group download and the first preview. GTK smoke sends late progress messages
after Cancel and checks that the progress bars stay still.

GTK smoke triggers the inactivity timer during search, installation, update checks
and update batches. It covers automatic cancellation, stopped spinners, retrying a
search, preserving partial results, late responses and the configurable 30-second
default. Batch tests verify that source percentages remain visible during checks
and group downloads while overall progress stays unchanged. They also verify
that a non-interruptible write can finish before the batch stops.

`test_repositories.py` covers separate user/system Flatpak sources, partial backend
failures, exact native repository IDs, stale configuration, cancellation, duplicate
names, bounded imports, HTTPS-only redirect hops, declared signature verification and
confirmation bytes. Service tests cover serialized writes, search cancellation, a finished
search never clearing a newer one, and catalogue invalidation after both successful and
failed changes.
GTK smoke verifies lazy loading in Preferences, source switches, failure recovery,
add/confirm/cancel flows, busy refusals shown inside Preferences, narrow layout and late
callbacks after closing. Set
`HOUSEKEEPER_SMOKE_SOURCES_ONLY=1` for these UI flows and the
`preferences-software-sources.png` capture.

`integration_repositories.py` runs only in a disposable Fedora container with
`HOUSEKEEPER_DISPOSABLE_TEST=1` and `PYTHONPATH=src`. It creates two temporary native
repositories with the same display name and tests listing, exact-ID enable/disable,
and stale-state rejection through real PackageKit as an unprivileged user. Temporary
Polkit rules provide test authorization; no packages are downloaded or installed.

`test_installations.py` covers URL validation and desktop Exec escaping, browser
selection, AppImage import/rollback/duplicate handling, AppStream-first native search
(packaged desktop apps only, named apps first, installed builds marked, a real
libappstream fixture catalogue), the GUI-filtered name fallback, per-remote Flatpak
AppStream catalogues (names, the largest cached icon, excluded addons, unlisted apps,
installed apps marked and other remotes' copies of them left out, reuse until replaced), phrase queries (whole phrase for AppStream, longest word
for name search), fuzzy package ranking,
exact PackageKit IDs, trusted flags, Flatpak scope/remote/ref preservation and
a runtime offered by several remotes. Tests check that installed catalogue matches
arrive before the native fallback and that one Flatpak remote can report results
before the next is queried. Service tests hold a search open while another source
finishes and cover cancellation of queued installations and obsolete searches.
Icon installation regressions cover both local app types,
durable PNG copies, restoring defaults, duplicate launchers, invalid/oversized images
and rollback, including removal of icons a failed or cancelled install added. GTK smoke checks icon selection, preview, reset, invalid images and
file-picker callbacks arriving after the window closes. It also checks the Install Apps
entry points, batches arriving out of preference order, stale search responses,
the progress indicator, and merged rows. It checks the Install button's source menu
with one or more sources, including when the main action is disabled. New sources
keep the selected package, and choosing a source does not start an installation.
The details checks cover developer and publisher labels, version changes, missing
fields, installed versions and keeping package architectures and Flatpak branches
out of the version row.
Size tests cover installed versus download bytes, exact PackageKit IDs, local
files, unknown sizes and late replies after switching sources. GTK smoke checks
the formatted estimate and the installed copy's inventory size.
It also covers the preferred-source order, website detection,
URL errors, automatic AppImage names, file drops and files opened with Housekeeper, the Snap Store handoff, installed
results (badge, View Details opening the installed app over the install page and back,
choosing another source, an installed package without an app), installation
results and inventory refresh. Service tests cover a failing source not stopping the
others, a rejected query failing once, and file reads that a newer search replaces.

Screenshot tests use AppStream XML, Snap responses and local images. They cover
default ordering, resolution selection, deduplication, HTTPS redirects, download
limits, scaling and stale callbacks. GTK smoke checks the carousel, opening the
selected screenshot in a larger window and switching between sources with multiple,
single, broken or missing images. It saves `install-screenshots.png`.

File installation tests cover type detection, `.flatpakref` review (signing key,
suggested source, runtimes refused), installing the reviewed bytes, refusing a file
changed after review, PackageKit local details, wrong-format packages, and requiring
the explicit switch for unverified packages. GTK smoke checks file dispatch, the
`.flatpakrepo` hand-off to Software Sources, read failures, the package and Flatpak
pages, and the requests they send. Set `HOUSEKEEPER_SMOKE_INSTALL_ONLY=1`
to run just these UI flows and capture the Install Apps page.
`test_website_icons.py` checks redirects, relative/base URLs, size preference, invalid
images, bounded downloads, disallowed URL schemes, cancellation, timeout fallback and
an actual HTTP download from a local fixture server. Installation tests verify that
custom icon reset restores the website icon and AppImages use the executable icon.
Web-launcher regressions follow creation through inventory classification and direct
Uninstall, preserving browser data, icons and unrelated files. Changed contents,
inodes, symlinks, package ownership and tampered plans stop removal; a symlinked data
directory does not. Trash failures
keep the launcher. External shortcuts and browser PWAs retain external management;
creation markers alone never authorize removal. Launchers are written as UTF-8
whatever the session locale is. GTK smoke checks removal confirmation, cancellation,
the exact file preview, successful completion and inventory refresh.

`integration_web_identity.py` runs real Chrome against disposable Xvfb and headless
Weston displays. It first starts an ordinary Chrome window, then launches three
generated website desktop entries in that same temporary browser profile. X11
instances must match StartupWMClass, and Wayland `set_app_id` messages must match
the desktop filename. It requires a disposable container with Chrome mounted
read-only at `/opt/google/chrome`, Weston, Xvfb and xwininfo, plus
`HOUSEKEEPER_DISPOSABLE_TEST=1`. It never opens the user's Chrome profile or display.

`integration_install.py` exports a tiny signed local Flatpak application and runtime,
imports its repository through `RepositoryManager`, verifies its signature settings,
rejects duplicate sources, and toggles the source. It then searches by a partial name,
installs the selected result, and checks both installed refs and the desktop export.
Disabling the source afterward must leave the application installed.
Run it as an unprivileged user in a disposable test
container with `HOUSEKEEPER_DISPOSABLE_TEST=1`, `PYTHONPATH=src` and the isolated
D-Bus session from the examples below.

`integration_install_system_runtime.py` starts as root only in the disposable
container, with the same opt-in variable and `PYTHONPATH=src`. It installs a tiny
system runtime, then runs the application installer as an unprivileged user with
an app-only repository. It verifies the desktop export, an unchanged system runtime
commit, and the absence of a duplicate user runtime. No fixture application runs.

`integration_package_install.py` runs as root **only inside the disposable test
container** with the same opt-in variable. It reuses the signed RPM fixtures from
`integration_rpm_update.py`, starts temporary D-Bus/Polkit/PackageKit daemons and
performs the actual search and install as the fixture user. It verifies a signed
application and its dependency. The image needs `rpm-sign` and `createrepo_c` as
listed in `tests/Containerfile`. Neither fixture runs the application itself.

Service tests verify that management requests queue behind inventory scans, previews
and batch checks use the completed inventory, failed scans still release queued work,
and a cancellation asked for while a request is queued withdraws it without contacting
a provider. A queued icon change is rejected when the completed scan no longer lists
the launcher the window validated. GTK smoke checks that existing details and launch
actions remain available during background scans, conflicting management operations
remain blocked, a queued operation offers a usable Cancel, and an inventory arriving
mid-operation defers its Updates reconciliation until the operation ends. Automatic
refresh requests coalesce for 30 seconds, wait for file changes to settle, observe the
five-minute cooldown of a successful scan and the shorter one of a failed scan. Manual
refresh bypasses the cooldown and turning off automatic refresh cancels its pending
timer.
Update regressions cover single-app checks, list refreshes and update confirmations
during scans, plus confirmed updates waiting for a scan before execution. Repeated
list refreshes (including F5) reuse the active check without displaying a busy toast.

Removal tests request cancellation before client setup, during the RPM handshake,
and inside RPM/Flatpak backend calls; synthetic backends must receive cancellation
without reporting completed removals. DEB tests report both metadata and ownership
query failures as UNAVAILABLE attribution for every launcher of a scan while running
dpkg-query once per index; only the fresh index of a later scan retries. Ownership
tests distinguish all-inapplicable databases from missing or failed queries, including
the default AppImage preview/execution path with a simulated Trash callback.

RPM activation tests use the canonical D-Bus resolver to reject inaccessible,
oversized, malformed, duplicate, or swapped service overrides and enforce exact
filenames in the runtime directory. GTK smoke excludes hidden and uncheckable
launchers from update summaries and checks singular update/unsupported-app text;
plural messages use gettext plural selection.

Inventory regressions require merged records to own copies of entries from every
input, including entries appended to an existing group. A partial callback may
change its snapshot without affecting reused scanner entries or final records.
Hidden-overlay lookup uses exact desktop IDs and leaves provider records unchanged.
RPM removal revalidates ownership once during its fresh execution preview; stale
launcher and non-host-database tests supply valid plans and still stop before any
PackageKit call. GTK smoke checks centered disclosure geometry in both states,
full-width expanded contents, and alias deduplication in the visible summary. The
disclosure reports its expanded state as a tristate integer, never a bool. Batch
checks name every launcher of an installation once, the checked application first.

Scan audit regressions live in `test_scan_regressions.py`, `test_attribution.py`,
`test_flatpak_attribution.py`, `test_launch.py`, and `test_file_ownership.py`.
They cover provider permutations, conflicting owners, changed installation selectors,
current deployment exports, spoofed command names, XDG defaults, environment lookup,
format-identifiable AppImage fixtures, and unavailable versus negative file queries.
Batch/cache tests verify component completion, evidence-bound previews and rejection
of schema 1; cached plans round-trip their sandbox permission and in-use process
disclosures, and a plan missing one is ignored rather than restored as harmless. GTK smoke
checks that conflict records cannot invoke direct operations.

`test_processes.py` builds a synthetic procfs to check that executables and mapped files
are separated, that a replaced binary still running is matched by path, and that a denied
or exited process is skipped instead of counted as idle. It uses absent entries rather
than permission modes, which root would bypass. RPM update tests cover the preview's
in-use lists, that they stay out of the fingerprint, that quitting a program before
updating still executes, and that a program started after the preview stops execution.
Flatpak tests cover instance disclosure without blocking, and ignore other refs. GTK
smoke checks that the card carries only the action, that the paths appear in Details
with a bounded remainder, that a running Flatpak is disclosed without a quit
instruction, and that it keeps the neutral accent while permissions and replaced files
take the warning accent. The disposable RPM container additionally resolves real package file
lists and detects a real running process.
The AppImage transaction fixture remains confined to the disposable container.


`test_rpm_attribution.py` uses temporary files and synthetic installed RPM metadata to
verify launcher/entry-point digests, symlink targets, shared command dependencies,
dependency versions and architectures, PATH shadowing, D-Bus service ownership and
user precedence, and provider revalidation after a launcher changes. Unverified apps
retain their RPM source but cannot enter update batches or direct management. Dependency
comparison cases use the optional RPM Python bindings; other cases run without them.

Update preference regressions cover daily/weekly expiry boundaries, cache source
matching (including older caches), and skipping disabled providers while passing
the complete inventory to enabled providers. GTK smoke exercises manual entry,
manual refresh, deferred-entry cancellation, weekly checks, source switches,
both sources disabled, late results after a source change, and Preferences controls.

`test_self_update.py` covers install-method detection (Flatpak sandbox ahead of package
ownership, Snap, source checkouts, RPM on supported and unsupported hosts, DEB, Pacman,
APK, unowned, ambiguous and unreadable ownership), choosing the host package record,
refusing sources Housekeeper cannot update and explaining them in the check's report,
keeping Housekeeper out of the Updates list
and its unsupported count, reusing RPM discovery, isolating its check failure, caching
its update, and restart decisions and arguments. `test_updates.py` checks that RPM
previews and executions accept Housekeeper's package only in self-update mode. GTK
smoke checks the sidebar row, its confirmation and restart, a cancelled update keeping
the offer, Updates details for an installation it cannot update, and withdrawing a
stale offer.
`tests/manual_self_update.py` opens the checkout with a pretend Housekeeper update for
trying the card by hand: success and `--partial` restart, `--fail` does not, and
`--flatpak` shows the guidance in Updates details. Other apps are still checked for
real; settings stay in memory and update results in a temporary cache.

GTK smoke checks that single and batch update confirmations start with Details
collapsed, show short summaries, retain complete transaction and authorization
information (including installation and target) in the expander, and omit launcher
aliases from the heading while showing them in the visible summary. The removal
confirmation also starts collapsed and keeps the plan's exact targets in the same
expander. Both batch and details-page confirmations disclose shared installations.
The list and dialog use
the same version text for RPM versions, packaging-only revisions, Flatpak commits,
and missing primary changes. The expanded preview is captured separately from the
default compact dialog. Cache tests bound snapshot serialization to once per app
per load, including inventories with many apps and only one pending update.

`test_sorting.py` checks numeric order, unknown and zero values, deterministic ties,
timestamp validation, RPM metadata reuse and Flatpak installation separation. Package
fixtures verify Pacman and Snap dates and keep unsupported dates unknown. GTK smoke
exercises the settings action, both views, filters, selection, inventory refreshes,
and the sort menu at 360 pixels wide. At that width, the external view buttons
must remain mapped and the header's minimum width must fit the window.

`test_flatpak_history.py` verifies Last Updated from structured journal timestamps,
default/user/named installation matching, user isolation, exact refs and commits,
reinstall/removal boundaries, malformed or absent records, and bounded journal
queries. GTK smoke checks the Last Updated menu label using an isolated display.

`test_packages.py` exercises installed Pacman and APK database fixtures, custom
Pacman roots, missing sizes, changed versions, ambiguous desktop ownership, and
provider failures. Snap tests cover active revisions, exclusion of bases and old
revisions, and HTTP transport over a temporary Unix socket (no real snap daemon or
applications are modified). GTK smoke checks DEB, Pacman, APK and Snap source rows
and their details-page management guidance. These fixtures do not replace tests on
actual Arch/Alpine desktops or a live snapd installation.

`test_platforms.py` checks native package labels, `ID_LIKE` inheritance, ID priority
and unknown/missing os-release fallback. GTK smoke checks the second sidebar row
against the actual host, keeps unsupported native categories selected across refresh,
and ensures RPM fixtures retain their source when run on Ubuntu.

`test_appearance.py` covers durable icon images, per-user desktop precedence,
restoring originals, preserving translations/actions/comments, conflicting and
symlinked launchers, and verified RPM/Flatpak attribution. GTK smoke additionally
exercises icon theme notifications, custom icon labels, the Technical Details path,
Appearance's position at the bottom, and the real serialized icon save/refresh/reset
flow using temporary launchers and a simulated file chooser. `appearance-light.png`
shows the new controls. No personal launcher is edited by these tests.

Unit tests exercise ownership, XDG overrides, invalid and hidden launchers, browser
profile identity, conservative removal plans, changed targets, and partial failures.
Run them with the system Python so GObject introspection modules are available.

```sh
PYTHONPATH=src /usr/bin/python3 -m pytest -q
ruff check src tests build-aux
ruff format --check src tests build-aux
mypy
```

Mypy keeps strict checking for the seven modules listed in `pyproject.toml`.
`follow_imports = "silent"` retains type information from imported modules while
limiting diagnostics to the explicit check targets; plain `mypy` uses this policy
both locally and in CI.

`tests/smoke_ui.py` uses synthetic records and does not invoke real uninstall
or update providers. It exercises list/grid switching, search, details, narrow layout, themes,
preferences, and About. The output is captured from Housekeeper's own rendered widget,
not the desktop or another application. Set `HOUSEKEEPER_SCREENSHOT_DIR` to choose
the output directory. The custom D-Bus configuration avoids activating unrelated
desktop services during tests.

`tests/benchmark_startup.py` opens a real, read-only inventory in an isolated session
with in-memory preferences, reports startup time and peak RSS, and closes it. It
does not remove applications. Run it using the same D-Bus wrapper as the smoke test.
Timing starts before GTK imports and excludes process creation. The synthetic smoke
test separately measures filtering with 1,000 records and asserts the matching result
count. It reports elapsed time without a pass/fail latency threshold, since shared
CI runners have variable CPU and rendering costs. Its peak RSS includes rendering
screenshots and is not an idle-memory measurement.

GTK smoke also resolves every symbolic icon referenced by the UI against the
active theme, Adwaita, Breeze, Breeze Dark and an empty theme with no filesystem
search path. It requires a real symbolic asset from Housekeeper's GResource at
16/32 pixels in both LTR and RTL, including the expected directional variant.
This catches missing sidebar icons and accidental dependence on a desktop's
artwork while checking that the display's icon theme stays unchanged.

`tests/stress_icons.py --runs 20` starts fresh GTK processes with generated SVG icons
containing text. It checks themed and file icons, missing-icon fallbacks, resizing,
theme refresh, and signal cleanup. It never reads the application inventory. Use the
same D-Bus wrapper as the smoke test, adding `xvfb-run -a` without a real display.
CI runs five repetitions on each tested GTK runtime. See [the startup crash
investigation](startup-crash.md) for the original failure and mitigation.

Update tests also cover candidate identity, dependency and repository changes,
stale PackageKit inventory, update cancellation, Flatpak commit pinning, partial
completion, and task submission failures. GTK smoke checks that the app icon,
description and right-aligned actions share one row even in a narrow window.
It also verifies keyboard focus, current/cancelled checks, confirmation defaults,
stale callbacks, deferred refresh, and update progress. Its additional screenshots
are `details-narrow.png` and `update-preview.png`.

`test_activity.py` covers the activity log: in-place progress, results moving to
Recent, outcome-less work dropped, the ten-result limit, Clear, relative times, page
keys, cancellability and listener removal. GTK smoke checks the Activity button's
spinner, live progress rows and their Cancel, a finished removal in Recent, a declined
operation left out, and Clear. It checks that the install header keeps the icon,
download status and right-aligned Cancel button vertically centered in wide and
narrow windows. Cancelling restores the summary and Install button. Other checks
cover the success toast, an app's update check on its details page with a stable
width under long messages, Cancel staying enabled across
backend phases and dimming once with "Cancelling…", and the Updates page's status
spinner during a check and after cancelling. Its screenshots are
`activity-button.png`, `activity-running.png`, `activity-recent.png`,
`install-progress.png`, `install-progress-wide.png`, `page-progress.png` and
`updates-checking.png`.

## Disposable Fedora environments

Local build outputs use the following directories:

- `build/`: the active Meson development build, including `housekeeper-dev`.
- `dist/sources/`: source archives produced by `build-aux/source_archive.py`.
- `dist/copr/`: current RPM and SRPM packages. Upload the `.src.rpm` file to COPR;
  install the `.noarch.rpm` matching your Fedora release. The validated packaging
  revision targets `0.1.15-1` for Fedora 43 and 44.
- `dist/archive/`: older packages and source archives, retained for reference.
- `work/logs/` and `work/screenshots/`: local diagnostics and current UI captures.
- `work/archive/`: historical UI captures and investigations. `work/containers/`
  and `work/python-tools/` are local tooling stores, not release artifacts.

Before building a new release, move the previous contents of `dist/copr/` into a
versioned directory under `dist/archive/`. If present, regenerate `SHA256SUMS`
after replacing packages: `(cd dist/copr && sha256sum *.rpm > SHA256SUMS)`.
CI uses `artifacts/`, `release-files/`, and `release-assets/` as temporary staging
directories; local package builds should use `dist/copr/` instead.

The container image contains build and test dependencies, not personal applications.
The source tree is mounted read-only; RPM installation modifies only the disposable
container. Integration scripts require a container marker and an explicit test flag.

```sh
podman build --build-arg FEDORA_VERSION=44 -t housekeeper-test:44 -f tests/Containerfile .
python3 build-aux/source_archive.py
mkdir -p dist/copr
podman run --rm --network none \
  -v "$PWD:/source:ro" -v "$PWD/dist/copr:/artifacts" \
  housekeeper-test:44 bash /source/build-aux/container_check.sh
podman run --rm --network none -v "$PWD:/source:ro" -w /source \
  -e HOUSEKEEPER_DISPOSABLE_TEST=1 \
  housekeeper-test:44 python3 tests/integration_host.py
```

On SELinux hosts, use `--security-opt label=disable` for these disposable test
containers to read the bind mount without relabeling the development checkout.
Repeat with Fedora 43. The packaging check builds RPM/SRPM artifacts, installs the
RPM, replaces that installed version, checks the command from another directory,
and removes Housekeeper from the container.

The real transaction harness starts an isolated system D-Bus and Polkit, builds two
fixture RPMs with a reverse dependency, and runs the provider as an unprivileged
test user. When the backend supports safe previews, it verifies dependency rejection,
an allowed removal, and denied authorization. Otherwise it verifies that the fixture
remains installed and prints an explicit limitation; it does not claim successful
removal or authorization coverage. Its Polkit rule exists only in the disposable container. A local
Flatpak repository supplies a tiny test app, so removal needs no downloaded runtime.
The harness verifies the default data-preserving uninstall, then reinstalls the
fixture and verifies explicit data deletion, permission reset, and preservation
of unrelated data and symlink targets. `test_flatpak_data.py` covers malformed IDs,
redirected parents, symlink swaps, cancellation, stale plans, failed uninstalls,
missing CLI support, and partial cleanup results. GTK smoke verifies both choices,
default preservation, cancellation, and omission for other providers. A temporary AppImage
and launcher exercise the real GIO Trash implementation and preservation of unrelated
application data. See [the validation record](validation.md) for observed results.

The update fixtures create a temporary signing key and a local RPM repository with
two application/dependency versions. They verify preview without installation, a
real signed update, a current-version check, and authorization denial. Update and
removal fallback results are recorded separately. Flatpak fixtures export a tiny
runtime and several application commits, then verify updating both, data preservation,
and rejection when dependencies change after preview. No fixture application is run.

PackageKit is started with `--keep-environment` and `GIO_USE_NETWORK_MONITOR=base`
only inside the disposable harness. This lets DNF5 read uncached `file://` payloads
instead of forcing all-cache mode when netlink sees no network interface. Containers
still run with `--network none`; no external network is available and no production
daemon configuration is changed.

## Ubuntu and Debian packages

`debian/` is standard debhelper packaging for Ubuntu 24.04 and Debian 13, using
Meson and dh_python3 for the private Python module directory. The package declares
GTK/libadwaita version floors and the SVG loader required for launcher icons.
PackageKit, libflatpak and AppStream integration are recommended dependencies,
not requirements for opening the application.

For a native build, install `build-essential`, `devscripts` and `equivs`, then
install build dependencies using `mk-build-deps` and run `dpkg-buildpackage`:

```sh
sudo mk-build-deps --install --remove --tool 'apt-get -y --no-install-recommends' debian/control
dpkg-buildpackage --no-sign -b
```

Run the complete checks in disposable containers instead of installing development
packages on the host. This example builds Ubuntu; use `debian:13` for Debian:

```sh
python3 build-aux/source_archive.py
podman build --target build --build-arg BASE_IMAGE=docker.io/library/ubuntu:24.04 -t housekeeper-deb-test -f tests/Containerfile.debian .
mkdir -p artifacts
podman run --rm --network none -v "$PWD:/source:ro" -v "$PWD/artifacts:/artifacts" housekeeper-deb-test bash /source/build-aux/debian_check.sh
for mode in allow deny; do
  podman run --rm --network none -v "$PWD:/source:ro" -e HOUSEKEEPER_DISPOSABLE_TEST=1 -e PYTHONPATH=/source/src housekeeper-deb-test python3 /source/tests/integration_deb_install.py "$mode"
done
podman build --target runtime --build-arg BASE_IMAGE=docker.io/library/ubuntu:24.04 -t housekeeper-deb-runtime -f tests/Containerfile.debian .
podman run --rm --network none housekeeper-deb-runtime
```

Use a separate checkout/output directory for each distribution: the runtime target
installs `artifacts/*.deb` from the build context. On SELinux hosts, add
`--security-opt label=disable` to the bind-mounted test runs. No host package
database, D-Bus socket or home directory should be mounted into these containers.

`debian_check.sh` validates a clean source build, the unit suite, GTK smoke with
GNOME and KDE session identities, fresh SVG startup, installed resources and
dpkg ownership, replacement and purge. It adds a distribution suffix to the DEB
version so release assets remain distinct. The separate runtime image installs
without Recommends and without build dependencies, then verifies the installed
entry point, schema, resources, SVG decoding and self-installation detection.

`integration_deb_install.py` builds tiny DEBs and a signed local APT repository.
It disables the disposable container's external sources, starts PackageKit and
Polkit, then searches and installs as an unprivileged user. The allowed fixture
checks both application and dependency versions and DEB attribution; the denied
fixture checks that neither package was installed. Network is disabled for both.
These policies test authorization outcomes, not the desktop authentication dialog.
Local `.deb` installation and native repository toggles remain desktop acceptance
items on these distributions.

## Arch packages

`packaging/arch/PKGBUILD.in` is rendered by `build-aux/arch_package.py` using the
current version and SHA256 of the clean source archive. The generated PKGBUILD and
its adjacent `housekeeper-VERSION-arch.tar.gz` can be built with `makepkg -si`.
The distinct archive name keeps the checksum paired with the Arch build when
release artifacts from multiple distributions are collected. No AUR publication
or repository configuration is performed.

```sh
python3 build-aux/source_archive.py
podman build --target build -t housekeeper-arch-test -f tests/Containerfile.arch .
mkdir -p artifacts/arch
podman run --rm --init --network none -v "$PWD:/source:ro" -v "$PWD/artifacts/arch:/artifacts" housekeeper-arch-test bash /source/build-aux/arch_check.sh
podman run --rm --init --network none -v "$PWD:/source:ro" -e HOUSEKEEPER_DISPOSABLE_TEST=1 -e PYTHONPATH=/source/src housekeeper-arch-test python /source/tests/integration_arch_install.py
podman build --target runtime --build-arg PACKAGE_DIR=artifacts/arch -t housekeeper-arch-runtime -f tests/Containerfile.arch .
podman run --rm --init --network none housekeeper-arch-runtime
```

On SELinux hosts, add `--security-opt label=disable` to the test runs, including
the minimal runtime run: Arch's glycin SVG loader uses a nested bubblewrap sandbox
that the host's default container label can block. Keep glycin's sandbox enabled;
no application setting or host SELinux policy needs changing.
The image uses a complete `pacman -Syu`, never a partial upgrade. Build images use
the current official Arch repositories: record `arch-environment.txt` with each
result instead of treating a rolling tag as a fixed platform version.

`arch_check.sh` invokes makepkg as an unprivileged user, verifies the source
checksum, runs unit and metadata checks, GTK smoke with GNOME and KDE session
identities, and five fresh SVG startups. It installs/reinstalls/removes the pacman
package and checks real ALPM attribution, size, installation date, ownership,
resources, GSettings and external update instructions. A separate runtime image
installs without build tools or optional PackageKit/Flatpak integrations. The
package is `any`; only x86_64 has been exercised.

`integration_arch_install.py` uses an unsigned, local fixture repository solely
to check transaction scope. It installs version 1 of an unrelated fixture, then
offers version 2 alongside a new application. AppStream search runs as an
unprivileged user. A direct ALPM installation simulation includes both the
requested package and the unrelated upgrade; Housekeeper's actual install entry
point refuses the operation and leaves both package states unchanged. This is not
a signature-validation or successful-installation test. GTK smoke checks the
external-install explanation and switching to an installable Flatpak source.
Desktop Polkit, repository toggles, and real Arch Plasma/GNOME sessions remain
separate acceptance checks.

## Manual desktop checks

Ubuntu 24.04, Debian 13 and KDE Plasma acceptance is tracked separately in
[native desktop acceptance](desktop-acceptance.md). The DEB container jobs use
Xvfb with both GNOME and KDE desktop identities; this exercises fallback behavior
with GNOME schemas installed, but does not validate a Plasma shell or graphical
authorization agent.

The [real Plasma VM record](plasma-vm-validation.md) documents the independent
Ubuntu 24.04.5 / Plasma 5.27 KVM environment, actual X11 installation and icon
checks, native Wayland startup, artifact hashes, console access and outstanding
acceptance items. Cloud images must give NetworkManager control of the guest
Ethernet device before using its online state to validate PackageKit downloads.

Before a public release, use Fedora Workstation virtual machines to check actual
GNOME Polkit dialogs (accept, deny, and dismiss), Orca, keyboard-only navigation,
fractional scaling, and an external browser/Steam management handoff. Container
authorization tests verify policy behavior but do not substitute for the graphical
authentication-agent dialog. Exercise real Wayland and X11 sessions separately.

Inspect a mixed inventory and compare effective visible desktop IDs with GIO. A
logical row can represent multiple identical launchers, so raw row counts need not
match the launcher's entry count. Unknown metadata must remain visibly unknown.

## Release process

Keep the version consistent in the Python package, Meson, RPM spec, Debian changelog,
AppStream release metadata and CHANGELOG; `tests/test_release_tools.py` fails when
they differ. Update the validation record. Review generated screenshots for synthetic
data only.

The tag workflow builds and validates Fedora 43/44/45, Ubuntu 24.04, Debian 13 and
current Arch Linux. Before creating the release, `build-aux/release_assets.py` checks
that the assets are exactly the source archive, three RPMs and SRPMs, the
`+ubuntu24.04` and `+debian13` DEBs, the Arch package, its PKGBUILD and source copy,
for the tagged version. The source archive is reproducible, so the Arch copy must be
byte-identical to the release source and match the PKGBUILD checksum. It then creates
a **draft** GitHub Release with those files and `SHA256SUMS`. Its notes are the
version's CHANGELOG section plus installation instructions from
`build-aux/release_notes.py`. It does not publish automatically. Tags and repository changes must be pushed deliberately; merely
building the app locally does not create a release.

Review installation instructions, platform claims, known limitations, and attached
files before publishing. Publishing a stable GitHub Release triggers
`.github/workflows/copr.yml`, which downloads and verifies one release SRPM and
uploads it to `yuelinxin/housekeeper` in COPR. COPR builds all chroots enabled in
that project. The Actions job waits for the result and fails if COPR reports a
failed build. Pre-releases are excluded. Users who enable the COPR repository receive
packages through normal DNF updates, which Housekeeper's own update also installs.

### One-time GitHub and COPR setup

1. Sign in as a COPR project owner or builder and open
   <https://copr.fedorainfracloud.org/api/>. Copy the entire generated configuration
   block, including `[copr-cli]`, `login`, `username`, `token`, and `copr_url`.
2. In the GitHub repository, open **Settings → Secrets and variables → Actions →
   New repository secret**. Name it `COPR_CONFIG` and paste that configuration.
   Keep it out of source files and release attachments. Refresh the secret when
   the COPR API credentials expire or are rotated.
3. Commit and push the workflow and helper with the other packaging fixes to the
   default branch before creating the next release tag. GitHub Actions must be
   enabled for the repository.

The normal sequence is: push a version tag, wait for **Draft release** to finish,
review the draft and its RPM/SRPM/checksum attachments, then click **Publish release**.
**Publish to COPR** starts automatically. It uses GitHub's token to download release
assets before uploading the SRPM, so it also works with a private GitHub repository.
The uploaded source and resulting packages are distributed through the COPR project.

For an existing release or a missed event, open **Actions → Publish to COPR → Run
workflow** on the default branch and enter its tag (for example `v0.1.15`). The
release must already be published and contain the validated SRPMs and `SHA256SUMS`.
A release containing only GitHub's automatic source ZIP/tarball will fail with an
explanation. Keep just one RPM revision per release; replace superseded RPM assets
and regenerate checksums before submitting a packaging revision.

Manual dispatch submits a new COPR build, so check for an existing successful or
running build before retrying. The job waits up to 90 minutes; if it times out,
check COPR before resubmitting because the remote build can continue. If publishing
is later automated using `GITHUB_TOKEN`, explicitly dispatch the COPR workflow:
GitHub does not start a second workflow for a release event generated by that token.

References: [COPR user documentation](https://docs.copr.fedorainfracloud.org/user_documentation.html),
[GitHub release events](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#release),
[triggering workflows](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow).

## Updates page and batch regression checks

Cache and GTK smoke regressions cover removing successfully updated installations from
the remaining list after both batch and details-page updates, including unchanged
inventory records. They check preserved selection, count, original
check time, cache restoration, partial completion, cancellation/failure, duplicate
launcher identities, incomplete check details, and the final up-to-date empty state.
After the last listed update completes, the up-to-date state survives inventory
changes limited to the completed installations and cache restoration. Unrelated
changes still mark the report stale, including pending rows pruned before completion,
new installations during an update, and details-page updates after an empty report.
The live page and restored cache must agree even when an unrelated change is observed
before the completion callback.

`test_batch_updates.py` covers duplicate installation grouping, separate installations,
incomplete checks, cancellation, shared dependencies, changed sources or targets,
stopping a batch after partial completion, reporting each item's progress and
completion as it happens, and downloading RPM updates in groups of the Parallel
Downloads preference, falling back to each update's own download when a group fails. Service tests cover batch task exclusivity
and cancellation before submission completes. Synthetic GTK smoke exercises the bottom
sidebar row, per-app checkboxes, Update Selected/Update All confirmation, narrow layout,
partial results, and navigation back to the inventory without executing package updates.
While a batch runs, the list stays in place with a progress bar on each confirmed row
and Cancel in the footer; finished rows leave the list at once.
The up-to-date state hides the summary and footer and shows the last check time and
Check for Updates on the status page (`updates-current.png`).

The offline Flatpak integration fixture publishes two applications sharing a runtime.
Both previews include that runtime; the batch must update it once, reconcile the second
preview, and verify both applications' exact target commits and retained personal data.
It then publishes only a newer runtime and verifies an empty application update list.

Update discovery regressions check one Flatpak query per installation, one RPM
refresh/update query for 101 desktop records, previews only for matching candidates,
exact architecture/branch matching, hidden NoDisplay entries, retained dependencies,
same-commit repairs, legacy cache filtering, failed sources and cancellation. Query
counts verify eliminated repeated work; they are not elapsed-time benchmarks.

The signed RPM fixture also installs two version-1 applications with a shared strict
versioned dependency, then checks and updates both in a batch. Version queries must
show version 2 for both applications and the dependency. A package already updated
as part of the preceding transaction is not executed again.

## System Flatpak authorization regression

`integration_flatpak_system_update.py` builds a signed local system repository and
runs the client as an unprivileged user. It reproduces the explicit-commit root
permission error, verifies that policy denial and a stale target cannot deploy,
and checks that the normal system-helper update reaches the confirmed commit while
preserving personal data. The harness starts the helper directly because container
D-Bus service activation cannot use its normal setuid launcher. Without `/dev/fuse`,
the fixture sets `FLATPAK_REVOKEFS_FUSE=/usr/bin/false` to exercise Flatpak's signed
child-repository fallback. Production helper and FUSE configuration remain unchanged.
Graphical password/fingerprint prompts still require a desktop authentication agent;
the fixture exercises Polkit allow/deny rules rather than collecting credentials.

The system Flatpak fixture also serves a deliberately slow extra-data payload over
localhost in the network-isolated container. After transfer begins, it requests
cancellation, checks that the payload was only partially transferred, and verifies
the app commit and personal data remain unchanged. The client runs in a worker with
a GLib main loop, matching the desktop. Unit tests cover cancellation before any
component changes and after a runtime completes; GTK smoke checks single-request
cancellation, its pending indicator and immunity to late progress callbacks.
