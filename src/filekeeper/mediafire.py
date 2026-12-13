"""A small MediaFire uploader (rclone has no MediaFire support).

Built from MediaFire's public API documentation (Core API 1.5). It needs a free "application" made in
your MediaFire account (Account Settings → Developers), whose app id (and API key) identify FileKeeper;
the password is only ever sent to mediafire.com, in the body of a POST over https.

It never reads, lists or deletes anything you already have in MediaFire beyond looking up the folders it
uploads into.
"""

from __future__ import annotations

import hashlib
import logging
import time
from pathlib import Path
from urllib.parse import quote

import requests

log = logging.getLogger("filekeeper.mediafire")

BASE = "https://www.mediafire.com"
TOKEN_SECONDS = 8 * 60          # a version-1 session token lasts 10 minutes; renew early
POLL_SECONDS = 2
POLL_LIMIT = 90                 # about three minutes of waiting for MediaFire to finish processing a file


class MediaFireError(Exception):
    def __init__(self, message: str, code: int | str | None = None):
        super().__init__(message)
        self.code = code


def _unwrap(payload: dict) -> dict:
    return payload.get("response", payload) if isinstance(payload, dict) else {}


class MediaFire:
    def __init__(self, email: str, password: str, app_id: str, api_key: str = "", *, base: str = BASE,
                 session: requests.Session | None = None):
        self.email, self.password, self.app_id, self.api_key = email, password, app_id, api_key or ""
        self.base = base.rstrip("/")
        self.http = session or requests.Session()
        self.token: str | None = None
        self.token_at = 0.0
        self.folders: dict[tuple[str, ...], str | None] = {(): None}

    # ------------------------------------------------------------------ plumbing

    def _call(self, path: str, *, params: dict | None = None, data: dict | None = None,
              headers: dict | None = None, body=None, retries: int = 3) -> dict:
        query = {"response_format": "json", **(params or {})}
        url = f"{self.base}{path}"
        for attempt in range(retries):
            try:
                if body is not None:        # a file upload: the bytes are the body, everything else is in the URL
                    resp = self.http.post(url, params=query, data=body, headers=headers, timeout=300)
                elif data is not None:      # signing in: the password travels in the body, never in the URL
                    resp = self.http.post(url, data={**query, **data}, headers=headers, timeout=60)
                else:
                    resp = self.http.post(url, params=query, headers=headers, timeout=60)
            except requests.RequestException as exc:
                if attempt + 1 == retries:
                    raise MediaFireError(f"could not reach MediaFire: {exc.__class__.__name__}") from None
                time.sleep(2 ** attempt)
                continue
            try:
                payload = _unwrap(resp.json())
            except ValueError:
                raise MediaFireError(f"MediaFire sent an answer FileKeeper couldn't read (HTTP {resp.status_code})") from None
            if payload.get("result") == "Error":
                code = payload.get("error")
                if str(code).lstrip("+-") == "261" and attempt + 1 < retries:     # rate limit
                    time.sleep(3 * (attempt + 1))
                    continue
                raise MediaFireError(payload.get("message") or f"MediaFire error {code}", code)
            return payload
        raise MediaFireError("MediaFire did not answer")

    def login(self) -> None:
        signature = hashlib.sha1(
            (self.email + self.password + self.app_id + self.api_key).encode("utf-8")).hexdigest()  # noqa: S324 - the documented scheme
        payload = self._call("/api/1.5/user/get_session_token.php", data={
            "email": self.email, "password": self.password, "application_id": self.app_id,
            "signature": signature, "token_version": "1"})
        self.token = payload.get("session_token")
        if not self.token:
            raise MediaFireError("MediaFire did not give a session token")
        self.token_at = time.time()

    def _session(self) -> str:
        if not self.token or time.time() - self.token_at > TOKEN_SECONDS:
            self.login()
        return self.token  # type: ignore[return-value]

    def _authed(self, path: str, **kw) -> dict:
        base_params = kw.pop("params", {})
        for attempt in (0, 1):
            params = {**base_params, "session_token": self._session()}
            if hasattr(kw.get("body"), "seek"):
                kw["body"].seek(0)                      # a retry must send the whole file again
            try:
                return self._call(path, params=params, **kw)
            except MediaFireError as exc:
                if attempt == 0 and str(exc.code).lstrip("+-") in ("105", "99"):   # token expired: sign in again
                    self.token = None
                    continue
                raise
        raise MediaFireError("could not stay signed in")

    # ------------------------------------------------------------------ folders

    def ensure_folder(self, parts: tuple[str, ...]) -> str | None:
        """Folder key for a path under the account's top level, creating missing folders. () is the top level."""
        if parts in self.folders:
            return self.folders[parts]
        parent = self.ensure_folder(parts[:-1])
        key = None
        try:
            info = self._authed("/api/1.5/folder/get_info.php", params={"folder_path": "/".join(parts)})
            key = (info.get("folder_info") or {}).get("folderkey")
        except MediaFireError:
            key = None
        if not key:
            params = {"foldername": parts[-1]}
            if parent:
                params["parent_key"] = parent
            try:
                made = self._authed("/api/1.5/folder/create.php", params=params)
                key = made.get("folder_key") or (made.get("folder") or {}).get("folderkey")
            except MediaFireError as exc:
                if str(exc.code).lstrip("+-") not in ("144", "159"):
                    raise
                info = self._authed("/api/1.5/folder/get_info.php", params={"folder_path": "/".join(parts)})
                key = (info.get("folder_info") or {}).get("folderkey")
        if not key:
            raise MediaFireError(f"could not find or create the MediaFire folder {'/'.join(parts)}")
        self.folders[parts] = key
        return key

    # ------------------------------------------------------------------ files

    def upload(self, local: Path, folder: tuple[str, ...], *, name: str | None = None) -> str:
        """Upload one file into `folder`; returns MediaFire's quick key for it."""
        folder_key = self.ensure_folder(folder)
        size = local.stat().st_size
        sha = hashlib.sha256()
        with open(local, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                sha.update(chunk)
        filename = name or local.name
        headers = {"x-filename": quote(filename), "x-filesize": str(size), "x-filehash": sha.hexdigest(),
                   "Content-Type": "application/octet-stream"}
        params = {"action_on_duplicate": "replace"}
        if folder_key:
            params["folder_key"] = folder_key
        with open(local, "rb") as fh:
            sent = self._authed("/api/unversioned/upload/simple.php", params=params, headers=headers, body=fh)
        upload = sent.get("doupload") or {}
        if isinstance(upload, list):
            upload = upload[0] if upload else {}
        if str(upload.get("result", "0")) not in ("0",):
            raise MediaFireError(f"MediaFire refused {filename} (code {upload.get('result')})", upload.get("result"))
        key = upload.get("key")
        if not key:
            raise MediaFireError(f"MediaFire did not accept {filename}")
        return self._wait(key, filename)

    def _wait(self, upload_key: str, filename: str) -> str:
        for _ in range(POLL_LIMIT):
            polled = self._authed("/api/unversioned/upload/poll_upload.php", params={"key": upload_key})
            info = polled.get("doupload") or {}
            if isinstance(info, list):
                info = info[0] if info else {}
            if str(info.get("result", "0")) != "0":
                raise MediaFireError(f"MediaFire could not store {filename} (code {info.get('result')})", info.get("result"))
            if str(info.get("status")) == "99":
                err = info.get("fileerror")
                if err and str(err) not in ("0", "13"):                       # 13 = the same file is already there
                    raise MediaFireError(f"MediaFire rejected {filename} (file error {err})", err)
                return str(info.get("quickkey") or "")
            time.sleep(POLL_SECONDS)
        raise MediaFireError(f"MediaFire took too long to finish {filename}")

    # ------------------------------------------------------------------ whole-run helpers

    def test(self, folder: tuple[str, ...]) -> str:
        """Sign in and make sure the destination folder exists. Returns a short description."""
        self.login()
        self.ensure_folder(folder)
        return "connected"
