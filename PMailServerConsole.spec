# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for P Mail Server Console (Python 3.12+).

Build from the repository root:

    pip install -r requirements.txt pyinstaller
    pyinstaller PMailServerConsole.spec

Result: dist/PMailServerConsole/PMailServerConsole(.exe)  (onedir layout)

Run the frozen app with NO commands at all (SMTP, POP3 and the web UI
start automatically; the console prints the web interface link):

    PMailServerConsole.exe

A leading legacy "serve" argument is still accepted and ignored.

Config lookup (mail_server/main.py, frozen build):
  - config.json is searched in the directory that contains the exe file
    itself (sys.executable), NOT inside the PyInstaller bundle/temp
    directory (sys._MEIPASS).
  - on startup the frozen app also chdirs to the exe directory, so relative
    paths from config.json (storage_root, archive.root, sqlite URL) land
    next to the executable too.
  - an explicit --config FILE argument still overrides the default.
When running from source ("python -m mail_server") behaviour is unchanged:
config.json in the current working directory.

After the build config.example.json is copied next to the exe; copy it to
config.json for the first run.
"""

import shutil
from pathlib import Path

ROOT = Path(SPECPATH)  # noqa: F821  (provided by PyInstaller)

datas = [
    (str(ROOT / "static"), "static"),
    (str(ROOT / "tools" / "create_tables.sql"), "tools"),
]
binaries = []
hiddenimports = [
    # uvicorn resolves its loop/protocol/lifespan implementations dynamically
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.protocols.websockets.wsproto_impl",
    "uvicorn.protocols.websockets.websockets_impl",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    # installed via uvicorn[standard]; keep explicit so the frozen app works
    # even if the extras are resolved only at runtime
    "websockets",
    "httptools",
    # runtime dependencies
    "aiosmtpd",
    "aiosmtpd.smtp",
    "aiosmtpd.controller",
    "sqlalchemy",
    "sqlalchemy.dialects.sqlite",
    "sqlalchemy.dialects.mysql",
    "mysql",
    "mysql.connector",
    "httpx",
]

a = Analysis(
    [str(ROOT / "mail_server" / "__main__.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "tests",
        "pytest",
        "tkinter",
    ],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="PMailServerConsole",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="PMailServerConsole",
)

# PyInstaller 6.x puts datas into the contents directory (dist/
# PMailServerConsole/_internal), but the app looks for config next to the exe
# file itself. Copy the example config there so the first run is:
#   copy config.example.json config.json  ->  PMailServerConsole.exe
_dist_dir = Path(DISTPATH) / "PMailServerConsole"
try:
    _dist_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "config.example.json", _dist_dir / "config.example.json")
except OSError as _exc:  # pragma: no cover - non-fatal build convenience
    print(f"WARNING: could not copy config.example.json next to the exe: {_exc}")
