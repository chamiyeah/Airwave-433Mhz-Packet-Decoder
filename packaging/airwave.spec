# PyInstaller recipe for the Airwave desktop app. Run through packaging/build.py,
# which sets AIRWAVE_VERSION and, on Windows, AIRWAVE_WIN_VERSION_FILE.
import os
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).parent
ICONS = ROOT / "src" / "screenshots"
VERSION = os.environ["AIRWAVE_VERSION"]

analysis = Analysis(
    [str(ROOT / "airwave_desktop.py")],
    pathex=[str(ROOT)],
    datas=[
        (str(ROOT / "index.html"), "."),
        (str(ROOT / "VERSION"), "."),
        (str(ICONS / "icon.png"), "src/screenshots"),
    ],
    hiddenimports=(
        collect_submodules("uvicorn")
        + collect_submodules("keyring.backends")
        + collect_submodules("psycopg")
    ),
    excludes=["pytest"],
)
pyz = PYZ(analysis.pure)

if sys.platform == "darwin":
    exe = EXE(
        pyz,
        analysis.scripts,
        exclude_binaries=True,
        name="Airwave",
        console=False,
        icon=str(ICONS / "icon.icns"),
    )
    collected = COLLECT(exe, analysis.binaries, analysis.datas, name="Airwave")
    app = BUNDLE(
        collected,
        name="Airwave.app",
        icon=str(ICONS / "icon.icns"),
        bundle_identifier="io.github.chamiyeah.airwave",
        version=VERSION,
        info_plist={
            "CFBundleDisplayName": "Airwave",
            "CFBundleName": "Airwave",
            "CFBundleShortVersionString": VERSION,
            "CFBundleVersion": VERSION,
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "11.0",
        },
    )
elif sys.platform == "win32":
    exe = EXE(
        pyz,
        analysis.scripts,
        analysis.binaries,
        analysis.datas,
        name="Airwave",
        console=False,
        icon=str(ICONS / "icon.ico"),
        version=os.environ["AIRWAVE_WIN_VERSION_FILE"],
    )
else:
    exe = EXE(
        pyz,
        analysis.scripts,
        analysis.binaries,
        analysis.datas,
        name="airwave",
        console=True,
    )
