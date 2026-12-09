"""Launchpad Qt user interface."""

import json
import os
import re
import shutil
import sys

import time

from PySide6.QtCore import (
    QEvent, QObject, QProcess, QProcessEnvironment, QRectF, QSize, Qt, QThread, QTimer, QUrl, Signal,
)
from PySide6.QtGui import (
    QColor, QDesktopServices, QFont, QFontDatabase, QFontMetrics, QGuiApplication, QIcon, QPainter,
    QPainterPath, QPalette, QPen, QTextCursor,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QButtonGroup, QCheckBox, QDialog, QDialogButtonBox, QFileDialog,
    QComboBox, QGridLayout,
    QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar,
    QPushButton, QScrollArea, QSizePolicy, QStackedWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout,
    QWidget,
)

from . import core

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
CONNECT_TIMEOUT_MS = 120_000
# mtk commands that change the device.
WRITE_COMMANDS = {"w", "wf", "wl", "wo", "e", "es", "ess", "da", "reset"}


def resource(*parts):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    if getattr(sys, "_MEIPASS", None):
        base = os.path.join(base, "launchpad")
    return os.path.join(base, *parts)


# ================================================================ jobs

class StepError(Exception):
    pass


class MtkStep:
    """Run one mtk command.

    guard: stop at once if mtk starts waiting for a fresh device (session lost).
    connect: this step may catch a device; time out if none shows up.
    on_done(output_text): may raise StepError.
    """

    def __init__(self, label, args, guard=True, connect=False, cancellable=False, on_done=None,
                 before=None, after=None):
        self.label = label
        self.args = args
        self.guard = guard
        self.connect = connect
        self.cancellable = cancellable or connect
        self.on_done = on_done
        self.before = before
        self.after = after


class PyStep:
    """Run fn(report, cancelled) in a worker thread. report(text, done, total)."""

    def __init__(self, label, fn, cancellable=True):
        self.label = label
        self.fn = fn
        self.cancellable = cancellable


class _Worker(QThread):
    report = Signal(str, object, object)
    failed = Signal(str)

    def __init__(self, fn):
        super().__init__()
        self.fn = fn
        self.cancel_flag = False

    def run(self):
        try:
            self.fn(lambda t="", d=None, n=None: self.report.emit(t, d, n), lambda: self.cancel_flag)
        except InterruptedError:
            self.failed.emit("Cancelled.")
        except Exception as e:  # noqa: BLE001  (shown to the user)
            self.failed.emit(str(e) or e.__class__.__name__)


class Runner(QObject):
    """Runs a job (a list of steps) one step at a time."""

    line = Signal(str, bool)          # text, replace previous line
    status = Signal(str)               # current step label
    progress = Signal(object, object)  # done, total (None = busy)
    cancellable = Signal(bool)
    finished = Signal(bool, str)       # ok, message
    busy = Signal(bool)

    def __init__(self, app_state):
        super().__init__()
        self.app = app_state
        self.steps = []
        self.step = None
        self.proc = None
        self.worker = None
        self.output = []
        self._partial = ""
        self._replace = False
        self._failed = None
        self.connect_timer = QTimer(self)
        self.connect_timer.setSingleShot(True)
        self.connect_timer.timeout.connect(self._connect_timeout)
        self.on_finish = None
        self.active = False

    def running(self):
        return self.active

    def start(self, title, steps, on_finish=None):
        if self.running():
            return False
        self.steps = list(steps)
        self.on_finish = on_finish
        self.active = True
        self.busy.emit(True)
        self.line.emit(f"— {title} —", False)
        self._next()
        return True

    def cancel(self):
        if not self.step or not self.step.cancellable:
            return
        self._failed = "Cancelled."
        if self.proc:
            self.proc.kill()
        if self.worker:
            self.worker.cancel_flag = True

    def abort(self, reason):
        """Stop the running job now, whatever the step (used when the app closes).

        Runs the job's clean-up (on_finish) before returning.
        """
        if not self.step:
            return
        self._failed = reason
        self.steps = []
        if self.proc:
            self.proc.kill()
            self.proc.waitForFinished(5000)   # emits finished -> _mtk_done -> _end
        if self.worker:
            w = self.worker
            w.cancel_flag = True
            w.wait(15000)
            self._py_done()                   # its queued signal will not arrive in time
        if self.step:
            self._end(False, reason)

    # -------------------------------------------------- internals

    def _next(self):
        if not self.steps:
            self._end(True, "Done.")
            return
        self.step = self.steps.pop(0)
        self._failed = None
        self.status.emit(self.step.label)
        self.progress.emit(None, None)
        self.cancellable.emit(self.step.cancellable)
        if isinstance(self.step, MtkStep):
            self._start_mtk()
        else:
            self._start_py()

    def _end(self, ok, msg):
        self.active = False
        self.step = None
        self.proc = None
        self.worker = None
        self.connect_timer.stop()
        self.cancellable.emit(False)
        self.line.emit(("✓ " if ok else "✗ ") + msg, False)
        self.busy.emit(False)
        cb, self.on_finish = self.on_finish, None
        if cb:
            cb(ok, msg)
        self.finished.emit(ok, msg)

    def _start_mtk(self):
        cmd = self.app.mtk_cmd
        if not cmd:
            self._end(False, "mtkclient not found.")
            return
        try:
            if self.step.before:
                self.step.before()
        except Exception as e:  # noqa: BLE001
            self._end(False, str(e))
            return
        self.output = []
        self._partial = ""
        self._replace = False
        self.line.emit("$ mtk " + " ".join(self.step.args), False)
        p = QProcess(self)
        p.setProgram(cmd[0])
        p.setArguments(cmd[1:] + self.step.args)
        p.setWorkingDirectory(self.app.paths.session)
        env = QProcessEnvironment()
        for k, v in core.mtk_env().items():
            env.insert(k, v)
        p.setProcessEnvironment(env)
        p.setProcessChannelMode(QProcess.MergedChannels)
        if core.SYSTEM == "Windows" and hasattr(p, "setCreateProcessArgumentsModifier"):
            def _no_window(args):
                args.flags |= 0x08000000  # CREATE_NO_WINDOW
            p.setCreateProcessArgumentsModifier(_no_window)
        p.readyRead.connect(self._read)
        p.finished.connect(self._mtk_done)
        p.errorOccurred.connect(self._mtk_error)
        self.proc = p
        p.start()

    def _read(self):
        data = bytes(self.proc.readAll()).decode("utf-8", errors="replace")
        data = ANSI.sub("", data)
        for piece in re.split(r"(\r\n|\n|\r)", data):
            if piece in ("\n", "\r\n", "\r"):
                self._commit(piece == "\r")
            else:
                self._partial += piece

    def _commit(self, carriage):
        text = self._partial
        self._partial = ""
        if not text.strip():
            self._replace = self._replace and carriage
            return
        self.output.append(text)
        self.line.emit(text, self._replace)
        self._replace = carriage
        self._watch(text)

    _MTK_PROGRESS = re.compile(
        r"(\d+(?:\.\d+)?)%\s*Write:\s*\(0x([0-9a-fA-F]+)/0x([0-9a-fA-F]+)\)"
        r"(?:,\s*([\d.]+)\s*MB/s)?")

    def _watch(self, text):
        if core.WAITING_FOR_DEVICE in text:
            if self.step.guard:
                self._failed = ("The device session was lost (mtk is waiting for a new device). "
                                "Nothing was written. Connect again.")
                self.app.session_lost()
                self.proc.kill()
            elif self.step.connect:
                self.status.emit("Waiting for the Cosmo: plug it in now (switched off)")
                self.connect_timer.start(CONNECT_TIMEOUT_MS)
        elif self.connect_timer.isActive() and text.strip(" .") != "":
            self.connect_timer.stop()
            self.status.emit(self.step.label)
        m = self._MTK_PROGRESS.search(text)
        if m:
            pct = float(m.group(1))
            done_bytes = int(m.group(2), 16)
            total_bytes = int(m.group(3), 16)
            rate_mbs = float(m.group(4)) if m.group(4) else 0
            self.progress.emit(pct, 100.0)
            parts = []
            if rate_mbs > 0:
                parts.append(f"{rate_mbs:.1f} MB/s")
                remaining = total_bytes - done_bytes
                eta_s = remaining / (rate_mbs * 1024 * 1024)
                if eta_s >= 60:
                    parts.append(f"~{int(eta_s) // 60}m {int(eta_s) % 60}s left")
                elif eta_s > 0:
                    parts.append(f"~{int(eta_s)}s left")
            if parts:
                self.status.emit(f"{self.step.label}  —  {'  ·  '.join(parts)}")

    def _connect_timeout(self):
        if self.proc:
            self._failed = ("No device found. Unplug the Cosmo, hold the power key for about 10 s "
                            "to switch it fully off, and try again.")
            self.proc.kill()

    def _mtk_error(self, err):
        if err == QProcess.FailedToStart:
            self._failed = self._failed or "mtk could not be started."
            self._mtk_done(-1, QProcess.CrashExit)

    def _mtk_done(self, code, status):
        if self.proc is None:
            return
        if self._partial:
            self._commit(False)
        self.connect_timer.stop()
        step = self.step
        self.proc = None
        try:
            if step.after:
                step.after()
        except Exception as e:  # noqa: BLE001
            self._failed = self._failed or str(e)
        if self._failed:
            self._end(False, self._failed)
            return
        if status != QProcess.NormalExit or code != 0:
            self._end(False, f"mtk stopped with an error (exit code {code}). See the log.")
            return
        if step.on_done:
            try:
                step.on_done("\n".join(self.output))
            except StepError as e:
                self._end(False, str(e))
                return
        self._next()

    def _start_py(self):
        w = _Worker(self.step.fn)
        w.report.connect(self._py_report)
        w.failed.connect(self._py_failed)
        w.finished.connect(self._py_done)
        self.worker = w
        w.start()

    def _py_report(self, text, done, total):
        if text:
            self.line.emit(text, False)
        if done is not None:
            self.progress.emit(done, total)

    def _py_failed(self, msg):
        self._failed = msg

    def _py_done(self):
        if self.worker is None:
            return
        self.worker = None
        if self._failed:
            self._end(False, self._failed)
        else:
            self._next()


# ================================================================ app state

class AppState(QObject):
    changed = Signal()

    def __init__(self):
        super().__init__()
        self.paths = core.Paths()
        self.config = core.Config(self.paths.config)
        self.checks = []
        self.mtk_cmd = None
        self.mtk_ver = ""
        self.device = None      # identity dict while connected
        self.partitions = {}
        self.gpt_text = ""
        self.screen = None      # ("nt36672"|..., details)
        self.installed_tag = None  # release written in this session
        self.releases = []      # all releases from GitHub, newest first
        self.release_error = ""
        self.release_checked = None  # time of the last successful check
        self.selected_tag = self.config.get("selected_tag")

    def run_checks(self):
        mtk_check, cmd = core.check_mtk(self.config)
        self.mtk_cmd = cmd
        self.mtk_ver = mtk_check.detail.split()[1] if cmd else ""
        self.checks = [mtk_check, core.check_usb(), core.check_zstd()]
        self.changed.emit()

    @property
    def ready(self):
        return self.mtk_cmd is not None

    def session_lost(self):
        self.device = None
        self.screen = None
        self.installed_tag = None
        self.changed.emit()

    def backups(self):
        return core.list_backups(self.paths)

    def backup_of_this_unit(self):
        if not self.device:
            return None
        for b in self.backups():
            if core.same_unit(b, self.device) and not b.get("problems"):
                return b
        return None

    def newest_good_backup(self):
        """Newest backup without problems: of the connected unit, else of any unit."""
        if self.device:
            return self.backup_of_this_unit()
        for b in self.backups():
            if not b.get("problems"):
                return b
        return None

    def latest_release(self):
        return next((r for r in self.releases if r["latest"]), None)

    def all_releases(self):
        """Releases from GitHub plus downloads that GitHub no longer lists (or offline)."""
        rels = list(self.releases)
        known = {r["tag"] for r in rels}
        for tag in core.downloaded_tags(self.paths):
            if tag not in known:
                rels.append(core.offline_release(self.paths, tag))
        return rels

    @property
    def release(self):
        """The release chosen on the Install page (default: the latest)."""
        rels = self.all_releases()
        for r in rels:
            if r["tag"] == self.selected_tag:
                return r
        return self.latest_release() or (rels[0] if rels else None)

    def select_release(self, tag):
        self.selected_tag = tag
        self.config.set("selected_tag", tag)
        self.changed.emit()

    def local_release(self):
        return core.local_release(self.paths, self.release["tag"]) if self.release else None

    def install_ready(self):
        """Everything Launchpad can check before writing is done."""
        dev = self.device
        loc = self.local_release()
        if not (self.ready and bool(dev) and dev["is_cosmo"]
                and self.screen is not None
                and self.backup_of_this_unit() is not None
                and loc is not None):
            return False
        manifest = loc.get("manifest")
        if manifest:
            ok_d, _ = core.manifest_check_device(manifest, dev)
            ok_s, _ = core.manifest_check_screen(manifest, self.screen)
            return ok_d and ok_s
        return self.screen[0] == "nt36672"

    def nav_badges(self):
        """Badge per sidebar item: (kind, text) or None."""
        setup = ("ok", "✓") if self.checks and all(c.status == "ok" for c in self.checks) else None
        dev = self.device
        device = ("ok", "✓") if dev and dev["is_cosmo"] else None
        b = self.newest_good_backup()
        backups = None
        if b:
            age = core.backup_age_days(b)
            backups = ("ok", "✓") if age is not None and age <= core.BACKUP_FRESH_DAYS else ("warn", "!")
        if self.installed_tag and dev:
            install = ("installed", "Installed")
        else:
            install = ("ready", "Ready!") if self.install_ready() else None
        return [setup, device, backups, install]


# ================================================================ widgets

def card(title=None, subtitle=None):
    frame = QFrame()
    frame.setObjectName("card")
    lay = QVBoxLayout(frame)
    lay.setContentsMargins(24, 20, 24, 22)
    lay.setSpacing(10)
    if title:
        t = QLabel(title)
        t.setObjectName("cardTitle")
        lay.addWidget(t)
    if subtitle:
        s = QLabel(subtitle)
        s.setObjectName("muted")
        s.setWordWrap(True)
        lay.addWidget(s)
    return frame, lay


def button(text, kind="secondary", slot=None):
    b = QPushButton(text)
    b.setProperty("kind", kind)
    b.setCursor(Qt.PointingHandCursor)
    if slot:
        b.clicked.connect(slot)
    return b


def pill(text, kind):
    lab = QLabel(text)
    lab.setObjectName("pill")
    lab.setProperty("kind", kind)
    lab.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
    return lab


def label(text, name=None, wrap=True, selectable=False):
    lab = QLabel(text)
    if name:
        lab.setObjectName(name)
    lab.setWordWrap(wrap)
    if selectable:
        lab.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return lab


def clear_layout(lay):
    while lay.count():
        item = lay.takeAt(0)
        w = item.widget()
        if w:
            # Detach now: deleteLater alone leaves the old widget drawn until the
            # event loop gets round to deleting it, overlapping the new one.
            w.hide()
            w.setParent(None)
            w.deleteLater()
        elif item.layout():
            sub = item.layout()
            clear_layout(sub)
            sub.setParent(None)
            sub.deleteLater()


class FitScrollArea(QScrollArea):
    """Scroll area that gives its page the height wrapped text really needs.

    QScrollArea sizes its widget from sizeHint, which guesses wrapped labels
    at one line; the last card on a page then gets squeezed. This sets the
    page's minimum height from heightForWidth at the current width.
    """

    def __init__(self):
        super().__init__()
        self._pending = False

    def setWidget(self, w):
        super().setWidget(w)
        w.installEventFilter(self)

    def eventFilter(self, obj, ev):
        if obj is self.widget() and ev.type() == QEvent.LayoutRequest and not self._pending:
            self._pending = True
            QTimer.singleShot(0, self.fit)
        return False

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        self.fit()

    def fit(self):
        self._pending = False
        w = self.widget()
        if w is None or w.layout() is None:
            return
        lay = w.layout()
        width = self.viewport().width()
        h = lay.totalHeightForWidth(width) if lay.hasHeightForWidth() else lay.totalSizeHint().height()
        if w.minimumHeight() != h:
            w.setMinimumHeight(h)


def page(title, subtitle):
    outer = QWidget()
    scroll = FitScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.NoFrame)
    inner = QWidget()
    inner.setObjectName("page")
    lay = QVBoxLayout(inner)
    lay.setContentsMargins(36, 30, 36, 30)
    lay.setSpacing(18)
    h = QLabel(title)
    h.setObjectName("pageTitle")
    lay.addWidget(h)
    s = QLabel(subtitle)
    s.setObjectName("muted")
    s.setWordWrap(True)
    lay.addWidget(s)
    scroll.setWidget(inner)
    v = QVBoxLayout(outer)
    v.setContentsMargins(0, 0, 0, 0)
    v.addWidget(scroll)
    return outer, lay


STATUS_TEXT = {"ok": "Ready", "warn": "Check", "fail": "Missing"}


# ---------------------------------------------------------------- Setup page

class SetupPage(QWidget):
    def __init__(self, app, win):
        super().__init__()
        self.app, self.win = app, win
        outer, self.lay = page("Setup", "Launchpad uses mtkclient to talk to the Cosmo over USB. "
                                        "It never installs anything itself: when something is "
                                        "missing, it shows you how to get it.")
        QVBoxLayout(self).addWidget(outer)
        self.layout().setContentsMargins(0, 0, 0, 0)
        self.list = QVBoxLayout()
        self.list.setSpacing(14)
        self.lay.addLayout(self.list)
        row = QHBoxLayout()
        row.addWidget(button("Check again", "secondary", self.app.run_checks))
        row.addWidget(button("Locate mtk…", "secondary", self.locate))
        row.addStretch()
        row.addWidget(button("Open data folder", "ghost",
                             lambda: core.open_folder(self.app.paths.root)))
        self.lay.addLayout(row)
        self.lay.addStretch()
        app.changed.connect(self.refresh)

    def locate(self):
        path, _ = QFileDialog.getOpenFileName(self, "Locate mtk or mtk.py", os.path.expanduser("~"))
        if path:
            self.app.config.set("mtk_path", path)
            self.app.run_checks()

    def refresh(self):
        clear_layout(self.list)
        for ch in self.app.checks:
            frame, lay = card()
            head = QHBoxLayout()
            t = QLabel(ch.title)
            t.setObjectName("cardTitle")
            head.addWidget(t)
            head.addStretch()
            head.addWidget(pill(STATUS_TEXT[ch.status], ch.status))
            lay.addLayout(head)
            lay.addWidget(label(ch.detail, "muted", selectable=True))
            for item in ch.help:
                kind, value = item[0], item[1]
                if kind == "text":
                    lay.addWidget(label(value))
                elif kind == "cmd":
                    r = QHBoxLayout()
                    c = label(value, "code", selectable=True)
                    r.addWidget(c, 1)
                    cp = button("Copy", "ghost")
                    cp.clicked.connect(lambda _=False, v=value: QGuiApplication.clipboard().setText(v))
                    r.addWidget(cp)
                    lay.addLayout(r)
                elif kind == "link":
                    lk = QLabel(f'<a href="{value}">{item[2]} ↗</a>')
                    lk.setOpenExternalLinks(True)
                    lk.setObjectName("link")
                    lay.addWidget(lk)
            if ch.status != "ok":
                lay.addWidget(button("Recheck", "secondary", self.app.run_checks))
            self.list.addWidget(frame)


# ---------------------------------------------------------------- Device page

class DevicePage(QWidget):
    def __init__(self, app, win):
        super().__init__()
        self.app, self.win = app, win
        outer, lay = page("Device", "Connect once. The Cosmo then stays connected for every "
                                    "backup, restore and install step until you press Finish.")
        QVBoxLayout(self).addWidget(outer)
        self.layout().setContentsMargins(0, 0, 0, 0)

        self.steps_card, sl = card("How to connect")
        self.steps_body = sl
        self._show_pre_connect()
        lay.addWidget(self.steps_card)

        self.info_card, self.info = card("Connected device")
        self.info_body = QVBoxLayout()
        self.info.addLayout(self.info_body)
        lay.addWidget(self.info_card)

        row = QHBoxLayout()
        self.connect_btn = button("Prepare to connect", "primary", self.connect)
        self.finish_btn = button("Disconnect and boot device", "danger", self.finish)
        self.forget_btn = button("Forget session", "ghost", self.forget)
        for b in (self.connect_btn, self.finish_btn):
            row.addWidget(b)
        row.addStretch()
        row.addWidget(self.forget_btn)
        lay.addLayout(row)
        lay.addStretch()
        app.changed.connect(self.refresh)
        win.runner.busy.connect(lambda _: self.refresh())

    def _show_pre_connect(self):
        clear_layout(self.steps_body)
        self.steps_body.addWidget(label("Press Prepare to connect below when you are ready."))

    def _show_waiting(self):
        clear_layout(self.steps_body)
        self.steps_body.addWidget(label(
            "Plug the Cosmo in over USB and power it off (or reboot it). "
            "Launchpad catches it during the first moment of boot."))
        self.steps_body.addWidget(label(
            "Nothing happens? Unplug, hold the power key for about 10 s, "
            "then plug it back in.", "muted"))

    def connect(self):
        self._show_waiting()

        def done(_out):
            ident = core.read_identity(self.app.paths)
            if not ident:
                raise StepError("mtk connected, but left no session information.")
            try:
                with open(os.path.join(self.app.paths.session, "printgpt.txt"), "w",
                          encoding="utf-8") as f:
                    f.write(_out)
            except OSError:
                pass
            self.app.gpt_text = _out
            self.app.partitions = core.parse_gpt(_out)
            self.app.device = ident
            self.app.screen = None
            self.app.changed.emit()

        def finished(ok, _m):
            if not ok:
                self._show_pre_connect()

        self.win.runner.start("Connect", [MtkStep("Waiting for device", ["printgpt"], guard=False,
                                                  connect=True, on_done=done)],
                              on_finish=finished)

    def finish(self):
        def after():
            core.forget_session(self.app.paths)
            self.app.session_lost()
        self.win.runner.start("Finish", [MtkStep("Restarting the device", ["reset"], after=after)],
                              on_finish=lambda ok, _m: ok and QMessageBox.information(
                                  self, "Finished", "The Cosmo is restarting. You can unplug it now."))

    def forget(self):
        core.forget_session(self.app.paths)
        self.app.session_lost()

    def refresh(self):
        clear_layout(self.info_body)
        busy = self.win.runner.running()
        dev = self.app.device
        if not dev:
            self.info_body.addWidget(label("No device connected.", "muted"))
        else:
            head = QHBoxLayout()
            name = "Cosmo Communicator" if dev["is_cosmo"] else "Unsupported device"
            t = QLabel(name)
            t.setObjectName("bigValue")
            head.addWidget(t)
            head.addStretch()
            head.addWidget(pill("Connected" if dev["is_cosmo"] else "Not a Cosmo",
                                "ok" if dev["is_cosmo"] else "fail"))
            self.info_body.addLayout(head)
            rows = [("Chip", f"0x{dev['hwcode']:x}" + ("  (MT6771)" if dev["is_cosmo"] else "")
                     if dev["hwcode"] is not None else "unknown"),
                    ("Unit ID (MEID)", dev["meid"] or "not reported"),
                    ("SoC ID", dev["socid"] or "not reported"),
                    ("Storage", core.human_size(dev["flashsize"]) if dev.get("flashsize") else "unknown"),
                    ("Partitions", str(len(self.app.partitions)))]
            for k, v in rows:
                r = QHBoxLayout()
                kl = QLabel(k)
                kl.setObjectName("key")
                kl.setFixedWidth(150)
                r.addWidget(kl)
                r.addWidget(label(v, "value", selectable=True), 1)
                self.info_body.addLayout(r)
            if not dev["is_cosmo"]:
                self.info_body.addWidget(label("Launchpad only supports the Cosmo. It will not "
                                               "write anything to this device.", "danger"))
        self.connect_btn.setEnabled(self.app.ready and not busy and not dev)
        self.finish_btn.setEnabled(self.app.ready and not busy and bool(dev))
        self.forget_btn.setEnabled(not busy)



# ---------------------------------------------------------------- partition map

TILE_COLORS = {
    # state: (background, fill, text, glyph colour)
    "waiting": ("#f4f5fa", None, "#1d2033", "#a6a9bf"),
    "reading": ("#f4f5fa", "#d9d9fc", "#1d2033", "#5b5bf0"),
    "done":    ("#e3f7ec", None, "#1d2033", "#17804a"),
    "failed":  ("#fde6e8", None, "#1d2033", "#b42332"),
    "skipped": ("#fafafc", None, "#a6a9bf", "#a6a9bf"),
}


class PartitionTile(QWidget):
    """One partition: name, size, and a fill that grows while it is read."""

    def __init__(self, name, size):
        super().__init__()
        self.name, self.size = name, size
        self.state, self.frac = "waiting", 0.0
        self.setMinimumSize(140, 52)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setToolTip(f"{name}  ({core.human_size(size)})")

    def sizeHint(self):
        return QSize(170, 52)

    def set(self, state, frac=None):
        self.state = state
        if frac is not None:
            self.frac = max(0.0, min(1.0, frac))
        self.update()

    def paintEvent(self, _ev):
        bg, fill, fg, glyph_col = TILE_COLORS[self.state]
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(r, 10, 10)
        p.fillPath(path, QColor(bg))
        if fill and self.frac > 0:
            p.save()
            p.setClipPath(path)
            p.fillRect(QRectF(r.x(), r.y(), r.width() * self.frac, r.height()), QColor(fill))
            p.restore()
        border = {"reading": "#5b5bf0", "failed": "#e07a84"}.get(self.state, "#e6e8f2")
        p.setPen(QPen(QColor(border), 1.5 if self.state == "reading" else 1))
        p.drawPath(path)

        glyph = {"done": "✓", "failed": "✗", "skipped": "–",
                 "reading": f"{self.frac * 100:.0f}%"}.get(self.state, "")
        f = QFont(self.font())
        f.setPixelSize(13)
        f.setBold(True)
        p.setFont(f)
        gw = QFontMetrics(f).horizontalAdvance(glyph) if glyph else 0
        p.setPen(QColor(glyph_col))
        if glyph:
            p.drawText(QRectF(r.right() - gw - 12, r.y(), gw + 4, r.height()), Qt.AlignVCenter, glyph)
        p.setPen(QColor(fg))
        name_w = r.width() - 24 - (gw + 8 if glyph else 0)
        p.drawText(QRectF(r.x() + 12, r.y() + 8, name_w, 18), Qt.AlignLeft | Qt.AlignVCenter,
                   QFontMetrics(f).elidedText(self.name, Qt.ElideRight, int(name_w)))
        f2 = QFont(self.font())
        f2.setPixelSize(12)
        p.setFont(f2)
        p.setPen(QColor("#a6a9bf" if self.state == "skipped" else "#6b6f8a"))
        sub = core.human_size(self.size) + ("  ·  skipped" if self.state == "skipped" else "")
        p.drawText(QRectF(r.x() + 12, r.y() + 27, r.width() - 24, 16), Qt.AlignLeft | Qt.AlignVCenter, sub)
        p.end()


class BackupMonitor(QWidget):
    """Partition tiles plus an overall bar for a running backup."""

    COLUMNS = 4

    def __init__(self):
        super().__init__()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 6, 0, 0)
        lay.setSpacing(10)
        head = QHBoxLayout()
        self.title = QLabel()
        self.title.setObjectName("stepTitle")
        head.addWidget(self.title)
        head.addStretch()
        self.right = QLabel()
        self.right.setObjectName("muted")
        head.addWidget(self.right)
        lay.addLayout(head)
        self.bar = QProgressBar()
        self.bar.setObjectName("bigBar")
        self.bar.setTextVisible(False)
        self.bar.setRange(0, 1000)
        self.bar.setFixedHeight(10)
        lay.addWidget(self.bar)
        self.detail = QLabel()
        self.detail.setObjectName("muted")
        lay.addWidget(self.detail)
        self.grid = QGridLayout()
        self.grid.setSpacing(8)
        lay.addLayout(self.grid)
        self.tiles = {}
        self.mode = "empty"
        self.current = None
        self.speed = ""

    def setup(self, partitions, skip):
        clear_layout(self.grid)
        self.tiles = {}
        for i, (name, info) in enumerate(partitions.items()):
            t = PartitionTile(name, info["size"])
            if name in skip:
                t.set("skipped")
            self.tiles[name] = t
            self.grid.addWidget(t, i // self.COLUMNS, i % self.COLUMNS)
        self.current = None
        self.speed = ""
        self.started = None

    def _to_read(self):
        return [t for t in self.tiles.values() if t.state != "skipped"]

    def preview(self, partitions, skip):
        self.setup(partitions, skip)
        self.mode = "preview"
        tiles = self._to_read()
        self.title.setText("Partitions on this Cosmo")
        self.right.setText(f"{len(tiles)} to read  ·  {core.human_size(sum(t.size for t in tiles))}")
        self.bar.setVisible(False)
        self.detail.setVisible(False)

    def start(self, partitions, skip):
        self.setup(partitions, skip)
        self.mode = "running"
        self.started = time.monotonic()
        self.bar.setVisible(True)
        self.detail.setVisible(True)
        self.title.setText("Reading partitions")
        self._update()

    def feed(self, text, _replace=False):
        if self.mode != "running":
            return
        m = core.RL_START.search(text)
        if m and m.group(1) in self.tiles:
            self.current = self.tiles[m.group(1)]
            self.current.set("reading", 0.0)
            self._update()
            return
        m = core.RL_DONE.search(text)
        if m and m.group(1) in self.tiles:
            self.tiles[m.group(1)].set("done", 1.0)
            self.current = None
            self._update()
            return
        m = core.RL_FAIL.search(text)
        if m and m.group(1) in self.tiles:
            self.tiles[m.group(1)].set("failed")
            self.current = None
            self._update()
            return
        m = core.MTK_PROGRESS.search(text)
        if m and self.current is not None:
            self.current.set("reading", float(m.group(1)) / 100)
            if m.group(2):
                self.speed = m.group(2).replace("MB", " MB").replace("  ", " ") + "/s"
            self._update()
            return
        m = re.search(r"Checking (\S+)\.bin \((\d+)/(\d+)\)", text)
        if m:
            done, total = int(m.group(2)), int(m.group(3))
            self.title.setText("Checking the backup")
            self.right.setText(f"file {done} of {total}")
            self.bar.setValue(int(done * 1000 / total))
            self.detail.setText("Computing checksums so a restore can verify every file.")

    def _update(self):
        tiles = self._to_read()
        total = sum(t.size for t in tiles) or 1
        done_bytes = sum(t.size * (1.0 if t.state == "done" else t.frac if t.state == "reading" else 0)
                         for t in tiles)
        n_done = sum(1 for t in tiles if t.state == "done")
        self.bar.setValue(int(done_bytes * 1000 / total))
        self.right.setText(f"{n_done} of {len(tiles)} partitions")
        bits = [f"{core.human_size(done_bytes)} of {core.human_size(total)}"]
        if self.speed:
            bits.append(self.speed)
        elapsed = time.monotonic() - self.started if self.started else 0
        if done_bytes > total * 0.01 and elapsed > 5:
            left = elapsed * (total - done_bytes) / done_bytes
            bits.append(f"about {int(left // 60)} min {int(left % 60):02d} s left" if left >= 60
                        else f"about {int(left)} s left")
        if self.current is not None:
            bits.insert(0, f"Now: {self.current.name}")
        self.detail.setText("  ·  ".join(bits))

    def finish(self, ok, msg, removed=False):
        if self.mode != "running":
            return
        self.mode = "finished"
        if self.current is not None and self.current.state == "reading":
            self.current.set("failed")
        if ok:
            elapsed = int(time.monotonic() - self.started)
            tiles = self._to_read()
            self.title.setText("Backup complete  ✓")
            self.bar.setValue(1000)
            self.right.setText(f"{len(tiles)} partitions")
            self.detail.setText(f"{core.human_size(sum(t.size for t in tiles))} in "
                                f"{elapsed // 60} min {elapsed % 60:02d} s. It is in the list below.")
        else:
            self.title.setText("Backup stopped")
            self.detail.setText(msg + (" The incomplete backup was removed." if removed else ""))

# ---------------------------------------------------------------- Backups page

class BackupsPage(QWidget):
    def __init__(self, app, win):
        super().__init__()
        self.app, self.win = app, win
        outer, lay = page("Backups", "A backup holds this unit's own data that cannot be "
                                     "downloaded anywhere: IMEI, Wi-Fi and Bluetooth addresses, "
                                     "radio and sensor calibration. Copy backups to a second place, "
                                     "and never share them.")
        QVBoxLayout(self).addWidget(outer)
        self.layout().setContentsMargins(0, 0, 0, 0)

        new_card, nl = card("New backup", "Reads every partition except userdata (your files). "
                                          "Takes a while.")
        self.userdata_cb = QCheckBox("Also back up userdata (tens of GB, much slower)")
        self.userdata_cb.toggled.connect(lambda _: self.refresh_monitor(force=True))
        nl.addWidget(self.userdata_cb)
        r = QHBoxLayout()
        self.backup_btn = button("Back up now", "primary", self.backup)
        r.addWidget(self.backup_btn)
        r.addStretch()
        nl.addLayout(r)
        self.monitor = BackupMonitor()
        nl.addWidget(self.monitor)
        self._monitor_unit = None
        win.runner.line.connect(self.monitor.feed)
        lay.addWidget(new_card)

        list_card, ll = card("Saved backups")
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Date", "Unit", "This device", "Size", "Userdata", "Checks"])
        self.tree.setRootIsDecorated(False)
        self.tree.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tree.header().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.tree.setMinimumHeight(220)
        self.tree.itemSelectionChanged.connect(self.refresh_buttons)
        ll.addWidget(self.tree)
        r2 = QHBoxLayout()
        self.restore_btn = button("Restore…", "secondary", self.restore)
        self.open_btn = button("Open folder", "ghost", self.open_selected)
        r2.addWidget(self.restore_btn)
        r2.addStretch()
        r2.addWidget(self.open_btn)
        ll.addLayout(r2)
        lay.addWidget(list_card)
        lay.addStretch()
        app.changed.connect(self.refresh)
        win.runner.busy.connect(lambda _: self.refresh())

    def selected(self):
        items = self.tree.selectedItems()
        return items[0].data(0, Qt.UserRole) if items else None

    def skip_set(self):
        return set() if self.userdata_cb.isChecked() else {"userdata"}

    def refresh_monitor(self, force=False):
        """Show the partitions of the connected Cosmo, unless a backup is shown."""
        dev = self.app.device
        unit = core.unit_label(dev) if dev else None
        if self.monitor.mode == "running":
            return
        if not dev or not self.app.partitions:
            self.monitor.setVisible(False)
            self.monitor.mode = "empty"
            self._monitor_unit = None
            return
        self.monitor.setVisible(True)
        if force or unit != self._monitor_unit or self.monitor.mode == "empty":
            self.monitor.preview(self.app.partitions, self.skip_set())
            self._monitor_unit = unit

    def refresh(self):
        self.refresh_monitor()
        keep = self.selected()
        keep_name = keep["name"] if keep else None
        self.tree.clear()
        for b in self.app.backups():
            created = b.get("created", "").replace("T", "  ")
            match = core.same_unit(b, self.app.device) if self.app.device else None
            this = {True: "Yes", False: "No", None: "—"}[match]
            checks = "OK" if not b.get("problems") else f"{len(b['problems'])} problem(s)"
            it = QTreeWidgetItem([created, core.unit_label(b), this, core.human_size(b["total_size"]),
                                  "Yes" if b.get("userdata") else "No", checks])
            it.setData(0, Qt.UserRole, b)
            if b.get("problems"):
                it.setToolTip(5, "\n".join(b["problems"]))
            self.tree.addTopLevelItem(it)
            if b["name"] == keep_name:
                it.setSelected(True)
        self.refresh_buttons()

    def refresh_buttons(self):
        busy = self.win.runner.running()
        dev = self.app.device
        can_write = self.app.ready and not busy and bool(dev) and dev["is_cosmo"]
        self.backup_btn.setEnabled(self.app.ready and not busy and bool(dev))
        self.restore_btn.setEnabled(can_write and self.selected() is not None)
        self.open_btn.setEnabled(self.selected() is not None)

    def open_selected(self):
        b = self.selected()
        if b:
            core.open_folder(b["path"])

    def backup(self):
        app = self.app
        ident = dict(app.device)
        userdata = self.userdata_cb.isChecked()
        bdir = core.new_backup_dir(app.paths, ident)
        state_copy = os.path.join(bdir, ".state")

        # mtk looks for its session in the backup folder during `rl`.
        def before():
            shutil.copy2(app.paths.state_file, state_copy)

        def after():
            if os.path.exists(state_copy):
                os.replace(state_copy, app.paths.state_file)
            stray = os.path.join(bdir, "hwparam.json")
            if os.path.exists(stray):
                os.remove(stray)

        def check(report, cancelled):
            ok, problems = core.finish_backup(bdir, ident, app.gpt_text, app.mtk_ver, userdata,
                                              progress=lambda t, d=None, n=None: report(t, d, n), cancelled=cancelled)
            if not ok:
                raise RuntimeError("Backup finished with problems: " + "; ".join(problems))

        args = ["rl", bdir] + ([] if userdata else ["--skip", "userdata"])
        self.monitor.start(app.partitions, self.skip_set())
        self.win.runner.start("Backup", [
            MtkStep("Reading partitions", args, before=before, after=after),
            PyStep("Checking the backup", check, cancellable=False),
        ], on_finish=lambda ok, m: self.backup_finished(ok, m, bdir))

    def backup_finished(self, ok, msg, bdir):
        removed = False
        if not ok:
            try:
                removed = core.remove_incomplete_backup(self.app.paths, bdir)
                if removed:
                    self.win.activity.add_line("Removed the incomplete backup folder.", False)
            except OSError as e:
                self.win.activity.add_line(f"Could not remove the incomplete backup {bdir}: {e}", False)
        self.monitor.finish(ok, msg, removed)
        self.app.changed.emit()

    def restore(self):
        b = self.selected()
        if b:
            RestoreDialog(self.app, self.win, b, self).exec()


class RestoreDialog(QDialog):
    def __init__(self, app, win, backup, parent):
        super().__init__(parent)
        self.app, self.win, self.backup = app, win, backup
        self.setWindowTitle("Restore backup")
        self.setMinimumWidth(560)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 22, 24, 20)
        lay.setSpacing(10)
        t = QLabel("Restore " + backup.get("created", "").replace("T", "  "))
        t.setObjectName("cardTitle")
        lay.addWidget(t)

        self.match = core.same_unit(backup, app.device)
        if self.match is False:
            lay.addWidget(label("⚠  This backup is from a different Cosmo (unit "
                                f"{core.unit_label(backup)}, connected unit "
                                f"{core.unit_label(app.device)}). Restoring its per-unit partitions "
                                "copies that unit's IMEI and Wi-Fi/Bluetooth addresses onto this one.",
                                "dangerBox"))
        elif self.match is None:
            lay.addWidget(label("⚠  Launchpad cannot tell whether this backup is from the "
                                "connected Cosmo.", "warnBox"))

        names = list(backup.get("partitions", {}))
        default, per_unit, other = core.classify_partitions(names)
        self.boxes = {}
        lay.addWidget(label("Partitions to write", "key"))
        for n in default:
            self._box(lay, n, True)
        adv = QCheckBox("Show advanced partitions")
        lay.addWidget(adv)
        self.adv_area = QWidget()
        al = QVBoxLayout(self.adv_area)
        al.setContentsMargins(18, 0, 0, 0)
        al.addWidget(label("Unique to one unit (IMEI, addresses, calibration):", "muted"))
        for n in per_unit:
            self._box(al, n, False)
        al.addWidget(label("Bootloader and system partitions. Writing the wrong ones can stop "
                           "the Cosmo from starting:", "muted"))
        grid = QScrollArea()
        grid.setWidgetResizable(True)
        grid.setMaximumHeight(200)
        gw = QWidget()
        gl = QVBoxLayout(gw)
        for n in other:
            self._box(gl, n, False)
        grid.setWidget(gw)
        al.addWidget(grid)
        self.adv_area.setVisible(False)
        adv.toggled.connect(self.adv_area.setVisible)
        lay.addWidget(self.adv_area)

        self.confirm = QCheckBox("I understand this overwrites the selected partitions"
                                 + (" with another unit's data" if self.match is False else ""))
        lay.addWidget(self.confirm)
        bb = QDialogButtonBox()
        self.go = button("Restore anyway" if self.match is False else "Restore",
                         "danger" if self.match is False else "primary")
        bb.addButton(self.go, QDialogButtonBox.AcceptRole)
        bb.addButton(button("Cancel", "ghost"), QDialogButtonBox.RejectRole)
        bb.accepted.connect(self.run)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.confirm.toggled.connect(self.update_go)
        self.update_go()

    def _box(self, lay, name, checked):
        size = self.backup["partitions"][name]["size"]
        cb = QCheckBox(f"{name}   ({core.human_size(size)})")
        cb.setChecked(checked)
        cb.toggled.connect(self.update_go)
        lay.addWidget(cb)
        self.boxes[name] = cb

    def chosen(self):
        return [n for n, cb in self.boxes.items() if cb.isChecked()]

    def update_go(self):
        self.go.setEnabled(self.confirm.isChecked() and bool(self.chosen()))

    def run(self):
        app, b = self.app, self.backup
        names = self.chosen()
        files = [os.path.join(b["path"], b["partitions"][n]["file"]) for n in names]
        for n, f in zip(names, files):
            dev_part = app.partitions.get(n)
            if dev_part and os.path.getsize(f) > dev_part["size"]:
                QMessageBox.critical(self, "Restore", f"{n}: the backup file is larger than the "
                                                      "partition on this device. Nothing was written.")
                return

        def verify(report, cancelled):
            for n, f in zip(names, files):
                report(f"Verifying {n}")
                got = core.sha256_file(f, lambda d, t: report("", d, t))
                if got != b["partitions"][n]["sha256"]:
                    raise RuntimeError(f"{n}.bin does not match its checksum. Nothing was written.")

        self.win.runner.start("Restore", [
            PyStep("Verifying backup files", verify),
            MtkStep("Writing " + ", ".join(names), ["w", ",".join(names), ",".join(files)]),
        ])
        self.accept()


# ---------------------------------------------------------------- Install page

class CustomImagesDialog(QDialog):
    """Pick a boot, dtbo and Debian image that are not a GitHub release (test builds)."""

    ROLES = [("boot", "Boot image", "boot.img"),
             ("dtbo", "dtbo image", "dtbo.img"),
             ("rootfs", "Debian image", ".img or .img.zst")]

    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("Use my own images")
        self.setMinimumWidth(620)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 22, 24, 20)
        lay.setSpacing(10)
        t = QLabel("Use my own images")
        t.setObjectName("cardTitle")
        lay.addWidget(t)
        lay.addWidget(label("For test builds that are not on GitHub. Choose the folder they are in, or "
                            "each file. If a SHA256SUMS file is next to them, Launchpad checks it.",
                            "muted"))
        lay.addWidget(label("⚠  Only install images from someone you trust. Launchpad checks the file "
                            "types, not what is inside.", "warnBox"))
        top = QHBoxLayout()
        top.addWidget(button("Choose folder…", "secondary", self.pick_folder))
        top.addStretch()
        lay.addLayout(top)
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        self.fields = {}
        for i, (role, text, hint) in enumerate(self.ROLES):
            grid.addWidget(label(text, "key", wrap=False), i, 0)
            e = QLineEdit()
            e.setPlaceholderText(hint)
            e.textChanged.connect(self.update_ok)
            grid.addWidget(e, i, 1)
            grid.addWidget(button("Browse…", "ghost", lambda _=False, r=role: self.pick_file(r)), i, 2)
            self.fields[role] = e
        grid.addWidget(label("Name", "key", wrap=False), 3, 0)
        self.name = QLineEdit()
        self.name.setPlaceholderText("shown in the version list, e.g. beta2-test1")
        self.name.textChanged.connect(self.update_ok)
        grid.addWidget(self.name, 3, 1)
        grid.setColumnStretch(1, 1)
        lay.addLayout(grid)
        self.problem = label("", "danger")
        self.problem.setVisible(False)
        lay.addWidget(self.problem)
        bb = QDialogButtonBox(QDialogButtonBox.Cancel)
        self.ok = bb.addButton("Check and add", QDialogButtonBox.AcceptRole)
        self.ok.setProperty("kind", "primary")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.folder = os.path.expanduser("~")
        self.manifest = None
        self.manifest_path = None
        self.update_ok()

    def pick_folder(self):
        d = QFileDialog.getExistingDirectory(self, "Folder with the images", self.folder)
        if not d:
            return
        self.folder = d
        self.manifest = None
        self.manifest_path = None
        mf = os.path.join(d, "manifest.json")
        if os.path.isfile(mf):
            try:
                manifest = core.parse_manifest(mf)
                core.resolve_manifest_local(manifest, d)
                fm = core.manifest_file_map(manifest)
                if fm.get("boot", {}).get("path"):
                    self.fields["boot"].setText(fm["boot"]["path"])
                if fm.get("dtbo", {}).get("path"):
                    self.fields["dtbo"].setText(fm["dtbo"]["path"])
                if fm.get("userdata", {}).get("path"):
                    self.fields["rootfs"].setText(fm["userdata"]["path"])
                if manifest.get("name") and not self.name.text():
                    self.name.setText(manifest["name"])
                self.manifest = manifest
                self.manifest_path = os.path.abspath(mf)
                return
            except (ValueError, OSError):
                pass
        for role, path in core.guess_images(d).items():
            self.fields[role].setText(path)
        if not self.name.text():
            self.name.setText(os.path.basename(os.path.normpath(d)))

    def pick_file(self, role):
        flt = "Images (*.img *.img.zst *.zst);;All files (*)" if role == "rootfs" else \
            "Images (*.img);;All files (*)"
        path, _ = QFileDialog.getOpenFileName(self, "Choose the " + dict(
            (r, t) for r, t, _h in self.ROLES)[role].lower(), self.folder, flt)
        if path:
            self.folder = os.path.dirname(path)
            self.fields[role].setText(path)
            if not self.name.text():
                self.name.setText(os.path.basename(self.folder))

    def files(self):
        return {r: e.text().strip() for r, e in self.fields.items()}

    def tag(self):
        return core.custom_tag(self.name.text())

    def update_ok(self):
        missing = [t for r, t, _h in self.ROLES if not os.path.isfile(self.files()[r])]
        self.ok.setEnabled(not missing and bool(self.name.text().strip()))


class InstallPage(QWidget):
    def __init__(self, app, win):
        super().__init__()
        self.app, self.win = app, win
        self.unlocked_ack = False
        self._filling = False
        outer, lay = page("Install", "Installs a Debian release for the Cosmo: the latest one, or "
                                     "an older one if you choose. This erases the data partition: "
                                     "apps, photos, messages, files.")
        QVBoxLayout(self).addWidget(outer)
        self.layout().setContentsMargins(0, 0, 0, 0)

        rel_card, rl = card("Release")
        pick = QHBoxLayout()
        self.version_box = QComboBox()
        self.version_box.setMinimumWidth(380)
        self.version_box.currentIndexChanged.connect(self.version_chosen)
        pick.addWidget(self.version_box)
        self.local_pill = pill("", "neutral")
        pick.addWidget(self.local_pill)
        pick.addStretch()
        rl.addLayout(pick)
        self.rel_body = QVBoxLayout()
        self.rel_body.setSpacing(8)
        rl.addLayout(self.rel_body)
        r = QHBoxLayout()
        self.check_btn = button("Check for updates", "secondary", self.fetch)
        self.dl_btn = button("Download", "primary", self.download)
        self.del_btn = button("Delete download", "ghost", self.delete_download)
        self.own_btn = button("Use my own images…", "ghost", self.add_custom)
        r.addWidget(self.check_btn)
        r.addWidget(self.dl_btn)
        r.addWidget(self.own_btn)
        r.addStretch()
        r.addWidget(self.del_btn)
        rl.addLayout(r)
        lay.addWidget(rel_card)

        steps_card, sl = card("Steps", "Connect the Cosmo on the Device page first.")
        self.step_rows = QVBoxLayout()
        self.step_rows.setSpacing(12)
        sl.addLayout(self.step_rows)
        lay.addWidget(steps_card)
        lay.addStretch()
        app.changed.connect(self.refresh)
        win.runner.busy.connect(lambda _: self.refresh())

    # -------------------------------------------------- release

    def fetch(self):
        def work(report, cancelled):
            report("Asking GitHub for the list of releases")
            try:
                rels = core.fetch_releases()
            except Exception as e:  # noqa: BLE001
                self.app.release_error = str(e)
                raise
            self.app.releases = rels
            self.app.release_error = ""
            self.app.release_checked = time.strftime("%H:%M")
            latest = self.app.latest_release()
            report(f"{len(rels)} releases; latest is {latest['tag'] if latest else 'none'}")
        self.win.runner.start("Check for updates", [PyStep("Checking GitHub", work)],
                              on_finish=lambda ok, m: self.app.changed.emit())

    def auto_check(self):
        """Check GitHub the first time the page is opened in a session."""
        if not self.app.release_checked and not self.app.release_error and not self.win.runner.running():
            self.fetch()

    def version_chosen(self, idx):
        if self._filling or idx < 0:
            return
        tag = self.version_box.itemData(idx)
        if tag and tag != self.app.selected_tag:
            self.app.select_release(tag)

    def delete_download(self):
        rel = self.app.release
        if not rel:
            return
        if rel.get("custom"):
            ask = (f"Remove {rel['name']} from the list? Your own image files are not deleted; "
                   "only Launchpad's unpacked copy, if it made one.")
        else:
            ask = f"Delete the downloaded files of {rel['tag']}? You can download them again later."
        if QMessageBox.question(self, "Remove" if rel.get("custom") else "Delete download",
                                ask) != QMessageBox.Yes:
            return
        try:
            core.delete_download(self.app.paths, rel["tag"])
        except OSError as e:
            QMessageBox.warning(self, "Delete download", str(e))
        self.app.changed.emit()

    def local(self):
        return self.app.local_release()

    def add_custom(self):
        dlg = CustomImagesDialog(self)
        if dlg.exec() != QDialog.Accepted:
            return
        app, files, tag, name = self.app, dlg.files(), dlg.tag(), dlg.name.text().strip()
        manifest = dlg.manifest
        manifest_path = dlg.manifest_path
        if core.local_release(app.paths, tag):
            if QMessageBox.question(self, "Use my own images",
                                    f"\"{name}\" is already in the list. Replace it?") != QMessageBox.Yes:
                return
            core.delete_download(app.paths, tag)
        d = core.release_dir(app.paths, tag)

        def check(report, cancelled):
            want = {"boot": ("boot",), "dtbo": ("dtbo",), "rootfs": ("ext4", "zstd")}
            for role, path in files.items():
                if "," in path:
                    raise RuntimeError(f"{path} has a comma in its path, which mtk cannot handle. "
                                       "Rename the file or folder.")
                kind = core.image_kind(path)
                if kind not in want[role]:
                    raise RuntimeError(
                        f"{os.path.basename(path)} is {core.IMAGE_KINDS.get(kind, 'not a known image type')}"
                        f", not {' or '.join(core.IMAGE_KINDS[k] for k in want[role])}. "
                        "Check that the files are in the right fields.")
            if manifest:
                for entry in manifest["files"]:
                    h = entry.get("sha256")
                    fpath = entry.get("path")
                    if not h or not fpath:
                        continue
                    report(f"Checking {entry['partition']} ({os.path.basename(fpath)})")
                    got = core.sha256_file(fpath, lambda dn, t: report("", dn, t), cancelled=cancelled)
                    if got != h:
                        raise RuntimeError(
                            f"{os.path.basename(fpath)} does not match the manifest checksum.\n"
                            f"Expected: {h}\nGot: {got}")
            else:
                for folder in sorted({os.path.dirname(p) for p in files.values()}):
                    sums_path = os.path.join(folder, "SHA256SUMS")
                    if not os.path.isfile(sums_path):
                        report(f"No SHA256SUMS in {folder}: skipping the checksum check")
                        continue
                    sums = core.parse_sums(sums_path)
                    for path in files.values():
                        name_ = os.path.basename(path)
                        if os.path.dirname(path) != folder or name_ not in sums:
                            continue
                        report(f"Checking {name_}")
                        if core.sha256_file(path, lambda dn, t: report("", dn, t), cancelled=cancelled) \
                                != sums[name_]:
                            raise RuntimeError(f"{name_} does not match SHA256SUMS in {folder}.")

        def unpack(report, cancelled):
            rootfs = files["rootfs"]
            if core.image_kind(rootfs) == "zstd":
                if not core.zstd_available():
                    raise RuntimeError("zstd is needed to unpack the image. See the Setup page.")
                out = os.path.join(d, os.path.basename(rootfs)[:-4] if rootfs.endswith(".zst")
                                   else "rootfs.img")
                size = core.zstd_content_size(rootfs) or 4 * os.path.getsize(rootfs)
                if core.free_space(d) < size:
                    raise RuntimeError(f"Not enough free space: about {core.human_size(size)} needed "
                                       f"in {d}.")
                report(f"Unpacking {os.path.basename(rootfs)}")
                core.decompress_zstd(rootfs, out, lambda dn, t: report("", dn, t), cancelled)
                if core.image_kind(out) != "ext4":
                    os.remove(out)
                    raise RuntimeError(f"{os.path.basename(rootfs)} does not hold an ext4 file system "
                                       "image.")
                rootfs = out
            ready = {"tag": tag, "label": name, "custom": True,
                     "published": time.strftime("%Y-%m-%d"),
                     "boot": files["boot"], "dtbo": files["dtbo"], "rootfs": rootfs,
                     "source": files}
            if manifest:
                ready["manifest"] = manifest
                ready["source"] = {"manifest": manifest_path}
            with open(os.path.join(d, "ready.json"), "w", encoding="utf-8") as f:
                json.dump(ready, f, indent=2)

        def finished(ok, _m):
            if ok:
                app.select_release(tag)
            else:
                ready = os.path.join(d, "ready.json")
                if not os.path.exists(ready):
                    shutil.rmtree(d, ignore_errors=True)
            app.changed.emit()
        self.win.runner.start("Add " + name, [PyStep("Checking the files", check, cancellable=True),
                                              PyStep("Unpacking", unpack, cancellable=True)],
                              on_finish=finished)

    def download(self):
        app, rel = self.app, self.app.release
        if self.local():
            if QMessageBox.question(self, "Download again",
                                    f"{rel['tag']} is already downloaded and verified. Delete it and "
                                    "download it again from GitHub?") != QMessageBox.Yes:
                return
            core.delete_download(app.paths, rel["tag"])
        d = core.release_dir(app.paths, rel["tag"])
        a = rel["assets"]
        has_manifest = "manifest" in a
        need = sum(x["size"] for x in a.values())
        zst = os.path.join(d, a["rootfs"]["name"])
        img = zst[:-4]

        def fetch(report, cancelled):
            est = need + 4 * a["rootfs"]["size"]
            if core.free_space(d) < est:
                raise RuntimeError(f"Not enough free space: about {core.human_size(est)} needed in {d}.")
            roles = (["manifest"] if has_manifest else []) + ["sums", "boot", "dtbo", "rootfs"]
            for role in roles:
                if role not in a:
                    continue
                x = a[role]
                path = os.path.join(d, x["name"])
                if os.path.exists(path) and os.path.getsize(path) == x["size"]:
                    continue
                if role == "rootfs" and os.path.exists(img):
                    continue
                report(f"Downloading {x['name']} ({core.human_size(x['size'])})")
                core.download(x["url"], path, lambda dn, t: report("", dn, t), cancelled)

        def verify(report, cancelled):
            manifest_data = None
            mf_path = os.path.join(d, "manifest.json")
            if has_manifest and os.path.exists(mf_path):
                try:
                    manifest_data = core.parse_manifest(mf_path)
                except (ValueError, OSError):
                    pass
            if manifest_data and "sums" not in a:
                for role in ("boot", "dtbo", "rootfs"):
                    name = a[role]["name"]
                    if role == "rootfs" and not os.path.exists(zst) and os.path.exists(img):
                        continue
                    entry = None
                    for e in manifest_data["files"]:
                        if e["url"] == name or os.path.basename(e.get("url", "")) == name:
                            entry = e
                            break
                    sha = entry.get("sha256") if entry else None
                    if not sha:
                        continue
                    report(f"Checking {name}")
                    got = core.sha256_file(os.path.join(d, name), lambda dn, t: report("", dn, t))
                    if got != sha:
                        os.remove(os.path.join(d, name))
                        raise RuntimeError(f"{name} does not match the manifest checksum. "
                                           "It was deleted; download again.")
            else:
                sums = core.parse_sums(os.path.join(d, a["sums"]["name"]))
                for role in ("boot", "dtbo", "rootfs"):
                    name = a[role]["name"]
                    if role == "rootfs" and not os.path.exists(zst) and os.path.exists(img):
                        continue
                    if name not in sums:
                        raise RuntimeError(f"{name} is not listed in SHA256SUMS.")
                    report(f"Checking {name}")
                    if core.sha256_file(os.path.join(d, name), lambda dn, t: report("", dn, t)) != sums[name]:
                        os.remove(os.path.join(d, name))
                        raise RuntimeError(f"{name} does not match SHA256SUMS. It was deleted; "
                                           "download again.")

        def unpack(report, cancelled):
            if not os.path.exists(img):
                if not core.zstd_available():
                    raise RuntimeError("zstd is needed to unpack the image. See the Setup page.")
                report(f"Unpacking {a['rootfs']['name']}")
                core.decompress_zstd(zst, img, lambda dn, t: report("", dn, t), cancelled)
                os.remove(zst)
            manifest_data = None
            mf_path = os.path.join(d, "manifest.json")
            if os.path.exists(mf_path):
                try:
                    manifest_data = core.parse_manifest(mf_path)
                except (ValueError, OSError):
                    pass
            with open(os.path.join(d, "ready.json"), "w", encoding="utf-8") as f:
                json.dump({"tag": rel["tag"], "published": rel["published"],
                           "boot": os.path.join(d, a["boot"]["name"]),
                           "dtbo": os.path.join(d, a["dtbo"]["name"]), "rootfs": img,
                           "manifest": manifest_data}, f, indent=2)

        self.win.runner.start("Download " + rel["tag"], [
            PyStep("Downloading", fetch), PyStep("Verifying", verify), PyStep("Unpacking", unpack),
        ], on_finish=lambda ok, m: app.changed.emit())

    # -------------------------------------------------- steps

    def screen_check(self):
        path = os.path.join(self.app.paths.session, "expdb.bin")

        def done(_out):
            self.app.screen = core.screen_check(path)
            self.app.changed.emit()
        self.win.runner.start("Screen check", [MtkStep("Reading the screen ID", ["r", "expdb", path],
                                                       on_done=done)])

    def unlock(self):
        if QMessageBox.warning(
                self, "Unlock the bootloader",
                "The Cosmo only starts a system that is not Planet's after the bootloader is "
                "unlocked.\n\nFrom now on it shows an \"orange state\" warning for a few seconds at "
                "every start. That is normal.\n\nUnlock now?",
                QMessageBox.Yes | QMessageBox.Cancel) != QMessageBox.Yes:
            return

        def done(_out):
            self.unlocked_ack = True
        self.win.runner.start("Unlock", [MtkStep("Unlocking the bootloader", ["da", "seccfg", "unlock"],
                                                 on_done=done)],
                              on_finish=lambda ok, m: self.refresh())

    def install(self):
        loc = self.local()
        rel = self.app.release
        shown = rel["name"] if rel.get("custom") else rel["tag"]
        manifest = (loc or {}).get("manifest")
        if manifest:
            scr = self.app.screen
            if scr:
                manifest = core.manifest_for_screen(manifest, scr[0])
            fm = core.manifest_file_map(manifest)
            parts_list = core.manifest_partitions(manifest)
            part_map = {}
            for p in parts_list:
                entry = fm.get(p)
                if entry and entry.get("path"):
                    part_map[p] = entry["path"]
                elif p == "boot":
                    part_map[p] = loc["boot"]
                elif p == "dtbo":
                    part_map[p] = loc["dtbo"]
                elif p == "userdata":
                    part_map[p] = loc["rootfs"]
            parts = [p for p in parts_list if p in part_map]
            paths = [part_map[p] for p in parts]
            has_userdata = "userdata" in parts
        else:
            parts = ["boot", "dtbo", "userdata"]
            paths = [loc["boot"], loc["dtbo"], loc["rootfs"]]
            has_userdata = True
        if has_userdata:
            warn = (f"Write {shown} to the Cosmo?\n\nThis erases the data "
                    "partition: apps, photos, messages, files. Writing takes several minutes.")
            go_text = "Erase and install"
        else:
            warn = (f"Write {shown} to the Cosmo?\n\nThis writes {', '.join(parts)}. "
                    "Your data partition is not changed.")
            go_text = "Install"
        box = QMessageBox(QMessageBox.Warning, "Install", warn, QMessageBox.Cancel, self)
        go = box.addButton(go_text, QMessageBox.AcceptRole)
        box.exec()
        if box.clickedButton() is not go:
            return
        for part, path in zip(parts, paths):
            room = self.app.partitions.get(part, {}).get("size")
            try:
                size = os.path.getsize(path)
            except OSError as e:
                QMessageBox.warning(self, "Install", str(e))
                return
            if room and size > room:
                QMessageBox.warning(self, "Install",
                                    f"{os.path.basename(path)} ({core.human_size(size)}) is larger "
                                    f"than the {part} partition ({core.human_size(room)}). Nothing "
                                    "was written.")
                return

        tag = shown

        def finished(ok, _m):
            if ok:
                self.app.installed_tag = tag
                self.app.changed.emit()
            else:
                QMessageBox.warning(self, "Install", "The install stopped part way. Press Install "
                                                     "again to retry: it writes the same files.")
        self.win.runner.start("Install", [MtkStep(f"Writing {', '.join(parts)}",
                                                  ["w", ",".join(parts), ",".join(paths)])],
                              on_finish=finished)

    def refresh(self):
        app = self.app
        busy = self.win.runner.running()
        rel = app.release
        loc = self.local()
        latest = app.latest_release()
        downloaded = set(core.downloaded_tags(app.paths))

        self._filling = True
        self.version_box.clear()
        for r in app.all_releases():
            bits = [r["name"] if r.get("custom") else r["tag"]]
            if r.get("custom"):
                bits.append("own images")
            if r["latest"]:
                bits.append("latest")
            if r["prerelease"]:
                bits.append("pre-release")
            if r["published"]:
                bits.append(r["published"][:10])
            if r["tag"] in downloaded and not r.get("custom"):
                bits.append("downloaded")
            if not r["online"] and not r.get("custom"):
                bits.append("not on GitHub")
            self.version_box.addItem("  ·  ".join(bits), r["tag"])
            if rel and r["tag"] == rel["tag"]:
                self.version_box.setCurrentIndex(self.version_box.count() - 1)
        if not self.version_box.count():
            self.version_box.addItem("No releases yet: check for updates", None)
        self._filling = False
        self.version_box.setEnabled(not busy and self.version_box.count() > 0 and rel is not None)
        self.local_pill.setVisible(rel is not None)
        custom = bool(rel and rel.get("custom"))
        self.local_pill.setText("Own images" if custom else "Downloaded" if loc else "Not downloaded")
        self.local_pill.setProperty("kind", "ok" if loc else "neutral")
        self.local_pill.style().unpolish(self.local_pill)
        self.local_pill.style().polish(self.local_pill)

        clear_layout(self.rel_body)
        if rel:
            bits = []
            if rel["published"]:
                bits.append(("Added " if custom else "Published ") + rel["published"][:10])
            if rel["assets"]:
                bits.append("download " + core.human_size(sum(x["size"] for x in rel["assets"].values())))
            if bits:
                self.rel_body.addWidget(label("  ·  ".join(bits), "muted"))
            if rel["url"]:
                lk = QLabel(f'<a href="{rel["url"]}">Release notes ↗</a>')
                lk.setOpenExternalLinks(True)
                self.rel_body.addWidget(lk)
            if custom:
                src = (loc or {}).get("source", {})
                has_manifest = bool((loc or {}).get("manifest"))
                if not has_manifest and src:
                    for p in (src.get("manifest"), src.get("boot"), src.get("rootfs")):
                        if p and os.path.isfile(os.path.join(os.path.dirname(p), "manifest.json")):
                            has_manifest = True
                            break
                for role, text in (("boot", "Boot"), ("dtbo", "dtbo"), ("rootfs", "Debian")):
                    if src.get(role):
                        lbl = QLabel(f"<b>{text}:</b> {src[role]}")
                        lbl.setProperty("class", "muted")
                        lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
                        self.rel_body.addWidget(lbl)
                if has_manifest:
                    chk = QLabel("<b>✓  Checksums verified</b>")
                    chk.setProperty("class", "muted")
                    chk.setAlignment(Qt.AlignCenter)
                    self.rel_body.addWidget(chk)
                else:
                    self.rel_body.addWidget(label(
                        "⚠  Your own images, not a release from GitHub.", "warnBox"))
            elif latest and rel["tag"] != latest["tag"]:
                self.rel_body.addWidget(label(
                    f"⚠  {rel['tag']} is an older release. The latest is {latest['tag']}; newer "
                    "releases fix bugs, so read the release notes before choosing an older one.",
                    "warnBox"))
            if rel["missing"]:
                self.rel_body.addWidget(label("This release is missing files Launchpad needs: "
                                              + ", ".join(rel["missing"]), "danger"))
        if app.release_error:
            self.rel_body.addWidget(label("Could not reach GitHub: " + app.release_error
                                          + (" Downloaded releases can still be installed."
                                             if downloaded else ""), "danger"))
        elif app.release_checked:
            self.rel_body.addWidget(label(f"Checked GitHub at {app.release_checked}.", "muted"))
        else:
            self.rel_body.addWidget(label("Not checked yet.", "muted"))
        self.check_btn.setEnabled(not busy)
        can_dl = bool(rel) and rel["online"] and not rel["missing"]
        self.dl_btn.setText("Download again" if loc else "Download")
        self.dl_btn.setProperty("kind", "secondary" if loc else "primary")
        self.dl_btn.style().unpolish(self.dl_btn)
        self.dl_btn.style().polish(self.dl_btn)
        self.dl_btn.setEnabled(not busy and can_dl)
        self.dl_btn.setVisible(not custom)
        self.del_btn.setText("Remove from list" if custom else "Delete download")
        self.del_btn.setVisible(bool(loc))
        self.del_btn.setEnabled(not busy)
        self.own_btn.setEnabled(not busy)

        clear_layout(self.step_rows)
        dev = app.device
        cosmo = bool(dev) and dev["is_cosmo"]
        can = app.ready and not busy and cosmo
        scr = app.screen
        backup = app.backup_of_this_unit()
        manifest = (loc or {}).get("manifest")
        supported_screens = manifest.get("screens") if manifest else ["nt36672"]

        def row(n, title, state, kind, detail, btn=None):
            r = QHBoxLayout()
            num = QLabel(str(n))
            num.setObjectName("stepNum")
            num.setProperty("kind", kind)
            num.setAlignment(Qt.AlignCenter)
            num.setFixedSize(30, 30)
            r.addWidget(num, 0, Qt.AlignTop)
            col = QVBoxLayout()
            col.setSpacing(2)
            tl = QHBoxLayout()
            tt = QLabel(title)
            tt.setObjectName("stepTitle")
            tl.addWidget(tt)
            tl.addWidget(pill(state, kind))
            tl.addStretch()
            col.addLayout(tl)
            col.addWidget(label(detail, "muted"))
            r.addLayout(col, 1)
            if btn:
                r.addWidget(btn, 0, Qt.AlignVCenter)
            self.step_rows.addLayout(r)

        if scr is None:
            row(1, "Screen check", "To do", "neutral", "Reads which screen this Cosmo has. Changes nothing.",
                self._b("Check screen", self.screen_check, can))
        elif scr[0] in supported_screens:
            row(1, "Screen check", "Supported", "ok", f"{scr[0].upper()} screen ({scr[1]}).")
        elif scr[0] == "ssd2092":
            row(1, "Screen check", "Stop", "fail",
                f"SSD2092 screen ({scr[1]}). Do not install the release image: it needs a kernel "
                "built for this screen.",
                self._link("SSD2092 guide", core.LINKS["cosmo_ssd2092"]))
        else:
            row(1, "Screen check", "Not supported", "fail",
                f"This Cosmo has a {scr[0]} screen ({scr[1]}), which is not supported by "
                f"this image (needs {', '.join(supported_screens)}).")

        if backup:
            row(2, "Backup", "Done", "ok", "Backup of this unit from "
                + backup["created"].replace("T", " ") + ".")
        else:
            row(2, "Backup", "Required", "neutral", "No good backup of this unit yet.",
                self._b("Go to Backups", lambda: self.win.show_page(2), cosmo))

        row(3, "Unlock bootloader", "Done" if self.unlocked_ack else "Once", "ok" if self.unlocked_ack
            else "neutral", "Needed once per Cosmo. Already unlocked? Skip this step.",
            None if self.unlocked_ack else self._b("Unlock…", self.unlock, can))

        ready = can and app.install_ready()
        why = []
        if not loc:
            why.append("download the release")
        if not (scr and scr[0] in supported_screens):
            why.append("pass the screen check")
        if not backup:
            why.append("make a backup")
        if app.installed_tag and dev:
            row(4, "Install", "Installed", "ok", f"{app.installed_tag} was written to this Cosmo.")
            # Finish only appears once the install has succeeded.
            row(5, "Finish", "Next", "ready", "Restarts the Cosmo into Debian. The first start takes "
                "a little longer, then setup opens by itself.",
                self._b("Disconnect and boot", self.win.device_page.finish, app.ready and not busy,
                        "danger"))
        else:
            if manifest:
                write_parts = core.manifest_partitions(manifest)
                write_desc = "Writes " + ", ".join(write_parts) + "."
            else:
                write_desc = "Writes boot, dtbo and the Debian image."
            row(4, "Install", "Ready" if ready else "Waiting", "ok" if ready else "neutral",
                write_desc + (" First: " + ", ".join(why) + "." if why else ""),
                self._b("Install…", self.install, ready, "primary"))

    def _b(self, text, slot, enabled, kind="secondary"):
        b = button(text, kind, slot)
        b.setEnabled(enabled)
        return b

    def _link(self, text, url):
        b = button(text + " ↗", "ghost", lambda: QDesktopServices.openUrl(QUrl(url)))
        return b


# ================================================================ main window

class ActivityPanel(QFrame):
    def __init__(self, runner):
        super().__init__()
        self.setObjectName("activity")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 12, 20, 14)
        lay.setSpacing(8)
        top = QHBoxLayout()
        self.status = QLabel("Idle")
        self.status.setObjectName("activityStatus")
        top.addWidget(self.status, 1)
        self.cancel_btn = button("Cancel", "ghost", runner.cancel)
        self.cancel_btn.setVisible(False)
        top.addWidget(self.cancel_btn)
        self.toggle = button("Show log", "ghost", self.toggle_log)
        top.addWidget(self.toggle)
        lay.addLayout(top)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(6)
        self.bar.setVisible(False)
        lay.addWidget(self.bar)
        self.log = QPlainTextEdit()
        self.log.setObjectName("log")
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(5000)
        self.log.setMinimumHeight(180)
        self.log.setVisible(False)
        lay.addWidget(self.log)

        runner.line.connect(self.add_line)
        runner.status.connect(self.status.setText)
        runner.progress.connect(self.set_progress)
        runner.cancellable.connect(self.cancel_btn.setVisible)
        runner.busy.connect(self.set_busy)
        runner.finished.connect(lambda ok, msg: self.status.setText(msg))

    def toggle_log(self):
        v = not self.log.isVisible()
        self.log.setVisible(v)
        self.toggle.setText("Hide log" if v else "Show log")

    def add_line(self, text, replace):
        if replace and self.log.blockCount() > 0:
            cur = self.log.textCursor()
            cur.movePosition(QTextCursor.End)
            cur.select(QTextCursor.BlockUnderCursor)
            cur.removeSelectedText()
            cur.insertText("\n" + text if self.log.blockCount() > 1 or cur.position() > 0 else text)
        else:
            self.log.appendPlainText(text)
        self.log.moveCursor(QTextCursor.End)

    def set_progress(self, done, total):
        if done is None or not total:
            self.bar.setRange(0, 0)
        else:
            self.bar.setRange(0, 1000)
            self.bar.setValue(int(done * 1000 / total))

    def set_busy(self, busy):
        self.bar.setVisible(busy)
        if not busy:
            self.cancel_btn.setVisible(False)


class MainWindow(QMainWindow):
    def __init__(self, app):
        super().__init__()
        self.app = app
        self.setWindowTitle(core.APP_NAME)
        self.resize(1080, 760)
        self.runner = Runner(app)

        root = QWidget()
        h = QHBoxLayout(root)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(0)

        side = QFrame()
        side.setObjectName("sidebar")
        side.setFixedWidth(230)
        sl = QVBoxLayout(side)
        sl.setContentsMargins(18, 26, 18, 20)
        sl.setSpacing(6)
        brand = QLabel(core.APP_NAME)
        brand.setObjectName("brand")
        sl.addWidget(brand)
        sub = QLabel("for Cosmo Communicator")
        sub.setObjectName("brandSub")
        sl.addWidget(sub)
        sl.addSpacing(22)
        self.nav = QButtonGroup(self)
        self.nav_buttons = []
        self.nav_badges = []
        for i, name in enumerate(["Setup", "Device", "Backups", "Install"]):
            b = QPushButton(name)
            b.setObjectName("nav")
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            bl = QHBoxLayout(b)
            bl.setContentsMargins(0, 0, 10, 0)
            bl.addStretch()
            badge = QLabel()
            badge.setObjectName("navBadge")
            badge.setAlignment(Qt.AlignCenter)
            badge.setAttribute(Qt.WA_TransparentForMouseEvents)
            badge.setVisible(False)
            bl.addWidget(badge)
            self.nav.addButton(b, i)
            self.nav_buttons.append(b)
            self.nav_badges.append(badge)
            sl.addWidget(b)
        sl.addStretch()
        self.device_chip = QLabel()
        self.device_chip.setObjectName("deviceChip")
        self.device_chip.setWordWrap(True)
        sl.addWidget(self.device_chip)
        ver = QLabel(f'<a href="{core.LINKS["launchpad"]}" style="text-decoration:none;color:#ffffff">'
                     f'Launchpad v{core.VERSION}</a>')
        ver.setObjectName("brandSub")
        ver.setAlignment(Qt.AlignCenter)
        ver.setOpenExternalLinks(True)
        ver.setCursor(Qt.PointingHandCursor)
        sl.addWidget(ver)
        h.addWidget(side)

        right = QVBoxLayout()
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(0)
        self.stack = QStackedWidget()
        self.setup_page = SetupPage(app, self)
        self.device_page = DevicePage(app, self)
        self.backups_page = BackupsPage(app, self)
        self.install_page = InstallPage(app, self)
        for p in (self.setup_page, self.device_page, self.backups_page, self.install_page):
            self.stack.addWidget(p)
        right.addWidget(self.stack, 1)
        self.activity = ActivityPanel(self.runner)
        right.addWidget(self.activity)
        h.addLayout(right, 1)
        self.setCentralWidget(root)

        self.nav.idClicked.connect(self.show_page)
        app.changed.connect(self.refresh)
        self.runner.busy.connect(lambda _: self.refresh())

    def show_page(self, i):
        self.stack.setCurrentIndex(i)
        self.nav_buttons[i].setChecked(True)
        if self.stack.widget(i) is self.install_page and self.app.ready:
            self.install_page.auto_check()

    def refresh(self):
        ready = self.app.ready
        for i, b in enumerate(self.nav_buttons):
            b.setEnabled(ready or i == 0)
        for badge, state in zip(self.nav_badges, self.app.nav_badges()):
            badge.setVisible(state is not None)
            if state:
                badge.setText(state[1])
                badge.setProperty("kind", state[0])
                badge.setMinimumWidth(22)
                badge.style().unpolish(badge)
                badge.style().polish(badge)
        dev = self.app.device
        if dev:
            self.device_chip.setText(("● Cosmo connected" if dev["is_cosmo"] else "● Unsupported device")
                                     + f"\nunit {core.unit_label(dev)}")
            self.device_chip.setProperty("kind", "ok" if dev["is_cosmo"] else "fail")
        else:
            self.device_chip.setText("○ No device")
            self.device_chip.setProperty("kind", "neutral")
        self.device_chip.style().unpolish(self.device_chip)
        self.device_chip.style().polish(self.device_chip)

    def closeEvent(self, ev):
        step = self.runner.step
        if self.runner.running() and step is not None and not step.cancellable:
            if isinstance(step, MtkStep) and step.args and step.args[0] in WRITE_COMMANDS:
                msg = ("The Cosmo is being written to. Closing now can leave it half written, "
                       "and it may not start.\n\nClose anyway?")
            else:
                msg = (f"\"{step.label}\" is still running. Closing now stops it, and its result "
                       "(for example a backup) will be incomplete.\n\nClose anyway?")
            if QMessageBox.warning(self, core.APP_NAME, msg,
                                   QMessageBox.Yes | QMessageBox.No) != QMessageBox.Yes:
                ev.ignore()
                return
        self.runner.abort("Stopped because Launchpad was closed.")
        ev.accept()


def load_fonts(qapp):
    fid = QFontDatabase.addApplicationFont(resource("fonts", "Nunito.ttf"))
    families = QFontDatabase.applicationFontFamilies(fid) if fid >= 0 else []
    family = families[0] if families else qapp.font().family()
    f = QFont(family, 10)
    qapp.setFont(f)
    return family


def apply_theme(qapp):
    """Fixed light look, independent of the desktop's colour scheme.

    Without this, dialogs take a dark system background while the style
    sheet sets dark text, and their text disappears.
    """
    qapp.setStyle("Fusion")
    pal = QPalette()
    colors = {
        QPalette.Window: "#f4f5fa", QPalette.WindowText: "#1d2033",
        QPalette.Base: "#ffffff", QPalette.AlternateBase: "#f1f2f8",
        QPalette.Text: "#1d2033", QPalette.Button: "#ffffff", QPalette.ButtonText: "#1d2033",
        QPalette.ToolTipBase: "#1d2033", QPalette.ToolTipText: "#ffffff",
        QPalette.Highlight: "#5b5bf0", QPalette.HighlightedText: "#ffffff",
        QPalette.Link: "#5b5bf0", QPalette.PlaceholderText: "#8a8ea8",
    }
    for role, value in colors.items():
        pal.setColor(role, QColor(value))
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        pal.setColor(QPalette.Disabled, role, QColor("#a6a9bf"))
    qapp.setPalette(pal)
    family = load_fonts(qapp)
    with open(resource("style.qss"), encoding="utf-8") as f:
        qapp.setStyleSheet(f.read().replace("@FONT@", family))


def main():
    qapp = QApplication(sys.argv)
    qapp.setApplicationName(core.APP_NAME)
    apply_theme(qapp)
    icon = resource("icon.png")
    if os.path.exists(icon):
        qapp.setWindowIcon(QIcon(icon))
    state = AppState()
    win = MainWindow(state)
    state.run_checks()
    setup_ok = state.checks and all(c.status == "ok" for c in state.checks)
    win.show_page(0 if not setup_ok else 1)
    win.show()
    return qapp.exec()
