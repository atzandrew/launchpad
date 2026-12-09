# Launchpad

Launchpad installs mainline Linux on Planet Computers devices over USB.
It backs them up first and can restore them afterwards.

It drives [mtkclient](https://github.com/bkerler/mtkclient) under the
hood — you install mtkclient separately and Launchpad finds it, or
links you to the right install guide for your OS.

Currently supports the **Cosmo Communicator**, installing
[cosmo-linux618](https://github.com/atzandrew/cosmo-linux618) releases.
Gemini PDA and Astro Slide are planned.

Not affiliated with Planet Computers.

## Features

- Checks your setup (mtkclient, USB permissions, zstd) and tells you
  what's missing
- Connects to the device once and stays connected through every step
- Backs up and restores partitions, with checksums and cross-unit
  warnings
- Downloads releases from GitHub, verifies checksums, checks the screen
  type (NT36672 / SSD2092) and picks the right images automatically
- Supports local images via manifest.json or manual file selection
- Handles kernel-only or full installs depending on what the release
  includes

## Running

Python 3.10+ and PySide6. If you have mtkclient installed, you already
have PySide6.

```sh
python3 launchpad.py
```

Downloadable builds for Linux, macOS and Windows are planned.

## Data location

| OS | Path |
|---|---|
| Linux | `~/.local/share/launchpad` |
| macOS | `~/Library/Application Support/Launchpad` |
| Windows | `%LOCALAPPDATA%\Launchpad` |

Backups contain your device's IMEI. Keep them somewhere safe and don't
share them.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE). The Nunito font
(`launchpad/fonts/`) is under the SIL Open Font License 1.1.
