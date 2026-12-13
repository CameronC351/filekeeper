"""Downloads rclone (the cloud-backup engine) into packaging/vendor/ so the app can bundle it.

The download is checked against the SHA-256 list published beside it. Run: python packaging/fetch_rclone.py
"""

import hashlib
import io
import platform
import sys
import urllib.request
import zipfile
from pathlib import Path

VERSION = "v1.76.1"
BASE = f"https://downloads.rclone.org/{VERSION}"
VENDOR = Path(__file__).parent / "vendor"


def target() -> str:
    machine = platform.machine().lower()
    arch = "arm64" if machine in ("arm64", "aarch64") else "amd64"
    osname = {"win32": "windows", "darwin": "osx"}.get(sys.platform, "linux")
    return f"{osname}-{arch}"


def get(url: str) -> bytes:
    import ssl

    try:  # python.org Python on a Mac has no root certificates of its own; certifi supplies them
        import certifi

        context = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        context = ssl.create_default_context()
    request = urllib.request.Request(url, headers={"User-Agent": "build-script"})  # the host refuses Python's default
    with urllib.request.urlopen(request, timeout=120, context=context) as r:  # noqa: S310 (fixed https host)
        return r.read()


def main() -> None:
    name = f"rclone-{VERSION}-{target()}.zip"
    sums = get(f"{BASE}/SHA256SUMS").decode()
    expected = next((line.split()[0] for line in sums.splitlines() if line.strip().endswith(" " + name)), None)
    if not expected:
        raise SystemExit(f"{name} is not in rclone's checksum list")
    data = get(f"{BASE}/{name}")
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected:
        raise SystemExit(f"checksum mismatch for {name}: expected {expected}, got {actual}")
    exe = "rclone.exe" if sys.platform == "win32" else "rclone"
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        member = next(m for m in z.namelist() if m.endswith("/" + exe))
        VENDOR.mkdir(exist_ok=True)
        (VENDOR / exe).write_bytes(z.read(member))
    (VENDOR / exe).chmod(0o755)
    print(f"rclone {VERSION} ({target()}) verified and saved to {VENDOR / exe}")


if __name__ == "__main__":
    main()
