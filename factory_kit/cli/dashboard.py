"""The local-only dashboard server of ``factorykit serve``.

A read-only, loopback-only projection of the status observation, its
safe task-board projection and the repository's local git state: a
:class:`http.server.ThreadingHTTPServer` bound to ``127.0.0.1`` that
serves exactly seven static assets (``/``, ``/dashboard.js``,
``/dashboard.css``, ``/tasks.js``, ``/tasks.css``, ``/git.js`` and
``/git.css``) out of the package and three JSON endpoints,
``/api/v1/status``, ``/api/v1/tasks`` and ``/api/v1/git``. A request
without exactly one ``Host`` header naming this server's own authority
(the port omitted only when it is the canonical 80), a foreign or
duplicate ``Origin``, or a cross-site ``Sec-Fetch-Site`` is refused;
any method other than GET is 405, any other path 404, and error bodies
are a generic word, never the failing detail. No CORS headers are ever
emitted.

All API endpoints require exactly one ``Authorization: Bearer`` of the
per-run access code, compared in constant time on bytes. The code never
appears in a URL, a log or a response. The status answer is the
count-only reduction of :func:`reduced` — never an item, never a field
of one; the tasks answer is the caller's explicitly safe projection;
the git answer is the shallow, redacted snapshot of
:func:`factory_kit.cli.git_view.snapshot`. A failing observation is a
generic 503. Every response carries ``Cache-Control: no-store``,
``X-Content-Type-Options: nosniff`` and a content security policy
limited to ``'self'`` with no form action and no framing. The server
writes no access log and resolves no names: :class:`_LoopbackServer`
binds without the stdlib's hostname lookup.
"""

import json
import secrets
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from typing import cast

from factory_kit.cli import git_view
from factory_kit.config.flow import STAGES
from factory_kit.diagnostics.views import DONE_BUCKETS, HELD_BUCKETS

__all__ = ["ACCESS_HEADERS", "make_server", "new_access_code", "reduced"]

_STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8"),
    "/dashboard.css": ("dashboard.css", "text/css; charset=utf-8"),
    "/tasks.js": ("tasks.js", "text/javascript; charset=utf-8"),
    "/tasks.css": ("tasks.css", "text/css; charset=utf-8"),
    "/git.js": ("git.js", "text/javascript; charset=utf-8"),
    "/git.css": ("git.css", "text/css; charset=utf-8"),
}

_ASSET_ROOT = Path(__file__).with_name("static")

#: Headers on every response, errors included.
ACCESS_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy":
        "default-src 'self'; form-action 'none'; frame-ancestors 'none'",
}


def new_access_code() -> str:
    """A fresh per-run access code (256 bits, URL-safe)."""
    return secrets.token_urlsafe(32)


def reduced(payload: dict) -> dict:
    """The count-only projection of a status observation: stage counts
    for the stages on the flow/held/done allowlist, and the number of
    stuck works. No item field ever crosses."""
    allowed = STAGES + HELD_BUCKETS + DONE_BUCKETS
    return {'version': 1,
            'stages': [{'stage': g['stage'], 'count': len(g['items'])}
                       for g in payload['stages'] if g['stage'] in allowed],
            'stuck': len(payload['stuck'])}


def _authorities(port: int) -> set[str]:
    """The exact ``Host`` authorities this server answers: its
    ``127.0.0.1:<port>``, the port omitted only when it is 80."""
    authority = f"127.0.0.1:{port}"
    return {authority, "127.0.0.1"} if port == 80 else {authority}


class _LoopbackServer(ThreadingHTTPServer):
    """A threading HTTP server that never resolves a hostname.

    ``HTTPServer.server_bind`` calls :func:`socket.getfqdn` on the bind
    address; the observation is offline and the dashboard only ever
    answers its literal ``127.0.0.1`` authority, so the lookup is
    skipped entirely."""

    def server_bind(self) -> None:
        # HTTPServer normally resolves the hostname; observation is offline.
        TCPServer.server_bind(self)
        address = cast("tuple[str, int]", self.server_address)
        self.server_name, self.server_port = address[:2]


def make_server(port: int, access_code: str,
                observe: Callable[[], dict], *,
                repo: str | None = None,
                tasks: Callable[[], dict] | None = None
                ) -> ThreadingHTTPServer:
    """A loopback dashboard server bound to ``127.0.0.1:port`` (port 0
    picks a free one), not yet serving.

    ``observe`` is called afresh for every authorized ``/api/v1/status``
    request and ``tasks`` for every authorized ``/api/v1/tasks`` request;
    ``repo`` is the explicit repository for ``/api/v1/git`` and is never
    replaced by the server's working directory. Their exceptions become
    a generic 503.
    """
    key = access_code.encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        server: ThreadingHTTPServer
        server_version = "factorykit"
        sys_version = ""

        def log_message(self, format: str, *args: object) -> None:
            pass

        # -- generic answers ---------------------------------------- #

        def _send(self, status: int, body: bytes,
                  content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for name, value in ACCESS_HEADERS.items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _deny(self, status: int) -> None:
            self._send(status, b"error\n", "text/plain; charset=utf-8")

        def _access_ok(self) -> bool:
            authorities = _authorities(self.server.server_port)
            hosts = self.headers.get_all("Host") or []
            if len(hosts) != 1 or hosts[0] not in authorities:
                return False
            origin = self.headers.get_all("Origin") or []
            if len(origin) > 1 or (origin and origin[0] not in
                                   {f"http://{a}" for a in authorities}):
                return False
            sites = self.headers.get_all("Sec-Fetch-Site") or []
            return sites in ([], ["none"], ["same-origin"])

        def _authorized(self) -> bool:
            headers = self.headers.get_all("Authorization") or []
            if len(headers) != 1:
                return False
            parts = headers[0].split(" ", 1)
            if len(parts) != 2 or parts[0] != "Bearer":
                return False
            return secrets.compare_digest(parts[1].encode("utf-8"), key)

        # -- routing ------------------------------------------------ #

        def do_GET(self) -> None:  # noqa: N802 (stdlib naming)
            if not self._access_ok():
                self._deny(403)
                return
            if self.path in _STATIC:
                name, content_type = _STATIC[self.path]
                body = (_ASSET_ROOT / name).read_bytes()
                self._send(200, body, content_type)
                return
            if self.path in ("/api/v1/status", "/api/v1/tasks",
                             "/api/v1/git"):
                if not self._authorized():
                    self._deny(401)
                    return
                try:
                    if self.path == "/api/v1/status":
                        data = reduced(observe())
                    elif self.path == "/api/v1/tasks" and tasks is not None:
                        data = tasks()
                    elif self.path == "/api/v1/git" and repo is not None:
                        data = git_view.snapshot(repo)
                    else:
                        raise ValueError("no provider configured")
                    body = json.dumps(data, sort_keys=True).encode("utf-8")
                except Exception:
                    self._deny(503)
                    return
                self._send(200, body, "application/json")
                return
            self._deny(404)

        def do_POST(self) -> None:  # noqa: N802
            self._deny(405)

        do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = do_POST

        def send_error(self, code: int, message: str | None = None,
                       explain: str | None = None) -> None:
            # The stdlib error page echoes the request path back; this
            # server only ever answers the generic word.
            self._deny(code)

    server = _LoopbackServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    return server
