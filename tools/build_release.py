"""Build a native PyInstaller bundle and a documentation-inclusive ZIP."""

from __future__ import annotations

import hashlib
import importlib.util
import platform
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
APP_DIR = DIST / "PMailServerConsole"
RELEASE_DIR = DIST / "releases"


def main() -> int:
    if importlib.util.find_spec("PyInstaller") is None:
        print("PyInstaller is missing. Install it with: python -m pip install pyinstaller")
        return 2
    if (
        importlib.util.find_spec("mysql") is None
        or importlib.util.find_spec("mysql.connector") is None
    ):
        print("mysql-connector-python is missing. Install requirements.txt before building.")
        return 2

    subprocess.run(
        [
            sys.executable,
            "-m",
            "PyInstaller",
            "--clean",
            "--noconfirm",
            "PMailServerConsole.spec",
        ],
        cwd=ROOT,
        check=True,
    )
    if not APP_DIR.is_dir():
        raise RuntimeError(f"PyInstaller output directory not found: {APP_DIR}")

    system = platform.system().lower()
    machine = platform.machine().lower().replace("amd64", "x86_64")
    archive_name = f"P_Mail_Server_console-{system}-{machine}.zip"
    RELEASE_DIR.mkdir(parents=True, exist_ok=True)
    archive_path = RELEASE_DIR / archive_name
    prefix = f"P_Mail_Server_console-{system}-{machine}"
    included = [ROOT / "README.md", ROOT / "config.example.json"]
    included.extend(sorted((ROOT / "docs").glob("*.md")))
    included.extend(
        ROOT / "tools" / name
        for name in ("install_firewall_rules.ps1", "remove_firewall_rules.ps1")
    )

    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(APP_DIR.rglob("*")):
            if path.is_file():
                archive.write(path, (Path(prefix) / "PMailServerConsole" / path.relative_to(APP_DIR)).as_posix())
        for path in included:
            archive.write(path, (Path(prefix) / path.relative_to(ROOT)).as_posix())

    digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    checksum_path = archive_path.with_suffix(archive_path.suffix + ".sha256")
    checksum_path.write_text(f"{digest}  {archive_name}\n", encoding="ascii")
    print(f"Release archive: {archive_path}")
    print(f"SHA-256: {checksum_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
