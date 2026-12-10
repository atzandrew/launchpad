"""Launchpad core: everything that does not need Qt.

Finding and running mtkclient, prerequisite checks, device identity,
backups, release downloads. The UI in ui.py calls into this module.
"""

import datetime
import glob
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import urllib.request

APP_NAME = "Launchpad"
VERSION = "0.8.0"

RELEASE_REPO = "atzandrew/cosmo-linux618"
COSMO_HWCODE = 0x788  # MT6771

# Partitions that hold data unique to one unit (IMEI, MACs, calibration).
PER_UNIT = ["nvram", "nvdata", "nvcfg", "proinfo", "protect1", "protect2", "persist"]
# Selected by default when restoring.
DEFAULT_RESTORE = ["boot", "dtbo", "userdata"]
# Must exist in a good backup.
REQUIRED_BACKUP = ["nvdata", "nvram", "proinfo", "protect1", "boot", "dtbo"]
# Must not be all 0x00 or all 0xff in a good backup.
NONBLANK_BACKUP = ["nvdata", "protect1"]

# Written by `mtk rl` next to the partitions: copies of the partition table.
TABLE_FILES = {"gpt.bin", "gpt_backup.bin"}

# Printed by mtk when it has no session and waits for a fresh device.
WAITING_FOR_DEVICE = "Waiting for PreLoader VCOM"

SYSTEM = platform.system()  # "Linux", "Darwin", "Windows"
FROZEN = getattr(sys, "frozen", False)

def _detect_distro():
    """Return a short distro family: 'debian', 'arch', 'fedora', or None."""
    try:
        with open("/etc/os-release", encoding="utf-8") as f:
            text = f.read().lower()
    except OSError:
        return None
    for tag in ("id=", "id_like="):
        for line in text.splitlines():
            if line.startswith(tag):
                val = line.split("=", 1)[1].strip().strip('"')
                if "debian" in val or "ubuntu" in val:
                    return "debian"
                if "arch" in val:
                    return "arch"
                if "fedora" in val or "rhel" in val or "centos" in val:
                    return "fedora"
    return None

DISTRO = _detect_distro() if SYSTEM == "Linux" else None

LINKS = {
    "mtk_install": "https://github.com/bkerler/mtkclient/blob/main/README-INSTALL.md",
    "mtk_windows": "https://github.com/bkerler/mtkclient/blob/main/README-WINDOWS.md",
    "mtk_windows_installer": "https://github.com/codefl0w/mtkclient-windows-installer/releases/latest",
    "usbdk": "https://github.com/daynix/UsbDk/releases",
    "zstd": "https://github.com/facebook/zstd/releases",
    "cosmo_install": "https://github.com/atzandrew/cosmo-linux618/blob/main/docs/install.md",
    "cosmo_ssd2092": "https://github.com/atzandrew/cosmo-linux618/blob/main/docs/ssd2092.md",
    "launchpad": "https://github.com/atzandrew/launchpad",
}


# ---------------------------------------------------------------- paths

def data_dir():
    home = os.path.expanduser("~")
    if SYSTEM == "Windows":
        base = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
        return os.path.join(base, APP_NAME)
    if SYSTEM == "Darwin":
        return os.path.join(home, "Library", "Application Support", APP_NAME)
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(home, ".local", "share")
    return os.path.join(base, "launchpad")


class Paths:
    def __init__(self, root=None):
        self.root = root or data_dir()
        self.session = os.path.join(self.root, "session")
        self.backups = os.path.join(self.root, "backups")
        self.downloads = os.path.join(self.root, "downloads")
        self.config = os.path.join(self.root, "config.json")
        for d in (self.root, self.session, self.backups, self.downloads):
            os.makedirs(d, exist_ok=True)

    @property
    def state_file(self):
        return os.path.join(self.session, ".state")

    @property
    def hwparam_file(self):
        return os.path.join(self.session, "hwparam.json")


class Config:
    def __init__(self, path):
        self.path = path
        self.data = {}
        try:
            with open(path, encoding="utf-8") as f:
                self.data = json.load(f)
        except (OSError, ValueError):
            self.data = {}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=2)
        os.replace(tmp, self.path)


# ---------------------------------------------------------------- finding mtk

def _exe(name):
    return name + ".exe" if SYSTEM == "Windows" else name


def _search_dirs():
    home = os.path.expanduser("~")
    if SYSTEM == "Windows":
        dirs = []
        for env in ("APPDATA", "LOCALAPPDATA"):
            base = os.environ.get(env)
            if base:
                dirs += glob.glob(os.path.join(base, "Python", "Python3*", "Scripts"))
                dirs += glob.glob(os.path.join(base, "Programs", "Python", "Python3*", "Scripts"))
        return dirs
    dirs = [os.path.join(home, ".local", "bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"]
    if SYSTEM == "Darwin":
        dirs += glob.glob(os.path.join(home, "Library", "Python", "3.*", "bin"))
    return dirs


def find_python_for(script):
    """The Python that should run a git-clone mtk.py."""
    folder = os.path.dirname(os.path.abspath(script))
    for venv in (".venv", "venv", "env"):
        for sub in (("bin", "python3"), ("bin", "python"), ("Scripts", "python.exe")):
            cand = os.path.join(folder, venv, *sub)
            if os.path.isfile(cand):
                return cand
    for name in ("python3", "python", "py"):
        found = shutil.which(name, path=_user_path())
        if found:
            return found
    return None


def _user_path():
    """PATH plus the usual install folders (a packaged app misses them)."""
    parts = os.environ.get("PATH", "").split(os.pathsep)
    for d in _search_dirs():
        if d not in parts:
            parts.append(d)
    return os.pathsep.join(p for p in parts if p)


def find_mtk(config):
    """Return the command list that runs mtk, or None.

    The result is a list such as ["/usr/bin/mtk"] or
    ["/home/u/mtkclient/.venv/bin/python", "/home/u/mtkclient/mtk.py"].
    """
    saved = config.get("mtk_path")
    candidates = []
    if saved:
        candidates.append(saved)
    # Look next to the Launchpad executable (bundled mtk).
    if FROZEN:
        beside = os.path.join(os.path.dirname(sys.executable),
                              "mtk.exe" if SYSTEM == "Windows" else "mtk")
        if os.path.isfile(beside):
            candidates.append(beside)
    found = shutil.which("mtk", path=_user_path())
    if found:
        candidates.append(found)
    for cand in candidates:
        if not os.path.isfile(cand):
            continue
        if cand.endswith(".py"):
            python = config.get("python_path") or find_python_for(cand)
            if python:
                return [python, cand]
            continue
        return [cand]
    return None


def mtk_env():
    """Environment for running mtk, without the packaged app's own paths."""
    env = dict(os.environ)
    if FROZEN:
        # PyInstaller saves the original value with an _ORIG suffix.
        for var in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"):
            orig = env.pop(var + "_ORIG", None)
            if orig is not None:
                env[var] = orig
            else:
                env.pop(var, None)
        for var in list(env):
            if var.startswith("QT_") or var in ("PYTHONHOME", "PYTHONPATH", "TCL_LIBRARY", "TK_LIBRARY"):
                env.pop(var, None)
    env["PYTHONUNBUFFERED"] = "1"
    env["PATH"] = _user_path()
    return env


def popen_flags():
    if SYSTEM == "Windows":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def mtk_version(cmd):
    """Run `mtk --help`; return (ok, version or error text)."""
    try:
        res = subprocess.run(cmd + ["--help"], capture_output=True, text=True,
                             timeout=60, env=mtk_env(), **popen_flags())
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    out = (res.stdout or "") + (res.stderr or "")
    m = re.search(r"MTK Flash/Exploit Client V(\S+)", out)
    if res.returncode == 0 and m:
        return True, m.group(1)
    tail = out.strip().splitlines()[-3:]
    return False, "\n".join(tail) or f"exit code {res.returncode}"


# ---------------------------------------------------------------- prerequisite checks

class Check:
    """One line of the prerequisites panel."""

    def __init__(self, key, title, status, detail, help_items=None, blocking=False):
        self.key = key
        self.title = title
        self.status = status  # "ok", "warn", "fail"
        self.detail = detail
        self.help = help_items or []  # list of ("text"|"cmd"|"link", value[, label])
        self.blocking = blocking


def _mtk_help():
    items = []
    if SYSTEM == "Linux":
        if DISTRO == "arch":
            items += [("text", "Install it from the AUR:"),
                      ("cmd", "yay -S mtkclient")]
        elif DISTRO == "debian":
            items += [("text", "Install mtkclient with pipx:"),
                      ("cmd", "sudo apt install python3-full pipx git libusb-1.0-0"),
                      ("cmd", "pipx install mtkclient")]
        elif DISTRO == "fedora":
            items += [("text", "Install mtkclient with pipx:"),
                      ("cmd", "sudo dnf install python3 pipx git libusb"),
                      ("cmd", "pipx install mtkclient")]
        else:
            items += [("text", "Install mtkclient with pip or pipx:"),
                      ("cmd", "pipx install mtkclient")]
        items.append(("link", LINKS["mtk_install"], "mtkclient: Linux install guide"))
    elif SYSTEM == "Darwin":
        items += [("text", "Follow the mtkclient install guide. It needs Homebrew's libusb."),
                  ("link", LINKS["mtk_install"], "mtkclient: macOS install guide")]
    else:
        items += [("text", "Download and run the mtkclient installer:"),
                  ("link", LINKS["mtk_windows_installer"], "Download mtkclient installer")]
    items.append(("text", "Installed it as a git clone, or somewhere Launchpad does not look? "
                          "Use \"Locate mtk...\" and pick mtk or mtk.py."))
    return items


def check_mtk(config):
    cmd = find_mtk(config)
    if not cmd:
        return Check("mtk", "mtkclient", "fail", "Not found.", _mtk_help(), blocking=True), None
    ok, info = mtk_version(cmd)
    shown = " ".join(cmd)
    if ok:
        return Check("mtk", "mtkclient", "ok", f"Version {info}  ({shown})", blocking=True), cmd
    return Check("mtk", "mtkclient", "fail", f"Found {shown}, but it does not run:\n{info}",
                 _mtk_help(), blocking=True), None


def _udev_has_mtk_rule():
    dirs = ["/etc/udev/rules.d", "/usr/lib/udev/rules.d", "/lib/udev/rules.d"]
    for d in dirs:
        for path in glob.glob(os.path.join(d, "*.rules")):
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    for line in f:
                        low = line.lower()
                        if "0e8d" in low and ("mode=" in low or "uaccess" in low or "group=" in low):
                            return True
            except OSError:
                pass
    return False


def _usbdk_installed():
    try:
        import winreg
        winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Services\UsbDk").Close()
        return True
    except OSError:
        return False


def check_usb():
    if SYSTEM == "Linux":
        if _udev_has_mtk_rule():
            return Check("usb", "USB access", "ok", "udev rule for MediaTek devices found.")
        rule = 'SUBSYSTEM=="usb", ATTR{idVendor}=="0e8d", MODE="0666"'
        help_ = [("text", "Create a udev rule for MediaTek devices and reload:"),
                 ("cmd", f"echo '{rule}' | sudo tee /etc/udev/rules.d/51-mediatek.rules"
                         " && sudo udevadm control -R && sudo udevadm trigger"),
                 ("text", "Then unplug and replug the device.")]
        if DISTRO == "arch":
            help_.insert(0, ("text", "If you installed mtkclient from the AUR, the rules should already "
                                     "be in place — try unplugging and replugging first."))
        help_.append(("link", LINKS["mtk_install"], "mtkclient: Linux install guide"))
        return Check("usb", "USB access", "warn",
                     "No udev rule for MediaTek devices found. Without it, mtk only works as root.",
                     help_)
    if SYSTEM == "Windows":
        if _usbdk_installed():
            return Check("usb", "USB access", "ok", "UsbDk driver installed.")
        return Check("usb", "USB access", "warn", "The UsbDk driver does not seem to be installed.",
                     [("text", "Install the 64-bit UsbDk .msi, then restart Windows."),
                      ("link", LINKS["usbdk"], "UsbDk releases"),
                      ("link", LINKS["mtk_windows"], "mtkclient: Windows install guide")])
    libs = ["/opt/homebrew/lib/libusb-1.0.dylib", "/usr/local/lib/libusb-1.0.dylib",
            "/opt/local/lib/libusb-1.0.dylib"]
    if any(os.path.exists(p) for p in libs):
        return Check("usb", "USB access", "ok", "libusb found.")
    return Check("usb", "USB access", "warn", "libusb not found.",
                 [("text", "Install libusb with Homebrew:"), ("cmd", "brew install libusb"),
                  ("link", LINKS["mtk_install"], "mtkclient: macOS install guide")])


def zstd_available():
    try:
        import compression.zstd  # noqa: F401  (Python 3.14+)
        return "stdlib"
    except ImportError:
        pass
    try:
        import zstandard  # noqa: F401
        return "zstandard"
    except ImportError:
        pass
    if shutil.which("zstd", path=_user_path()):
        return "program"
    return None


def check_zstd():
    how = zstd_available()
    if how in ("stdlib", "zstandard"):
        return Check("zstd", "zstd (unpacking images)", "ok", "Built in.")
    if how == "program":
        return Check("zstd", "zstd (unpacking images)", "ok", "zstd program found.")
    if SYSTEM == "Linux":
        if DISTRO == "arch":
            items = [("cmd", "sudo pacman -S zstd")]
        elif DISTRO == "debian":
            items = [("cmd", "sudo apt install zstd")]
        elif DISTRO == "fedora":
            items = [("cmd", "sudo dnf install zstd")]
        else:
            items = [("text", "Install zstd with your package manager.")]
    else:
        items = {"Darwin": [("cmd", "brew install zstd")],
                 "Windows": [("link", LINKS["zstd"], "zstd releases")]}[SYSTEM]
    return Check("zstd", "zstd (unpacking images)", "warn",
                 "Needed to unpack the downloaded Debian image.", items)


# ---------------------------------------------------------------- device identity

def _hexstr(v):
    if isinstance(v, int):
        return v
    try:
        return int(str(v), 0)
    except ValueError:
        return None


def read_identity(paths):
    """Device identity from mtk's session files, or None."""
    try:
        with open(paths.state_file, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        return None
    ident = {
        "hwcode": _hexstr(st.get("hwcode")),
        "meid": st.get("meid") or "",
        "socid": st.get("socid") or "",
        "cid": "",
        "flashsize": st.get("flashsize"),
        "flashtype": st.get("flashtype"),
    }
    try:
        with open(paths.hwparam_file, encoding="utf-8") as f:
            hp = json.load(f)
        if hp.get("meid") and hp.get("meid") == ident["meid"]:
            ident["cid"] = hp.get("cid") or ""
    except (OSError, ValueError):
        pass
    ident["is_cosmo"] = ident["hwcode"] == COSMO_HWCODE
    return ident


def unit_label(ident):
    uid = ident.get("meid") or ident.get("socid") or ""
    return uid[:8] if uid else "unknown"


def same_unit(a, b):
    """True if two identities are the same unit, None if it cannot be told."""
    known = False
    for key in ("meid", "socid", "cid"):
        x, y = a.get(key), b.get(key)
        if x and y:
            known = True
            if x.lower() != y.lower():
                return False
    return True if known else None


def forget_session(paths):
    for p in (paths.state_file, paths.hwparam_file):
        try:
            os.remove(p)
        except OSError:
            pass


# mtk output while reading partitions (mtkclient 2.1.x).
RL_START = re.compile(r"Dumping partition (\S+) with sector count")
RL_DONE = re.compile(r"Dumped partition (\S+) as")
RL_FAIL = re.compile(r"Failed to dump partition (\S+)")
MTK_PROGRESS = re.compile(r"(?:Progress:|Done)\s*\|[^|]*\|\s*([\d.]+)%(?:.*?,\s*([\d.]+\s*\w+)/s)?")

GPT_LINE = re.compile(r"^(\S+):\s+Offset 0x([0-9a-fA-F]+), Length 0x([0-9a-fA-F]+)")


def parse_gpt(text):
    parts = {}
    for line in text.splitlines():
        m = GPT_LINE.match(line.strip())
        if m:
            parts[m.group(1)] = {"offset": int(m.group(2), 16), "size": int(m.group(3), 16)}
    return parts


# ---------------------------------------------------------------- screen check

def screen_check(expdb_path):
    """Read the panel ID the bootloader logged in expdb.

    Returns ("nt36672" | "ssd2092" | "unknown", details).
    """
    with open(expdb_path, "rb") as f:
        data = f.read()
    nt = set(re.findall(rb"NT36672 id = 0x([0-9a-fA-F]+), id1=0x([0-9a-fA-F]+)", data))
    ssd = set(re.findall(rb"ssd2092 id = 0x([0-9a-fA-F]+)", data))
    nt_good = any(int(a, 16) == 0x80 and int(b, 16) == 0x70 for a, b in nt)
    ssd_real = [i for i in ssd if int(i, 16) != 0]
    details = ", ".join([f"NT36672 0x{a.decode()}/0x{b.decode()}" for a, b in sorted(nt)] +
                        [f"SSD2092 0x{i.decode()}" for i in sorted(ssd)]) or "no panel ID in the log"
    if ssd_real:
        return "ssd2092", details
    if nt_good:
        return "nt36672", details
    return "unknown", details


# ---------------------------------------------------------------- hashing and blank checks

def sha256_file(path, progress=None, chunk=8 << 20, cancelled=None):
    h = hashlib.sha256()
    total = os.path.getsize(path)
    done = 0
    with open(path, "rb") as f:
        while True:
            if cancelled and cancelled():
                raise InterruptedError("cancelled")
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
            done += len(b)
            if progress:
                progress(done, total)
    return h.hexdigest()


def is_blank(path, chunk=8 << 20):
    """True if the file is empty, all 0x00 or all 0xff."""
    seen = None
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            for byte in (0x00, 0xFF):
                if b.count(byte) == len(b):
                    if seen is None:
                        seen = byte
                    if seen != byte:
                        return False
                    break
            else:
                return False
    return True


# ---------------------------------------------------------------- backups

NAME_OK = re.compile(r"^[0-9A-Za-z._-]+$")


def new_backup_dir(paths, ident):
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    d = os.path.join(paths.backups, f"{stamp}-{unit_label(ident)}")
    os.makedirs(d)
    return d


def finish_backup(backup_dir, ident, gpt_text, mtk_ver, userdata, progress=None, cancelled=None):
    """Hash the files, run the checks, write backup.json. Returns (ok, problems)."""
    parts = {}
    extra = {}
    files = sorted(f for f in os.listdir(backup_dir) if f.endswith(".bin"))
    for i, fn in enumerate(files):
        path = os.path.join(backup_dir, fn)
        if progress:
            progress(f"Checking {fn} ({i + 1}/{len(files)})", i, len(files))
        entry = {"file": fn, "size": os.path.getsize(path), "sha256": sha256_file(path, cancelled=cancelled)}
        # mtk rl also saves the partition table twice; those are not partitions.
        (extra if fn in TABLE_FILES else parts)[fn[:-4]] = entry
    problems = [f"{p}.bin is missing" for p in REQUIRED_BACKUP if p not in parts]
    for p in NONBLANK_BACKUP:
        if p in parts and is_blank(os.path.join(backup_dir, parts[p]["file"])):
            problems.append(f"{p}.bin is blank (all 0x00 or 0xff)")
    manifest = {
        "format": 1,
        "app": f"{APP_NAME} {VERSION}",
        "created": datetime.datetime.now().isoformat(timespec="seconds"),
        "device": "cosmo" if ident.get("is_cosmo") else "unknown",
        "hwcode": ident.get("hwcode"),
        "meid": ident.get("meid"),
        "socid": ident.get("socid"),
        "cid": ident.get("cid"),
        "mtkclient": mtk_ver,
        "userdata": userdata,
        "partitions": parts,
        "table_files": extra,
        "problems": problems,
        "printgpt": gpt_text,
    }
    with open(os.path.join(backup_dir, "backup.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
    return not problems, problems


BACKUP_FRESH_DAYS = 30  # older good backups get the "!" badge


def backup_age_days(manifest):
    try:
        created = datetime.datetime.fromisoformat(manifest["created"])
    except (KeyError, ValueError):
        return None
    return (datetime.datetime.now() - created).total_seconds() / 86400


def remove_incomplete_backup(paths, backup_dir):
    """Delete a backup folder that never got its backup.json.

    Complete backups (with backup.json, even ones with problems) are kept.
    """
    backup_dir = os.path.abspath(backup_dir)
    if os.path.dirname(backup_dir) != os.path.abspath(paths.backups):
        raise ValueError(f"not a backup folder: {backup_dir}")
    if os.path.isdir(backup_dir) and not os.path.exists(os.path.join(backup_dir, "backup.json")):
        shutil.rmtree(backup_dir)
        return True
    return False


def list_backups(paths):
    out = []
    for d in sorted(os.listdir(paths.backups), reverse=True):
        full = os.path.join(paths.backups, d)
        mf = os.path.join(full, "backup.json")
        if not os.path.isfile(mf):
            continue
        try:
            with open(mf, encoding="utf-8") as f:
                m = json.load(f)
        except (OSError, ValueError):
            continue
        # Backups made before 0.1.0's fix listed the partition table copies
        # written by mtk rl as partitions; move them out so restore never offers them.
        parts = m.setdefault("partitions", {})
        tables = m.setdefault("table_files", {})
        for fn in TABLE_FILES:
            name = fn[:-4]
            if name in parts:
                tables[name] = parts.pop(name)
        m["name"] = d
        m["path"] = full
        m["total_size"] = sum(p["size"] for p in m.get("partitions", {}).values())
        out.append(m)
    return out


def classify_partitions(names):
    """Split partition names into (default, per_unit, other) for the restore list."""
    default = [n for n in DEFAULT_RESTORE if n in names]
    per_unit = [n for n in PER_UNIT if n in names]
    other = sorted(n for n in names if n not in default and n not in per_unit)
    return default, per_unit, other


# ---------------------------------------------------------------- releases

USER_AGENT = f"{APP_NAME}/{VERSION}"
ASSET_PATTERNS = {
    "boot": re.compile(r"^cosmo-boot-.*\.img$"),
    "dtbo": re.compile(r"^cosmo-dtbo-.*\.img$"),
    "rootfs": re.compile(r"^cosmo-debian-.*\.img\.zst$"),
    "sums": re.compile(r"^SHA256SUMS$"),
}
TAG_OK = re.compile(r"^[0-9A-Za-z._-]+$")


def _parse_release(rel):
    tag = rel["tag_name"]
    if not TAG_OK.match(tag):
        return None
    assets = {}
    for a in rel.get("assets", []):
        if a["name"] == "manifest.json":
            assets["manifest"] = {"name": "manifest.json", "size": a["size"],
                                  "url": a["browser_download_url"]}
        for role, pat in ASSET_PATTERNS.items():
            if pat.match(a["name"]) and NAME_OK.match(a["name"]):
                assets[role] = {"name": a["name"], "size": a["size"], "url": a["browser_download_url"]}
    missing = [r for r in ASSET_PATTERNS if r not in assets]
    if "manifest" in assets and "sums" in missing:
        missing.remove("sums")
    return {"tag": tag, "name": rel.get("name") or tag, "published": rel.get("published_at") or "",
            "url": rel.get("html_url", ""), "assets": assets, "missing": missing,
            "prerelease": bool(rel.get("prerelease")), "latest": False, "online": True}


def fetch_releases():
    """All published releases, newest first. The newest full release is marked latest."""
    req = urllib.request.Request(f"https://api.github.com/repos/{RELEASE_REPO}/releases?per_page=50",
                                 headers={"User-Agent": USER_AGENT,
                                          "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.load(r)
    rels = [p for p in (_parse_release(x) for x in data if not x.get("draft")) if p]
    rels.sort(key=lambda x: x["published"], reverse=True)
    for rel in rels:
        if not rel["prerelease"] and not rel["missing"]:
            rel["latest"] = True
            break
    return rels


def downloaded_tags(paths):
    """Tags with a verified, unpacked download on disk."""
    out = []
    for tag in sorted(os.listdir(paths.downloads)):
        if TAG_OK.match(tag) and local_release(paths, tag):
            out.append(tag)
    return out


def offline_release(paths, tag):
    """A release entry built from a local download only (GitHub not reachable), or custom images."""
    ready = local_release(paths, tag)
    custom = bool(ready.get("custom"))
    return {"tag": tag, "name": ready.get("label") or tag, "published": ready.get("published", ""),
            "url": "", "assets": {}, "missing": [], "prerelease": False, "latest": False,
            "online": False, "custom": custom}


# ---------------------------------------------------------------- custom images

CUSTOM_PREFIX = "custom-"
IMAGE_KINDS = {"boot": "an Android boot image", "dtbo": "a dtbo table image",
               "ext4": "an ext4 file system image", "zstd": "a zstd-compressed file"}


def image_kind(path):
    """What a file is, from its first bytes: boot, dtbo, ext4, zstd or None."""
    with open(path, "rb") as f:
        h = f.read(2048)
    if h[:8] == b"ANDROID!":
        return "boot"
    if h[:4] == b"\xd7\xb7\xab\x1e":
        return "dtbo"
    if h[:4] == b"\x28\xb5\x2f\xfd":
        return "zstd"
    if len(h) >= 1082 and h[1080:1082] == b"\x53\xef":
        return "ext4"
    return None


def custom_tag(name):
    """A folder-safe tag for a set of custom images."""
    slug = re.sub(r"[^0-9A-Za-z._-]+", "-", name.strip()).strip("-.")[:40]
    return CUSTOM_PREFIX + (slug or time.strftime("%Y%m%d-%H%M"))


def guess_images(folder):
    """Pick boot, dtbo and rootfs files from a folder by name, for the file fields."""
    out = {}
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return out
    for n in names:
        low, path = n.lower(), os.path.join(folder, n)
        if not os.path.isfile(path):
            continue
        if low.endswith(".img") and "boot" in low and "boot" not in out:
            out["boot"] = path
        elif low.endswith(".img") and "dtbo" in low and "dtbo" not in out:
            out["dtbo"] = path
        elif (low.endswith(".img.zst") or (low.endswith(".img") and
              any(k in low for k in ("debian", "rootfs", "userdata")))) and "rootfs" not in out:
            out["rootfs"] = path
    return out


def delete_download(paths, tag):
    d = os.path.abspath(release_dir(paths, tag))
    if os.path.dirname(d) != os.path.abspath(paths.downloads):
        raise ValueError(f"not a download folder: {d}")
    shutil.rmtree(d)


def download(url, dest, progress=None, cancelled=None):
    """Download with resume into dest (via dest.part)."""
    part = dest + ".part"
    have = os.path.getsize(part) if os.path.exists(part) else 0
    headers = {"User-Agent": USER_AGENT}
    if have:
        headers["Range"] = f"bytes={have}-"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as r:
        if have and r.status != 206:
            have = 0  # server ignored the range: start again
        total = have + int(r.headers.get("Content-Length") or 0)
        with open(part, "ab" if have else "wb") as f:
            done = have
            while True:
                if cancelled and cancelled():
                    raise InterruptedError("cancelled")
                b = r.read(1 << 20)
                if not b:
                    break
                f.write(b)
                done += len(b)
                if progress:
                    progress(done, total)
    os.replace(part, dest)


def parse_sums(path):
    sums = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            bits = line.split()
            if len(bits) == 2:
                sums[bits[1].lstrip("*")] = bits[0].lower()
    return sums


def zstd_content_size(path):
    """Decompressed size from the first zstd frame header, or None."""
    with open(path, "rb") as f:
        h = f.read(18)
    if len(h) < 6 or h[:4] != b"\x28\xb5\x2f\xfd":
        return None
    fhd = h[4]
    fcs_flag, single, dict_flag = fhd >> 6, (fhd >> 5) & 1, fhd & 3
    pos = 5 + (0 if single else 1) + [0, 1, 2, 4][dict_flag]
    size_len = [1 if single else 0, 2, 4, 8][fcs_flag]
    if size_len == 0 or len(h) < pos + size_len:
        return None
    val = int.from_bytes(h[pos:pos + size_len], "little")
    return val + 256 if size_len == 2 else val


def decompress_zstd(src, dst, progress=None, cancelled=None):
    tmp = dst + ".part"
    total = zstd_content_size(src)
    how = zstd_available()
    if how == "stdlib":
        from compression import zstd
        done = 0
        with zstd.open(src, "rb") as fin, open(tmp, "wb") as fout:
            while True:
                if cancelled and cancelled():
                    raise InterruptedError("cancelled")
                b = fin.read(8 << 20)
                if not b:
                    break
                fout.write(b)
                done += len(b)
                if progress:
                    progress(done, total)
    elif how == "zstandard":
        import zstandard
        dctx = zstandard.ZstdDecompressor()
        done = 0
        with open(src, "rb") as fin, open(tmp, "wb") as fout:
            for chunk in dctx.read_to_iter(fin, read_size=8 << 20, write_size=8 << 20):
                if cancelled and cancelled():
                    raise InterruptedError("cancelled")
                fout.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
    else:
        res = subprocess.run(["zstd", "-d", "-f", "-q", "-o", tmp, src], env=mtk_env(),
                             capture_output=True, text=True, **popen_flags())
        if res.returncode != 0:
            raise RuntimeError(res.stderr.strip() or "zstd failed")
    os.replace(tmp, dst)


def release_dir(paths, tag):
    if not TAG_OK.match(tag):
        raise ValueError("bad tag")
    d = os.path.join(paths.downloads, tag)
    os.makedirs(d, exist_ok=True)
    return d


def local_release(paths, tag):
    """The verified, unpacked files of a release, or None."""
    try:
        with open(os.path.join(release_dir(paths, tag), "ready.json"), encoding="utf-8") as f:
            ready = json.load(f)
    except (OSError, ValueError):
        return None
    for role in ("boot", "dtbo", "rootfs"):
        if not os.path.isfile(ready.get(role, "")):
            return None
    return ready


def free_space(path):
    return shutil.disk_usage(path).free


def human_size(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def open_folder(path):
    if SYSTEM == "Windows":
        os.startfile(path)  # noqa: S606
    elif SYSTEM == "Darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path], env=mtk_env())


# ---------------------------------------------------------------- manifests

MANIFEST_FORMAT = 1


def parse_manifest(source):
    """Parse and validate a manifest.json.

    source: a file path, a JSON string or a dict.
    Returns the validated dict; raises ValueError on problems.
    """
    if isinstance(source, dict):
        data = source
    elif isinstance(source, str) and not source.lstrip().startswith("{"):
        with open(source, encoding="utf-8") as f:
            data = json.load(f)
    else:
        data = json.loads(source)
    fmt = data.get("format")
    if not isinstance(fmt, int) or fmt < 1:
        raise ValueError("Missing or invalid 'format' in the manifest.")
    if fmt > MANIFEST_FORMAT:
        raise ValueError(
            f"Manifest format {fmt} is newer than this version of {APP_NAME}. "
            f"Update {APP_NAME} to use it.")
    files = data.get("files")
    if not files or not isinstance(files, list):
        raise ValueError("No files listed in the manifest.")
    seen = set()
    for entry in files:
        part = entry.get("partition")
        if not part or not isinstance(part, str):
            raise ValueError("A file entry is missing 'partition'.")
        key = (part, entry.get("screen"))
        if key in seen:
            raise ValueError(f"Duplicate partition '{part}'"
                             + (f" for screen '{key[1]}'." if key[1] else "."))
        seen.add(key)
        if not entry.get("url"):
            raise ValueError(f"File entry '{part}' has no URL.")
        h = entry.get("sha256")
        if h is not None and (not isinstance(h, str) or not re.match(r"^[0-9a-f]{64}$", h)):
            raise ValueError(f"Invalid sha256 for '{part}'.")
    return data


def resolve_manifest_local(manifest, base_dir):
    """Resolve relative URLs in a manifest to local file paths.

    Adds a 'path' key to each file entry.  Returns a list of
    (partition, problem) for files that do not exist locally.
    """
    problems = []
    for entry in manifest["files"]:
        url = entry["url"]
        if url.startswith("http://") or url.startswith("https://"):
            problems.append((entry["partition"], "remote URL (use a local manifest)"))
            continue
        path = url if os.path.isabs(url) else os.path.join(base_dir, url)
        path = os.path.normpath(path)
        if os.path.isfile(path):
            entry["path"] = path
        else:
            problems.append((entry["partition"], f"not found: {path}"))
    return problems


def manifest_check_device(manifest, ident):
    """Check the manifest against the connected device.  (ok, message)."""
    hwcode = manifest.get("hwcode")
    if hwcode is not None:
        want = int(hwcode, 0) if isinstance(hwcode, str) else hwcode
        got = ident.get("hwcode")
        if got is None:
            return False, "Cannot read the connected device's chip ID."
        if got != want:
            return False, (f"This image is for device 0x{want:x}, "
                           f"but the connected device is 0x{got:x}.")
    if manifest.get("device") == "cosmo" and not ident.get("is_cosmo"):
        return False, "This image is for the Cosmo Communicator."
    return True, ""


def manifest_check_screen(manifest, screen_result):
    """Check the manifest's screen list.  (ok, message)."""
    screens = manifest.get("screens")
    if not screens:
        return True, ""
    if screen_result is None:
        return False, "Run the screen check first."
    if screen_result[0] not in screens:
        return False, (f"This image needs a {' or '.join(screens)} screen, "
                       f"but this Cosmo has a {screen_result[0]} screen.")
    return True, ""


def manifest_for_screen(manifest, screen_id):
    """Return a copy with files filtered for one screen.

    Entries with a 'screen' field matching screen_id win over entries
    with no 'screen' field for the same partition.  The result has at
    most one entry per partition.
    """
    best = {}
    for entry in manifest["files"]:
        part = entry["partition"]
        s = entry.get("screen")
        if s == screen_id:
            best[part] = entry
        elif s is None and part not in best:
            best[part] = entry
    out = dict(manifest)
    out["files"] = list(best.values())
    return out


def manifest_partitions(manifest):
    """Partition names the manifest wants to write, in order (deduplicated)."""
    seen = set()
    result = []
    for f in manifest["files"]:
        if f["partition"] not in seen:
            seen.add(f["partition"])
            result.append(f["partition"])
    return result


def manifest_file_map(manifest):
    """partition -> file entry (first entry per partition wins)."""
    result = {}
    for f in manifest["files"]:
        result.setdefault(f["partition"], f)
    return result
