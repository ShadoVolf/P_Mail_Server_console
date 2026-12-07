# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for P Mail Server Console (Python 3.12+).

Build from the repository root:

    pip install -r requirements.txt pyinstaller
    pyinstaller PMailServerConsole.spec

Result: dist/PMailServerConsole/PMailServerConsole(.exe)  (onedir layout)

The web UI (static/), the example config and the SQL bootstrap script are
bundled as data files. mail_server/webapp.py resolves static/ as
Path(__file__).parent.parent / "static"; inside a frozen app that path points
into the bundle root (sys._MEIPASS), so the frozen app serves the same web UI
as when run with "python -m mail_server".

config.json is NOT bundled: it stays next to the executable (default value of
--config is "config.json", resolved against the current working directory).
Copy config.example.json to config.json before the first run.
"""

from pathlib import Path

ROOT = Path(SPECPATH)  # noqa: F821  (provided by PyInstaller)

datas = [
    (str(ROOT / "static"), "static"),
    (str(ROOT / "config.example.json"), "."),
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
