# Launchpad

A desktop app for installing mainline Linux on Planet Computers devices
over USB, and for backing them up and restoring them.

**Status:** early prototype. See [docs/design.md](docs/design.md).

**Supported devices:** Cosmo Communicator (installs the
[cosmo-linux618](https://github.com/atzandrew/cosmo-linux618) releases).
Gemini PDA and Astro Slide are planned.

Launchpad is not affiliated with Planet Computers. It does not flash
anything by itself: it drives [mtkclient](https://github.com/bkerler/mtkclient),
which you install separately. Launchpad detects it and links to its
install guides when it is missing.

## What it does

- **Setup:** checks for mtkclient, USB access and zstd, with install
  hints for your OS.
- **Device:** connects once; the Cosmo stays connected for every later
  step until you press Finish. Shows the chip and unit ID.
- **Backups:** reads every partition except userdata (optionally with
  it), checks the result, lists saved backups. Restores selected
  partitions, with a warning when the backup comes from another unit.
- **Install:** downloads the latest release from GitHub, verifies it,
  checks the screen type, and writes boot, dtbo and the Debian image.
  Older releases, and test images that are not on GitHub ("Use my own
  images"), can be installed too.

## Running from source

Needs Python 3.10 or newer and PySide6. Every mtkclient install already
has PySide6.

```sh
python3 launchpad.py
```

Downloadable builds for Linux, macOS and Windows are planned.

## Where it keeps its files

| OS | Folder |
|---|---|
| Linux | `~/.local/share/launchpad` |
| macOS | `~/Library/Application Support/Launchpad` |
| Windows | `%LOCALAPPDATA%\Launchpad` |

Backups are in `backups/` there. They hold the unit's IMEI: copy them
somewhere safe and never share them.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE). The Nunito font
(`launchpad/fonts/`) is under the SIL Open Font License 1.1.
