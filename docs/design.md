# Launchpad design

## Goals

- One window that takes a Cosmo from stock to an installed
  [cosmo-linux618](https://github.com/atzandrew/cosmo-linux618) release,
  with a backup first and a way back.
- Runs on Linux, macOS and Windows. Regular users download one app file
  per OS and double-click it; nothing else to install apart from
  mtkclient.
- Never installs or ships third-party tools. Missing tools get
  instructions and links only.

Out of scope for now: kernel-only or OS-only installs (the kernel
modules live in the root filesystem, so the two must match), Gemini PDA
and Astro Slide (no releases yet).

## Stack

- Python with Qt (PySide6). Qt style sheets give the look; the Nunito
  font is bundled (`launchpad/fonts/`, SIL Open Font License) and loaded
  at start, so it looks the same on every OS.
- **Downloadable builds:** PyInstaller packs Python, Qt and Launchpad
  into one app per OS, built by GitHub Actions on each release. The
  builds are unsigned: Windows shows an "unknown publisher" warning,
  macOS needs right-click, Open the first time. The download page says so.
- **From source:** `python3 launchpad.py`. Needs PySide6, which every
  mtkclient install already has (it is in mtkclient's requirements).
- mtkclient is run as a separate program (`mtk ...`), never imported and
  never bundled. Reasons: its device loaders are MediaTek binaries with
  no clear license; the USB driver or udev rules need admin rights
  anyway; and users get mtkclient fixes without a Launchpad release.

## Finding mtk

A packaged app does not see the shell's `PATH` on macOS (and often not
on Windows), so Launchpad searches itself, in this order:

1. The path saved in Settings ("Locate mtk...").
2. `mtk` on `PATH`.
3. Usual install folders: `~/.local/bin`, `/opt/homebrew/bin`,
   `/usr/local/bin`, `/usr/bin`; on Windows the Python `Scripts` folders
   under `%APPDATA%` and `%LOCALAPPDATA%`.

A git clone gives `mtk.py`, which must run with the user's Python, not
the app's. Launchpad uses a `.venv`/`venv` next to `mtk.py` if there is
one, else `python3`/`python`/`py` on `PATH`, else the Python chosen in
Settings.

`mtk` is started with a cleaned environment: the packaged app's own
library and Qt paths are removed (they can break the user's Python),
`PYTHONUNBUFFERED=1` is set for live output, and on Windows no console
window opens.

## Prerequisites panel

Shown at start. Each line is a check with a status and, when it fails,
per-platform instructions with links. Only mtkclient blocks the rest of
the app; the other checks warn, because their detection can miss
unusual setups.

| Check | Blocks | How it is detected |
|---|---|---|
| mtkclient | yes | found as above; `mtk --help` must succeed |
| USB access | no | Linux: a udev rule giving access to vendor `0e8d`. Windows: UsbDk service installed. macOS: libusb present |
| zstd | installs only | Python 3.14+ (`compression.zstd`) in the app; else the `zstd` program |

## Connect and identity

mtkclient keeps the device in download mode after a command and saves
the session in `.state` (and `hwparam.json`). A later `mtk` run that
finds `.state` and the device still on USB picks the session up without
a power-cycle. `mtk reset` reboots the device and deletes `.state`.

Where mtk looks for `.state`: the working directory, except for `rl`
and `wl`, which use the directory given on the command line. Launchpad:

1. Runs every `mtk` command from one fixed session folder.
2. For `rl` (backups), copies `.state` into the backup folder before the
   run and moves it back after.
3. **Connect** is the only step allowed to catch a device. It runs
   `mtk printgpt` and waits for the power-cycle (timeout with the
   "hold power for about 10 s and try again" advice).
4. Every other step is guarded: if mtk prints that it is waiting for a
   device, the session was lost. Launchpad stops mtk at once (nothing has
   been written yet) and asks for a new Connect. This way a write can
   never go to a device that was swapped in after Connect.
5. Identity comes from `.state`, which mtk rewrites on each fresh
   connect:
   - `hwcode` must be `0x788` (MT6771, Cosmo). Anything else: no writes.
   - `meid` and `socid` identify the unit; `cid` (eMMC) from
     `hwparam.json` when present. Shown in the window and stored with
     every backup.
6. **Finish** runs `mtk reset` and tells the user to unplug.

## Backups

- Stored in `<data folder>/backups/<date>-<unit id>/`.
- Default: `mtk rl <dir> --skip userdata` (every partition except
  userdata). Optional: include userdata (tens of GB, slow).
- Each backup gets `backup.json`: date, unit IDs, mtkclient version,
  partition list with sizes and SHA-256, and the `printgpt` output.
- Check after reading: `nvdata`, `nvram`, `proinfo`, `protect1`, `boot`,
  `dtbo` present; `nvdata` and `protect1` not all `0x00` or all `0xff`.
- The list shows date, unit (and whether it matches the connected
  unit), size, and whether userdata is included.
- Reminder in the UI: copy backups somewhere else; never share them
  (they hold the IMEI).

## Restore

- Pick a backup, then partitions from a checklist.
- Default selection: `boot`, `dtbo`, and `userdata` if the backup has it.
- Per-unit partitions (`nvram`, `nvdata`, `nvcfg`, `proinfo`,
  `protect1`, `protect2`, `persist`) and every other partition are
  unchecked, under "Advanced".
- Each file is checked against its SHA-256 before writing, and against
  the partition size on the device.
- The backup's unit IDs are compared with the connected unit. On a
  mismatch Launchpad shows a strong warning (restoring another unit's
  per-unit partitions clones its IMEI and MAC addresses) and requires an
  explicit "restore anyway". It never blocks.

## Download

- GitHub API (unauthenticated): every published release of
  `atzandrew/cosmo-linux618`, newest first. The newest full release (not
  a pre-release, all files present) is marked latest.
- Checked automatically the first time the Install page opens, and
  again whenever the user presses "Check for updates" (always
  available, even when the latest release is already downloaded).
- A version picker lists all releases. Choosing an older one shows a
  warning that newer releases fix bugs, with the release notes link.
  The choice is remembered.
- Download with resume; verify every file against `SHA256SUMS`;
  decompress the `.img.zst`. "Download again" deletes the local copy
  and fetches it fresh; "Delete download" frees the space.
- Downloads stay usable offline: if GitHub cannot be reached, verified
  downloads still appear in the picker and can be installed.
- Check free disk space first (compressed plus decompressed image).
- Planned: a `manifest.json` per release (see "Release manifest"
  below). Until then, file names follow the current release pattern.
- GitHub caps one release asset at 2 GB; the root image is close
  (1.84 GB in beta1.2). Splitting it is a release-side change.

## Own images (test builds)

- "Use my own images" on the Install page takes a boot image, a dtbo
  image and a Debian image (`.img` or `.img.zst`) from local files, for
  test builds that are not published on GitHub. "Choose folder" fills
  the fields from file names (`boot`, `dtbo`, `debian`/`rootfs`).
- Checks before adding: each file's type from its first bytes (Android
  boot magic, dtbo table magic, ext4 superblock, zstd frame), and
  `SHA256SUMS` when one sits next to the files. Paths with a comma are
  refused, because `mtk w` splits its file list on commas.
- Files are used where they are; only a `.zst` image is unpacked into
  `downloads/custom-<name>/`. "Remove from list" deletes that folder,
  never the user's files.
- At install time, every file is checked against the partition sizes
  from the connected unit's GPT (for releases too).

## Full install

Steps, each with a confirm:

1. **Screen check:** `mtk r expdb`, search for the panel ID.
   `NT36672 id = 0x80, id1=0x70`: carry on. SSD2092 or unknown: stop,
   with a link to the cosmo-linux618 docs. (Searching for the panel
   names alone is wrong: the NT36672 log also prints `SSD2092`.)
2. **Backup:** required unless a backup of this unit already exists.
3. **Unlock bootloader** (only if still locked): `mtk da seccfg unlock`,
   with a warning about the "orange state" screen at every start.
4. **Write:** `mtk w boot,dtbo,userdata <boot>,<dtbo>,<rootfs>` in one
   run. If it stops part way, offer "retry" (the same command).
5. **Finish:** `mtk reset`, then the first-start steps.

## Open questions

- `meid`, `socid` and `cid` are all reported on a real Cosmo with
  mtkclient 2.1.4 (2026-12-09). Other mtkclient versions: unchecked.
- How to detect whether the bootloader is already unlocked.
- Exact list of Cosmo bootloader partitions, from `printgpt` on a unit.
- Windows test machine.

## Release manifest (planned)

A `manifest.json` that describes one installable set of images, so
Launchpad does not depend on file names and testers can be pointed at
builds that are not GitHub releases.

```json
{
  "format": 1,
  "name": "beta2-test1",
  "device": "cosmo",
  "hwcode": "0x788",
  "screens": ["nt36672"],
  "files": [
    {"partition": "boot", "url": "https://…/boot.img",
     "size": 10995712, "sha256": "…"},
    {"partition": "dtbo", "url": "https://…/dtbo.img",
     "size": 307, "sha256": "…"},
    {"partition": "userdata", "url": "https://…/debian.img.zst",
     "size": 1980000000, "sha256": "…", "unpack": "zstd"}
  ],
  "notes": "https://…"
}
```

- `url` may be absolute or relative to the manifest's own location, so
  a folder of files plus the manifest can be shared as is.
- `size` and `sha256` are of the file as downloaded; after `unpack`,
  the written image is checked against the partition size from the GPT.

Sources:
- **Releases:** each cosmo-linux618 release carries `manifest.json` as
  an asset, made by a script at release time. It replaces
  `SHA256SUMS`. Releases without one keep using the file-name patterns.
- **Testers:** "Add from manifest…" on the Install page takes a URL or a
  local file. It uses the same download, resume and verify path as
  releases. Anything not from the official release repo shows the
  "own images" warning.

Checks before installing:
- `device` and `hwcode` must match the connected unit; a mismatch is
  refused (an Astro image on a Cosmo, for example).
- `screens` must include the result of the screen check.
- Only partitions named in `files` are written, so a kernel-only
  manifest (boot and dtbo) works without changes to the app.
- Unknown `format` versions are refused with a message to update
  Launchpad.

Work:
1. cosmo-linux618: a script that writes `manifest.json` for a release
   and uploads it with the other assets.
2. Launchpad: manifest reader, "Add from manifest…", the checks above,
   and the fallback for releases without a manifest.
