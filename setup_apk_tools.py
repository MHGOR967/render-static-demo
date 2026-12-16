#!/usr/bin/env python3
"""Install pinned Android signing tools and a JRE into the build artifact."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parent
DEST = ROOT / ".android-tools"
DOWNLOADS = (
    ("https://dl.google.com/android/repository/build-tools_r35_linux.zip", "sha1", "2cfaa0bbb2336e9ec18ed3ecea84fa2e2af607bc"),
    ("https://github.com/adoptium/temurin17-binaries/releases/download/jdk-17.0.21.1%2B2/OpenJDK17U-jre_x64_linux_hotspot_17.0.21.1_2.tar.gz", "sha256", "5a092a0bc21de4c3d855480edd7945be9cfe157b38cdb84dac280511893bb009"),
)


def download(url: str, algorithm: str, expected: str, destination: Path) -> None:
    digest = hashlib.new(algorithm)
    request = urllib.request.Request(url, headers={"User-Agent": "VidLynx-Android-Tools/1.0"})
    with urllib.request.urlopen(request, timeout=120) as source, destination.open("wb") as target:
        while True:
            chunk = source.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            target.write(chunk)
    if digest.hexdigest() != expected:
        raise RuntimeError("Android signing tool checksum mismatch")


def main() -> None:
    if os.uname().sysname != "Linux" or os.uname().machine != "x86_64":
        raise RuntimeError("APK tools require Linux x86_64")
    with tempfile.TemporaryDirectory(prefix="vidlynx-tools-") as tmp:
        tmpdir = Path(tmp)
        android_zip = tmpdir / "android.zip"
        jre_tar = tmpdir / "jre.tar.gz"
        for (url, algorithm, checksum), target in zip(DOWNLOADS, (android_zip, jre_tar)):
            download(url, algorithm, checksum, target)
        unpacked = tmpdir / "unpacked"
        unpacked.mkdir()
        with zipfile.ZipFile(android_zip) as z:
            for name in z.namelist():
                parts = Path(name).parts
                if name.startswith("/") or ".." in parts:
                    raise RuntimeError("Invalid Android archive path")
            z.extractall(unpacked)
        candidates = list(unpacked.glob("*/lib/apksigner.jar"))
        if len(candidates) != 1:
            raise RuntimeError("Android tools archive has unexpected layout")
        tools_dir = candidates[0].parent.parent
        jre_extract = tmpdir / "java"
        jre_extract.mkdir()
        with tarfile.open(jre_tar, "r:gz") as tar:
            tar.extractall(jre_extract, filter="data")
        java_roots = [p for p in jre_extract.iterdir() if (p / "bin/java").is_file()]
        if len(java_roots) != 1:
            raise RuntimeError("Java archive has unexpected layout")
        staged = tmpdir / "staged"
        staged.mkdir()
        shutil.move(str(tools_dir), staged / "build-tools")
        shutil.move(str(java_roots[0]), staged / "jre")
        (staged / "build-tools/zipalign").chmod(0o755)
        (staged / "jre/bin/java").chmod(0o755)
        signer = staged / "apksigner"
        signer.write_text('#!/bin/sh\nROOT="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"\nexec "$ROOT/jre/bin/java" -Xmx192m -jar "$ROOT/build-tools/lib/apksigner.jar" "$@"\n')
        signer.chmod(0o755)
        aligner = staged / "zipalign"
        aligner.write_text('#!/bin/sh\nROOT="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"\nexport LD_LIBRARY_PATH="$ROOT/build-tools/lib64${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"\nexec "$ROOT/build-tools/zipalign" "$@"\n')
        aligner.chmod(0o755)
        subprocess.run([str(signer), "version"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30)
        if DEST.exists():
            shutil.rmtree(DEST)
        shutil.move(str(staged), DEST)
    print("APK signing tools installed and checked")


if __name__ == "__main__":
    main()
