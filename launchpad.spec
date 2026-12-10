"""PyInstaller spec for Launchpad.

Builds a one-file binary on Linux and Windows, and a .app bundle on
macOS.  Run from the repo root:

    pip install pyinstaller PySide6 zstandard
    pyinstaller launchpad.spec
"""
import os
import sys

NAME = "Launchpad"

datas = [
    ("launchpad/style.qss", "launchpad"),
    ("launchpad/fonts", "launchpad/fonts"),
]
if os.path.exists("launchpad/icon.png"):
    datas.append(("launchpad/icon.png", "launchpad"))

excludes = [
    "PySide6.QtWebEngine", "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets",
    "PySide6.QtQml", "PySide6.QtQuick", "PySide6.QtQuickWidgets",
    "PySide6.Qt3DCore", "PySide6.Qt3DRender", "PySide6.Qt3DInput",
    "PySide6.Qt3DLogic", "PySide6.Qt3DAnimation", "PySide6.Qt3DExtras",
    "PySide6.QtMultimedia", "PySide6.QtMultimediaWidgets",
    "PySide6.QtBluetooth", "PySide6.QtNfc",
    "PySide6.QtSensors", "PySide6.QtPositioning",
    "PySide6.QtTest", "PySide6.QtDesigner", "PySide6.QtHelp",
    "PySide6.QtPdf", "PySide6.QtPdfWidgets",
]

icon = None
if sys.platform == "win32" and os.path.exists("launchpad/icon.ico"):
    icon = "launchpad/icon.ico"
elif sys.platform == "darwin" and os.path.exists("launchpad/icon.icns"):
    icon = "launchpad/icon.icns"

a = Analysis(
    ["launchpad.py"],
    datas=datas,
    excludes=excludes,
    noarchive=False,
)
pyz = PYZ(a.pure)

if sys.platform == "darwin":
    exe = EXE(pyz, a.scripts, exclude_binaries=True, name=NAME, icon=icon, console=False)
    coll = COLLECT(exe, a.binaries, a.datas, name=NAME)
    app = BUNDLE(coll, name=f"{NAME}.app", icon=icon,
                 bundle_identifier="com.atzandrew.launchpad")
else:
    exe = EXE(pyz, a.scripts, a.binaries, a.datas, name=NAME, icon=icon, console=False)
