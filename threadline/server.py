"""Serve the Threadline browser from a snapshot store."""

from __future__ import annotations

import copy
import errno
import json
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from socketserver import TCPServer
from urllib.parse import parse_qs, urlsplit

from .changes import review_changes
from .coverage import set_review
from .logs import get_logger
from .query_api import UnknownQuery, query_api
from .service import SnapshotStore, ThreadlineError

logger = get_logger(__name__)

ASSETS = {
    "/": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/workflow.js": ("workflow.js", "text/javascript"),
    "/method.js": ("method.js", "text/javascript"),
    "/review_data.js": ("review_data.js", "text/javascript"),
    "/codefirst.js": ("codefirst.js", "text/javascript"),
    "/theme.js": ("theme.js", "text/javascript"),
    "/styles.css": ("styles.css", "text/css"),
}


class BoundedHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, *args):
        self.slots = threading.BoundedSemaphore(8)
        super().__init__(*args)

    def server_bind(self):
        # This loopback-only service needs no reverse DNS lookup at startup.
        TCPServer.server_bind(self)
        self.server_name = "localhost"
        self.server_port = self.server_address[1]

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            logger.warning("refused a request from %s: all 8 request slots are busy", client_address[0])
            try:
                request.sendall(b"HTTP/1.0 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n")
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def handle_error(self, request, client_address):
        # The default prints a traceback to standard error; a dropped connection is not worth one.
        if isinstance(sys.exception(), (ConnectionError, TimeoutError)):
            logger.debug("connection from %s ended early: %r", client_address[0], sys.exception())
        else:
            logger.error("request from %s failed", client_address[0], exc_info=sys.exception())

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def make_server(
    root,
    host="127.0.0.1",
    port=4173,
    retention=2,
    base=None,
    source_roots=None,
    exclude=None,
    change_files=None,
    any_port_if_busy=False,
):
    store = SnapshotStore(root, retention=retention, source_roots=source_roots, exclude=exclude)
    store.refresh()

    def enrich(candidate):
        if base:
            changes = review_changes(root, base, change_files, candidate)
            candidate.current["changes"] = changes

    enrich(store)
    lock = threading.Lock()
    ledger_lock = threading.Lock()
    token = secrets.token_urlsafe(32)
    allowed_hosts = set()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            # One line per API request would bury the review URL in the terminal, so these need --log-level debug.
            logger.debug("%s %s", self.address_string(), format % args)

        def log_error(self, format, *args):
            logger.warning("%s %s", self.address_string(), format % args)

        def reply(self, code, body, content_type="application/json"):
            if not isinstance(body, bytes):
                encoded = bytearray()
                for chunk in json.JSONEncoder(ensure_ascii=False).iterencode(body):
                    encoded.extend(chunk.encode())
                    if len(encoded) > 4 * 1024 * 1024:
                        break
                body = bytes(encoded)
            if len(body) > 4 * 1024 * 1024:
                code, body = (
                    413,
                    b'{"error":"Response exceeds 4 MiB; narrow the source roots or request a smaller page"}',
                )
                content_type = "application/json"
            self.send_response(code)
            self.send_header("Content-Type", content_type + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'",
            )
            self.end_headers()
            self.wfile.write(body)

        def setup(self):
            self.request.settimeout(5)
            super().setup()

        def authorized_host(self):
            if self.headers.get("Host") not in allowed_hosts or len(self.headers.get_all("Host", [])) != 1:
                self.reply(403, {"error": "Host must match this loopback server"})
                return False
            return True

        def do_GET(self):
            if not self.authorized_host():
                return
            # Pin the store for the whole request, even while refresh publishes a replacement.
            pinned = store
            request = urlsplit(self.path)
            path = request.path
            query = parse_qs(request.query)
            try:
                if path == "/api/session":
                    return self.reply(200, {"token": token})
                if path.startswith("/api/"):
                    try:
                        return self.reply(200, query_api(pinned, path, query))
                    except UnknownQuery:
                        return self.reply(404, {"error": "Not found"})
                if path in ASSETS:
                    name, mime = ASSETS[path]
                    return self.reply(200, files("threadline.static").joinpath(name).read_bytes(), mime)
                if path == "/favicon.ico":
                    return self.reply(204, b"", "image/x-icon")
                return self.reply(404, {"error": "Not found"})
            except (ThreadlineError, ValueError) as exc:
                return self.reply(400, {"error": str(exc)})

        def do_POST(self):
            nonlocal store
            if not self.authorized_host():
                return
            request = urlsplit(self.path)
            if request.path not in ("/api/reindex", "/api/review"):
                return self.reply(404, {"error": "Not found"})
            origin = self.headers.get("Origin")
            if origin and origin != "http://" + self.headers.get("Host"):
                return self.reply(403, {"error": "Cross-origin requests are not allowed"})
            supplied_token = self.headers.get("X-Threadline-Token", "")
            if not supplied_token.isascii() or not secrets.compare_digest(supplied_token, token):
                return self.reply(403, {"error": "A session token is required to change anything"})
            if request.path == "/api/review":
                # The only request that writes to the project: one review record in .threadline/reviews.json.
                query = parse_qs(request.query)
                pinned = store
                try:
                    with ledger_lock:
                        return self.reply(
                            200,
                            set_review(
                                pinned,
                                query.get("symbol", [""])[0],
                                query.get("snapshot", [None])[0],
                                query.get("action", [""])[0],
                            ),
                        )
                except (ThreadlineError, ValueError, OSError) as exc:
                    logger.warning("review of %s was not recorded: %s", query.get("symbol", [""])[0], exc)
                    return self.reply(400, {"error": str(exc)})
            if not lock.acquire(blocking=False):
                return self.reply(409, {"error": "Refresh already in progress"})
            started = time.monotonic()
            try:
                candidate = SnapshotStore(root, retention=retention, source_roots=source_roots, exclude=exclude)
                candidate._models = dict(store._models)
                candidate._order = copy.copy(store._order)
                candidate.refresh()
                candidate._models[candidate.current_id] = copy.deepcopy(candidate.current)
                enrich(candidate)
                store = candidate
                server.threadline_store = candidate
                logger.info("refreshed to snapshot %s in %.2fs", candidate.current_id, time.monotonic() - started)
                self.reply(200, candidate.summary())
            except (ThreadlineError, ValueError, OSError) as exc:
                logger.warning(
                    "refresh failed after %.2fs; the previous snapshot stays: %s", time.monotonic() - started, exc
                )
                self.reply(400, {"error": str(exc), "notice": "Previous snapshot is still available"})
            finally:
                lock.release()

    if host != "127.0.0.1":
        raise ValueError("Threadline must bind to IPv4 loopback")
    try:
        server = BoundedHTTPServer((host, port), Handler)
    except OSError as exc:
        if not (any_port_if_busy and exc.errno == errno.EADDRINUSE):
            raise
        server = BoundedHTTPServer((host, 0), Handler)
    allowed_hosts.update({f"127.0.0.1:{server.server_port}", f"localhost:{server.server_port}"})
    server.threadline_store = store
    logger.info("serving %s on http://127.0.0.1:%d/ (snapshot %s)", store.root, server.server_port, store.current_id)
    return server
