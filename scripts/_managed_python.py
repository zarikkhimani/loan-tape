"""Provision the reviewed x64 CPython build for source installs and CI."""

import hashlib
import os
import platform
import shutil
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

from _support import ROOT

BUILD = "20261201"
VERSION = "3.12.16"
# GitHub release asset SHA-256 digests from astral-sh/python-build-standalone.
ARCHIVES = {
    "win32": (
        "x86_64-pc-windows-msvc",
        "952f83b16f7e8023bac5e1c48dba9e4c1b9a14d63341eb5433c05869093acb97",
    ),
    "linux": (
        "x86_64-unknown-linux-gnu",
        "9c494efad4224aa6f6ed2e0083ff26abd2a743c6698451fd99758974b453a617",
    ),
}


def extract_verified(archive: Path, expected: str, destination: Path) -> None:
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise ValueError("Python archive SHA-256 mismatch. Installation stopped.")
        stream.seek(0)
        with tarfile.open(fileobj=stream, mode="r:gz") as package:
            package.extractall(destination, filter="data")


def managed_python() -> Path:
    if platform.machine().lower() not in {"amd64", "x86_64"} or sys.platform not in ARCHIVES:
        raise ValueError("Provide a trusted Python 3.12.16 or later 3.12 build on this platform.")
    target, expected = ARCHIVES[sys.platform]
    parent = ROOT / ".local"
    destination = parent / f"cpython-{VERSION}-{BUILD}-{target}"
    relative_python = Path("python/python.exe" if os.name == "nt" else "python/bin/python3.12")
    python = destination / relative_python
    if destination.exists():
        if not python.is_file():
            raise ValueError(f"Incomplete managed Python directory: {destination}")
        return python
    parent.mkdir(exist_ok=True)
    asset = f"cpython-{VERSION}%2B{BUILD}-{target}-install_only_stripped.tar.gz"
    url = f"https://github.com/astral-sh/python-build-standalone/releases/download/{BUILD}/{asset}"
    with tempfile.TemporaryDirectory(prefix="python-stage-", dir=parent) as temporary:
        stage = Path(temporary)
        archive = stage / "runtime.tar.gz"
        with urllib.request.urlopen(url, timeout=120) as response, archive.open("xb") as output:
            shutil.copyfileobj(response, output)
        unpacked = stage / "unpacked"
        unpacked.mkdir()
        extract_verified(archive, expected, unpacked)
        if not (unpacked / relative_python).is_file():
            raise ValueError("Expected Python executable missing from the verified archive.")
        unpacked.rename(destination)
    return python
