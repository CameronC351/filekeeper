"""The app window's tiny web server.

It only listens on 127.0.0.1, and every request needs a secret that is handed to the window on launch
(so other programs, web pages and other users on the computer can't drive it). It shuts itself down when
the window closes.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import secrets as pysecrets
import socketserver
import sys
import threading
import time
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .. import paths
from .api import Controller, UserError

log = logging.getLogger("filekeeper")

COOKIE = "fk"
IDLE_SECONDS = 40         # the window pings every few seconds; this long without one means it was closed
FIRST_PING_SECONDS = 90   # how long to wait for the window to appear at all


def _index_html() -> bytes:
    try:
        return resources.files("filekeeper.ui").joinpath("static/index.html").read_bytes()
    except (FileNotFoundError, ModuleNotFoundError, OSError):  # inside a packaged app the page sits beside the code
        bundled = Path(getattr(sys, "_MEIPASS", ".")) / "filekeeper" / "ui" / "static" / "index.html"
        return bundled.read_bytes()


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, controller: Controller | None = None, token: str | None = None):
        super().__init__(("127.0.0.1", 0), Handler)
        self.controller = controller or Controller()
        self.token = token or pysecrets.token_urlsafe(24)
        self.last_ping = time.time()
        self.seen_ping = False
        self.started = time.time()
        self.stopping = threading.Event()

    def server_bind(self) -> None:
        # The standard version looks up the computer's own name (a network call that can hang for a long time
        # on a slow or locked-down network). Only the loopback address is ever used here, so skip it.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    @property
    def port(self) -> int:
        return self.server_address[1]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/?t={self.token}"

    def watch_window(self) -> None:
        """Stop when the window has gone away."""
        while not self.stopping.wait(2):
            now = time.time()
            if (self.seen_ping and now - self.last_ping > IDLE_SECONDS) or (
                not self.seen_ping and now - self.started > FIRST_PING_SECONDS
            ):
                log.info("The window was closed; stopping.")
                self.stop()

    def stop(self) -> None:
        self.stopping.set()
        threading.Thread(target=self.shutdown, daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    server: Server
    protocol_version = "HTTP/1.1"
    server_version = "FileKeeper"

    def log_message(self, fmt: str, *args) -> None:  # keep the console quiet
        log.debug("ui: " + fmt, *args)

    # ---- plumbing

    def _send(self, status: int, body: bytes, ctype: str = "application/json", headers: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
                         "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, status: int = 200) -> None:
        self._send(status, json.dumps(data).encode())

    def _host_ok(self) -> bool:
        return self.headers.get("Host", "") in (f"127.0.0.1:{self.server.port}", f"localhost:{self.server.port}")

    def _authorised(self) -> bool:
        cookies = SimpleCookie(self.headers.get("Cookie", ""))
        given = cookies[COOKIE].value if COOKIE in cookies else self.headers.get("X-FK-Token", "")
        return hmac.compare_digest(given, self.server.token)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length > 1_000_000:
            raise UserError("Request too large")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            raise UserError("Bad request") from None
        return data if isinstance(data, dict) else {}

    # ---- routes

    def do_GET(self) -> None:  # noqa: N802
        if not self._host_ok():
            return self._send(HTTPStatus.FORBIDDEN, b"{}")
        url = urlparse(self.path)
        if url.path == "/":
            token = parse_qs(url.query).get("t", [""])[0]
            if token and hmac.compare_digest(token, self.server.token):  # first visit: set the cookie, drop the secret from the URL
                return self._send(HTTPStatus.FOUND, b"", headers={
                    "Location": "/", "Set-Cookie": f"{COOKIE}={self.server.token}; Path=/; HttpOnly; SameSite=Strict"})
            if not self._authorised():
                return self._send(HTTPStatus.FORBIDDEN, b"Open FileKeeper from its own window.", "text/plain")
            return self._send(200, _index_html(), "text/html; charset=utf-8")
        if not self._authorised():
            return self._send(HTTPStatus.FORBIDDEN, b"{}")
        self._api("GET", url)

    def do_POST(self) -> None:  # noqa: N802
        origin = self.headers.get("Origin")
        if (not self._host_ok() or not self._authorised()
                or (origin and origin not in (f"http://127.0.0.1:{self.server.port}", f"http://localhost:{self.server.port}"))
                or not self.headers.get("Content-Type", "").startswith("application/json")):
            return self._send(HTTPStatus.FORBIDDEN, b"{}")
        self._api("POST", urlparse(self.path))

    def _api(self, method: str, url) -> None:
        c = self.server.controller
        try:
            route = (method, url.path)
            if route == ("GET", "/api/ping"):
                self.server.last_ping, self.server.seen_ping = time.time(), True
                return self._json({"ok": True})
            if route == ("POST", "/api/quit"):
                self._json({"ok": True})
                return self.server.stop()
            if method == "GET":
                q = parse_qs(url.query)
                table = {
                    "/api/state": c.snapshot,
                    "/api/job": c.job_status,
                    "/api/unsafe": c.unsafe_items,
                    "/api/outlook": c.outlook_status,
                    "/api/upload/signin": c.upload_signin_status,
                    "/api/folders": c.folder_list,
                    "/api/ai/models": c.ai_models,
                    "/api/update": lambda: c.update_info(q.get("force", ["0"])[0] == "1"),
                    "/api/applemail": c.apple_mail_accounts,
                    "/api/log": lambda: {"text": c.log_tail(int(q.get("lines", ["200"])[0]))},
                }
                if url.path in table:
                    return self._json(table[url.path]())
            else:
                body = self._body()
                table = {
                    "/api/setup": lambda: c.first_run(body.get("root", ""), int(body.get("lookback_days", 365)),
                                                      int(body.get("interval_minutes", 30))),
                    "/api/run": lambda: c.run(body.get("task", "")),
                    "/api/account/imap": lambda: c.add_imap(body.get("kind", "other"), body.get("email", ""),
                                                            body.get("password", ""), body.get("name"),
                                                            body.get("host"), body.get("port")),
                    "/api/account/local": lambda: c.add_local(body.get("kind", "folder"), body.get("path"),
                                                              body.get("account_id"), body.get("name")),
                    "/api/account/outlook": lambda: c.start_outlook(body.get("email", ""), body.get("client_id", ""),
                                                                    body.get("name")),
                    "/api/update/install": c.install_update,
                    "/api/update/skip": lambda: c.skip_update(body.get("version", "")),
                    "/api/upload/add": lambda: c.add_upload(body.get("provider", ""), body.get("values") or {},
                                                            body.get("path", ""), body.get("name") or None,
                                                            body.get("include_existing", True)),
                    "/api/upload/signin": lambda: c.start_upload_signin(body.get("provider", ""), body.get("path", ""),
                                                                        body.get("name") or None,
                                                                        body.get("include_existing", True)),
                    "/api/upload/reconnect": lambda: c.reconnect_upload(body.get("name", ""), body.get("values") or {}),
                    "/api/upload/remove": lambda: c.remove_upload(body.get("name", "")),
                    "/api/upload/enabled": lambda: c.set_upload_enabled(body.get("name", ""), bool(body.get("enabled"))),
                    "/api/account/password": lambda: c.update_password(body.get("name", ""), body.get("password", "")),
                    "/api/account/remove": lambda: c.remove_account(body.get("name", "")),
                    "/api/account/enabled": lambda: c.set_account_enabled(body.get("name", ""), bool(body.get("enabled"))),
                    "/api/release": lambda: c.release(int(body.get("id", 0))),
                    "/api/settings": lambda: c.save_settings(body),
                    "/api/ai": lambda: c.set_ai(bool(body.get("enabled")), body.get("key"), body.get("provider"), body.get("model")),
                    "/api/schedule": lambda: c.set_schedule(bool(body.get("on"))),
                }
                if url.path in table:
                    return self._json(table[url.path]())
            self._json({"error": "Not found"}, 404)
        except UserError as exc:
            self._json({"error": str(exc)}, 400)
        except Exception as exc:  # noqa: BLE001 - never leak a traceback to the page; it is in the log
            log.exception("ui request failed: %s %s", method, url.path)
            self._json({"error": f"Something went wrong: {exc}"}, 500)


# --------------------------------------------------------------------------- running it


def _info_file():
    return paths.data_dir() / "ui.json"


def existing_instance() -> str | None:
    """URL of an app window server that is already running for this user, if there is one."""
    import urllib.error
    import urllib.request

    try:
        info = json.loads(_info_file().read_text(encoding="utf-8"))
        req = urllib.request.Request(f"http://127.0.0.1:{info['port']}/api/ping",
                                     headers={"X-FK-Token": info["token"]})
        with urllib.request.urlopen(req, timeout=2) as resp:
            if resp.status == 200:
                return f"http://127.0.0.1:{info['port']}/?t={info['token']}"
    except (OSError, ValueError, KeyError, urllib.error.URLError):
        pass
    return None


def serve(open_window: bool = True) -> int:
    from ..runtime import setup_logging
    from . import launcher

    setup_logging(scheduled=True)  # log to the file only; there is no console
    found = existing_instance()
    if found:
        if open_window:
            launcher.open_window(found)
        return 0
    server = Server()
    server.controller.request_quit = server.stop
    paths.ensure_private_dir(paths.data_dir())
    fd = os.open(_info_file(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"port": server.port, "token": server.token, "pid": os.getpid()}, fh)
    threading.Thread(target=server.watch_window, daemon=True).start()
    log.info("FileKeeper window at port %s", server.port)
    if open_window:
        launcher.open_window(server.url)
    else:
        print(server.url, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        try:
            _info_file().unlink()
        except OSError:
            pass
    return 0
