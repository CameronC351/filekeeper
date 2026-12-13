"""Builds the downloadable app for the computer it runs on.

    pip install .  pyinstaller
    python packaging/build.py

Windows → FileKeeper-<version>-windows-<x64|arm64>-setup.exe  (needs Inno Setup 6: https://jrsoftware.org/isinfo.php)
          and a portable .zip
macOS   → FileKeeper-<version>-macos-<arm64|x64>.dmg
Linux   → FileKeeper-<version>-linux-<x64|arm64>.tar.gz
Everything lands in dist/release/. Windows installers can only be built on Windows, and so on:
the GitHub workflow in .github/workflows/build.yml builds all of them.
"""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from filekeeper import __version__  # noqa: E402

DIST = ROOT / "dist"
OUT = DIST / "release"


def arch() -> str:
    machine = platform.machine().lower()
    return "arm64" if machine in ("arm64", "aarch64") else "x64"


def run(cmd: list[str], **kw) -> None:
    print("+", " ".join(str(c) for c in cmd), flush=True)
    subprocess.run(cmd, check=True, **kw)


def find_iscc() -> str | None:
    found = shutil.which("iscc")
    if found:
        return found
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"), os.environ.get("LOCALAPPDATA")):
        if base:
            for sub in ("Inno Setup 6", "Programs/Inno Setup 6"):
                cand = Path(base) / sub / "ISCC.exe"
                if cand.is_file():
                    return str(cand)
    return None


def pyinstaller() -> None:
    env = {**os.environ, "FILEKEEPER_VERSION": __version__}
    run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--distpath", str(DIST),
         "--workpath", str(ROOT / "build"), str(ROOT / "packaging" / "filekeeper.spec")], env=env, cwd=ROOT)


def windows() -> list[Path]:
    app = DIST / "FileKeeper"
    OUT.mkdir(parents=True, exist_ok=True)
    made = []
    zip_path = OUT / f"FileKeeper-{__version__}-windows-{arch()}-portable.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for p in app.rglob("*"):
            if p.is_file():
                z.write(p, Path("FileKeeper") / p.relative_to(app))
    made.append(zip_path)
    iscc = find_iscc()
    if iscc:
        run([iscc, f"/DAppVersion={__version__}", f"/DArch={arch()}", f"/DSourceDir={app}", f"/DOutDir={OUT}",
             str(ROOT / "packaging" / "windows" / "filekeeper.iss")])
        made.append(OUT / f"FileKeeper-{__version__}-windows-{arch()}-setup.exe")
    else:
        print("Inno Setup (iscc) not found: only the portable zip was built. Install it from https://jrsoftware.org/isinfo.php")
    return made


def macos() -> list[Path]:
    app = DIST / "FileKeeper.app"
    run(["codesign", "--force", "--deep", "--sign", "-", str(app)])  # ad-hoc signature: required for Apple silicon to run it
    run(["codesign", "--verify", "--deep", "--strict", str(app)])
    stage = DIST / "dmg"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    run(["ditto", str(app), str(stage / "FileKeeper.app")])
    (stage / "Applications").symlink_to("/Applications")
    OUT.mkdir(parents=True, exist_ok=True)
    dmg = OUT / f"FileKeeper-{__version__}-macos-{arch()}.dmg"
    dmg.unlink(missing_ok=True)
    run(["hdiutil", "create", "-volname", "FileKeeper", "-srcfolder", str(stage), "-ov", "-format", "UDZO", str(dmg)])
    shutil.rmtree(stage, ignore_errors=True)
    return [dmg]


def linux() -> list[Path]:
    OUT.mkdir(parents=True, exist_ok=True)
    stage = DIST / "linux-stage" / f"FileKeeper-{__version__}"
    shutil.rmtree(stage.parent, ignore_errors=True)
    stage.mkdir(parents=True)
    shutil.copytree(DIST / "FileKeeper", stage / "FileKeeper", symlinks=True)
    for name in ("install.sh", "uninstall.sh"):
        shutil.copy2(ROOT / "packaging" / "linux" / name, stage / name)
    shutil.copy2(ROOT / "packaging" / "icons" / "filekeeper-256.png", stage / "filekeeper.png")
    (stage / "README.txt").write_text("Run ./install.sh to install for your user, or run FileKeeper/FileKeeper directly.\n")
    target = OUT / f"FileKeeper-{__version__}-linux-{arch()}.tar.gz"
    with tarfile.open(target, "w:gz") as tf:
        tf.add(stage, arcname=stage.name)
    shutil.rmtree(stage.parent, ignore_errors=True)
    return [target]


def main() -> int:
    argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter).parse_args()
    shutil.rmtree(DIST, ignore_errors=True)
    pyinstaller()
    made = windows() if sys.platform == "win32" else macos() if sys.platform == "darwin" else linux()
    print("\nBuilt:")
    for p in made:
        print(f"  {p}  ({p.stat().st_size / 1024 / 1024:.1f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
