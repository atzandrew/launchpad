"""PyInstaller spec for the bundled mtk executable.

Builds a one-file mtk binary that ships alongside Launchpad.
Run from the repo root:

    pip install pyinstaller mtkclient
    pyinstaller mtk.spec
"""
import sys

NAME = "mtk"

a = Analysis(
    ["mtk_cli.py"],
    hiddenimports=["Cryptodome", "Cryptodome.Cipher", "Cryptodome.Cipher.AES",
                   "Cryptodome.Hash", "Cryptodome.Hash.SHA256", "Cryptodome.Util",
                   "Cryptodome.Util.Padding"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(pyz, a.scripts, a.binaries, a.datas, name=NAME, console=True)
