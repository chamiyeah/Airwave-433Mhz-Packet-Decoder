"""Build the Airwave desktop app for the current OS and package it for release.

    python packaging/build.py

Outputs one file in dist/release/:
    Airwave-<version>-windows-<arch>.exe
    Airwave-<version>-macos-<arch>.zip     (contains Airwave.app)
    Airwave-<version>-linux-<arch>.tar.gz  (contains the airwave binary)

The version comes from the VERSION file. On a GitHub tag build the tag must be
v<VERSION>, so a release can never ship with a mismatched version number.
"""

import os
import platform
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD_DIR = ROOT / "build" / "pyinstaller"
RELEASE_DIR = ROOT / "dist" / "release"


def read_version() -> str:
    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    if os.environ.get("GITHUB_REF_TYPE") == "tag":
        tag = os.environ.get("GITHUB_REF_NAME", "")
        if tag != f"v{version}":
            sys.exit(f"Tag {tag!r} does not match VERSION {version!r}; expected tag v{version}.")
    return version


def architecture() -> str:
    machine = platform.machine().lower()
    return {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get(machine, machine)


def platform_name() -> str:
    if sys.platform == "darwin":
        return "macos"
    if sys.platform == "win32":
        return "windows"
    return "linux"


def write_windows_version_file(version: str) -> Path:
    numbers = [int(part) for part in version.split("-")[0].split(".")[:4] if part.isdigit()]
    numbers += [0] * (4 - len(numbers))
    four = tuple(numbers[:4])
    text = f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={four}, prodvers={four}, mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'Chamiyeah'),
      StringStruct('FileDescription', 'Airwave rtl_433 dashboard'),
      StringStruct('FileVersion', '{version}'),
      StringStruct('InternalName', 'Airwave'),
      StringStruct('OriginalFilename', 'Airwave.exe'),
      StringStruct('ProductName', 'Airwave'),
      StringStruct('ProductVersion', '{version}')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"""
    path = BUILD_DIR / "windows_version.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def run_pyinstaller(version: str) -> Path:
    env = dict(os.environ, AIRWAVE_VERSION=version)
    if sys.platform == "win32":
        env["AIRWAVE_WIN_VERSION_FILE"] = str(write_windows_version_file(version))
    dist = BUILD_DIR / "dist"
    subprocess.run(
        [
            sys.executable, "-m", "PyInstaller", str(ROOT / "packaging" / "airwave.spec"),
            "--noconfirm", "--clean", "--distpath", str(dist), "--workpath", str(BUILD_DIR / "work"),
        ],
        check=True,
        cwd=ROOT,
        env=env,
    )
    return dist


def package(dist: Path, version: str) -> Path:
    RELEASE_DIR.mkdir(parents=True, exist_ok=True)
    stem = f"Airwave-{version}-{platform_name()}-{architecture()}"
    if sys.platform == "darwin":
        output = RELEASE_DIR / f"{stem}.zip"
        output.unlink(missing_ok=True)
        # ditto keeps the bundle's symlinks and code signature intact.
        subprocess.run(["ditto", "-c", "-k", "--keepParent", str(dist / "Airwave.app"), str(output)], check=True)
    elif sys.platform == "win32":
        output = RELEASE_DIR / f"{stem}.exe"
        shutil.copy2(dist / "Airwave.exe", output)
    else:
        output = RELEASE_DIR / f"{stem}.tar.gz"
        with tarfile.open(output, "w:gz") as archive:
            archive.add(dist / "airwave", arcname=f"{stem}/airwave")
            archive.add(ROOT / "src" / "screenshots" / "icon.png", arcname=f"{stem}/airwave.png")
            archive.add(ROOT / "README.md", arcname=f"{stem}/README.md")
    return output


def main() -> None:
    version = read_version()
    output = package(run_pyinstaller(version), version)
    print(f"Built {output}")
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as handle:
            handle.write(f"asset={output}\n")


if __name__ == "__main__":
    main()
