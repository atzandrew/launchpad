# Launchpad design

## Goals

- One window that takes a Cosmo from stock to an installed
  [cosmo-linux618](https://github.com/atzandrew/cosmo-linux618) release,
  with a backup first and a way back.
- Runs on Linux, macOS and Windows with as few extra dependencies as
  possible.
- Never installs third-party tools. Missing tools get instructions and
  links only.

Out of scope for now: kernel-only or OS-only installs (the kernel
modules live in the root filesystem, so the two must match), Gemini PDA
and Astro Slide (no releases yet).

## Stack

- One Python file, Tkinter for the UI, standard library only.
- mtkclient is run as a separate program (`mtk ...`), not imported.
  mtkclient already needs Python, so anyone with a working `mtk` has
  what Launchpad needs.
- No bundled executables: a bundle could not use the user's own
  mtkclient, and unsigned builds trip SmartScreen and Gatekeeper.

## Prerequisites panel

Shown at start. Each line is a check with a status and, when it fails,
per-platform instructions with links. Every other control stays disabled
until the required checks pass.

| Check | Required | How it is detected |
|---|---|---|
| mtkclient | yes | `mtk` on `PATH`, or a path set in Settings (git clones run as `python mtk.py`); `mtk --help` must succeed |
| USB access | yes | Linux: mtkclient udev rules present. Windows: UsbDk installed. macOS: libusb present. A failed connect also points here |
| Tkinter | yes | if missing, Launchpad cannot open a window; the command-line error message names the package (`python3-tk`, `tk`, Homebrew `python-tk`) |
| zstd | for installs | Python 3.14+ (`compression.zstd`), else the `zstd` program |

## Connect and identity

mtkclient keeps the device in download mode after a command, and saves
the session in `.state` and `hwparam.json` in its working directory. The
next `mtk` run started in the same directory picks the session up
without a power-cycle. `mtk reset` reboots the device and deletes
`.state`.

Launchpad therefore:

1. Runs every `mtk` command from one fixed working directory (its own
   data folder).
2. **Connect:** asks the user to start with the device off and plugged
   in, runs `mtk printgpt` (saved with each backup), and waits for the
   power-cycle. Shows the steps for the device; times out with the
   "hold power for about 10 s and try again" advice.
3. Reads `hwparam.json`:
   - `hwcode` must be `0x788` (MT6771, Cosmo). Anything else: refuse all
     writes.
   - `meid`, `socid` and `cid` (eMMC) identify the unit. Shown in the
     window and stored with every backup.
4. **Finish:** runs `mtk reset` and tells the user to unplug.
5. A stale session (device unplugged or rebooted while `.state` exists)
   is detected by a timeout; Launchpad deletes `.state` and asks for a
   fresh connect.

## Backups

- Stored in `<data folder>/backups/<date>-<unit id>/`.
- Default: `mtk rl <dir> --skip userdata` (every partition except
  userdata). Optional: include userdata (tens of GB, slow).
- Each backup gets `backup.json`: date, unit IDs, mtkclient version,
  partition list with sizes and SHA-256.
- Check after reading: `nvdata`, `nvram`, `proinfo`, `protect1`, `boot`,
  `dtbo` present; `nvdata` and `protect1` not all `0x00` or all `0xff`.
- The list view shows date, unit ID (and whether it matches the
  connected unit), size, and whether userdata is included.
- Reminder in the UI: copy backups somewhere else; never share them
  (they hold the IMEI).

## Restore

- Pick a backup, then partitions from a checklist.
- Default selection: `boot`, `dtbo`, and `userdata` if the backup has it.
- Per-unit partitions (`nvram`, `nvdata`, `nvcfg`, `proinfo`,
  `protect1`, `protect2`, `persist`) and bootloader partitions
  (`seccfg`, `lk`, `tee` and the like) are unchecked and under
  "Advanced".
- Before writing, the backup's unit IDs are compared with the connected
  unit. On a mismatch Launchpad shows a strong warning (restoring
  another unit's per-unit partitions clones its IMEI and MAC addresses)
  and requires an explicit "restore anyway". It never blocks.

## Download

- GitHub API (unauthenticated): latest release of
  `atzandrew/cosmo-linux618`, list of assets.
- Download with resume; verify every file against `SHA256SUMS`;
  decompress the `.img.zst`.
- Check free disk space first (compressed plus decompressed image).
- Planned: a `manifest.json` asset in each release (device, `hwcode`,
  partition to file mapping, SHA-256), so Launchpad does not depend on
  file names. Until then, file names follow the current release pattern.
- GitHub caps one release asset at 2 GB; the root image is close
  (1.84 GB in beta1.2). Splitting it is a release-side change.

## Full install

Steps, each its own screen with a confirm:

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

- Are `meid`, `socid` and `cid` filled in on every Cosmo and every
  mtkclient version?
- Exact stale-session behaviour of `mtk` (hang or error).
- How to detect whether the bootloader is already unlocked.
- Exact list of Cosmo bootloader partitions, from `printgpt` on a unit.
- Windows test machine.
