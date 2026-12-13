# PyInstaller recipe for the FileKeeper app. Build with:  python packaging/build.py
import os
import sys

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))
VERSION = os.environ.get("FILEKEEPER_VERSION", "0.0.0")
WINDOWS, MAC = sys.platform == "win32", sys.platform == "darwin"

hidden = collect_submodules("keyring.backends") + collect_submodules("anthropic") + ["filekeeper.ui.static"]
datas = [(os.path.join(ROOT, "src", "filekeeper", "ui", "static"), "filekeeper/ui/static")]
datas += collect_data_files("certifi") + collect_data_files("msal")

binaries = []
vendor = os.path.join(ROOT, "packaging", "vendor", "rclone.exe" if WINDOWS else "rclone")
if os.path.isfile(vendor):                      # rclone is bundled so cloud backups work with nothing else to install
    binaries.append((vendor, "bin"))

icon = os.path.join(ROOT, "packaging", "icons", "filekeeper.ico" if WINDOWS else "filekeeper.icns" if MAC else "filekeeper.png")

a = Analysis(
    [os.path.join(ROOT, "packaging", "entry.py")],
    pathex=[os.path.join(ROOT, "src")],
    binaries=binaries,
    datas=datas,
    hiddenimports=hidden,
    excludes=["tkinter", "test", "unittest", "pytest", "twisted"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="FileKeeper",
    console=not (WINDOWS or MAC),               # the Windows and Mac apps open a window, not a terminal
    icon=icon,
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name="FileKeeper", upx=False)

if MAC:
    app = BUNDLE(
        coll,
        name="FileKeeper.app",
        icon=icon,
        bundle_identifier="com.filekeeper.app",
        version=VERSION,
        info_plist={
            "CFBundleName": "FileKeeper",
            "CFBundleDisplayName": "FileKeeper",
            "CFBundleShortVersionString": VERSION,
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "11.0",
            "LSApplicationCategoryType": "public.app-category.productivity",
        },
    )
