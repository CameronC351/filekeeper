"""Passwords and API keys.

Secrets go into the OS keychain (macOS Keychain, Secret Service on Linux).
Machines without a usable keychain — headless Linux boxes, mostly — fall back
to a 0600 JSON file in the config directory, and say so.
"""

from __future__ import annotations

import json
import logging
import os

from . import paths

SERVICE = "filekeeper"
log = logging.getLogger(__name__)

_keyring_ok: bool | None = None


def _keyring():
    global _keyring_ok
    if _keyring_ok is False or os.environ.get("FILEKEEPER_NO_KEYRING"):
        return None
    try:
        import keyring
        from keyring.backends import fail

        if isinstance(keyring.get_keyring(), fail.Keyring):
            raise RuntimeError("no keyring backend")
        _keyring_ok = True
        return keyring
    except Exception as exc:  # noqa: BLE001 - any failure means "use the file"
        if _keyring_ok is None:
            log.warning("System keychain unavailable (%s); storing secrets in %s", exc, paths.secrets_fallback_file())
        _keyring_ok = False
        return None


def _read_file() -> dict[str, str]:
    path = paths.secrets_fallback_file()
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _write_file(data: dict[str, str]) -> None:
    path = paths.secrets_fallback_file()
    paths.ensure_private_dir(path.parent)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, path)


def get(key: str) -> str | None:
    kr = _keyring()
    if kr is not None:
        try:
            value = kr.get_password(SERVICE, key)
            if value is not None:
                return value
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not read %s from the keychain: %s", key, exc)
    return _read_file().get(key)


def set(key: str, value: str) -> str:
    """Store a secret; returns where it went ("keychain" or the fallback path)."""
    kr = _keyring()
    if kr is not None:
        try:
            kr.set_password(SERVICE, key, value)
            return "keychain"
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not write to the keychain (%s); using the secrets file", exc)
    data = _read_file()
    data[key] = value
    _write_file(data)
    return str(paths.secrets_fallback_file())


def delete(key: str) -> None:
    kr = _keyring()
    if kr is not None:
        try:
            kr.delete_password(SERVICE, key)
        except Exception:  # noqa: BLE001 - absent is fine
            pass
    data = _read_file()
    if key in data:
        del data[key]
        _write_file(data)


def anthropic_key() -> str | None:
    return os.environ.get("ANTHROPIC_API_KEY") or get("anthropic")
